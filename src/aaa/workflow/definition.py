"""独立 Workflow 定义：校验、JSON Schema 子集编译与零依赖谓词。"""

from __future__ import annotations

import hashlib
import keyword
import re
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, create_model

_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
_SCRIPT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_MODES = {"coordinate", "route", "broadcast", "tasks"}
_STDIN_MODES = {"none", "previous", "input"}
_INTERPRETERS = {"python", "sh", "bash"}
_CONDITION_STATUSES = {"succeeded", "failed"}
_PREDICATES = ("equals", "status", "contains")
_STEP_KINDS = ("agent", "team", "workflow", "command", "condition", "parallel", "loop", "router")
_ACTOR_KINDS = ("agent", "team", "workflow")
_HUMAN_REVIEW_FIELDS = {
    "requires_confirmation",
    "confirmation_message",
    "requires_user_input",
    "user_input_message",
    "user_input_schema",
    "allow_multiple_selections",
    "requires_output_review",
    "output_review_message",
    "requires_iteration_review",
    "iteration_review_message",
    "on_reject",
    "on_error",
    "max_retries",
    "timeout",
    "on_timeout",
}
_ON_REJECT = {"skip", "cancel", "else", "retry"}
_ON_ERROR = {"fail", "skip", "pause"}
_ON_TIMEOUT = {"cancel", "skip", "approve"}
_USER_INPUT_TYPES = {"str", "int", "float", "bool", "list", "dict"}

MAX_SCRIPT_BYTES = 64 * 1024
MAX_SCRIPTS_COUNT = 16
MAX_SCRIPTS_TOTAL_BYTES = 256 * 1024


def identifier(value, label: str = "Workflow") -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ValueError(f"无效{label}名称：{value!r}")
    return value


def router_else_name(router_spec: dict) -> str:
    """Router 默认分支的 Agno Steps 名称；校验时会与用户步骤名互斥。"""
    return f"{router_spec['name']}__else"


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
        if not isinstance(filename, str) or not _SCRIPT_NAME.fullmatch(filename) or ".." in filename:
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


def workflow_scripts(definition: dict, workflow_name: str) -> dict[str, str]:
    """返回指定 Workflow（入口或嵌套 workflow actor）的脚本映射。"""
    if workflow_name == definition.get("name"):
        scripts = definition.get("scripts") or {}
        return dict(scripts) if isinstance(scripts, dict) else {}
    spec = (definition.get("actors") or {}).get(workflow_name)
    if isinstance(spec, dict) and spec.get("kind") == "workflow":
        scripts = spec.get("scripts") or {}
        return dict(scripts) if isinstance(scripts, dict) else {}
    return {}


def collect_scripts(definition: dict) -> dict[str, dict[str, str]]:
    """收集入口与全部嵌套 workflow actor 的随包脚本：{workflow_name: {filename: content}}。"""
    out: dict[str, dict[str, str]] = {}
    entry = definition.get("name")
    if isinstance(entry, str):
        scripts = workflow_scripts(definition, entry)
        if scripts:
            out[entry] = scripts
    for name, spec in (definition.get("actors") or {}).items():
        if isinstance(spec, dict) and spec.get("kind") == "workflow":
            scripts = workflow_scripts(definition, name)
            if scripts:
                out[name] = scripts
    return out


# ── 输入 JSON Schema 子集 → Pydantic 模型 ────────────────────────────────────

