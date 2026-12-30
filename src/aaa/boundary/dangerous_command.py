"""危险命令清单：规则与穿透口径取自 `openai/codex` 的 `shell-command/src/command_safety`。

删除按目标判定，保留嵌套命令与 Windows 外部程序启动规则。

判定只用来**发现**危险命令，不用来证明命令安全：解析不了的形态不触发拦截，交给调用方按
「未命中」放行。脚本解析使用 tree-sitter 的 bash 语法，不手写解析器。
"""

import json
import os
import re
import shlex
import subprocess
from typing import Callable, List, Optional, Sequence
from urllib.parse import urlsplit

from .critical_path import Hit, Paths, shell_target

MAX_WRAPPER_DEPTH = 8

WINDOWS_DANGEROUS = "Windows 危险命令（拉起外部程序）"

_SHELL_TYPES = {"sh": "sh", "bash": "bash", "zsh": "zsh"}
# 解释器选项里带着值的几个：它们的值是下一个 argv，不能当成脚本。
_OPTIONS_WITH_VALUE = frozenset({"-o", "-O", "--rcfile", "--init-file"})
# 裸词里出现这些字符即可能触发展开或转义，不作字面量。
_DYNAMIC_CHARS = set("{}*?[]\\~^#$`")


# ---------------------------------------------------------------------------
# POSIX：删除与包装穿透
# ---------------------------------------------------------------------------

def _executable_name(raw: str, windows=None) -> Optional[str]:
    """可执行名：路径最后一段；Windows 下再去盘符、可执行后缀并转小写。"""
    if windows is None:
        windows = os.name == "nt"
    if windows:
        name = re.split(r"[/\\]", raw)[-1]
        if not name:
            return None
        if len(name) >= 2 and name[1] == ":" and name[0].isascii() and name[0].isalpha():
            name = name[2:]
        name = name.lower()
        for suffix in (".exe", ".cmd", ".bat", ".com"):
            if name.endswith(suffix):
                return name[: -len(suffix)]
        return name or None
    return raw.rsplit("/", 1)[-1] or None


class _ShellWord(str):
    """静态值供包装层使用，只有目标判定才解释语法节点。"""

    def __new__(cls, value, node):
        word = super().__new__(cls, value)
        word.node = node
        return word


def _delete_hit(args, paths, *, native=False):
    targets = []
    recursive = literal = False
    options = True
    for arg in args:
        if options and arg == "--":
            options = False
        elif options and arg.startswith("-") and arg != "-":
            if native:
                recursive |= arg.lower() in ("-recurse", "-r")
                literal |= arg.lower() == "-literalpath"
            else:
                recursive |= arg == "--recursive" or (not arg.startswith("--") and bool(set(arg) & set("rR")))
        elif native and arg.lower() in ("/s", "/q", "/f", "/a", "/p"):
            recursive |= arg.lower() == "/s"
        else:
            targets.append(arg)
    for target in targets:
        if isinstance(target, _ShellWord):
            hit = shell_target(target.node, paths, recursive)
        elif native:
            value = target.strip('"')
            if recursive and re.fullmatch(r"\$\(.*\)", value):
                return Hit("substitution", target, "递归删除的目标完全来自命令替换")
            value = re.sub(r"(?i)\$(?:env:userprofile|home)\b|%userprofile%", lambda _: paths.home, value)
            value = re.sub(r"(?i)\$(?:env:)?\w+|%\w+%", "", value)
            hit = paths.check(target, value=value, glob=not literal, expand_home=True)
        else:
            hit = paths.check(target)
        if hit:
            return hit
    return None


