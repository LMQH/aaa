"""`/memory` 与嵌入增强：状态、引擎切换、引擎配置面、后台安装。"""

import shlex
import threading
from pathlib import Path
from typing import Optional

from ... import trust as trust_mod
from ...config.settings import save as save_settings
from ...memory import engine_ids, service_config
from ...memory.agno import read_builtin
from ...memory.service_client import parse_distill_status
from ...memory.service_external import ThirdPartyServiceClient
from .. import picker
from ..render import sanitize
from ..state import AppState
from ..ui import GLYPH
from .shared import _ask_value, _confirm, _format_value, _menu


def memory_choices(extra_dir: Optional[Path] = None) -> dict[str, str]:
    return {"off": "关闭", "builtin": "内置"} | {
        f"external:{engine_id}": f"外置：{engine_id}" for engine_id in engine_ids(extra_dir)
    }


def _memory_page(state: AppState, *, limit: int, page: int):
    if state.memory == "builtin":
        user_id = str(state.settings.get("memory.user_id"))
        return read_builtin(state.runnable.db, user_id, limit=limit, page=page)
    return state.memory.read(session_id=state.session_id, limit=limit, page=page)


def _memory_command(state: AppState, argument: str) -> None:
    """/memory 入口：状态 + 引擎菜单；`engine` 直达切换。失败在此收口，绝不把命令交给模型。"""
    try:
        if not argument:
            _memory_status(state)
            _memory_action_menu(state)
            return
        parts = argument.split(None, 1)
        sub = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub == "engine":
            _memory_engine(state, rest)
        elif sub == "config":
            _memory_config(state, rest)
        elif sub == "embedding":
            _memory_embedding(state, rest)
        elif sub == "cognition":
            _memory_cognition(state, rest)
        elif sub == "access":
            _memory_access(state, rest)
        elif sub == "block":
            _memory_block(state, rest)
        elif sub == "service":
            _memory_service(state, rest)
        else:
            print(f"未知子命令：{sanitize(sub)}（可用：engine、config、embedding、cognition、access、block、service）")
    except Exception as exc:
        print(f"{GLYPH['fail']} 记忆命令失败：{sanitize(str(exc))}")


def _memory_action_menu(state: AppState) -> None:
    """空闲引导菜单：切换引擎；外置引擎附带配置入口。Esc 逐级返回，静默退出。"""
    while True:
        choices = [picker.Item("engine", "切换记忆引擎…")]
        if state.memory is not None and state.memory != "builtin" and state.memory.config_specs():
            choices.append(picker.Item("config", "引擎配置…"))
        if state.memory is not None and state.memory != "builtin":
            choices.extend([
                picker.Item("cognition", "用户认知…"),
                picker.Item("access", "用户认知权限…"),
                picker.Item("block", "禁止记忆内容…"),
            ])
        action = _menu(state, "记忆操作", choices, subtitle="Esc 返回输入")
        if action in (picker.BACK, picker.ABORT):
            return
        if action == "engine":
            if _memory_engine(state, ""):
                return
            continue
        if action == "config":
            if _memory_config(state, ""):
                return
            continue
        if action == "cognition":
            _memory_cognition(state, "")
            continue
        if action == "access":
            _memory_access(state, "")
            continue
        if action == "block":
            _memory_block(state, "")
            continue


def _memory_engine_status(state: AppState):
    """安全查询外置记忆引擎的 status()；旧服务或异常返回 None。"""
    memory = getattr(state, "memory", None)
    if memory is None or memory == "builtin":
        return None
    engine = getattr(memory, "engine", None)
    status_fn = getattr(engine, "status", None)
    if not callable(status_fn):
        return None
    try:
        raw = status_fn()
    except Exception:
        return None
    return raw if isinstance(raw, dict) else None


def memory_distill_notice(state: AppState) -> str:
    """返回 miniviking 实际蒸馏状态提示；非 miniviking 或未开启返回空字符串。"""
    memory = getattr(state, "memory", None)
    if memory is None or memory == "builtin":
        return ""
    engine_id = str(getattr(memory, "engine_id", "") or "")
    raw = _memory_engine_status(state)
    if engine_id != "miniviking":
        if not isinstance(raw, dict) or ("distill" not in raw and "distill_status" not in raw):
            return ""
    label, reason = parse_distill_status(raw)
    if reason:
        return f"记忆蒸馏：{label}（{sanitize(reason)}）"
    if label == "未知":
        return "记忆蒸馏：未知（当前服务未上报蒸馏状态）"
    return f"记忆蒸馏：{label}"


