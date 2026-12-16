"""安装插件的写入口：`create_plugin`（命令 / MCP / 工作模式）与 `create_skill`。"""

from __future__ import annotations

import os
import tomllib

from agno.tools.function import Function

from . import _base
from ._base import COMMAND_NAME_RE, SettingsLike, _frontmatter
from .modes import BUILTIN_COMMAND_NAMES, RESERVED_MODE_IDS
from .skills import resolve_user_skill_dirs


def make_create_tools(settings: SettingsLike | None = None):
    """agent 创建插件的写入口：`create_plugin`（命令/MCP/工作模式）与 `create_skill`（技能）。

    `create_plugin` 写 `~/.aaa`；`create_skill` 写当前生效的首个用户级技能目录
    （用户级技能关闭时拒绝创建）。逐次确认由 `requires_confirmation` 保证；写入后提示重启生效。
    """
    def create_plugin(kind: str, name: str, content: str) -> str:
        """安装一个 aaa 插件：自定义命令、MCP 插件或工作模式。

        Args:
            kind: "command"（自定义斜杠命令）、"extension"（MCP 插件）或
                "mode"（工作模式：可选 frontmatter + Markdown 正文提示词）。
            name: 插件名；须为 [a-z0-9][a-z0-9_-]*，且不与内置命令或内置
                工作模式（default、plan、goal）重名。
            content: 文件全文——command 是提示词模板；extension 是含 [mcp]
                段的 TOML；mode 是工作模式文件全文。
        """
        if kind not in ("command", "extension", "mode"):
            return f"未知类型：{kind}（应为 command、extension 或 mode）"
        if not COMMAND_NAME_RE.fullmatch(name or ""):
            return f"名称不合法：{name}（须为 [a-z0-9][a-z0-9_-]*）"
        if not content or not content.strip():
            return "内容为空。"
        try:
            if kind == "command":
                target = _base.COMMANDS_DIR_DEFAULT / f"{name}.md"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            elif kind == "mode":
                if name in RESERVED_MODE_IDS or name in BUILTIN_COMMAND_NAMES:
                    return f"名称 {name} 是内置保留名，不能用作工作模式。"
                target = _base.MODES_DIR / f"{name}.md"
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_name(target.name + ".tmp")
                tmp.write_text(content, encoding="utf-8")
                os.replace(tmp, target)
            else:
                parsed = tomllib.loads(content)
                if not isinstance(parsed.get("mcp"), dict) or not (
                    parsed["mcp"].get("command") or parsed["mcp"].get("url")
                ):
                    return "TOML 缺少 [mcp] 段或其中没有 command/url。"
                target = _base.EXTENSIONS_DIR_DEFAULT / name / "extension.toml"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
        except (OSError, tomllib.TOMLDecodeError) as exc:
            return f"创建失败：{exc}"
        if kind == "mode":
            hint = "重启后即可用 /%s 切入该工作模式" % name
        elif kind == "command":
            hint = "重启后即可使用 /%s" % name
        else:
            hint = "重启生效；/plugin 可见"
        return f"已创建 {kind}:{name} → {target}。{hint}。"

    def create_skill(name: str, content: str, force: bool = False) -> str:
        """安装一个技能到当前配置的用户级技能目录（默认当前 Agent 的 `skills/<name>/SKILL.md`）。

        Args:
            name: 技能名，[a-z0-9][a-z0-9_-]*；与目录名一致。
            content: SKILL.md 全文，必须以 YAML frontmatter 开头并含 name 与
                description（description 说明什么场景该读它）。
            force: 同名技能已存在时是否覆盖（默认拒绝，避免静默改写已有技能）。
        """
        if settings is not None:
            dirs = resolve_user_skill_dirs(settings, default_dirs=(_base.SKILLS_ROOT_DEFAULT,))
            if not dirs:
                return (
                    "用户级技能发现已关闭（skills.user_enabled=false），无法创建用户级技能。"
                    "请先在 /config 中启用 skills.user_enabled 并确认 skills.user_dirs。"
                )
            skills_root = dirs[0]
        else:
            skills_root = _base.SKILLS_ROOT_DEFAULT
        if not COMMAND_NAME_RE.fullmatch(name or ""):
            return f"名称不合法：{name}（须为 [a-z0-9][a-z0-9_-]*）"
        if not content or not content.strip():
            return "内容为空。"
        meta, body = _frontmatter(content)
        if not body.strip():
            return "缺少正文：frontmatter 之后应有技能内容。"
        if meta.get("name") != name:
            return f"frontmatter 的 name（{meta.get('name')!r}）须与技能名一致：{name}"
        if not meta.get("description"):
            return "frontmatter 缺少 description（说明什么场景该读这个技能）。"
        target = skills_root / name / "SKILL.md"
        if target.exists() and not force:
            return f"技能 {name} 已存在（{target}）。要覆盖请带 force=true，并先向用户确认。"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        except OSError as exc:
            return f"创建失败：{exc}"
        return f"已创建 skill:{name} → {target}。重启生效；/skills 可见，模型可用 get_skill_instructions 读取。"

    create_plugin_fn = Function(
        name="create_plugin",
        description=(
            "安装 aaa 插件：kind=command 装自定义斜杠命令（提示词模板），"
            "kind=extension 装 MCP 插件（[mcp] 段的 TOML），kind=mode 装工作模式"
            "（可选 frontmatter + Markdown 协作提示词，重启后 /<名> 切入）。"
            "安装需用户确认，重启 aaa 生效。"
        ),
        entrypoint=create_plugin,
        requires_confirmation=True,
    )
    create_skill_fn = Function(
        name="create_skill",
        description=(
            "安装 aaa 技能：把 SKILL.md 全文（frontmatter 含 name/description）写到"
            "当前配置的用户级技能目录（默认当前 Agent 的 skills/<名>/；用户级技能关闭时拒绝创建）。"
            "同名已存在时默认拒绝（force=true 覆盖，需先向用户确认）。"
            "安装需用户确认，重启 aaa 生效。"
        ),
        entrypoint=create_skill,
        requires_confirmation=True,
    )
    return create_plugin_fn, create_skill_fn
