"""斜杠命令、模型名与配置键的补全。"""

from typing import Any, Callable, Dict, List, Optional, Protocol

from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.formatted_text import FormattedText

from .. import trust as trust_mod
from ..boundary.policy import APPROVAL_POLICIES, MODES
from ..knowledge import engine_ids as knowledge_engine_ids
from ..memory import engine_ids
from . import usage_stats
from .picker import _label_segments, _score
from .ui import COMMANDS, COMMON_COMMANDS, ICONS

# /model 之后的固定参数（档位表与子命令优先）。
MODEL_ARGUMENTS = [
    ("fast", "切换到 fast 档位表"),
    ("default", "切换到 default 档位表"),
    ("deep", "切换到 deep 档位表"),
    ("list", "管理第 2 层模型清单表"),
    ("types", "管理第 3 层模型类型绑定"),
    ("info", "查看当前模型能力与来源"),
    ("refresh", "从 models.dev 更新能力字典"),
    ("next", "切换到下一个"),
    ("prev", "切换到上一个"),
]


def _prefix_completion(value: str, prefix: str, meta: str, *, command: bool = False) -> Completion:
    """按筛选字符标出模糊命中位置。"""
    match = _score(value, prefix.lower())
    fragments = _label_segments(value, "class:completion-command" if command else "", match[1] if match else set())
    fragments = [("class:completion.match" if style == "class:picker.match" else style, text)
                 for style, text in fragments]
    return Completion(value, start_position=-len(prefix), display=FormattedText(fragments), display_meta=meta)

# /memory 之后的子命令与引擎 id 补全。
MEMORY_ARGUMENTS = [
    ("engine", "切换记忆引擎"), ("config", "引擎配置"),
    ("embedding", "嵌入增强（安装/状态）"), ("cognition", "用户认知管理"),
    ("access", "用户认知权限"), ("block", "禁记词表"),
    ("service", "第三方记忆服务记录"),
]


def memory_choices(extra_dir=None) -> dict[str, str]:
    return {"off": "关闭", "builtin": "内置"} | {
        f"external:{engine_id}": f"外置：{engine_id}" for engine_id in engine_ids(extra_dir)
    }


# /knowledge 之后的子命令与引擎 id 补全。
KNOWLEDGE_ARGUMENTS = [("engine", "切换知识库引擎"), ("add", "入库文件或目录")]

# /session、/mcp、/usage 之后的子命令补全。
SESSION_ARGUMENTS = [
    ("rename", "重命名当前会话"),
    ("delete", "删除历史会话"),
    ("results", "查看后台委派结果"),
]
MCP_ARGUMENTS = [
    ("add", "新增 MCP 插件"),
    ("remove", "移除 MCP 插件"),
    ("test", "测试 MCP 连接"),
]
WORKFLOW_ARGUMENTS = [
    ("list", "列出可用 Workflow"),
    ("show", "查看 Workflow 定义"),
    ("run", "交互式前台运行 Workflow"),
    ("runs", "查看 Workflow 运行记录"),
]
USAGE_ARGUMENTS = [
    ("day", "今天用量与花费"),
    ("3d", "近3天用量与花费"),
    ("week", "近一周用量与花费"),
    ("month", "近30天用量与花费"),
    ("all", "累计用量与花费"),
]


def knowledge_choices(extra_dir=None) -> dict[str, str]:
    return {"off": "关闭", "builtin": "内置"} | {
        f"external:{engine_id}": f"外置：{engine_id}" for engine_id in knowledge_engine_ids(extra_dir)
    }


class SettingsLike(Protocol):
    def groups(self) -> List[str]: ...

    def keys_of(self, group: str) -> List[Any]: ...


def _default_animation_choices() -> Dict[str, str]:
    """包内与用户目录的动画；未注入 animation_choices 时的兜底。"""
    from .commands.settings import animation_choices

    return animation_choices()