def _memory_status(state: AppState) -> None:
    if state.memory is None:
        print("记忆已关闭。")
        return
    label = "内置" if state.memory == "builtin" else f"外置：{sanitize(state.memory.engine_id)}"
    print(f"记忆引擎：{label}")
    notice = memory_distill_notice(state)
    if notice:
        print(notice)
    result = _memory_page(state, limit=1, page=1)
    if result is None:
        print("当前引擎不提供条目查看。")
    else:
        _, total = result
        print(f"共 {total} 条")


def _ask_engine_choice(state: AppState, choices: dict[str, str]):
    picked = _menu(
        state,
        "选择记忆引擎（重启后生效）",
        [picker.Item(value, label) for value, label in choices.items()],
        default=str(state.settings.get("memory.source")),
        subtitle="Esc 返回",
    )
    return None if picked in (picker.BACK, picker.ABORT) else picked


def _memory_engine(state: AppState, source: str) -> bool:
    choices = memory_choices(trust_mod.trusted_project_dir(state.settings, "memory_engines"))
    if not source:
        source = _ask_engine_choice(state, choices)
        if source is None:
            print(f"{GLYPH['dot']} 已取消。")
            return False
    if source not in choices:
        print(f"未知记忆引擎：{sanitize(source)}。用 /memory engine 选择。")
        return False
    previous = state.settings.get("memory.source")
    state.settings.set("memory.source", source)
    try:
        save_settings(state.settings)
    except Exception as exc:
        state.settings.set("memory.source", previous)
        print(f"{GLYPH['fail']} 保存失败：{sanitize(str(exc))}")
        return False
    print(f"{GLYPH['ok']} 已保存：{choices[source]}。重启后生效；输入 /restart 即可原地重启并保留当前对话。")
    if source.startswith("external:miniviking") and not _embedding_installed():
        answer = _confirm(
            state,
            "开启完整能力（安装语义检索增强，约 50MB，需要网络，后台执行）？",
            default=True,
        )
        if answer is True:
            _memory_embedding(state, "install")
        else:
            print("已跳过；之后可用 /memory embedding install 开启。")
    return True


def _shared_memory_engine(state: AppState):
    if state.memory is None or state.memory == "builtin":
        print("当前记忆引擎不支持用户认知治理。")
        return None
    engine = getattr(state.memory, "engine", None)
    if engine is None:
        print("当前记忆引擎不支持用户认知治理。")
        return None
    return engine


def _memory_identity(state: AppState):
    identity = getattr(state.memory, "identity", None)
    if callable(identity):
        return identity(session_id=getattr(state, "session_id", None))
    return None