_SUDO_OPTIONS_WITH_VALUE = frozenset({
    "-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "-R", "-a", "-c",
    "--user", "--group", "--close-from", "--chdir", "--host", "--prompt",
    "--role", "--type", "--other-user", "--command-timeout", "--chroot",
    "--auth-type", "--login-class",
})
_SUDO_SHORT_VALUE_CHARS = frozenset("ugCDhprtUTRca")
_ENV_FLAGS_NO_VALUE = frozenset({"-i", "--ignore-environment", "-0", "--null", "-v", "--debug"})
_ENV_OPTIONS_WITH_VALUE = frozenset({"-u", "--unset", "-C", "--chdir"})
_ENV_SPLIT_OPTIONS = frozenset({"-S", "--split-string"})


def _after_sudo_prefix(command: Sequence[str]) -> List[str]:
    index = 1
    while index < len(command):
        argument = command[index]
        if argument == "--":
            index += 1
            break
        if argument in _SUDO_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if argument.startswith("--"):
            index += 1
            continue
        if argument.startswith("-") and len(argument) > 1:
            consumes_next = False
            for pos, ch in enumerate(argument[1:]):
                if ch in _SUDO_SHORT_VALUE_CHARS:
                    if pos == len(argument) - 2:
                        consumes_next = True
                    break
            index += 2 if consumes_next else 1
            continue
        name, sep, _ = argument.partition("=")
        if sep and name and not name.startswith("-"):
            index += 1
            continue
        break
    return list(command[index:])


def _after_env_prefix(command: Sequence[str]) -> List[str]:
    pending = list(command[1:])
    index = 0
    split_count = 0
    while index < len(pending):
        argument = pending[index]
        if argument == "--":
            index += 1
            break
        if argument in _ENV_FLAGS_NO_VALUE:
            index += 1
            continue
        if argument in _ENV_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if argument.startswith(("--unset=", "--chdir=")):
            index += 1
            continue
        split_arg: Optional[str] = None
        consume = 1
        if argument in _ENV_SPLIT_OPTIONS:
            if index + 1 >= len(pending):
                return []
            split_arg = pending[index + 1]
            consume = 2
        elif argument.startswith("--split-string="):
            split_arg = argument.split("=", 1)[1]
        elif argument.startswith("-") and not argument.startswith("--") and len(argument) > 1:
            flags = argument[1:]
            pos = 0
            while pos < len(flags):
                ch = flags[pos]
                if ch in ("i", "0", "v"):
                    pos += 1
                    continue
                if ch == "S":
                    rest = flags[pos + 1:]
                    if rest:
                        split_arg = rest
                        consume = 1
                    else:
                        if index + 1 >= len(pending):
                            return []
                        split_arg = pending[index + 1]
                        consume = 2
                    break
                if ch in ("u", "C"):
                    index += 1 if pos + 1 < len(flags) else 2
                    flags = ""
                    break
                break
            else:
                index += 1
                continue
            if not flags:
                continue
        if split_arg is not None:
            split_count += 1
            if split_count > MAX_WRAPPER_DEPTH:
                return []
            try:
                parts = shlex.split(split_arg)
            except ValueError:
                return []
            pending = parts + pending[index + consume:]
            index = 0
            continue
        if argument.startswith("--") and "=" in argument:
            index += 1
            continue
        name, sep, _ = argument.partition("=")
        if sep and name and not name.startswith("-"):
            index += 1
            continue
        break
    return pending[index:]


def _after_exec_prefix(command: Sequence[str]) -> List[str]:
    index = 1
    while index < len(command):
        argument = command[index]
        if argument == "--":
            index += 1
            break
        if argument == "-a":
            index += 2
            continue
        if argument.startswith("-") and not argument.startswith("--") and len(argument) > 1:
            flags = set(argument[1:])
            if argument.endswith("a") and flags <= {"a", "c", "l"}:
                index += 2
                continue
            if flags <= {"c", "l"}:
                index += 1
                continue
            if argument[1] == "a":
                index += 1
                continue
        break
    return list(command[index:])


