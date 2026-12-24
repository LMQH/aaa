"""独立 Workflow 资产注册表：会话内临时快照、原子保存与只读脚本物化。"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .definition import (
    collect_scripts,
    identifier,
    script_sha256,
    workflow_scripts,
)


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _remove_tree(path: Path) -> None:
    """安全删除包含只读脚本文件的目录树（兼容 POSIX / Windows）。"""
    if not path.exists():
        return
    for item in path.rglob("*"):
        if item.is_file() and not item.is_symlink():
            try:
                os.chmod(item, 0o600)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


class WorkflowRegistry:
    """保存于 `<root>/<name>.json` 与 `<root>/<name>.scripts/<wf>/<file>`。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.temporary: dict[tuple[str, str, str], str] = {}

    def _target(self, name) -> Path:
        return self.path / f"{identifier(name)}.json"

    def scripts_dir(self, saved_name) -> Path:
        return self.path / f"{identifier(saved_name)}.scripts"

    def _read_saved(self, name: str) -> dict:
        clean = identifier(name)
        target = self._target(clean)
        if target.is_symlink() or not target.is_file():
            raise ValueError(f"没有已保存的 Workflow：{clean}")
        try:
            definition = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"已保存 Workflow 无效：{clean}（{exc}）") from None
        if (
            not isinstance(definition, dict)
            or definition.get("name") != clean
            or not isinstance(definition.get("steps"), list)
        ):
            raise ValueError(f"已保存 Workflow 无效：{clean}")
        return definition

    def public(self, name: str) -> dict:
        return self._read_saved(name)

    def register(self, owner, definition: dict, validate) -> str:
        name = validate(definition)
        key = (*owner, name)
        if key in self.temporary or self._target(name).exists():
            raise ValueError(f"Workflow 重名：{name}")
        self.temporary[key] = encode(definition)
        return name

    def resolve(self, owner, name: str) -> dict:
        definition, _saved = self.resolve_with_source(owner, name)
        return definition

    def resolve_with_source(self, owner, name: str) -> tuple[dict, str | None]:
        clean = identifier(name)
        raw = self.temporary.get((*owner, clean))
        if raw is not None:
            return json.loads(raw), None
        return self._read_saved(clean), clean

    def discover(self, owner) -> list[dict]:
        entries: list[dict] = []
        local = {
            key[-1]: json.loads(raw)
            for key, raw in self.temporary.items()
            if key[:-1] == owner
        }
        saved_names: set[str] = set()
        if self.path.is_dir():
            for path in self.path.glob("*.json"):
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    if identifier(path.stem) == path.stem:
                        saved_names.add(path.stem)
                except ValueError:
                    continue
        for name in sorted(local.keys() | saved_names):
            try:
                definition = local[name] if name in local else self._read_saved(name)
                if not isinstance(definition, dict):
                    continue
                entries.append({
                    "name": name,
                    "description": str(definition.get("description") or ""),
                    "saved": name not in local,
                })
            except (OSError, ValueError, TypeError, KeyError):
                continue
        return entries

    def save(self, owner, snapshot: dict) -> str:
        name = identifier(snapshot["name"])
        raw = self.temporary.get((*owner, name))
        if raw is None or encode(snapshot) != raw:
            raise ValueError("保存定义与当前会话的临时快照不一致")
        target = self._target(name)
        scripts_target = self.scripts_dir(name)
        if target.exists() or scripts_target.exists():
            raise ValueError(f"Workflow 已存在，拒绝覆盖：{name}")
        bundled_scripts = collect_scripts(snapshot)
        self.path.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.path) as directory:
            staging = Path(directory) / "definition.json"
            staging.write_text(raw, encoding="utf-8")
            scripts_moved = False
            try:
                if bundled_scripts:
                    staging_scripts = Path(directory) / "scripts"
                    for wf_name, wf_scripts in bundled_scripts.items():
                        wf_dir = staging_scripts / identifier(wf_name)
                        wf_dir.mkdir(parents=True, exist_ok=True)
                        for filename, content in wf_scripts.items():
                            script_file = wf_dir / filename
                            script_file.write_text(content, encoding="utf-8")
                            os.chmod(script_file, 0o444)
                    os.replace(staging_scripts, scripts_target)
                    scripts_moved = True
                target.hardlink_to(staging)
            except BaseException:
                if scripts_moved:
                    _remove_tree(scripts_target)
                raise
        del self.temporary[(*owner, name)]
        return name

    def materialize_scripts(
        self,
        definition: dict,
        workflow_name: str,
        *,
        saved_entry: str | None = None,
    ) -> tuple[Path | None, object]:
        """准备只读脚本目录；返回 `(scripts_dir, cleanup_callable_or_None)`。

        - 已保存资产：返回 `<saved>.scripts/<workflow_name>` 并逐文件校验 SHA-256；
        - 临时定义：物化到 `<root>/.staging/<token>/<workflow_name>`，由调用方运行结束清理。
        """
        scripts = workflow_scripts(definition, workflow_name)
        if not scripts:
            return None, None
        wf_id = identifier(workflow_name, "Workflow")
        if saved_entry is not None:
            root = self.scripts_dir(saved_entry)
            wf_dir = root / wf_id
            if root.is_symlink() or wf_dir.is_symlink() or not wf_dir.is_dir():
                raise ValueError(f"已保存随包脚本目录缺失或无效：{saved_entry}/{wf_id}")
            for filename, expected_content in scripts.items():
                script_file = wf_dir / filename
                if script_file.is_symlink() or not script_file.is_file():
                    raise ValueError(f"已保存随包脚本缺失或无效：{saved_entry}/{wf_id}/{filename}")
                actual = script_file.read_text(encoding="utf-8")
                if script_sha256(actual) != script_sha256(expected_content):
                    raise ValueError(f"已保存随包脚本校验失败（文件已被修改）：{saved_entry}/{wf_id}/{filename}")
            return wf_dir, None

        staging_base = self.path / ".staging"
        staging_base.mkdir(parents=True, exist_ok=True)
        run_dir = staging_base / uuid4().hex
        wf_dir = run_dir / wf_id
        wf_dir.mkdir(parents=True, exist_ok=True)
        try:
            for filename, content in scripts.items():
                script_file = wf_dir / filename
                script_file.write_text(content, encoding="utf-8")
                os.chmod(script_file, 0o444)
        except BaseException:
            _remove_tree(run_dir)
            raise
        return wf_dir, lambda: _remove_tree(run_dir)
