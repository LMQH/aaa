"""删除目标的词法判定。只解释已知的路径形态，不访问文件系统或求值脚本。"""

import ntpath
import os
import posixpath
import re
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import Optional


@dataclass(frozen=True)
class Hit:
    category: str
    target: str
    reason: str

    def __str__(self):
        return f"删除关键路径：{self.target}（{self.reason}）"


@dataclass(frozen=True)
class Paths:
    cwd: str
    home: str
    workspace: str
    windows: bool
    temp: tuple[str, ...] = ()

    @classmethod
    def current(cls, cwd=None, home=None, workspace=None, windows=None):
        base = str(cwd or os.getcwd())
        return cls(base, str(home or os.path.expanduser("~")), str(workspace or base),
                   os.name == "nt" if windows is None else windows,
                   tuple(filter(None, (os.getenv("TMPDIR"), os.getenv("TEMP"), os.getenv("TMP")))))

    def normalize(self, raw):
        if not self.windows:
            return PurePosixPath("/" + posixpath.normpath(posixpath.join(self.cwd, raw)).lstrip("/"))
        path = ntpath.normcase(str(raw))
        if path.startswith("\\\\?\\unc\\"):
            path = "\\\\" + path[8:]
        elif path.startswith(("\\\\?\\", "\\\\.\\")):
            path = path[4:]
        return PureWindowsPath(ntpath.normpath(ntpath.join(self.cwd, path)))

    def check(self, target: str, *, value=None, glob=False, expand_home=False) -> Optional[Hit]:
        path = value if value is not None else target
        if not path:
            return None
        if expand_home and (path == "~" or path.startswith(("~/", "~\\"))):
            path = self.home + path[1:]
        dest = self.normalize(path)
        workspace = self.normalize(self.workspace)
        home = self.normalize(self.home)
        temps = {self.normalize(t) for t in self.temp}
        if dest.parent == dest:
            return Hit("root", target, "文件系统根目录")
        if dest in temps:
            return Hit("temp", target, "临时目录本身")
        if dest.parent == dest.parent.parent:
            return Hit("top", target, "顶层目录")
        if dest == home:
            return Hit("home", target, "用户主目录")
        if dest == workspace or dest in workspace.parents:
            return Hit("workspace", target, "当前文件夹或其上级目录")
        if glob and dest.name.strip("*") == "" and dest.parent in {workspace, home, *temps}:
            return Hit("wipe", target, "将清空整个文件夹")
        return None


def shell_target(node, paths: Paths, recursive: bool) -> Optional[Hit]:
    """保留引号语义。只模拟未保护变量为空这一种退化情况。"""
    target = node.text.decode()
    glob = empty = substitution = False

    def part(n):
        nonlocal glob, empty, substitution
        raw = n.text.decode()
        if n.type in ("concatenation", "string"):
            return "".join(part(child) for child in n.named_children)
        if n.type == "raw_string":
            return raw[1:-1]
        if n.type == "command_substitution":
            substitution = True
            return ""
        if n.type in ("simple_expansion", "expansion"):
            if raw in ("$HOME", "${HOME}"):
                return paths.home
            if raw in ("$PWD", "${PWD}"):
                return paths.cwd
            if raw in ("$TMPDIR", "${TMPDIR}") and paths.temp:
                return paths.temp[0]
            if re.fullmatch(r"\$(?:\w+|\{\w+(?::?[-+=]?)?\})", raw):
                empty = True
                return ""
            return raw
        if n.type == "word":
            glob |= "*" in raw.replace("\\*", "")
            return re.sub(r"\\(.)", r"\1", raw)
        return raw

    value = part(node)
    if recursive and substitution and not value:
        return Hit("substitution", target, "递归删除的目标完全来自命令替换")
    if substitution:
        return None
    hit = paths.check(target, value=value, glob=glob, expand_home=target.startswith("~"))
    if empty and hit:
        return Hit("empty", target, "变量为空时将删除" + hit.reason)
    return hit