class SlashCompleter(Completer):
    """补全：/ 开头的命令、/model 后的模型引用、$ 技能调用，以及 /config 的键。"""

    def __init__(
        self,
        models: List[str],
        settings: SettingsLike,
        extra_commands: Optional[list] = None,
        skills=None,
        status_provider: Optional[Callable[[], Dict[str, str]]] = None,
        animation_choices: Optional[Callable[[], Dict[str, str]]] = None,
    ) -> None:
        self.models = models
        self.settings = settings
        self.extra_commands = extra_commands or []
        self.skills = skills
        self.status_provider = status_provider
        self.animation_choices = animation_choices

    def _skill_entries(self) -> List[tuple]:
        """已发现技能的 (名, 首行描述)；无技能束时为空。"""
        bundle = self.skills
        if bundle is None:
            return []
        entries: List[tuple] = []
        try:
            skills = bundle.get_all_skills()
        except Exception:
            return entries
        for skill in skills or ():
            description = str(getattr(skill, "description", "") or "")
            first = description.splitlines()[0] if description.splitlines() else ""
            entries.append((str(getattr(skill, "name", "")), first))
        return entries

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor

        if text.startswith("/config "):
            prefix = text[len("/config "):]
            if "start".startswith(prefix):
                yield _prefix_completion("start", prefix, "选择启动动画", command=True)
                if prefix:
                    return
            if prefix == "":
                # 一级：/config 后先给子命令与分组；键名要等分组带出「.」才出现。
                # boundary 两键归 /permissions 独占（keys_of 已排除），分组列表同步隐藏。
                for group in self.settings.groups():
                    if not self.settings.keys_of(group):
                        continue
                    yield _prefix_completion(f"{group}.", prefix, "配置分组")
                return
            if prefix.startswith("start ") or prefix == "start":
                # /config start [动画名]：动画名候选，展示名与选择器一致。
                if prefix == "start":
                    return
                arg = prefix[6:]
                choices = (self.animation_choices or _default_animation_choices)()
                for name, description in sorted(choices.items()):
                    if _score(name, arg.lower()) is not None:
                        yield _prefix_completion(name, arg, description, command=True)
                return
            if "." in prefix:
                # 三级：分组已定（ui. 或 ui.s），只列该组里前缀命中的键。
                group = prefix.split(".", 1)[0]
                for key in self.settings.keys_of(group):
                    path = key.path
                    if path.startswith(prefix.lower()):
                        yield _prefix_completion(path, prefix, key.label)
                return
            # 未带「.」的一律只补全分组，不再模糊倾泻键名；空组（boundary）不出现。
            for group in self.settings.groups():
                if not self.settings.keys_of(group):
                    continue
                if group.startswith(prefix.lower()):
                    yield _prefix_completion(f"{group}.", prefix, "配置分组")
            return

        if text.startswith("/permissions "):
            rest = text[len("/permissions "):]
            parts = rest.split(" ")
            prefix = parts[-1]
            used = set(parts[:-1])
            has_mode = any(tok in MODES for tok in used)
            has_approval = any(tok in APPROVAL_POLICIES for tok in used)
            if not has_mode:
                for value in MODES:
                    if _score(value, prefix.lower()) is not None:
                        yield _prefix_completion(value, prefix, "沙箱写边界")
            if not has_approval:
                for value in APPROVAL_POLICIES:
                    if _score(value, prefix.lower()) is not None:
                        yield _prefix_completion(value, prefix, "审批偏好")
            return

        if text.startswith("/model "):
            prefix = text[len("/model "):]
            for value, description in MODEL_ARGUMENTS:
                if _score(value, prefix.lower()) is not None:
                    yield _prefix_completion(value, prefix, description, command=True)
            for model in self.models:
                if _score(model, prefix.lower()) is not None:
                    yield _prefix_completion(model, prefix, "model")
            return

        if text.startswith("/memory "):
            parts = text[len("/memory "):].split(" ", 1)
            sub = parts[0]
            if len(parts) == 1:
                for value, description in MEMORY_ARGUMENTS:
                    if _score(value, sub.lower()) is not None:
                        yield _prefix_completion(value, sub, description, command=True)
                return
            if sub == "engine":
                prefix = parts[1]
                extra = trust_mod.trusted_project_dir(self.settings, "memory_engines")
                for value, label in memory_choices(extra).items():
                    if _score(value, prefix.lower()) is not None:
                        yield _prefix_completion(value, prefix, label)
            return

        if text.startswith("/knowledge "):
            parts = text[len("/knowledge "):].split(" ", 1)
            sub = parts[0]
            if len(parts) == 1:
                for value, description in KNOWLEDGE_ARGUMENTS:
                    if _score(value, sub.lower()) is not None:
                        yield _prefix_completion(value, sub, description, command=True)
                return
            if sub == "engine":
                prefix = parts[1]
                extra = trust_mod.trusted_project_dir(self.settings, "knowledge_engines")
                for value, label in knowledge_choices(extra).items():
                    if _score(value, prefix.lower()) is not None:
                        yield _prefix_completion(value, prefix, label)
            return

        if text.startswith("/workflow "):
            prefix = text[len("/workflow "):]
            if " " not in prefix:
                for value, description in WORKFLOW_ARGUMENTS:
                    if _score(value, prefix.lower()) is not None:
                        yield _prefix_completion(value, prefix, description, command=True)
            return

        if text.startswith("/session "):
            prefix = text[len("/session "):]
            if " " not in prefix:
                for value, description in SESSION_ARGUMENTS:
                    if _score(value, prefix.lower()) is not None:
                        yield _prefix_completion(value, prefix, description, command=True)
            return

        if text.startswith("/mcp "):
            prefix = text[len("/mcp "):]
            if " " not in prefix:
                for value, description in MCP_ARGUMENTS:
                    if _score(value, prefix.lower()) is not None:
                        yield _prefix_completion(value, prefix, description, command=True)
            return

        if text.startswith("/usage "):
            prefix = text[len("/usage "):]
            if " " not in prefix:
                for value, description in USAGE_ARGUMENTS:
                    if _score(value, prefix.lower()) is not None:
                        yield _prefix_completion(value, prefix, description, command=True)
            return

        # $引用：补全已发现的技能名（显式技能调用，与 @文件 同层）；¥ 与 $ 等价。
        trigger = max(text.rfind("$"), text.rfind("¥"))
        if trigger >= 0:
            prefix = text[trigger + 1:]
            if (not prefix or (" " not in prefix and "\n" not in prefix)
                    and (trigger == 0 or text[trigger - 1] in " \t\n")):
                for name, description in self._skill_entries():
                    if _score(name, prefix.lower()) is not None:
                        yield _prefix_completion(name, prefix, description)
                return

        # @引用：补全当前目录（递归一层）下的文件。
        if "@" in text:
            at_index = text.rfind("@")
            prefix = text[at_index + 1:]
            if " " not in prefix:
                import os
                base = prefix.rsplit("/", 1)
                directory, name = (base[0] or ".", base[1]) if len(base) == 2 else (".", prefix)
                try:
                    entries = sorted(os.scandir(directory), key=lambda e: e.name)
                except OSError:
                    return
                for entry in entries:
                    if _score(entry.name, name.lower()) is not None:
                        suffix = "/" if entry.is_dir() else ""
                        yield _prefix_completion(
                            entry.name + suffix, name,
                            "目录" if entry.is_dir() else "文件",
                        )
                return

        if text.startswith("/"):
            status: Dict[str, str] = {}
            if callable(self.status_provider):
                try:
                    status = dict(self.status_provider() or {})
                except Exception:
                    status = {}
            active_collab = status.get("work_mode", "")
            status_map = {
                "/memory": status.get("memory"),
                "/knowledge": status.get("knowledge"),
            }
            entries = ([c for c in COMMANDS if c[0] in COMMON_COMMANDS]
                       if text == "/" else [*COMMANDS, *self.extra_commands])
            counts = usage_stats.read_counts()
            query = text.lower()
            matched = []
            for entry in entries:
                command, description = entry[0], entry[1]
                if _score(command, query) is None:
                    continue
                is_prefix = command.lower().startswith(query)
                # 退出命令 `/exit` 不参与裸 `/` 的频次加权，避免每次退出累加后永久霸占首位。
                freq = 0 if (query == "/" and command == "/exit") else counts.get(command.lstrip("/"), 0)
                matched.append((0 if is_prefix else 1, -freq, command, description))
            matched.sort(key=lambda item: (item[0], item[1], item[2]))
            for _prefix, _neg_freq, command, description in matched:
                live = status_map.get(command)
                if live:
                    shown_desc = f"{description}（当前：{live}）"
                elif active_collab and active_collab != "default" and command == f"/{active_collab}":
                    shown_desc = f"{description}（当前激活）"
                else:
                    shown_desc = description
                item = _prefix_completion(command, text, shown_desc, command=True)
                icon = ICONS.get(command) or ("▸" if description.startswith("[工作模式]") else "›")
                item.display = FormattedText([
                    ("class:completion-icon", icon + " "),
                    *item.display,
                ])
                yield item