def _after_command_prefix(command: Sequence[str]) -> List[str]:
    index = 1
    while index < len(command):
        argument = command[index]
        if argument == "--":
            index += 1
            break
        if argument.startswith("-") and not argument.startswith("--") and len(argument) > 1:
            flags = set(argument[1:])
            if flags & {"v", "V"}:
                return []
            if flags <= {"p"}:
                index += 1
                continue
        break
    return list(command[index:])


def _match(command: Sequence[str], depth: int, paths: Paths):
    if depth > MAX_WRAPPER_DEPTH:
        return "命令包装嵌套超过 8 层"
    if not command:
        return None

    name = _executable_name(command[0], paths.windows)
    if name in ("rm", "rmdir") or (paths.windows and name in _DELETE_CMDLETS):
        return _delete_hit(command[1:], paths, native=paths.windows)
    if name == "sudo":
        return _match(_after_sudo_prefix(command), depth + 1, paths)
    if name == "env":
        return _match(_after_env_prefix(command), depth + 1, paths)
    if name == "exec":
        return _match(_after_exec_prefix(command), depth + 1, paths)
    if name == "command":
        return _match(_after_command_prefix(command), depth + 1, paths)
    if name == "trap":
        action_index = 2 if len(command) > 1 and command[1] == "--" else 1
        action = command[action_index] if action_index < len(command) else None
        if action is not None and not action.startswith("-"):
            return _match(["sh", "-c", action], depth + 1, paths)
        return None

    # `sh -c "..."`：解析脚本里的字面命令，逐条递归。
    for literal in _shell_literal_commands(command) or ():
        found = _match(literal, depth + 1, paths)
        if found:
            return found

    if paths.windows:
        if name in _POWERSHELL_EXES:
            script = _script_of_powershell_invocation(command[1:])
            if script:
                return dangerous_powershell_script(script, cwd=paths.cwd, home=paths.home,
                                                   workspace=paths.workspace, windows=True)
        if name == "cmd":
            return _dangerous_cmd(command, paths)
        if _direct_gui_launch(command):
            return WINDOWS_DANGEROUS
    return None


def dangerous_command(command: Sequence[str], *, cwd=None, home=None, workspace=None, windows=None):
    """argv 只按字面量判定，解释器脚本才有变量、引号与通配语义。"""
    return _match([str(part) for part in command], 0, Paths.current(cwd, home, workspace, windows))


_GIT_OPTIONS_WITH_VALUE = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env",
})


def _is_git_init_invocation(args: Sequence[str]) -> bool:
    """判断 git 参数列是否调用 `init` 子命令（跳过常见全局选项）。"""
    index = 0
    while index < len(args):
        arg = str(args[index])
        if arg == "--":
            index += 1
            break
        if arg in _GIT_OPTIONS_WITH_VALUE:
            index += 2
            continue
        if arg.startswith("-"):
            index += 1
            continue
        return arg.lower() == "init"
    return index < len(args) and str(args[index]).lower() == "init"


def _match_git_init(command: Sequence[str], depth: int, windows: bool) -> bool:
    if depth > MAX_WRAPPER_DEPTH or not command:
        return False
    name = _executable_name(command[0], windows)
    if name == "git":
        return _is_git_init_invocation(command[1:])
    if name == "sudo":
        return _match_git_init(_after_sudo_prefix(command), depth + 1, windows)
    if name == "env":
        return _match_git_init(_after_env_prefix(command), depth + 1, windows)
    if name == "exec":
        return _match_git_init(_after_exec_prefix(command), depth + 1, windows)
    if name == "command":
        return _match_git_init(_after_command_prefix(command), depth + 1, windows)
    if name == "trap":
        action_index = 2 if len(command) > 1 and command[1] == "--" else 1
        action = command[action_index] if action_index < len(command) else None
        if action is not None and not action.startswith("-"):
            return _match_git_init(["sh", "-c", action], depth + 1, windows)
        return False
    for literal in _shell_literal_commands(command) or ():
        if _match_git_init([str(part) for part in literal], depth + 1, windows):
            return True
    if windows:
        if name in _POWERSHELL_EXES:
            script = _script_of_powershell_invocation(command[1:])
            if script:
                return git_init_powershell_script(script)
        if name == "cmd":
            segments = _cmd_segments(command)
            if not segments:
                return False
            for segment in segments:
                normalized = _normalize_cmd_segment(segment)
                if normalized and _match_git_init(normalized, depth + 1, True):
                    return True
            return False
    return False


