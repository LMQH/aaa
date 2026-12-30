"""旧版 `~/.aaa` 根布局到 `~/.aaa/agent/` 新布局的一次性迁移。

新版本不再兼容旧布局：用户确认后仅将旧根目录的 `secret.yaml`、`config.toml`
复制到 `agent/agents/amaterasu/`。新目录整体发布前可恢复旧目录，发布后只清理暂存区。
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from . import instances, paths

MIGRATE_FILES = ("secret.yaml", "config.toml")
DEFAULT_AGENT_ID = "amaterasu"
DEFAULT_DISPLAY_NAME = "Amaterasu"
DEFAULT_ROLE_ID = "default"
_STAGING = ".aaa-layout-migration"


def legacy_layout_present(base_home: Path | None = None) -> bool:
    """迁移未收尾时，即使注册表已发布也不能跳过检查。"""
    base = Path(base_home or paths.BASE_HOME_DIR)
    if (base / _STAGING).exists():
        return True
    if (base / "agent" / "agents.json").is_file():
        return False
    if not base.is_dir():
        return False
    entries = [entry for entry in base.iterdir() if entry.name != ".DS_Store"]
    if not entries:
        return False
    return any(entry.name != "agent" for entry in entries)


def _rewrite_config_paths(config_file: Path, old_base: Path, new_home: Path) -> None:
    """config.toml 中指向旧家目录的路径改写到 amaterasu 新家目录。"""
    if not config_file.is_file():
        return
    text = config_file.read_text(encoding="utf-8")
    old = str(old_base)
    new = str(new_home)
    updated = text.replace(old, new)
    old_default = '"~/.aaa/skills, ~/.agents/skills"'
    if old_default in updated:
        updated = updated.replace(old_default, '"self"')
    if updated != text:
        temp = config_file.with_name(config_file.name + ".tmp")
        temp.write_text(updated, encoding="utf-8")
        temp.replace(config_file)


def migration_notice() -> str:
    if (paths.BASE_HOME_DIR / "agent" / "agents.json").is_file():
        return (
            "新布局已生效，旧数据尚未清理完。仅永久删除上次迁移暂存的旧数据："
            f"{paths.BASE_HOME_DIR / _STAGING / 'old'}。不会再次迁移或改写新数据。"
        )
    return (
        f"检测到旧版数据布局：{paths.BASE_HOME_DIR}\n"
        "仅保留：secret.yaml、config.toml，迁入 agent/agents/amaterasu/。\n"
        "永久删除：该目录内其余所有文件（包括旧 Agent、角色、会话、记忆、知识库、"
        "技能、扩展、日志和备份）。如需保留，请先取消并自行备份。"
    )


def _prepare_agent(base: Path, candidate: Path) -> None:
    home = candidate / "agents" / DEFAULT_AGENT_ID
    home.mkdir(parents=True)
    (candidate / "roles").mkdir()
    for name in MIGRATE_FILES:
        source = base / name
        if source.is_file():
            target = home / name
            shutil.copy2(source, target)
            if name == "secret.yaml":
                os.chmod(target, 0o600)
    _rewrite_config_paths(home / "config.toml", base, base / "agent" / "agents" / DEFAULT_AGENT_ID)
    registry = {
        "version": 1,
        "default": DEFAULT_AGENT_ID,
        "last_number": 0,
        "agents": {DEFAULT_AGENT_ID: {"display_name": DEFAULT_DISPLAY_NAME, "role": DEFAULT_ROLE_ID}},
    }
    (candidate / "agents.json").write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _restore(base: Path, old: Path, candidate: Path) -> None:
    if old.exists():
        for saved in list(old.iterdir()):
            target = base / saved.name
            if os.path.lexists(target):
                raise OSError(f"恢复冲突，未覆盖 {target}，原文件保留在 {saved}")
            saved.rename(target)
        old.rmdir()
    if candidate.exists():
        shutil.rmtree(candidate)


def migrate_legacy_layout(base_home: Path | None = None) -> bool:
    """只在用户确认后调用。注册表随整个 agent/ 原子发布，是恢复与清理的分界。"""
    base = Path(base_home or paths.BASE_HOME_DIR)
    if not legacy_layout_present(base):
        return False
    with instances.short_lock(base.with_name(base.name + ".layout.lock")):
        if not legacy_layout_present(base):
            return False
        staging = base / _STAGING
        old, candidate, lock = staging / "old", staging / "new", staging / "lock"
        if any(p.is_symlink() for p in (staging, old, candidate, lock)):
            raise OSError(f"迁移暂存路径不能是符号链接：{staging}")
        staging.mkdir(mode=0o700, exist_ok=True)
        try:
            agent = base / "agent"
            if not (agent / "agents.json").is_file():
                # 进程被强制中断时，旧文件可能分散在根目录与 old/ 两处。
                _restore(base, old, candidate)
                try:
                    _prepare_agent(base, candidate)
                    old.mkdir()
                    for child in list(base.iterdir()):
                        if child != staging:
                            child.rename(old / child.name)
                    candidate.rename(agent)
                except BaseException:
                    if not (agent / "agents.json").is_file():
                        _restore(base, old, candidate)
                    raise
            if old.exists():
                shutil.rmtree(old)
        finally:
            if not old.exists() and not candidate.exists():
                lock.unlink(missing_ok=True)
                staging.rmdir()
    return True
