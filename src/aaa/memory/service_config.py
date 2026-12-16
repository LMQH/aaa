"""第三方服务化记忆引擎记录（engine-client.toml 的 [services.<id>]）。"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Dict, Mapping, Optional
from urllib.parse import urlparse

from ..config import paths

SERVICE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
RESERVED_SERVICE_IDS = frozenset({"miniviking"})
AUTH_MODES = ("none", "bearer")
ACCOUNT_MAX_CHARS = 256


class ServiceConfigError(ValueError):
    """服务记录或 engine-client.toml 不合法。"""


def config_path(path: Optional[Path] = None) -> Path:
    return Path(path) if path is not None else Path(paths.ENGINE_CLIENT_FILE)


def validate_service_id(service_id: str) -> str:
    if not isinstance(service_id, str) or not SERVICE_ID_RE.fullmatch(service_id):
        raise ServiceConfigError("服务 id 只能使用小写字母、数字、下划线和连字符，且不能以符号开头")
    if service_id in RESERVED_SERVICE_IDS:
        raise ServiceConfigError(f"服务 id {service_id!r} 是保留名")
    return service_id


def _is_loopback(host: str) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def endpoint_scheme(endpoint: Any, *, allow_insecure_http: bool = False) -> str:
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ServiceConfigError("endpoint 必须是非空字符串")
    parsed = urlparse(endpoint)
    scheme = parsed.scheme.lower()
    if scheme not in ("unix", "npipe", "http", "https"):
        raise ServiceConfigError("endpoint 只支持 unix:///、npipe://、http://、https://")
    if parsed.username or parsed.password:
        raise ServiceConfigError("endpoint 不允许内嵌用户名或密码")
    if scheme == "unix":
        if parsed.netloc or not parsed.path.startswith("/"):
            raise ServiceConfigError("unix endpoint 必须使用 unix:///绝对路径")
        if parsed.path in ("/", "") or "/../" in parsed.path:
            raise ServiceConfigError("unix endpoint 路径不合法")
        return scheme
    if scheme == "npipe":
        if parsed.netloc != "." or not parsed.path.startswith("/pipe/"):
            raise ServiceConfigError("npipe endpoint 必须使用 npipe://./pipe/<name>")
        name = parsed.path[len("/pipe/"):]
        if not name or "/" in name or name in (".", ".."):
            raise ServiceConfigError("npipe endpoint 名称不合法")
        return scheme
    if not parsed.hostname:
        raise ServiceConfigError("HTTP(S) endpoint 缺少主机名")
    if scheme == "http" and not _is_loopback(parsed.hostname) and not allow_insecure_http:
        raise ServiceConfigError("非回环地址必须使用 HTTPS；仅显式 insecure_http 测试模式可例外")
    return scheme


def validate_account_id(value: Any, *, field: str = "account_id") -> str:
    if not isinstance(value, str) or not value:
        raise ServiceConfigError(f"{field} 必须是非空字符串")
    if len(value) > ACCOUNT_MAX_CHARS or any(ord(ch) < 32 or ch == "\x7f" for ch in value):
        raise ServiceConfigError(f"{field} 过长或包含控制字符")
    return value


def validate_service_record(
    service_id: str,
    record: Mapping[str, Any],
    *,
    require_endpoint: bool = True,
) -> Dict[str, Any]:
    validate_service_id(service_id)
    if not isinstance(record, Mapping):
        raise ServiceConfigError("服务记录必须是对象")
    normalized = dict(record)
    insecure = normalized.get("insecure_http", False)
    if not isinstance(insecure, bool):
        raise ServiceConfigError("insecure_http 必须是布尔值")
    endpoint = normalized.get("endpoint")
    scheme = None
    if require_endpoint or endpoint is not None:
        scheme = endpoint_scheme(endpoint, allow_insecure_http=insecure)
    auth = normalized.get("auth", "none")
    if auth not in AUTH_MODES:
        raise ServiceConfigError("auth 只能是 none 或 bearer")
    token = normalized.get("token", "")
    if not isinstance(token, str):
        raise ServiceConfigError("token 必须是字符串")
    if auth == "bearer" and not token:
        raise ServiceConfigError("auth=bearer 时 token 不能为空")
    if auth != "none" and scheme in ("unix", "npipe"):
        raise ServiceConfigError("本机 IPC 服务不支持 Bearer/Token 认证")
    if "account_id" in normalized:
        validate_account_id(normalized["account_id"])
    return normalized


def _load_document(path: Optional[Path] = None) -> Dict[str, Any]:
    file = config_path(path)
    try:
        raw = file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ServiceConfigError(f"无法读取 engine-client.toml：{exc}") from exc
    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        raise ServiceConfigError("engine-client.toml 解析失败") from exc
    if not isinstance(data, dict):
        raise ServiceConfigError("engine-client.toml 顶层必须是表")
    return data


def _toml_key(key: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_-]+", key):
        return key
    return json.dumps(key, ensure_ascii=False)


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, Mapping):
        return "{ " + ", ".join(f"{_toml_key(str(k))} = {_toml_value(v)}" for k, v in value.items()) + " }"
    if value is None:
        return '""'
    return json.dumps(str(value), ensure_ascii=False)


def _dump_table(prefix: str, table: Mapping[str, Any], lines: list[str]) -> None:
    scalars = [(str(k), v) for k, v in table.items() if not isinstance(v, Mapping)]
    children = [(str(k), v) for k, v in table.items() if isinstance(v, Mapping)]
    if prefix and (scalars or not children):
        if lines and lines[-1] != "":
            lines.append("")
        lines.append(f"[{_toml_key(prefix.split('.', 1)[0])}{prefix[len(prefix.split('.', 1)[0]):]}]")
    for key, value in scalars:
        lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
    for key, value in children:
        child_prefix = f"{prefix}.{key}" if prefix else key
        _dump_table(child_prefix, value, lines)


def _format_document(data: Mapping[str, Any]) -> str:
    lines: list[str] = []
    _dump_table("", data, lines)
    return "\n".join(lines).strip() + "\n"


def _write_document(data: Mapping[str, Any], path: Optional[Path] = None) -> None:
    file = config_path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{file.name}.", dir=str(file.parent))
    tmp = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(_format_document(data))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, file)
        os.chmod(file, 0o600)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def service_records(path: Optional[Path] = None) -> Dict[str, Dict[str, Any]]:
    data = _load_document(path)
    services = data.get("services")
    if services is None:
        return {}
    if not isinstance(services, dict):
        raise ServiceConfigError("services 必须是表")
    result: Dict[str, Dict[str, Any]] = {}
    for key, value in services.items():
        if not isinstance(value, dict):
            raise ServiceConfigError(f"services.{key} 必须是表")
        result[str(key)] = dict(value)
    return result


def get_service(service_id: str, path: Optional[Path] = None) -> Optional[Dict[str, Any]]:
    records = service_records(path)
    record = records.get(service_id)
    if record is None:
        return None
    return validate_service_record(service_id, record, require_endpoint=False)


def save_service(service_id: str, record: Mapping[str, Any], path: Optional[Path] = None) -> Dict[str, Any]:
    validate_service_id(service_id)
    normalized = validate_service_record(service_id, record, require_endpoint=True)
    data = _load_document(path)
    services = data.get("services")
    if services is None:
        services = {}
    if not isinstance(services, dict):
        raise ServiceConfigError("services 必须是表")
    services[service_id] = normalized
    data["services"] = services
    _write_document(data, path)
    return normalized


def remove_service(service_id: str, path: Optional[Path] = None) -> bool:
    records = service_records(path)
    if service_id not in records:
        return False
    data = _load_document(path)
    services = data.get("services")
    if isinstance(services, dict):
        services.pop(service_id, None)
        if services:
            data["services"] = services
        else:
            data.pop("services", None)
    _write_document(data, path)
    return True