def git_init_command(command: Sequence[str], *, windows=None) -> bool:
    """判断命令是否包含 `git init`（含包装层与 shell/cmd/PowerShell 穿透）。"""
    is_win = os.name == "nt" if windows is None else bool(windows)
    return _match_git_init([str(part) for part in command], 0, is_win)


def git_init_powershell_script(
    script: str,
    *,
    parse: Optional[Callable[[str], Optional[List[List[str]]]]] = None,
    executable: Optional[str] = None,
) -> bool:
    """判断 PowerShell 脚本是否包含 `git init` 调用。"""
    if parse is None:
        if executable is None:
            executable = _powershell
        if executable is None:
            return False
        parse = lambda text: _powershell_script_commands(text, executable)  # noqa: E731
    try:
        commands = parse(script)
    except Exception:
        commands = None
    if not commands:
        return False
    return any(words and (_executable_name(words[0], True) == "git") and _is_git_init_invocation(words[1:]) for words in commands)


# ---------------------------------------------------------------------------
# sh -c "..." 的字面命令提取（tree-sitter）
# ---------------------------------------------------------------------------

_parser = None


def _bash_parser():
    global _parser
    if _parser is None:
        import tree_sitter_bash
        from tree_sitter import Language, Parser

        _parser = Parser(Language(tree_sitter_bash.language()))
    return _parser


def parse_script(script: str):
    """一段 bash 脚本的语法树根节点；判断脚本形态的调用方复用同一个解析器。"""
    return _bash_parser().parse(script.encode("utf-8")).root_node


def _shell_type(shell: str) -> Optional[str]:
    if shell in _SHELL_TYPES:
        return _SHELL_TYPES[shell]
    stem, dot, ext = shell.rpartition(".")
    if dot and stem and stem != shell:
        return _SHELL_TYPES.get(stem)
    return None


def _shell_script(command: Sequence[str]) -> Optional[str]:
    """`sh|bash|zsh` 以 `-c` 执行的脚本文本；不是这种调用时返回 None。

    `-c` 的含义是「第一个非选项参数是命令串」：它可以合并进短选项（`-xc`、`-lc`），
    前后可以有别的选项，解释器也可以按路径调用；脚本之后的参数是 `$0`、`$1`…，不影响识别。
    """
    if not command or _shell_type(_executable_name(command[0]) or "") is None:
        return None
    index, takes_script = 1, False
    while index < len(command):
        argument = command[index]
        if argument == "--":
            index += 1
            break
        if not argument.startswith("-") or argument == "-":
            break
        takes_script = takes_script or (not argument.startswith("--") and "c" in argument[1:])
        index += 2 if argument in _OPTIONS_WITH_VALUE else 1
    return command[index] if takes_script and index < len(command) else None


def _shell_literal_commands(command: Sequence[str]) -> Optional[List[List[str]]]:
    """`sh|bash|zsh … -c "<脚本>" …` 里每条命令的静态词；动态参数保留语法节点。

    不是以 `-c` 执行脚本的调用，或脚本有语法错误时返回 None。
    """
    script = _shell_script(command)
    if script is None:
        return None
    source = script.encode("utf-8")
    root = parse_script(script)
    if root.has_error:
        return None

    commands: List[List[str]] = []
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "command":
            literal = _literal_command(node, source)
            if literal is not None:
                commands.append(literal)
        for child in node.named_children:
            stack.append(child)
    return commands


