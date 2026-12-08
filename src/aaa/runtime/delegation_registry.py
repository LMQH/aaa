"""Immutable delegation bundles, script assets, and session-local discovery."""

import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
_SCRIPT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_KINDS = {"agent", "team", "workflow"}
_MODES = {"coordinate", "route", "broadcast", "tasks"}
_STDIN_MODES = {"none", "previous", "input"}
_INTERPRETERS = {"python", "sh", "bash"}
_CONDITION_STATUSES = {"succeeded", "failed"}
_CONDITION_PREDICATES = ("equals", "status", "contains")

MAX_SCRIPT_BYTES = 64 * 1024
MAX_SCRIPTS_COUNT = 16
MAX_SCRIPTS_TOTAL_BYTES = 256 * 1024


def identifier(value):
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ValueError(f"无效委派名称：{value!r}")
    return value


def script_sha256(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _object(value, required, optional=()):
    if not isinstance(value, dict) or not set(required) <= value.keys() or value.keys() - set(required) - set(optional):
        raise ValueError(f"字段不匹配：必需 {', '.join(required)}；可选 {', '.join(optional)}")


def _array(value):
    if not isinstance(value, list) or not value:
        raise ValueError("预期非空列表")
    return value


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("预期非空文本")


def _validate_scripts(scripts) -> dict[str, str]:
    if not isinstance(scripts, dict):
        raise ValueError("scripts 必须为文件名到脚本正文的映射")
    if len(scripts) > MAX_SCRIPTS_COUNT:
        raise ValueError(f"单个 Workflow 最多包含 {MAX_SCRIPTS_COUNT} 个随包脚本")
    seen_lower: set[str] = set()
    total_bytes = 0
    for filename, content in scripts.items():
        if (
            not isinstance(filename, str)
            or not _SCRIPT_NAME.fullmatch(filename)
            or ".." in filename
        ):
            raise ValueError(f"无效随包脚本文件名：{filename!r}")
        lowered = filename.lower()
        if lowered in seen_lower:
            raise ValueError(f"随包脚本文件名存在大小写冲突：{filename!r}")
        seen_lower.add(lowered)
        if not isinstance(content, str) or not content.strip() or "\x00" in content:
            raise ValueError(f"随包脚本内容无效：{filename}")
        size = len(content.encode("utf-8"))
        if size > MAX_SCRIPT_BYTES:
            raise ValueError(f"随包脚本 {filename} 超出单文件 {MAX_SCRIPT_BYTES} 字节上限")
        total_bytes += size
        if total_bytes > MAX_SCRIPTS_TOTAL_BYTES:
            raise ValueError(f"随包脚本总大小超出 {MAX_SCRIPTS_TOTAL_BYTES} 字节上限")
    return scripts


def _validate_command_step(step, scripts, check_sandbox, parent_mode):
    _object(
        step,
        ("kind", "name"),
        ("command", "script", "args", "interpreter", "stdin", "timeout", "fail_fast", "sandbox_mode"),
    )
    has_command = "command" in step
    has_script = "script" in step
    if has_command == has_script:
        raise ValueError("command 步骤必须在 command 与 script 之间二选一")
    if has_command:
        _text(step["command"])
        if "\x00" in step["command"]:
            raise ValueError("command 不能包含空字节")
        if "args" in step or "interpreter" in step:
            raise ValueError("args 与 interpreter 仅可与 script 搭配使用")
    else:
        script_name = step["script"]
        if not isinstance(script_name, str) or script_name not in scripts:
            raise ValueError(f"步骤引用了未在当前 Workflow scripts 中声明的脚本：{script_name!r}")
        if "args" in step:
            args = step["args"]
            if not isinstance(args, list) or not all(isinstance(a, str) and "\x00" not in a for a in args):
                raise ValueError("args 必须为不含空字节的字符串列表")
        if "interpreter" in step:
            if not isinstance(step["interpreter"], str) or step["interpreter"] not in _INTERPRETERS:
                raise ValueError(f"不支持的脚本解释器：{step['interpreter']!r}（仅支持 {', '.join(sorted(_INTERPRETERS))}）")
        else:
            lowered = script_name.lower()
            if not (lowered.endswith(".py") or lowered.endswith(".sh")):
                raise ValueError(f"无法按后缀推断脚本解释器：{script_name}，请显式指定 interpreter")
    if "stdin" in step:
        if not isinstance(step["stdin"], str) or step["stdin"] not in _STDIN_MODES:
            raise ValueError(f"无效的 stdin 模式：{step['stdin']!r}（仅支持 none、previous、input）")
    if "timeout" in step:
        timeout = step["timeout"]
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("timeout 必须为正数（秒）")
    if "fail_fast" in step and not isinstance(step["fail_fast"], bool):
        raise ValueError("fail_fast 必须为布尔值")
    if "sandbox_mode" in step:
        _text(step["sandbox_mode"])
        if check_sandbox is not None:
            check_sandbox(step["sandbox_mode"], parent_mode)


def _validate_condition_step(step, previous):
    _object(
        step,
        ("kind", "name", "after", "then"),
        ("else", *_CONDITION_PREDICATES),
    )
    if identifier(step["after"]) not in previous:
        raise ValueError(f"条件引用的前序步骤不存在：{step['after']!r}")
    present = [field for field in _CONDITION_PREDICATES if field in step]
    if len(present) != 1:
        raise ValueError("条件步骤必须在 equals、status、contains 中恰好指定一项")
    predicate = present[0]
    if predicate == "equals":
        if not isinstance(step["equals"], str):
            raise ValueError("条件 equals 必须为字符串")
    elif predicate == "status":
        if not isinstance(step["status"], str) or step["status"] not in _CONDITION_STATUSES:
            raise ValueError("条件 status 只能是 succeeded 或 failed")
    elif predicate == "contains":
        _text(step["contains"])


def _actor(spec, check_actor, *, parent_mode=None):
    _text(spec["instructions"])
    if "model" in spec:
        _text(spec["model"])
    if "sandbox_mode" in spec:
        _text(spec["sandbox_mode"])
    tools = spec.get("tools", [])
    if not isinstance(tools, list) or not all(isinstance(name, str) for name in tools):
        raise ValueError("tools 必须为工具名称列表")
    check_actor(spec, parent_mode)


def _steps(steps, resolve, seen, previous, *, scripts, check_sandbox, parent_mode):
    for step in _array(steps):
        if not isinstance(step, dict):
            raise ValueError("步骤必须为对象")
        kind = step.get("kind")
        name = identifier(step.get("name"))
        if name in seen:
            raise ValueError(f"步骤重名：{name}")
        seen.add(name)
        if isinstance(kind, str) and kind in _KINDS:
            _object(step, ("kind", "name", "ref"))
            resolve(step["ref"], {kind}, child_parent_mode=parent_mode)
        elif kind == "command":
            _validate_command_step(step, scripts, check_sandbox, parent_mode)
        elif kind == "parallel":
            _object(step, ("kind", "name", "steps"))
            for branch in _array(step["steps"]):
                _steps(
                    [branch], resolve, seen, previous.copy(),
                    scripts=scripts, check_sandbox=check_sandbox, parent_mode=parent_mode,
                )
        elif kind == "condition":
            _validate_condition_step(step, previous)
            _steps(
                step["then"], resolve, seen, previous.copy(),
                scripts=scripts, check_sandbox=check_sandbox, parent_mode=parent_mode,
            )
            if "else" in step:
                _steps(
                    step["else"], resolve, seen, previous.copy(),
                    scripts=scripts, check_sandbox=check_sandbox, parent_mode=parent_mode,
                )
        else:
            raise ValueError(f"不支持的步骤类型：{kind}")
        previous.add(name)


def validate(bundle, load_public, check_actor, *, check_sandbox=None):
    """Resolve a complete graph before publishing or starting any native run."""
    visited = set()
    active = set()
    bundles = {}

    def visit(package, name, kinds, parent_mode=None):
        root = package["entry"]
        definitions = package["definitions"]
        spec = definitions[name]
        kind = spec.get("kind") if isinstance(spec, dict) else None
        if not isinstance(kind, str) or kind not in kinds:
            raise ValueError(f"执行对象类型不匹配：{name}")
        key = (root, name)
        if key in active:
            raise ValueError(f"循环引用：{name}")
        if key in visited:
            if parent_mode is not None:
                if kind in ("agent", "team"):
                    check_actor(spec, parent_mode)
                elif kind == "workflow" and check_sandbox is not None:
                    check_sandbox(spec.get("sandbox_mode"), parent_mode)
            return
        active.add(key)

        def resolve(ref, allowed, child_parent_mode=parent_mode):
            if not isinstance(ref, str):
                raise ValueError("引用必须为文本")
            if ref.startswith("public:"):
                public_name = identifier(ref.removeprefix("public:"))
                public = bundles.get(public_name)
                if public is None:
                    public = load_public(public_name)
                    bundles[public_name] = public
                visit(public, public_name, allowed, parent_mode=child_parent_mode)
            else:
                if identifier(ref) not in definitions:
                    raise ValueError(f"不存在的私有引用：{ref}")
                visit(package, ref, allowed, parent_mode=child_parent_mode)

        if "description" in spec:
            _text(spec["description"])
        if kind == "agent":
            _object(spec, ("kind", "instructions"), ("description", "model", "tools", "sandbox_mode"))
            _actor(spec, check_actor, parent_mode=parent_mode)
        elif kind == "team":
            _object(spec, ("kind", "instructions", "mode", "members"), ("description", "model", "tools", "sandbox_mode"))
            if not isinstance(spec["mode"], str) or spec["mode"] not in _MODES:
                raise ValueError("不支持的 Team 模式")
            _actor(spec, check_actor, parent_mode=parent_mode)
            team_mode = spec.get("sandbox_mode") or parent_mode
            members = _array(spec["members"])
            for ref in members:
                resolve(ref, {"agent"}, child_parent_mode=team_mode)
            if len(members) != len({ref.removeprefix("public:") for ref in members}):
                raise ValueError("Team 成员 ID 冲突")
        else:
            _object(spec, ("kind", "steps"), ("description", "sandbox_mode", "scripts"))
            if "sandbox_mode" in spec:
                _text(spec["sandbox_mode"])
                if check_sandbox is not None:
                    check_sandbox(spec["sandbox_mode"], parent_mode)
            scripts = _validate_scripts(spec["scripts"]) if "scripts" in spec else {}
            wf_mode = spec.get("sandbox_mode") or parent_mode
            _steps(
                spec["steps"], resolve, set(), set(),
                scripts=scripts, check_sandbox=check_sandbox, parent_mode=wf_mode,
            )
        active.remove(key)
        visited.add(key)

    _object(bundle, ("entry", "definitions"))
    entry = identifier(bundle["entry"])
    definitions = bundle["definitions"]
    if not isinstance(definitions, dict) or entry not in definitions:
        raise ValueError("definitions 必须包含入口定义")
    visit(bundle, entry, _KINDS)
    if any((entry, name) not in visited for name in definitions):
        raise ValueError("包内存在入口未引用的定义")
    return bundles


def collect_bundle_scripts(bundle: dict) -> dict[str, dict[str, str]]:
    """收集包内所有 Workflow 声明的随包脚本：{workflow_name: {filename: content}}。"""
    out: dict[str, dict[str, str]] = {}
    for name, spec in (bundle.get("definitions") or {}).items():
        if isinstance(spec, dict) and spec.get("kind") == "workflow":
            scripts = spec.get("scripts")
            if isinstance(scripts, dict) and scripts:
                out[name] = dict(scripts)
    return out


def encode(value):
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


class DelegationRegistry:
    def __init__(self, path: Path):
        self.path = path
        self.temporary: dict[tuple[str, str, str], str] = {}

    def _target(self, name):
        return self.path / f"{identifier(name)}.json"

    def scripts_dir(self, name) -> Path:
        return self.path / f"{identifier(name)}.scripts"

    def public(self, name):
        target = self._target(name)
        if target.is_symlink() or not target.is_file():
            raise ValueError(f"没有已保存的委派对象：{name}")
        bundle = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(bundle, dict) or bundle.get("entry") != name:
            raise ValueError(f"已保存定义无效：{name}")
        return bundle

    def register(self, owner, bundle, check_actor, *, check_sandbox=None):
        validate(bundle, self.public, check_actor, check_sandbox=check_sandbox)
        key = (*owner, bundle["entry"])
        if key in self.temporary or self._target(bundle["entry"]).exists():
            raise ValueError(f"委派入口重名：{bundle['entry']}")
        self.temporary[key] = encode(bundle)

    def resolve(self, owner, name):
        bundle, _saved = self.resolve_with_source(owner, name)
        return bundle

    def resolve_with_source(self, owner, name) -> tuple[dict, str | None]:
        """返回 `(bundle, saved_entry_name_or_None)`；临时注册返回 `None`。"""
        clean = identifier(name)
        raw = self.temporary.get((*owner, clean))
        if raw is not None:
            return json.loads(raw), None
        return self.public(clean), clean

    def discover(self, owner):
        entries = []
        local = {key[-1]: json.loads(raw) for key, raw in self.temporary.items() if key[:-1] == owner}
        for name in sorted(local.keys() | {p.stem for p in self.path.glob("*.json") if _NAME.fullmatch(p.stem)}):
            try:
                bundle = local[name] if name in local else self.public(name)
                spec = bundle["definitions"][name]
                entries.append({"ref": name, "kind": spec["kind"], "description": spec.get("description", ""),
                                "saved": name not in local})
            except (OSError, ValueError, TypeError, KeyError):
                continue
        return entries

    def save(self, owner, snapshot):
        name = identifier(snapshot["entry"])
        raw = self.temporary.get((*owner, name))
        if raw is None or encode(snapshot) != raw:
            raise ValueError("保存定义与当前会话的临时快照不一致")
        target = self._target(name)
        scripts_target = self.scripts_dir(name)
        if target.exists() or scripts_target.exists():
            raise ValueError(f"委派入口已存在，拒绝覆盖：{name}")
        bundled_scripts = collect_bundle_scripts(snapshot)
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

    def materialize_scripts(
        self,
        bundle: dict,
        workflow_name: str,
        *,
        saved_entry: str | None = None,
    ) -> tuple[Path | None, object]:
        """为指定 Workflow 准备只读脚本目录；返回 `(scripts_dir, cleanup_callable_or_None)`。

        - 已保存包：直接返回 `<entry>.scripts/<workflow_name>` 并逐文件校验 SHA-256 防篡改；
        - 临时包：在 `self.path/.staging/<token>/<workflow_name>` 物化只读副本，由调用方在运行结束清理。
        """
        spec = (bundle.get("definitions") or {}).get(workflow_name) or {}
        scripts = spec.get("scripts") if isinstance(spec, dict) else None
        if not scripts:
            return None, None
        wf_id = identifier(workflow_name)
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
