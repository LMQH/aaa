"""Immutable Agent/Team delegation bundles and session-local discovery."""

import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
_KINDS = {"agent", "team"}
_MODES = {"coordinate", "route", "broadcast", "tasks"}


def identifier(value):
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ValueError(f"无效委派名称：{value!r}")
    return value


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


def _reject_legacy_workflow(bundle, name):
    definitions = bundle.get("definitions") if isinstance(bundle, dict) else None
    if isinstance(definitions, dict) and any(
        isinstance(spec, dict) and spec.get("kind") == "workflow"
        for spec in definitions.values()
    ):
        raise ValueError(f"旧 Workflow 委派包不再支持：{name}；请改用独立 Workflow 资产")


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


def validate(bundle, load_public, check_actor, *, check_sandbox=None, parent_mode=None):
    """Resolve a complete Agent/Team graph before publishing or starting any native run."""
    visited = set()
    active = set()
    bundles = {}

    def visit(package, name, kinds, enclosing_mode=None):
        root = package["entry"]
        definitions = package["definitions"]
        spec = definitions[name]
        _reject_legacy_workflow(package, root)
        kind = spec.get("kind") if isinstance(spec, dict) else None
        if not isinstance(kind, str) or kind not in kinds:
            raise ValueError(f"执行对象类型不匹配：{name}")
        key = (root, name)
        if key in active:
            raise ValueError(f"循环引用：{name}")
        if key in visited:
            if enclosing_mode is not None:
                check_actor(spec, enclosing_mode)
            return
        active.add(key)

        def resolve(ref, allowed, child_parent_mode=enclosing_mode):
            if not isinstance(ref, str):
                raise ValueError("引用必须为文本")
            if ref.startswith("public:"):
                public_name = identifier(ref.removeprefix("public:"))
                public = bundles.get(public_name)
                if public is None:
                    public = load_public(public_name)
                    bundles[public_name] = public
                visit(public, public_name, allowed, enclosing_mode=child_parent_mode)
            else:
                if identifier(ref) not in definitions:
                    raise ValueError(f"不存在的私有引用：{ref}")
                visit(package, ref, allowed, enclosing_mode=child_parent_mode)

        if "description" in spec:
            _text(spec["description"])
        if kind == "agent":
            _object(spec, ("kind", "instructions"), ("description", "model", "tools", "sandbox_mode"))
            _actor(spec, check_actor, parent_mode=enclosing_mode)
        else:
            _object(spec, ("kind", "instructions", "mode", "members"), ("description", "model", "tools", "sandbox_mode"))
            if not isinstance(spec["mode"], str) or spec["mode"] not in _MODES:
                raise ValueError("不支持的 Team 模式")
            _actor(spec, check_actor, parent_mode=enclosing_mode)
            if "sandbox_mode" in spec:
                _text(spec["sandbox_mode"])
                if check_sandbox is not None:
                    check_sandbox(spec["sandbox_mode"], enclosing_mode)
            team_mode = spec.get("sandbox_mode") or enclosing_mode
            members = _array(spec["members"])
            for ref in members:
                resolve(ref, {"agent"}, child_parent_mode=team_mode)
            if len(members) != len({ref.removeprefix("public:") for ref in members}):
                raise ValueError("Team 成员 ID 冲突")
        active.remove(key)
        visited.add(key)

    _object(bundle, ("entry", "definitions"))
    entry = identifier(bundle["entry"])
    definitions = bundle["definitions"]
    if not isinstance(definitions, dict) or entry not in definitions:
        raise ValueError("definitions 必须包含入口定义")
    _reject_legacy_workflow(bundle, entry)
    visit(bundle, entry, _KINDS, enclosing_mode=parent_mode)
    if any((entry, name) not in visited for name in definitions):
        raise ValueError("包内存在入口未引用的定义")
    return bundles


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


class DelegationRegistry:
    def __init__(self, path: Path):
        self.path = path
        self.temporary: dict[tuple[str, str, str], str] = {}

    def _target(self, name):
        return self.path / f"{identifier(name)}.json"

    def public(self, name):
        clean = identifier(name)
        target = self._target(clean)
        if target.is_symlink() or not target.is_file():
            raise ValueError(f"没有已保存的委派对象：{clean}")
        bundle = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(bundle, dict) or bundle.get("entry") != clean:
            raise ValueError(f"已保存定义无效：{clean}")
        _reject_legacy_workflow(bundle, clean)
        spec = (bundle.get("definitions") or {}).get(clean)
        if not isinstance(spec, dict) or spec.get("kind") not in _KINDS:
            raise ValueError(f"已保存定义无效：{clean}")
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
        saved_names: set[str] = set()
        if self.path.is_dir():
            for path in self.path.glob("*.json"):
                if path.is_symlink() or not path.is_file() or not _NAME.fullmatch(path.stem):
                    continue
                saved_names.add(path.stem)
        for name in sorted(local.keys() | saved_names):
            try:
                if name in local:
                    bundle = local[name]
                else:
                    bundle = self.public(name)
                _reject_legacy_workflow(bundle, name)
                spec = bundle["definitions"][name]
                if spec.get("kind") not in _KINDS:
                    raise ValueError(f"已保存定义无效：{name}")
                entries.append({
                    "ref": name,
                    "kind": spec["kind"],
                    "description": spec.get("description", ""),
                    "saved": name not in local,
                })
            except ValueError as exc:
                if "旧 Workflow 委派包不再支持" in str(exc):
                    raise
                continue
            except (OSError, TypeError, KeyError):
                continue
        return entries

    def save(self, owner, snapshot):
        name = identifier(snapshot["entry"])
        _reject_legacy_workflow(snapshot, name)
        raw = self.temporary.get((*owner, name))
        if raw is None or encode(snapshot) != raw:
            raise ValueError("保存定义与当前会话的临时快照不一致")
        target = self._target(name)
        if target.exists():
            raise ValueError(f"委派入口已存在，拒绝覆盖：{name}")
        self.path.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.path) as directory:
            staging = Path(directory) / "definition.json"
            staging.write_text(raw, encoding="utf-8")
            target.hardlink_to(staging)
        del self.temporary[(*owner, name)]