_SCHEMA_META = {"title", "description", "default"}
_SCHEMA_KEYS = {
    "string": _SCHEMA_META | {"type", "enum", "const", "minLength", "maxLength", "pattern"},
    "integer": _SCHEMA_META | {"type", "enum", "const", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"},
    "number": _SCHEMA_META | {"type", "enum", "const", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"},
    "boolean": _SCHEMA_META | {"type", "enum", "const"},
    "array": _SCHEMA_META | {"type", "items", "minItems", "maxItems"},
    "object": _SCHEMA_META | {"type", "properties", "required", "additionalProperties"},
    "null": _SCHEMA_META | {"type"},
}
_FIELD_NAME_BAD = re.compile(r"[^A-Za-z0-9_]")


def _safe_field_names(properties: dict) -> dict[str, str]:
    """JSON 属性名 → 合法 Pydantic 字段名；需要时用 alias 保留原名。"""
    used: set[str] = set()
    mapping: dict[str, str] = {}
    for index, prop in enumerate(properties):
        if (
            isinstance(prop, str)
            and prop.isidentifier()
            and not keyword.iskeyword(prop)
            and not prop.startswith("_")
            and prop not in used
        ):
            name = prop
        else:
            base = _FIELD_NAME_BAD.sub("_", str(prop))
            if not base or not base[0].isalpha():
                base = f"field_{index}_{base}"
            if keyword.iskeyword(base):
                base = f"{base}_"
            name = base
            suffix = 2
            while name in used:
                name = f"{base}_{suffix}"
                suffix += 1
        used.add(name)
        mapping[str(prop)] = name
    return mapping


def _check_value_type(value, kind: str | None) -> None:
    if kind is None:
        return
    if kind == "string" and not isinstance(value, str):
        raise ValueError(f"默认值不符合类型 string：{value!r}")
    if kind == "integer" and (isinstance(value, bool) or not isinstance(value, int)):
        raise ValueError(f"默认值不符合类型 integer：{value!r}")
    if kind == "number" and (isinstance(value, bool) or not isinstance(value, (int, float))):
        raise ValueError(f"默认值不符合类型 number：{value!r}")
    if kind == "boolean" and not isinstance(value, bool):
        raise ValueError(f"默认值不符合类型 boolean：{value!r}")
    if kind == "array" and not isinstance(value, list):
        raise ValueError(f"默认值不符合类型 array：{value!r}")
    if kind == "object" and not isinstance(value, dict):
        raise ValueError(f"默认值不符合类型 object：{value!r}")


def _compile_schema(schema, model_name: str, path: str = "$", *, root: bool = False):
    if not isinstance(schema, dict):
        raise ValueError(f"inputs 必须是 JSON Schema 对象（位置 {path}）")
    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        non_null = [item for item in raw_type if item != "null"]
        if len(non_null) == 1 and len(non_null) < len(raw_type) and all(isinstance(item, str) for item in raw_type):
            raw_type = non_null[0]
        else:
            raise ValueError(f"inputs 仅支持单一类型或 [类型, \"null\"]（位置 {path}）")
    if raw_type is None:
        if root:
            raw_type = "object"
        else:
            raise ValueError(f"inputs 子 schema 缺少 type（位置 {path}）")
    if raw_type not in _SCHEMA_KEYS:
        raise ValueError(f"不支持的 JSON Schema 类型：{raw_type!r}（位置 {path}）")
    unknown = set(schema) - _SCHEMA_KEYS[raw_type]
    if unknown:
        raise ValueError(f"不支持的 JSON Schema 关键字：{', '.join(sorted(unknown))}（位置 {path}）")
    kind = raw_type
    default_present = "default" in schema
    default = schema.get("default")

    if "enum" in schema:
        values = schema["enum"]
        if not isinstance(values, list) or not values:
            raise ValueError(f"enum 必须为非空列表（位置 {path}）")
        for value in values:
            _check_value_type(value, kind)
        _check_value_type(default, kind) if default_present else None
    if "const" in schema:
        _check_value_type(schema["const"], kind)

    if kind == "null":
        if default_present and default is not None:
            raise ValueError(f"type=null 的默认值只能为 null（位置 {path}）")
        annotation = type(None)
    elif kind == "string":
        annotation = str
        field_kwargs: dict[str, Any] = {}
        if "minLength" in schema:
            field_kwargs["min_length"] = _non_negative_int(schema["minLength"], "minLength", path)
        if "maxLength" in schema:
            field_kwargs["max_length"] = _non_negative_int(schema["maxLength"], "maxLength", path)
        if "pattern" in schema:
            if not isinstance(schema["pattern"], str):
                raise ValueError(f"pattern 必须为字符串（位置 {path}）")
            try:
                re.compile(schema["pattern"])
            except re.error as exc:
                raise ValueError(f"pattern 不是合法正则：{exc}（位置 {path}）") from None
            field_kwargs["pattern"] = schema["pattern"]
        if "enum" in schema:
            annotation = Literal[tuple(schema["enum"])]
        elif "const" in schema:
            annotation = Literal[schema["const"]]
        return annotation, dict(field_kwargs)
    elif kind in ("integer", "number"):
        annotation = int if kind == "integer" else float
        field_kwargs = {}
        for key, target in (
            ("minimum", "ge"), ("maximum", "le"),
            ("exclusiveMinimum", "gt"), ("exclusiveMaximum", "lt"),
        ):
            if key in schema:
                value = schema[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise ValueError(f"{key} 必须为数字（位置 {path}）")
                if kind == "integer" and key in ("minimum", "exclusiveMinimum") and int(value) != value:
                    # 整数边界的闭区间按 ceil，开区间按 floor+1 不在此展开；保留为数字约束可被 Pydantic 校验。
                    pass
                field_kwargs[target] = value
        if "enum" in schema:
            annotation = Literal[tuple(schema["enum"])]
        elif "const" in schema:
            annotation = Literal[schema["const"]]
        return annotation, field_kwargs
    elif kind == "boolean":
        if "enum" in schema:
            return Literal[tuple(schema["enum"])], {}
        if "const" in schema:
            return Literal[schema["const"]], {}
        return bool, {}
    elif kind == "array":
        field_kwargs = {}
        if "minItems" in schema:
            field_kwargs["min_length"] = _non_negative_int(schema["minItems"], "minItems", path)
        if "maxItems" in schema:
            field_kwargs["max_length"] = _non_negative_int(schema["maxItems"], "maxItems", path)
        if "items" in schema:
            item_type, _ = _compile_schema(schema["items"], model_name, f"{path}[*]")
            annotation = list[item_type]
        else:
            annotation = list[Any]
        return annotation, field_kwargs
    else:  # object
        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            raise ValueError(f"properties 必须为对象（位置 {path}）")
        required = schema.get("required", [])
        if not isinstance(required, list) or not all(isinstance(item, str) for item in required):
            raise ValueError(f"required 必须为属性名列表（位置 {path}）")
        if not set(required) <= set(properties):
            missing = sorted(set(required) - set(properties))
            raise ValueError(f"required 引用了未声明的属性：{', '.join(missing)}（位置 {path}）")
        extra = schema.get("additionalProperties", True)
        if not isinstance(extra, bool):
            raise ValueError(f"additionalProperties 必须为布尔值（位置 {path}）")
        names = _safe_field_names(properties)
        fields: dict[str, Any] = {}
        used_required: set[str] = set()
        for prop_name, prop_schema in properties.items():
            if not isinstance(prop_schema, dict):
                raise ValueError(f"属性 {prop_name!r} 的 schema 必须为对象（位置 {path}）")
            field_name = names[str(prop_name)]
            annotation, field_kwargs = _compile_schema(
                prop_schema, model_name, f"{path}.{prop_name}",
            )
            nullable_prop = isinstance(prop_schema.get("type"), list) and "null" in prop_schema["type"]
            if nullable_prop:
                annotation = Optional[annotation]
            has_default = "default" in prop_schema
            default_value = prop_schema.get("default")
            if has_default:
                _check_value_type(default_value, prop_schema.get("type") if isinstance(prop_schema.get("type"), str) else None)
            if field_name != prop_name:
                field_kwargs["alias"] = prop_name
            if str(prop_name) in required:
                if has_default:
                    raise ValueError(f"必填属性不能声明 default：{prop_name!r}（位置 {path}）")
                fields[field_name] = (annotation, Field(..., **field_kwargs))
                used_required.add(str(prop_name))
            else:
                default = default_value if has_default else None
                if not has_default and not nullable_prop:
                    # JSON Schema 中可选属性可以缺省；缺省用 None 表示，字段类型允许 None。
                    annotation = Optional[annotation]
                fields[field_name] = (annotation, Field(default, **field_kwargs))
        model_config = ConfigDict(
            extra="forbid" if not extra else "allow",
            populate_by_name=True,
        )
        nested_name = f"{model_name}_{_model_suffix(path)}"
        model = create_model(nested_name, __config__=model_config, **fields)
        return model, {}

    # scalar fallthrough (null)
    field_kwargs = {}
    if icon_enum := schema.get("enum"):
        annotation = Literal[tuple(icon_enum)]
    if "const" in schema:
        annotation = Literal[schema["const"]]
    return annotation, field_kwargs


def _non_negative_int(value, key: str, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{key} 必须为非负整数（位置 {path}）")
    return value


def _model_suffix(path: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", path).strip("_")
    return cleaned[-48:] or "root"


def compile_input_schema(schema, name: str) -> type[BaseModel]:
    """把 inputs 的 JSON Schema 子集编译为 Pydantic BaseModel 类。"""
    if not isinstance(schema, dict):
        raise ValueError("inputs 必须为 JSON Schema 对象")
    if schema.get("type") not in (None, "object"):
        raise ValueError("inputs 顶层 schema 必须为 type=object")
    model_name = f"Workflow_{re.sub(r'[^A-Za-z0-9_]', '_', str(name))}_Inputs"
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        raise ValueError("inputs.properties 必须为对象")
    # 重新用 _compile_schema 的 object 分支构建顶层，确保约束和额外字段一致。
    model, _ = _compile_schema({**schema, "type": "object"}, model_name, "$", root=True)
    return model


def validate_inputs(definition: dict, value: Any) -> Any:
    """按 inputs schema 校验结构化输入；无 schema 时输入必须是文本。"""
    schema = definition.get("inputs") if isinstance(definition, dict) else None
    if schema is None:
        if value is None:
            raise ValueError("该 Workflow 需要文本输入")
        if not isinstance(value, str):
            raise ValueError("该 Workflow 未声明 inputs schema，输入必须为文本")
        return value
    if isinstance(value, str):
        import json

        try:
            value = json.loads(value)
        except Exception as exc:
            raise ValueError(f"inputs 不是合法 JSON：{exc}") from None
    if not isinstance(value, dict):
        raise ValueError("该 Workflow 声明了 inputs schema，输入必须为 JSON 对象")
    model = compile_input_schema(schema, str(definition.get("name") or "Workflow"))
    try:
        validated = model(**value)
    except Exception as exc:
        raise ValueError(f"inputs 校验失败：{exc}") from None
    # 返回规范化字典：Workflow.input_schema 在装配时重新编译为独立模型类，不能传另一类实例。
    return validated.model_dump(by_alias=True)


# ── 零依赖谓词 ───────────────────────────────────────────────────────────────

def _validate_predicate_fields(spec: dict, *, prefix: str = "") -> str:
    present = [field for field in _PREDICATES if field in spec]
    if len(present) != 1:
        label = f"{prefix}条件" if prefix else "谓词"
        raise ValueError(f"{label}必须在 equals、status、contains 中恰好指定一项")
    predicate = present[0]
    if predicate == "equals":
        if not isinstance(spec["equals"], str):
            raise ValueError("条件 equals 必须为字符串")
    elif predicate == "status":
        if not isinstance(spec["status"], str) or spec["status"] not in _CONDITION_STATUSES:
            raise ValueError("条件 status 只能是 succeeded 或 failed")
    elif predicate == "contains":
        _text(spec["contains"])
    return predicate


def _match_predicate(spec: dict, out) -> bool:
    if out is None:
        return False
    if "equals" in spec:
        expected = spec["equals"]
        if out.content is None:
            return False
        text = str(out.content)
        return text == expected or (expected.strip() != "" and text.strip() == expected.strip())
    if "status" in spec:
        return bool(out.success) is (spec["status"] == "succeeded")
    if out.content is None:
        return False
    return spec["contains"] in str(out.content)


def compile_condition_evaluator(spec: dict) -> Callable:
    """把 condition 步骤的 `after` + 谓词编译为 Agno StepInput -> bool callable。"""
    after = spec["after"]

    def evaluate(step_input) -> bool:
        return _match_predicate(spec, step_input.get_step_output(after))

    return evaluate


def compile_loop_end_condition(spec: dict) -> Optional[Callable]:
    """把 loop 的 end_condition 声明编译为 Agno Loop 的 `List[StepOutput] -> bool` callable。"""
    if "end_condition" not in spec:
        return None
    predicate = spec["end_condition"]

    def evaluate(iteration_results) -> bool:
        if not iteration_results:
            return False
        return _match_predicate(predicate, iteration_results[-1])

    return evaluate


def compile_router_selector(spec: dict) -> Callable:
    """把 router 的 routes/else 编译为 Agno Router selector callable（返回分支名或 None）。"""
    after = spec["after"]
    routes = [route for route in spec["routes"]]
    else_steps = spec.get("else")
    else_name = router_else_name(spec)

    def select(step_input):
        out = step_input.get_step_output(after)
        for route in routes:
            if _match_predicate(route["when"], out):
                return route["name"]
        if else_steps:
            return else_name
        return None

    return select


# ── human_review ─────────────────────────────────────────────────────────────

def _validate_human_review(raw, step_kind: str) -> None:
    if raw is None:
        return
    if not isinstance(raw, dict):
        raise ValueError("human_review 必须为对象")
    unknown = set(raw) - _HUMAN_REVIEW_FIELDS
    if unknown:
        raise ValueError(f"human_review 含未知字段：{', '.join(sorted(unknown))}")
    for key in (
        "requires_confirmation", "requires_user_input", "allow_multiple_selections",
        "requires_output_review", "requires_iteration_review",
    ):
        if key in raw and not isinstance(raw[key], bool):
            raise ValueError(f"human_review.{key} 必须为布尔值")
    for key in ("confirmation_message", "user_input_message", "output_review_message", "iteration_review_message"):
        if key in raw and raw[key] is not None:
            _text(raw[key])
    if "on_reject" in raw and raw["on_reject"] not in _ON_REJECT:
        raise ValueError(f"不支持的 human_review.on_reject：{raw['on_reject']!r}")
    if "on_error" in raw and raw["on_error"] not in _ON_ERROR:
        raise ValueError(f"不支持的 human_review.on_error：{raw['on_error']!r}")
    if "on_timeout" in raw and raw["on_timeout"] not in _ON_TIMEOUT:
        raise ValueError(f"不支持的 human_review.on_timeout：{raw['on_timeout']!r}")
    if "max_retries" in raw:
        value = raw["max_retries"]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("human_review.max_retries 必须为非负整数")
    if "timeout" in raw and raw["timeout"] is not None:
        value = raw["timeout"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            raise ValueError("human_review.timeout 必须为正数（秒）")
    if "user_input_schema" in raw and raw["user_input_schema"] is not None:
        schema = raw["user_input_schema"]
        if not isinstance(schema, list):
            raise ValueError("human_review.user_input_schema 必须为列表")
        names: set[str] = set()
        for field in schema:
            if not isinstance(field, dict):
                raise ValueError("user_input_schema 项必须为对象")
            if set(field) - {"name", "field_type", "description", "required", "allowed_values"}:
                raise ValueError("user_input_schema 项含未知字段")
            _text(field.get("name"))
            if field["name"] in names:
                raise ValueError(f"user_input_schema 字段重名：{field['name']}")
            names.add(field["name"])
            if field.get("field_type", "str") not in _USER_INPUT_TYPES:
                raise ValueError(f"不支持的 user_input 字段类型：{field.get('field_type')!r}")
            if "required" in field and not isinstance(field["required"], bool):
                raise ValueError("user_input_schema.required 必须为布尔值")
            if "allowed_values" in field and not isinstance(field["allowed_values"], list):
                raise ValueError("user_input_schema.allowed_values 必须为列表")
    flags = {
        "requires_confirmation": bool(raw.get("requires_confirmation")),
        "requires_user_input": bool(raw.get("requires_user_input")),
        "requires_output_review": bool(raw.get("requires_output_review")),
        "requires_iteration_review": bool(raw.get("requires_iteration_review")),
    }
    if step_kind in ("agent", "team", "workflow", "command", "router"):
        if flags["requires_iteration_review"]:
            raise ValueError("requires_iteration_review 仅支持 loop")
    elif step_kind == "loop":
        if flags["requires_output_review"] or flags["requires_user_input"]:
            raise ValueError("loop 的 human_review 仅支持 requires_confirmation 与 requires_iteration_review")
    elif step_kind == "condition":
        if flags["requires_output_review"] or flags["requires_user_input"] or flags["requires_iteration_review"]:
            raise ValueError("condition 的 human_review 仅支持 requires_confirmation")
    elif step_kind == "parallel":
        if any(flags.values()):
            raise ValueError("parallel 不支持 human_review 暂停字段")


def _human_review_pauses(raw) -> bool:
    if not isinstance(raw, dict):
        return False
    if any(raw.get(key) for key in (
        "requires_confirmation", "requires_user_input", "requires_output_review", "requires_iteration_review",
    )):
        return True
    return raw.get("on_error") == "pause"


def has_human_review(definition: dict) -> bool:
    """Workflow 入口或任一嵌套 workflow 是否声明了会暂停的 human_review。"""
    if not isinstance(definition, dict):
        return False

    def steps_have(steps) -> bool:
        for step in steps or ():
            if not isinstance(step, dict):
                continue
            if _human_review_pauses(step.get("human_review")):
                return True
            kind = step.get("kind")
            if kind == "parallel":
                if steps_have(step.get("steps")):
                    return True
            elif kind == "condition":
                if steps_have(step.get("then")) or steps_have(step.get("else")):
                    return True
            elif kind == "loop":
                if steps_have(step.get("steps")):
                    return True
            elif kind == "router":
                if any(steps_have(route.get("steps")) for route in step.get("routes") or ()):
                    return True
                if steps_have(step.get("else")):
                    return True
        return False

    if steps_have(definition.get("steps")):
        return True
    for spec in (definition.get("actors") or {}).values():
        if isinstance(spec, dict) and spec.get("kind") == "workflow" and steps_have(spec.get("steps")):
            return True
    return False


# ── 定义校验 ─────────────────────────────────────────────────────────────────

def _validate_command_step(step, scripts, check_sandbox, parent_mode):
    _object(
        step,
        ("kind", "name"),
        (
            "command", "script", "args", "interpreter", "stdin", "timeout", "fail_fast",
            "sandbox_mode", "human_review",
        ),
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
                raise ValueError(
                    f"不支持的脚本解释器：{step['interpreter']!r}（仅支持 {', '.join(sorted(_INTERPRETERS))}）"
                )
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
    _validate_human_review(step.get("human_review"), "command")


def _validate_actor_fields(spec, check_actor, parent_mode, *, kind):
    _text(spec["instructions"])
    if "description" in spec:
        _text(spec["description"])
    if "model" in spec:
        _text(spec["model"])
    if "sandbox_mode" in spec:
        _text(spec["sandbox_mode"])
    tools = spec.get("tools", [])
    if not isinstance(tools, list) or not all(isinstance(name, str) for name in tools):
        raise ValueError("tools 必须为工具名称列表")
    check_actor(spec, parent_mode)


def _validate_definition_graph(
    definition: dict,
    *,
    check_public: Callable[[str, str, str | None], None],
    check_actor: Callable[[dict, str | None], None],
    check_sandbox: Optional[Callable[[str, str | None], None]],
) -> None:
    actors = definition.get("actors") or {}
    wf_mode = definition.get("sandbox_mode")
    if "sandbox_mode" in definition and check_sandbox is not None:
        check_sandbox(wf_mode, None)
    visited_workflows: set[str] = set()
    active_workflows: set[str] = set()
    used_actors: set[str] = set()

    def resolve_external(ref: str, expected_kind: str, parent_mode: str | None) -> None:
        name = ref.removeprefix("public:")
        if not name or ref == "public:":
            raise ValueError(f"无效引用：{ref!r}")
        if not _NAME.fullmatch(name):
            raise ValueError(f"无效引用名称：{name!r}")
        if expected_kind == "workflow":
            raise ValueError(f"子 workflow 只能引用私有 actors 中的 workflow：{ref}")
        check_public(name, expected_kind, parent_mode)

    def resolve_ref(ref, expected_kind, parent_mode, *, allow_workflow=False):
        if not isinstance(ref, str):
            raise ValueError("引用必须为文本")
        if ref in actors:
            spec = actors[ref]
            used_actors.add(ref)
            if not isinstance(spec, dict):
                raise ValueError(f"actor 定义必须为对象：{ref}")
            kind = spec.get("kind")
            if kind != expected_kind:
                raise ValueError(f"执行对象类型不匹配：{ref}（期望 {expected_kind}，实际 {kind}）")
            if kind in ("agent", "team"):
                validate_actor(ref, spec, parent_mode)
            elif kind == "workflow":
                if not allow_workflow:
                    raise ValueError(f"workflow 引用只能出现在 workflow 步骤：{ref}")
                validate_workflow_actor(ref, spec, parent_mode)
            return
        if expected_kind == "workflow":
            raise ValueError(f"子 workflow 只能引用私有 actors 中的 workflow：{ref}")
        resolve_external(ref, expected_kind, parent_mode)

    def validate_workflow_actor(name: str, spec: dict, parent_mode: str | None):
        _object(spec, ("kind", "steps"), ("description", "sandbox_mode", "scripts"))
        if "description" in spec:
            _text(spec["description"])
        if "sandbox_mode" in spec:
            _text(spec["sandbox_mode"])
            if check_sandbox is not None:
                check_sandbox(spec["sandbox_mode"], parent_mode)
        scripts = _validate_scripts(spec["scripts"]) if "scripts" in spec else {}
        if name in active_workflows:
            raise ValueError(f"循环引用：{name}")
        if name in visited_workflows:
            return
        active_workflows.add(name)
        nested_mode = spec.get("sandbox_mode") or parent_mode
        validate_steps(spec["steps"], nested_mode, scripts=scripts)
        active_workflows.remove(name)
        visited_workflows.add(name)

    def validate_actor(name: str, spec: dict, parent_mode: str | None):
        kind = spec.get("kind")
        if kind == "agent":
            _object(spec, ("kind", "instructions"), ("description", "model", "tools", "sandbox_mode"))
            _validate_actor_fields(spec, check_actor, parent_mode, kind="agent")
        elif kind == "team":
            _object(
                spec, ("kind", "instructions", "mode", "members"),
                ("description", "model", "tools", "sandbox_mode"),
            )
            if not isinstance(spec["mode"], str) or spec["mode"] not in _MODES:
                raise ValueError("不支持的 Team 模式")
            _validate_actor_fields(spec, check_actor, parent_mode, kind="team")
            team_mode = spec.get("sandbox_mode") or parent_mode
            members = _array(spec["members"])
            for ref in members:
                resolve_ref(ref, "agent", team_mode)
            if len(members) != len({ref.removeprefix("public:") if isinstance(ref, str) else ref for ref in members}):
                raise ValueError("Team 成员 ID 冲突")

    def validate_steps(steps, parent_mode, *, scripts):
        seen: set[str] = set()
        previous: set[str] = set()

        def walk(items, path_mode, prev):
            for step in _array(items):
                if not isinstance(step, dict):
                    raise ValueError("步骤必须为对象")
                kind = step.get("kind")
                name = identifier(step.get("name"), "步骤")
                if name in seen:
                    raise ValueError(f"步骤重名：{name}")
                seen.add(name)
                if kind in ("agent", "team"):
                    _object(step, ("kind", "name", "ref"), ("human_review",))
                    _validate_human_review(step.get("human_review"), kind)
                    resolve_ref(step["ref"], kind, path_mode)
                elif kind == "workflow":
                    _object(step, ("kind", "name", "ref"), ("human_review",))
                    _validate_human_review(step.get("human_review"), "workflow")
                    resolve_ref(step["ref"], "workflow", path_mode, allow_workflow=True)
                elif kind == "command":
                    _validate_command_step(step, scripts, check_sandbox, path_mode)
                elif kind == "parallel":
                    _object(step, ("kind", "name", "steps"), ("human_review",))
                    _validate_human_review(step.get("human_review"), "parallel")
                    for branch in _array(step["steps"]):
                        walk([branch], path_mode, prev.copy())
                elif kind == "condition":
                    _object(
                        step, ("kind", "name", "after", "then"),
                        ("else", *_PREDICATES, "human_review"),
                    )
                    _validate_human_review(step.get("human_review"), "condition")
                    if identifier(step["after"], "步骤") not in prev:
                        raise ValueError(f"条件引用的前序步骤不存在：{step['after']!r}")
                    _validate_predicate_fields(step)
                    walk(step["then"], path_mode, prev.copy())
                    if "else" in step:
                        walk(step["else"], path_mode, prev.copy())
                elif kind == "loop":
                    _object(
                        step, ("kind", "name", "max_iterations", "steps"),
                        ("end_condition", "human_review"),
                    )
                    _validate_human_review(step.get("human_review"), "loop")
                    max_iterations = step["max_iterations"]
                    if (
                        isinstance(max_iterations, bool)
                        or not isinstance(max_iterations, int)
                        or max_iterations < 1
                    ):
                        raise ValueError("loop 必须提供正整数 max_iterations")
                    if "end_condition" in step:
                        predicate = step["end_condition"]
                        if not isinstance(predicate, dict) or set(predicate) - set(_PREDICATES):
                            raise ValueError("loop end_condition 必须为 equals、status、contains 之一的对象")
                        _validate_predicate_fields(predicate, prefix="循环结束")
                    for child in _array(step["steps"]):
                        walk([child], path_mode, prev.copy())
                elif kind == "router":
                    _object(
                        step, ("kind", "name", "after", "routes"),
                        ("else", "human_review"),
                    )
                    _validate_human_review(step.get("human_review"), "router")
                    if identifier(step["after"], "步骤") not in prev:
                        raise ValueError(f"路由引用的前序步骤不存在：{step['after']!r}")
                    routes = _array(step["routes"])
                    route_names: set[str] = set()
                    for route in routes:
                        if not isinstance(route, dict):
                            raise ValueError("router route 必须为对象")
                        _object(route, ("name", "when", "steps"))
                        route_name = identifier(route["name"], "路由分支")
                        if route_name in seen or route_name in route_names:
                            raise ValueError(f"步骤重名：{route_name}")
                        if not isinstance(route["when"], dict) or set(route["when"]) - set(_PREDICATES):
                            raise ValueError("router when 必须为 equals、status、contains 之一的对象")
                        _validate_predicate_fields(route["when"], prefix="路由")
                        route_names.add(route_name)
                        seen.add(route_name)
                        walk(route["steps"], path_mode, prev.copy())
                    if "else" in step:
                        else_name = router_else_name(step)
                        if else_name in seen:
                            raise ValueError(f"步骤重名：{else_name}")
                        seen.add(else_name)
                        walk(step["else"], path_mode, prev.copy())
                else:
                    raise ValueError(f"不支持的步骤类型：{kind}")
                prev.add(name)

        walk(steps, parent_mode, previous)

    validate_steps(definition["steps"], wf_mode, scripts=definition.get("scripts") or {})
    for name, spec in actors.items():
        if not isinstance(spec, dict):
            raise ValueError(f"actor 定义必须为对象：{name}")
        if spec.get("kind") not in _ACTOR_KINDS:
            raise ValueError(f"不支持的 actor 类型：{spec.get('kind')}")
        if spec.get("kind") in ("agent", "team"):
            # 未在入口或嵌套 workflow 引用的孤立定义拒绝。
            if name not in used_actors:
                raise ValueError("actors 存在未被引用的定义")
            validate_actor(name, spec, wf_mode)
        elif name not in used_actors:
            raise ValueError("actors 存在未被引用的定义")
    # 嵌套 workflow 已在其被引用时完整校验；未被引用的情况由上一步拒绝。


def validate_definition(
    definition,
    *,
    check_public: Callable[[str, str, str | None], None],
    check_actor: Callable[[dict, str | None], None],
    check_sandbox: Optional[Callable[[str, str | None], None]] = None,
) -> str:
    """校验独立 Workflow 定义并返回名称。"""
    _object(
        definition,
        ("name", "steps"),
        ("description", "inputs", "actors", "scripts", "sandbox_mode"),
    )
    name = identifier(definition["name"])
    if "description" in definition:
        _text(definition["description"])
    if "sandbox_mode" in definition:
        _text(definition["sandbox_mode"])
    if "inputs" in definition:
        compile_input_schema(definition["inputs"], name)
    if "scripts" in definition:
        _validate_scripts(definition["scripts"])
    actors = definition.get("actors")
    if actors is not None:
        if not isinstance(actors, dict):
            raise ValueError("actors 必须为名称到定义对象的映射")
        for actor_name in actors:
            actor_name = identifier(actor_name, "actor")
            if actor_name == name:
                raise ValueError(f"actor 名称不能与 Workflow 入口同名：{actor_name}")
    else:
        definition = {**definition, "actors": {}}
    # 入口 steps 必须存在且非空；_slide validation 在执行图校验时检查。
    _validate_definition_graph(
        definition,
        check_public=check_public,
        check_actor=check_actor,
        check_sandbox=check_sandbox,
    )
    return name


# ── 描述与人工审阅 ───────────────────────────────────────────────────────────

def iter_command_steps(steps) -> list[dict]:
    found: list[dict] = []
    for step in steps or ():
        if not isinstance(step, dict):
            continue
        kind = step.get("kind")
        if kind == "command":
            found.append(step)
        elif kind == "parallel":
            found.extend(iter_command_steps(step.get("steps")))
        elif kind == "condition":
            found.extend(iter_command_steps(step.get("then")))
            found.extend(iter_command_steps(step.get("else")))
        elif kind == "loop":
            found.extend(iter_command_steps(step.get("steps")))
        elif kind == "router":
            for route in step.get("routes") or ():
                if isinstance(route, dict):
                    found.extend(iter_command_steps(route.get("steps")))
            found.extend(iter_command_steps(step.get("else")))
    return found


def _describe_steps(steps, depth: int = 0) -> list[str]:
    lines: list[str] = []
    pad = "  " * depth
    for step in steps or ():
        if not isinstance(step, dict):
            continue
        kind = step.get("kind")
        name = step.get("name", "?")
        if kind in ("agent", "team", "workflow"):
            suffix = f" -> {step.get('ref')}" if "ref" in step else ""
            lines.append(f"{pad}- {name} [{kind}{suffix}]")
        elif kind == "command":
            target = f"script:{step['script']}" if "script" in step else f"command:{step.get('command', '')}"
            lines.append(f"{pad}- {name} [command: {target[:120]}]")
        elif kind == "condition":
            pred = next((f"{p}={step[p]!r}" for p in _PREDICATES if p in step), "")
            lines.append(f"{pad}- {name} [condition after={step.get('after')} {pred}]")
            lines.extend(_describe_steps(step.get("then"), depth + 1))
            if step.get("else"):
                lines.append(f"{pad}  else:")
                lines.extend(_describe_steps(step.get("else"), depth + 1))
        elif kind == "parallel":
            lines.append(f"{pad}- {name} [parallel]")
            lines.extend(_describe_steps(step.get("steps"), depth + 1))
        elif kind == "loop":
            lines.append(f"{pad}- {name} [loop max_iterations={step.get('max_iterations')}]")
            lines.extend(_describe_steps(step.get("steps"), depth + 1))
        elif kind == "router":
            lines.append(f"{pad}- {name} [router after={step.get('after')}]")
            for route in step.get("routes") or ():
                if isinstance(route, dict):
                    lines.append(f"{pad}  route {route.get('name')}:")
                    lines.extend(_describe_steps(route.get("steps"), depth + 2))
            if step.get("else"):
                lines.append(f"{pad}  else:")
                lines.extend(_describe_steps(step.get("else"), depth + 2))
    return lines


def describe_definition(definition: dict, detail: bool = False) -> str:
    """Workflow 保存审阅与 `/workflow show` 共用摘要。"""
    if not isinstance(definition, dict):
        return "Workflow 定义（格式异常）"
    name = str(definition.get("name") or "?")
    actors = definition.get("actors") if isinstance(definition.get("actors"), dict) else {}
    lines = [f"Workflow：{name}（actors {len(actors)} 个）"]
    if definition.get("description"):
        lines.append(f"说明：{definition['description']}")
    if definition.get("sandbox_mode"):
        lines.append(f"权限上限：{definition['sandbox_mode']}")
    if isinstance(definition.get("inputs"), dict):
        inputs = definition["inputs"]
        props = inputs.get("properties") if isinstance(inputs, dict) else None
        keys = list(props) if isinstance(props, dict) else []
        lines.append(f"输入 schema：{', '.join(keys) if keys else '(无字段)'}")
    if actors:
        parts = []
        for actor_name, spec in actors.items():
            kind = spec.get("kind") if isinstance(spec, dict) else "?"
            parts.append(f"{actor_name}({kind})")
        lines.append("私有 actors：" + "、".join(parts))
    step_lines = _describe_steps(definition.get("steps"))
    if step_lines:
        lines.append("步骤：")
        lines.extend(step_lines)

    scripts_map = collect_scripts(definition)
    if scripts_map:
        max_preview = 24 if detail else 8
        lines.append("随包脚本（落盘为只读文件，运行期校验防篡改；按 Ctrl-O 可查看完整定义）：")
        for wf_name, wf_scripts in scripts_map.items():
            for filename, content in wf_scripts.items():
                body_lines = content.splitlines()
                size = len(content.encode("utf-8"))
                lines.append(f"- {wf_name}/{filename}（{len(body_lines)} 行，{size} 字节）：")
                for raw_line in body_lines[:max_preview]:
                    lines.append(f"    {raw_line[:120]}")
                if len(body_lines) > max_preview:
                    lines.append(f"    … 其余 {len(body_lines) - max_preview} 行（按 Ctrl-O 查看全文）")
    return "\n".join(lines)


def describe_save_workflow(definition: dict, detail: bool = False) -> str:
    return describe_definition(definition, detail=detail) + "\n批准后落盘至 ~/.aaa/data/workflows/"