def _memory_cognition(state: AppState, rest: str) -> None:
    engine = _shared_memory_engine(state)
    if engine is None:
        return
    identity = _memory_identity(state)
    if identity is None:
        print("当前记忆引擎不支持用户认知治理。")
        return
    account, user = identity.account_id, identity.user_id
    method = getattr(engine, "cognition_list", None)
    if not callable(method):
        print("当前记忆引擎不支持用户认知治理。")
        return
    parts = rest.split(None, 1)
    sub = parts[0] if parts else ""
    argument = parts[1].strip() if len(parts) > 1 else ""
    if sub in ("", "list"):
        entries = engine.cognition_list(account, user)
        if not entries:
            print("用户认知为空。")
            return
        print(f"用户认知（{len(entries)} 条）：")
        for item in entries:
            status = item.get("status", "active")
            scope = item.get("scope") or "global"
            source = item.get("source_type") or "-"
            print(
                f"- [{status}] {sanitize(str(item.get('title') or ''))}"
                f" · scope={sanitize(scope)} · source={sanitize(source)}"
                f" · v{item.get('version', 1)} · {sanitize(str(item.get('uri') or ''))}"
            )
        return
    if sub == "delete":
        if not argument:
            print("用法：/memory cognition delete <uri>")
            return
        print(sanitize(engine.cognition_delete(account, user, argument)))
        return
    if sub == "edit":
        if not argument:
            print("用法：/memory cognition edit <uri> <完整内容>")
            return
        uri, _, content = argument.partition(" ")
        if not content.strip():
            print("用法：/memory cognition edit <uri> <完整内容>")
            return
        print(sanitize(engine.cognition_update(account, user, uri, content.strip())))
        return
    if sub == "resolve":
        if not argument:
            print("用法：/memory cognition resolve <uri> keep|delete")
            return
        uri, _, action = argument.partition(" ")
        if action.strip() not in ("keep", "delete"):
            print("用法：/memory cognition resolve <uri> keep|delete")
            return
        print(sanitize(engine.cognition_resolve(account, user, uri, action.strip())))
        return
    if sub == "export":
        if not argument:
            print("用法：/memory cognition export <path>")
            return
        print(sanitize(engine.cognition_export(account, user, argument.strip())))
        return
    if sub == "import":
        if not argument:
            print("用法：/memory cognition import <path>")
            return
        print(sanitize(engine.cognition_import(account, user, argument.strip())))
        return
    if sub == "promote":
        if not argument:
            print("用法：/memory cognition promote <Agent 记忆 URI>")
            return
        if _confirm(state, f"确认将 {argument} 提升为用户认知？", default=False) is not True:
            print("已取消。")
            return
        print(sanitize(engine.promote(identity, argument.strip())))
        return
    print("用法：/memory cognition [list|delete|edit|resolve|export|import|promote]")


def _memory_access(state: AppState, rest: str) -> None:
    engine = _shared_memory_engine(state)
    if engine is None:
        return
    identity = _memory_identity(state)
    if identity is None or not hasattr(engine, "access_set"):
        print("当前记忆引擎不支持用户认知权限。")
        return
    account, user, current_agent = identity.account_id, identity.user_id, identity.agent_id
    tokens = rest.split()
    if not tokens:
        access = engine.access_get(account, user, current_agent)
        print(
            f"{sanitize(current_agent)}：读取={'开' if access.get('read', True) else '关'}，"
            f"贡献={'开' if access.get('contribute', True) else '关'}"
        )
        print("用法：/memory access [<agent>] read|contribute on|off")
        return
    if tokens[0] in ("read", "contribute") and len(tokens) == 2:
        agent, option, value = current_agent, tokens[0], tokens[1]
    elif len(tokens) == 3:
        agent, option, value = tokens
    else:
        print("用法：/memory access [<agent>] read|contribute on|off")
        return
    low = value.strip().lower()
    if low in ("on", "true", "1", "开"):
        enabled = True
    elif low in ("off", "false", "0", "关"):
        enabled = False
    else:
        print("开关只能是 on 或 off。")
        return
    if option == "read":
        result = engine.access_set(account, user, agent, read=enabled)
    elif option == "contribute":
        result = engine.access_set(account, user, agent, contribute=enabled)
    else:
        print("只能设置 read 或 contribute。")
        return
    print(
        f"{sanitize(agent)}：读取={'开' if result.get('read', True) else '关'}，"
        f"贡献={'开' if result.get('contribute', True) else '关'}"
    )


def _memory_block(state: AppState, rest: str) -> None:
    engine = _shared_memory_engine(state)
    if engine is None or not hasattr(engine, "block_list"):
        print("当前记忆引擎不支持禁记词表。")
        return
    parts = rest.split(None, 1)
    sub = parts[0] if parts else ""
    argument = parts[1].strip() if len(parts) > 1 else ""
    if sub in ("", "list"):
        terms = engine.block_list()
        if not terms:
            print("禁记词表为空。")
            return
        print("禁记词表：")
        for term in terms:
            print(f"- {sanitize(str(term))}")
        return
    if sub in ("add", "remove"):
        if not argument:
            print(f"用法：/memory block {sub} <内容>")
            return
        terms = engine.block_add(argument) if sub == "add" else engine.block_remove(argument)
        print(f"已更新禁记词表（{len(terms)} 项）。")
        return
    print("用法：/memory block [list|add|remove]")