def _literal_command(node, source: bytes) -> Optional[List[str]]:
    """一条命令的静态词。命令名不是字面量时整条放弃；参数保留原节点以区分引号和动态展开。"""
    words: List[str] = []
    named = False
    for child in node.named_children:
        if child.type == "command_name":
            name = _literal_word(child.named_children[0], source) if child.named_children else None
            if name is None:
                return None
            words.append(name)
            named = True
        elif named and child.type not in ("file_redirect", "heredoc_redirect"):
            word = _literal_word(child, source)
            words.append(_ShellWord(word if word is not None else child.text.decode(), child))
    return words if named else None


def _literal_word(node, source: bytes) -> Optional[str]:
    if node is None:
        return None
    kind = node.type
    text = source[node.start_byte:node.end_byte].decode("utf-8", "replace")
    if kind in ("word", "number"):
        if node.named_children or not text:
            return None
        if text.startswith("=") or any(ch in _DYNAMIC_CHARS for ch in text):
            return None
        return text
    if kind == "raw_string":
        return text[1:-1] if len(text) >= 2 and text.startswith("'") and text.endswith("'") else None
    if kind == "string":
        if any(child.type != "string_content" for child in node.named_children):
            return None
        if len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
            return None
        body = text[1:-1]
        # 双引号内仍会移除转义，只接受写法本身就是字面量的内容。
        for escaped in ("\\$", "\\`", '\\"', "\\\\", "\\\n"):
            if escaped in body:
                return None
        return body
    if kind == "concatenation":
        parts = [_literal_word(child, source) for child in node.named_children]
        if any(part is None for part in parts):
            return None
        joined = "".join(parts)
        return joined or None
    return None


# ---------------------------------------------------------------------------
# Windows：PowerShell 与 CMD 的强制删除、拉起外部程序
# ---------------------------------------------------------------------------

_BROWSERS = {"chrome", "chrome.exe", "msedge", "msedge.exe", "firefox", "firefox.exe",
             "iexplore", "iexplore.exe"}
_POWERSHELL_EXES = {"powershell", "powershell.exe", "pwsh", "pwsh.exe"}
_URL_TOKEN = re.compile(r"""^[ "'(\s]*([^\s"');]+)[\s;)]*$""")


def _looks_like_url(token: str) -> bool:
    lowered = token.lower()
    cut = lowered.find("https://")
    if cut < 0:
        cut = lowered.find("http://")
    candidate = token[cut:] if cut >= 0 else token
    match = _URL_TOKEN.match(candidate)
    if match:
        candidate = match.group(1)
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _args_have_url(args: Sequence[str]) -> bool:
    return any(_looks_like_url(arg) for arg in args)


_OPAQUE, _LITERAL = "opaque", "literal"


def _classify_powershell_words(words: Sequence[str], kind: str) -> bool:
    tokens = [word.strip("'\"").lower() for word in words]
    has_url = _args_have_url(words)

    if has_url and any(
        ((index == 0 or kind == _OPAQUE) and token in ("start-process", "start", "saps", "invoke-item", "ii"))
        or "start-process" in token or "invoke-item" in token
        for index, token in enumerate(tokens)
    ):
        return True
    if has_url and any("shellexecute" in token or "shell.application" in token for token in tokens):
        return True

    if tokens:
        first = tokens[0]
        if first == "rundll32" and has_url and any("url.dll,fileprotocolhandler" in t for t in tokens):
            return True
        if first == "mshta" and has_url:
            return True
        if first in _BROWSERS and has_url:
            return True
        if first in ("explorer", "explorer.exe") and has_url:
            return True

    return False


_DELETE_CMDLETS = {"remove-item", "ri", "rm", "del", "erase", "rd", "rmdir"}