def _service_args(rest: str):
    try:
        tokens = shlex.split(rest)
    except ValueError as exc:
        raise ValueError(f"参数解析失败：{exc}") from exc
    positional: list[str] = []
    options: dict[str, object] = {}
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token in ("--auth", "--token", "--account", "--endpoint"):
            if i + 1 >= len(tokens):
                raise ValueError(f"{token} 缺少值")
            keys = {"--auth": "auth", "--token": "token", "--account": "account", "--endpoint": "endpoint"}
            options[keys[token]] = tokens[i + 1]
            i += 2
            continue
        if token == "--insecure-http":
            options["insecure_http"] = True
        elif token == "--no-insecure-http":
            options["insecure_http"] = False
        elif token.startswith("--"):
            raise ValueError(f"未知选项：{token}")
        else:
            positional.append(token)
        i += 1
    return positional, options


def _memory_service_add(rest: str) -> bool:
    positional, options = _service_args(rest)
    if len(positional) != 2:
        print("用法：/memory service add <id> <endpoint> [--auth bearer --token <token>] [--account <id>] [--insecure-http]")
        return False
    service_id, endpoint = positional
    record: dict[str, object] = {"endpoint": endpoint}
    if "auth" in options:
        record["auth"] = options["auth"]
    elif "token" in options:
        record["auth"] = "bearer"
    if "token" in options:
        record["token"] = options["token"]
    if "account" in options:
        record["account_id"] = options["account"]
    if "insecure_http" in options:
        record["insecure_http"] = options["insecure_http"]
    try:
        if service_id in service_config.service_records():
            raise service_config.ServiceConfigError("服务记录已存在")
        service_config.save_service(service_id, record)
    except (service_config.ServiceConfigError, OSError) as exc:
        print(f"{GLYPH['fail']} {sanitize(str(exc))}")
        return False
    print(f"{GLYPH['ok']} 已保存第三方记忆服务：{sanitize(service_id)}（token 不显示）")
    return True


def _memory_service_list() -> bool:
    try:
        records = service_config.service_records()
    except service_config.ServiceConfigError as exc:
        print(f"{GLYPH['fail']} {sanitize(str(exc))}")
        return False
    if not records:
        print("尚未登记第三方记忆服务。用 /memory service add <id> <endpoint> 添加。")
        return True
    for service_id in sorted(records):
        record = records[service_id]
        auth = str(record.get("auth") or "none")
        token_state = "已设置" if record.get("token") else "未设置"
        account = str(record.get("account_id") or "default")
        endpoint = sanitize(str(record.get("endpoint") or "(未设置)"))
        print(f"{sanitize(service_id)}  {endpoint}  auth={sanitize(auth)} token={token_state} account={sanitize(account)}")
    return True


def _memory_service_edit(rest: str) -> bool:
    positional, options = _service_args(rest)
    if len(positional) != 1:
        print("用法：/memory service edit <id> [--endpoint <url>] [--auth none|bearer] [--token <token>] [--account <id>] [--insecure-http]")
        return False
    service_id = positional[0]
    try:
        records = service_config.service_records()
    except service_config.ServiceConfigError as exc:
        print(f"{GLYPH['fail']} {sanitize(str(exc))}")
        return False
    if service_id not in records:
        print(f"{GLYPH['fail']} 找不到服务记录：{sanitize(service_id)}")
        return False
    record = dict(records[service_id])
    if "endpoint" in options:
        record["endpoint"] = options["endpoint"]
    if "auth" in options:
        record["auth"] = options["auth"]
    elif "token" in options and "auth" not in record:
        record["auth"] = "bearer"
    if "token" in options:
        record["token"] = options["token"]
    if "account" in options:
        record["account_id"] = options["account"]
    if "insecure_http" in options:
        record["insecure_http"] = options["insecure_http"]
    try:
        service_config.save_service(service_id, record)
    except (service_config.ServiceConfigError, OSError) as exc:
        print(f"{GLYPH['fail']} {sanitize(str(exc))}")
        return False
    print(f"{GLYPH['ok']} 已更新第三方记忆服务：{sanitize(service_id)}（token 不显示）")
    return True


def _memory_service_remove(rest: str) -> bool:
    positional, _options = _service_args(rest)
    if len(positional) != 1:
        print("用法：/memory service remove <id>")
        return False
    service_id = positional[0]
    try:
        removed = service_config.remove_service(service_id)
    except (service_config.ServiceConfigError, OSError) as exc:
        print(f"{GLYPH['fail']} {sanitize(str(exc))}")
        return False
    if not removed:
        print(f"{GLYPH['fail']} 找不到服务记录：{sanitize(service_id)}")
        return False
    print(f"{GLYPH['ok']} 已移除服务记录：{sanitize(service_id)}（未停止或删除外部服务）")
    return True


def _memory_service_test(rest: str) -> bool:
    positional, _options = _service_args(rest)
    if len(positional) != 1:
        print("用法：/memory service test <id>")
        return False
    service_id = positional[0]
    try:
        record = service_config.get_service(service_id)
        if record is None:
            print(f"{GLYPH['fail']} 找不到服务记录：{sanitize(service_id)}")
            return False
        client = ThirdPartyServiceClient(service_id, record)
    except Exception as exc:
        print(f"{GLYPH['fail']} 连接测试失败：{sanitize(str(exc))}")
        return False
    try:
        server = client.server or {}
        name = sanitize(str(server.get("name") or service_id))
        version = sanitize(str(server.get("version") or "unknown"))
        caps = ", ".join(sorted(client.capabilities))
        print(f"{GLYPH['ok']} 握手成功：{name} {version}；能力：{caps or '（无）'}")
        health = client.health() if "health" in client.capabilities else None
        if isinstance(health, dict):
            print(f"健康状态：{sanitize(str(health.get('status') or 'unknown'))}")
        else:
            status = client.status() if "status" in client.capabilities else None
            if isinstance(status, dict):
                print(f"运行状态：{sanitize(str(status.get('state') or status.get('status') or 'unknown'))}")
        return True
    except Exception as exc:
        print(f"{GLYPH['fail']} 连接测试失败：{sanitize(str(exc))}")
        return False
    finally:
        client.close()


def _memory_service(state: AppState, rest: str) -> None:
    parts = rest.split(None, 1)
    sub = parts[0] if parts else "list"
    argument = parts[1].strip() if len(parts) > 1 else ""
    try:
        if sub == "list":
            _memory_service_list()
        elif sub == "add":
            _memory_service_add(argument)
        elif sub == "edit":
            _memory_service_edit(argument)
        elif sub == "remove":
            _memory_service_remove(argument)
        elif sub == "test":
            _memory_service_test(argument)
        else:
            print("用法：/memory service [list|add|edit|remove|test]")
    except (ValueError, service_config.ServiceConfigError) as exc:
        print(f"{GLYPH['fail']} {sanitize(str(exc))}")


def _config_mask(spec: dict) -> str:
    current = spec.get("current")
    if spec.get("secret") and current:
        return "******"
    return _format_value(current)


def _config_label(spec: dict) -> str:
    return f"{spec['key']} = {_config_mask(spec)}  ·  {spec.get('description', '')}"


def _show_config_spec(spec: dict) -> None:
    print(f"{spec['key']}  ·  {spec.get('description', '')}")
    kind = spec.get("type", "str")
    bounds = []
    if spec.get("minimum") is not None:
        bounds.append(f"≥ {spec['minimum']}")
    if spec.get("maximum") is not None:
        bounds.append(f"≤ {spec['maximum']}")
    if spec.get("choices"):
        bounds.append("可选：" + "、".join(str(c) for c in spec["choices"]))
    detail = f"（{kind}，{'，'.join(bounds)}）" if bounds else f"（{kind}）"
    print(f"  当前：{_config_mask(spec)}　{detail}")