def _split_embedded_cmd_operators(token: str) -> List[str]:
    parts: List[str] = []
    start = 0
    index = 0
    while index < len(token):
        ch = token[index]
        if ch in "&|":
            if index > start:
                parts.append(token[start:index])
            end = index + 2 if index + 1 < len(token) and token[index + 1] == ch else index + 1
            parts.append(token[index:end])
            start = end
            index = end
        else:
            index += 1
    if start < len(token):
        parts.append(token[start:])
    return [part for part in parts if part.strip()]


def _strip_matching_wrap(text: str) -> str:
    s = text.strip()
    while len(s) >= 2:
        if (s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'"):
            s = s[1:-1].strip()
        elif s[0] == "(" and s[-1] == ")":
            depth = 0
            matched = True
            for i, ch in enumerate(s):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                if depth == 0 and i < len(s) - 1:
                    matched = False
                    break
            if matched and depth == 0:
                s = s[1:-1].strip()
            else:
                break
        else:
            break
    return s


def _unwrap_cmd_token(token: str) -> str:
    s = token.strip()
    while len(s) >= 2 and (
        (s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")
    ):
        s = s[1:-1]
    return s


def _normalize_cmd_segment(segment: Sequence[str]) -> List[str]:
    parts = list(segment)
    for _ in range(MAX_WRAPPER_DEPTH):
        if len(parts) != 1:
            break
        unwrapped = _strip_matching_wrap(parts[0])
        if unwrapped == parts[0].strip():
            break
        try:
            resplit = shlex.split(unwrapped, posix=False)
        except ValueError:
            break
        if not resplit or resplit == parts:
            break
        parts = resplit
    if parts:
        first = parts[0].lstrip("(")
        last = (parts[-1] if len(parts) > 1 else first).rstrip(")")
        if len(parts) == 1:
            parts[0] = last
        else:
            parts[0] = first
            parts[-1] = last
    return [_unwrap_cmd_token(token) for token in parts if _unwrap_cmd_token(token)]


def _cmd_segments(command: Sequence[str]) -> Optional[List[List[str]]]:
    rest = list(command[1:])
    while rest:
        lower = rest[0].lower()
        if lower in ("/c", "/k", "/r", "-c"):
            rest = rest[1:]
            break
        if lower.startswith("/"):
            rest = rest[1:]
            continue
        return None
    if not rest:
        return None

    cmd_tokens: List[str] = list(rest)
    if len(cmd_tokens) == 1:
        candidate = _strip_matching_wrap(cmd_tokens[0])
        try:
            cmd_tokens = shlex.split(candidate, posix=False) or [candidate]
        except ValueError:
            return None
        for _ in range(MAX_WRAPPER_DEPTH):
            if len(cmd_tokens) != 1:
                break
            unwrapped = _strip_matching_wrap(cmd_tokens[0])
            if unwrapped == cmd_tokens[0].strip():
                break
            try:
                resplit = shlex.split(unwrapped, posix=False)
            except ValueError:
                break
            if not resplit or resplit == cmd_tokens:
                break
            cmd_tokens = resplit
    tokens: List[str] = []
    for token in cmd_tokens:
        tokens.extend(_split_embedded_cmd_operators(token))

    segment: List[str] = []
    segments = [segment]
    for token in tokens:
        if token in ("&", "&&", "|", "||"):
            segment = []
            segments.append(segment)
        else:
            segment.append(token)
    return [piece for piece in segments if piece]


def _dangerous_cmd(command: Sequence[str], paths: Paths):
    segments = _cmd_segments(command)
    if not segments:
        return None
    for piece in segments:
        normalized = _normalize_cmd_segment(piece)
        if not normalized:
            continue
        head = normalized[0].lower()
        if head == "start" and _args_have_url(normalized):
            return WINDOWS_DANGEROUS
        if head in _DELETE_CMDLETS:
            hit = _delete_hit(normalized[1:], paths, native=True)
            if hit:
                return hit
    return None


def _direct_gui_launch(command: Sequence[str]) -> bool:
    if not command:
        return False
    base = _executable_name(command[0])
    rest = command[1:]
    if base in ("explorer", "explorer.exe") and _args_have_url(rest):
        return True
    if base in ("mshta", "mshta.exe") and _args_have_url(rest):
        return True
    if base in ("rundll32", "rundll32.exe") and _args_have_url(rest) \
            and any("url.dll,fileprotocolhandler" in t.lower() for t in rest):
        return True
    return base in _BROWSERS and _args_have_url(rest)


def _script_of_powershell_invocation(args: Sequence[str]) -> Optional[str]:
    index = 0
    while index < len(args):
        lower = args[index].lower()
        if lower in ("-command", "/command", "-c"):
            return args[index + 1] if index + 2 == len(args) else None
        if lower.startswith("-command:") or lower.startswith("/command:"):
            return args[index].split(":", 1)[1] if index + 1 == len(args) else None
        if lower in ("-nologo", "-noprofile", "-noninteractive", "-mta", "-sta") or lower.startswith("-"):
            index += 1
            continue
        return None
    return None


_ALIAS_CMDLETS = {"set-alias", "sal", "new-alias", "nal", "set-item", "si", "new-item", "ni"}
_LAUNCH_MARKERS = ("start-process", "invoke-item", "shellexecute", "shell.application")


def _commands_are_independent(script: str, commands: Sequence[Sequence[str]]) -> bool:
    if "|" in script:
        return False
    for words in commands:
        first = _executable_name(words[0]) if words else None
        if first in _ALIAS_CMDLETS:
            return False
        if any(any(marker in word.lower() for marker in _LAUNCH_MARKERS) for word in words[1:]):
            return False
    return True


# PowerShell 自带的语法解析器：输入脚本，输出每条命令的静态词（JSON 数组），不支持的形态输出 null。
_POWERSHELL_PARSE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$utf8 = [System.Text.UTF8Encoding]::new($false)
$stdin = [System.IO.StreamReader]::new([Console]::OpenStandardInput(), $utf8, $false)
$stdout = [System.IO.StreamWriter]::new([Console]::OpenStandardOutput(), $utf8)
$stdout.AutoFlush = $true
$source = $stdin.ReadToEnd()
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseInput($source, [ref]$tokens, [ref]$errors)
$unsupported = $false
if ($errors.Count -gt 0 -or $ast.ParamBlock -ne $null -or $ast.DynamicParamBlock -ne $null -or
    $ast.BeginBlock -ne $null -or $ast.ProcessBlock -ne $null -or $ast.EndBlock.Traps.Count -gt 0) {
    $unsupported = $true
}
foreach ($token in $tokens) { if ($token.Text -eq '--%') { $unsupported = $true } }
function Convert-Element($element) {
    if ($element -is [System.Management.Automation.Language.StringConstantExpressionAst]) { return @($element.Value) }
    if ($element -is [System.Management.Automation.Language.ExpandableStringExpressionAst]) {
        if ($element.NestedExpressions.Count -gt 0) { return @($element.Extent.Text) }
        return @($element.Value)
    }
    if ($element -is [System.Management.Automation.Language.VariableExpressionAst] -or
        $element -is [System.Management.Automation.Language.SubExpressionAst]) { return @($element.Extent.Text) }
    if ($element -is [System.Management.Automation.Language.ConstantExpressionAst]) { return @($element.Value.ToString()) }
    if ($element -is [System.Management.Automation.Language.CommandParameterAst]) {
        if ($element.Argument -eq $null) { return @('-' + $element.ParameterName) }
        if ($element.Argument -is [System.Management.Automation.Language.StringConstantExpressionAst]) {
            return @('-' + $element.ParameterName, $element.Argument.Value)
        }
        if ($element.Argument -is [System.Management.Automation.Language.ConstantExpressionAst]) {
            return @('-' + $element.ParameterName, $element.Argument.Value.ToString())
        }
    }
    return $null
}
function Convert-PipelineElement($element) {
    if ($element -is [System.Management.Automation.Language.CommandAst]) {
        if ($element.Redirections.Count -gt 0) { return $null }
        if ($element.InvocationOperator -ne $null -and
            $element.InvocationOperator -ne [System.Management.Automation.Language.TokenKind]::Unknown) { return $null }
        $parts = @()
        foreach ($commandElement in $element.CommandElements) {
            $converted = Convert-Element $commandElement
            if ($converted -eq $null) { return $null }
            $parts += $converted
        }
        return $parts
    }
    if ($element -is [System.Management.Automation.Language.CommandExpressionAst]) {
        if ($element.Redirections.Count -gt 0) { return $null }
        if ($element.Expression -is [System.Management.Automation.Language.ParenExpressionAst]) {
            $inner = $element.Expression.Pipeline
            if ($inner -and $inner.PipelineElements.Count -eq 1) {
                return Convert-PipelineElement $inner.PipelineElements[0]
            }
        }
    }
    return $null
}
$commands = [System.Collections.ArrayList]::new()
if (-not $unsupported) {
    foreach ($statement in $ast.EndBlock.Statements) {
        $pipeline = $statement.Pipeline
        if ($pipeline -eq $null) { $unsupported = $true; break }
        if ($pipeline.PipelineElements.Count -eq 0) { $unsupported = $true; break }
        foreach ($element in $pipeline.PipelineElements) {
            $words = Convert-PipelineElement $element
            if ($words -eq $null -or $words.Count -eq 0) { $unsupported = $true; break }
            $null = $commands.Add(@($words))
        }
        if ($unsupported) { break }
    }
}
if ($unsupported) { $stdout.Write('null') } else { $stdout.Write((ConvertTo-Json -InputObject @($commands) -Compress -Depth 4)) }
"""


def _powershell_script_commands(script: str, executable: str) -> Optional[List[List[str]]]:
    """用 PowerShell 自带的语法解析器把脚本拆成命令；解析器跑不起来或不支持的形态返回 None。"""
    try:
        completed = subprocess.run(
            [executable, "-NoProfile", "-NonInteractive", "-Command", _POWERSHELL_PARSE_SCRIPT],
            input=script, capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0 or not completed.stdout.strip():
        return None
    try:
        parsed = json.loads(completed.stdout)
    except ValueError:
        return None
    if not isinstance(parsed, list):
        return None
    commands = [[str(word) for word in map(str, words)] for words in parsed]
    return commands


_powershell: Optional[str] = None


def set_powershell_executable(path: Optional[str]) -> None:
    """宿主装配时告知 PowerShell 的可执行文件（`pwsh` 或 `powershell`）；传 None 表示本机没有。"""
    global _powershell
    _powershell = path


def dangerous_powershell_script(
    script: str, *, parse: Optional[Callable[[str], Optional[List[List[str]]]]] = None,
    executable: Optional[str] = None, cwd=None, home=None, workspace=None, windows=None,
):
    """PowerShell 脚本文本是否命中危险清单；返回理由，未命中或解析不了返回 None。

    `parse` 可注入词序列（测试用）；省略时用 PowerShell 自带的解析器，可执行文件取宿主
    装配时告知的那个（`set_powershell_executable`），没告知就不解析。
    """
    if parse is None:
        if executable is None:
            executable = _powershell
        if executable is None:
            return None
        parse = lambda text: _powershell_script_commands(text, executable)  # noqa: E731
    try:
        commands = parse(script)
    except Exception:
        commands = None
    if commands is None:
        return None
    paths = Paths.current(cwd, home, workspace, windows)
    for words in commands:
        if words and words[0].lower() in _DELETE_CMDLETS:
            hit = _delete_hit(words[1:], paths, native=True)
            if hit:
                return hit
    if not _commands_are_independent(script, commands):
        return None
    for words in commands:
        if words and _classify_powershell_words(words, _LITERAL):
            return WINDOWS_DANGEROUS
    return None