def _convert_config_value(spec: dict, raw: str):
    kind = spec.get("type", "str")
    text = raw.strip()
    if kind == "bool":
        low = text.lower()
        if low in ("true", "1", "是", "开"):
            return True
        if low in ("false", "0", "否", "关"):
            return False
        raise ValueError("需要 true / false")
    if kind == "int":
        try:
            value = int(text)
        except ValueError as exc:
            raise ValueError("需要整数") from exc
    elif kind == "float":
        try:
            value = float(text)
        except ValueError as exc:
            raise ValueError("需要数字") from exc
    else:
        value = text
    choices = spec.get("choices")
    if choices and str(value) not in {str(c) for c in choices}:
        raise ValueError("可选值：" + "、".join(str(c) for c in choices))
    minimum, maximum = spec.get("minimum"), spec.get("maximum")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if minimum is not None and value < minimum:
            raise ValueError(f"不能小于 {minimum}")
        if maximum is not None and value > maximum:
            raise ValueError(f"不能大于 {maximum}")
    return value


def _apply_config_value(state: AppState, spec: dict, raw: str) -> bool:
    try:
        value = _convert_config_value(spec, raw)
    except (ValueError, TypeError) as exc:
        print(f"{GLYPH['fail']} {sanitize(str(exc))}")
        return False
    result = state.memory.apply_config({spec["key"]: value})
    if result:
        print(f"{GLYPH['fail']} {sanitize(result)}")
        return False
    shown = "******" if spec.get("secret") and value else sanitize(str(value))
    print(f"{GLYPH['ok']} 已保存：{spec['key']} = {shown}。重启后生效；输入 /restart 即可原地重启并保留当前对话。")
    return True


def _memory_config(state: AppState, rest: str) -> bool:
    """当前记忆引擎的配置面：无参进两级菜单，`config <键> <值>` 直达修改。"""
    if state.memory is None:
        print("记忆已关闭；先切换到一个记忆引擎。")
        return False
    if state.memory == "builtin":
        print("内置记忆没有引擎级配置。")
        return False
    specs = state.memory.config_specs()
    if not specs:
        print("当前记忆引擎未提供配置面。")
        return False
    by_key = {spec["key"]: spec for spec in specs}
    if rest:
        parts = rest.split(None, 1)
        spec = by_key.get(parts[0])
        if spec is None:
            print(f"未知配置键：{sanitize(parts[0])}。用 /memory config 查看。")
            return False
        if len(parts) < 2 or not parts[1].strip():
            _show_config_spec(spec)
            return True
        _apply_config_value(state, spec, parts[1].strip())
        return True
    sections = sorted({spec.get("section") or spec["key"].split(".", 1)[0] for spec in specs})
    while True:
        section = _menu(
            state, "配置分组",
            [picker.Item(value, value) for value in sections],
            subtitle="Esc 返回输入",
        )
        if section in (picker.BACK, picker.ABORT):
            return False
        group = [
            spec for spec in specs
            if (spec.get("section") or spec["key"].split(".", 1)[0]) == section
        ]
        while True:
            key = _menu(
                state, "修改哪一项",
                [picker.Item(spec["key"], _config_label(spec)) for spec in group],
                subtitle="Esc 返回分组",
            )
            if key is picker.BACK:
                break
            if key is picker.ABORT:
                return False
            spec = by_key[key]
            _show_config_spec(spec)
            default = "" if (spec.get("secret") and spec.get("current")) else _format_value(spec.get("current"))
            if spec.get("choices"):
                picked = _menu(
                    state,
                    f"{spec['key']} · {spec.get('description', '')}",
                    [picker.Item(str(choice), str(choice)) for choice in spec["choices"]],
                    default=default,
                    subtitle="Esc 返回列表",
                )
                if picked is picker.BACK:
                    continue
                if picked is picker.ABORT:
                    return False
                raw = picked
            else:
                raw = _ask_value(
                    state,
                    f"{spec['key']} · {spec.get('description', '')}",
                    default=default,
                    hint=f"{spec.get('type', 'str')} · Enter 保存 · Esc 返回列表",
                )
                if raw is picker.BACK:
                    continue
                if raw is picker.ABORT:
                    return False
                if not str(raw).strip():
                    continue
            if not _apply_config_value(state, spec, str(raw).strip()):
                continue
            return True


def show_memory_status(state: AppState) -> None:
    """运行中放行的 `/memory`：只显示当前引擎状态，不弹菜单。"""
    _memory_status(state)


# ---- /memory embedding：可选增强的安装与状态 ------------------------

_EMBEDDING_INSTALL: dict = {
    "thread": None,
    "running": False,
    "lines": [],
    "ok": None,
}
_INSTALL_LINES_MAX = 60


def _embedding_install_log(line: str) -> None:
    lines = _EMBEDDING_INSTALL["lines"]
    lines.append(line)
    del lines[:-_INSTALL_LINES_MAX]


def _embedding_installed() -> bool:
    try:
        from miniviking.embed_install import extra_installed
    except ImportError:
        return False
    return extra_installed()


def _memory_embedding(state: AppState, argument: str) -> None:
    if argument not in ("", "install", "status"):
        print("用法：/memory embedding [install]")
        return
    installed = _embedding_installed()
    if argument == "install":
        if installed:
            print(f"{GLYPH['ok']} 嵌入增强已安装。重启后生效；输入 /restart 即可原地重启并保留当前对话。")
            return
        if _EMBEDDING_INSTALL["running"]:
            print(f"{GLYPH['dot']} 安装已在后台进行，用 /memory embedding 查看进度。")
            return
        _EMBEDDING_INSTALL["lines"].clear()
        _EMBEDDING_INSTALL["ok"] = None
        try:
            from miniviking.embed_install import install
        except ImportError:
            print(f"{GLYPH['fail']} 未找到 miniviking 包，无法安装增强。")
            return

        def job():
            ok = False
            try:
                ok = bool(install(_embedding_install_log))
            except Exception as exc:
                _embedding_install_log(
                    f"依赖安装异常中止（{type(exc).__name__}），可重试 /memory embedding install。"
                )
                ok = False
            finally:
                _EMBEDDING_INSTALL["ok"] = ok
                _EMBEDDING_INSTALL["running"] = False

        thread = threading.Thread(target=job, name="miniviking-embed-install", daemon=True)
        _EMBEDDING_INSTALL["thread"] = thread
        _EMBEDDING_INSTALL["running"] = True
        thread.start()
        print(f"{GLYPH['dot']} 已开始后台安装 embedding extra 依赖（约 50MB，需要网络）。")
        print("继续聊天不受影响；用 /memory embedding 查看进度。")
        print("完成后输入 /restart 即可原地重启并保留当前对话，模型权重将在下次启动自动下载。")
        return
    # status
    if installed:
        print(f"{GLYPH['ok']} 嵌入增强依赖：已安装（embedding extra）。")
        if state.memory is not None and getattr(state.memory, "engine_id", "") == "miniviking":
            raw = _memory_engine_status(state)
            emb = raw.get("embedding") if isinstance(raw, dict) and isinstance(raw.get("embedding"), dict) else None
            if emb and emb.get("active"):
                print(f"语义检索：已启用（{sanitize(str(emb.get('name') or ''))}）。")
            elif emb and emb.get("error_stage") == "weights":
                print(
                    f"{GLYPH['fail']} 依赖已安装，但模型权重下载失败（非依赖安装问题）："
                    f"{sanitize(str(emb.get('error') or '请检查网络或镜像'))}"
                )
                print("可在 /memory config 调整 embedding.endpoint 或 embedding.model_path。")
            elif emb and emb.get("error_stage") == "vector_db":
                print(f"{GLYPH['fail']} 依赖已安装，但向量索引不可用：{sanitize(str(emb.get('error') or ''))}")
            else:
                print("输入 /restart 即可原地重启并保留当前对话，语义检索将自动启用（模型权重在下次启动自动下载）。")
        return
    if _EMBEDDING_INSTALL["running"]:
        thread = _EMBEDDING_INSTALL["thread"]
        alive = bool(thread and thread.is_alive())
        print(f"{GLYPH['dot']} 依赖安装进行中（{'执行中' if alive else '收尾中'}）。")
    elif _EMBEDDING_INSTALL["ok"] is False:
        print(f"{GLYPH['fail']} 上次依赖安装失败（未进入模型权重下载阶段），可重试 /memory embedding install。")
    else:
        print("嵌入增强依赖：未安装。用 /memory embedding install 开启完整能力（约 50MB，需要网络）。")
    lines = _EMBEDDING_INSTALL["lines"]
    if lines:
        print("最近日志：")
        for line in lines[-8:]:
            print(f"  {sanitize(line)}")
