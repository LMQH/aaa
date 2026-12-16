"""旧 per-Agent miniviking 数据迁移到共享引擎根。

只迁移各 Agent 的 `<memory.data_root>/miniviking`，不触碰同根其他引擎；
迁移成功并确认后才删除旧 miniviking 子树。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import tomllib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Optional

from ..config import paths
from .engine_config import load_engine_root

_OPENAI_COMPAT_APIS = frozenset({
    "openai", "openai-completions", "deepseek", "moonshot",
    "dashscope", "minimax", "openrouter", "siliconflow", "glm",
})


class MigrationCancelled(ValueError):
    """用户在迁移配置差异选择中取消迁移。"""


@dataclass(frozen=True)
class LegacyMiniViking:
    agent_id: str
    data_dir: Path
    data_root: Path
    config: Path


def _agent_config(agent_dir: Path) -> dict:
    path = agent_dir / "config.toml"
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _agent_data_root(agent_dir: Path, config: dict) -> Path:
    memory = config.get("memory") if isinstance(config, dict) else None
    raw = memory.get("data_root") if isinstance(memory, dict) else None
    if isinstance(raw, str) and raw.strip():
        return Path(raw).expanduser()
    return agent_dir / "memory"


def legacy_entries(base_home: Optional[Path] = None) -> list[LegacyMiniViking]:
    base = Path(base_home) if base_home is not None else Path(paths.BASE_HOME_DIR)
    agents = base / "agent" / "agents"
    if not agents.is_dir():
        return []
    entries: list[LegacyMiniViking] = []
    for agent_dir in sorted(path for path in agents.iterdir() if path.is_dir()):
        config = _agent_config(agent_dir)
        root = _agent_data_root(agent_dir, config)
        data_dir = root / "miniviking"
        if data_dir.is_dir():
            entries.append(LegacyMiniViking(
                agent_id=agent_dir.name,
                data_dir=data_dir,
                data_root=root,
                config=agent_dir / "config.toml",
            ))
    return entries


def _slug(text: str, fallback: str) -> str:
    raw = str(text or "").strip()
    cleaned = re.sub(r"[^\w.-]+", "_", raw, flags=re.UNICODE).strip("._-")
    if not cleaned:
        cleaned = fallback
    if cleaned != raw or len(cleaned) > 64:
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
        cleaned = f"{cleaned[:56]}-{digest}"
    return cleaned


def _rewrite_payload(payload: dict, target_agent_slug: str, old_agent_slug: str) -> dict:
    payload = dict(payload)
    payload.setdefault("account_id", "default")
    if "agent" in payload:
        payload["agent"] = target_agent_slug
    uris = payload.get("uris")
    if isinstance(uris, list):
        rewritten = []
        for uri in uris:
            text = str(uri)
            if text.startswith("viking://"):
                parts = text[len("viking://"):].strip("/").split("/")
                if (
                    len(parts) >= 4
                    and parts[1] == old_agent_slug
                    and parts[2] in ("memories", "sessions", "resources", "skills")
                ):
                    user, _old_agent, kind, *rel = parts
                    text = f"viking://default/{user}/agents/{target_agent_slug}/{kind}/{'/'.join(rel)}"
            rewritten.append(text)
        payload["uris"] = rewritten
    return payload


def _copy_tasks(old_db: Path, new_db: Path, target_agent_slug: str, old_agent_slug: str) -> None:
    if not old_db.is_file():
        return
    if not new_db.exists():
        new_db.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old_db, new_db)
        conn = sqlite3.connect(str(new_db))
        try:
            conn.row_factory = sqlite3.Row
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone() is None:
                return
            rows = conn.execute("SELECT id, payload FROM tasks").fetchall()
            with conn:
                for row in rows:
                    try:
                        payload = json.loads(row["payload"])
                    except Exception:
                        continue
                    conn.execute(
                        "UPDATE tasks SET payload=? WHERE id=?",
                        (json.dumps(_rewrite_payload(payload, target_agent_slug, old_agent_slug), ensure_ascii=False), row["id"]),
                    )
        finally:
            conn.close()
        return
    src = sqlite3.connect(str(old_db))
    dst = sqlite3.connect(str(new_db))
    try:
        src.row_factory = sqlite3.Row
        if src.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone() is None:
            return
        dst.execute(
            "CREATE TABLE IF NOT EXISTS tasks("
            "id TEXT PRIMARY KEY, kind TEXT NOT NULL, status TEXT NOT NULL,"
            "payload TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',"
            "attempts INTEGER NOT NULL DEFAULT 0, created INTEGER NOT NULL, updated INTEGER NOT NULL)"
        )
        with dst:
            for row in src.execute("SELECT * FROM tasks"):
                try:
                    payload = _rewrite_payload(json.loads(row["payload"]), target_agent_slug, old_agent_slug)
                except Exception:
                    payload = {"account_id": "default"}
                dst.execute(
                    "INSERT OR IGNORE INTO tasks(id, kind, status, payload, message, attempts, created, updated)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (row["id"], row["kind"], row["status"], json.dumps(payload, ensure_ascii=False),
                     row["message"], row["attempts"], row["created"], row["updated"]),
                )
    finally:
        src.close()
        dst.close()


def _read_legacy_config(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"旧 miniviking 配置无法解析：{path}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"旧 miniviking 配置顶层必须是表：{path}")
    return data


def _toml_key(key: str) -> str:
    return key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)


def _dump_toml_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_dump_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(
            f"{_toml_key(str(k))} = {_dump_toml_value(v)}"
            for k, v in value.items()
        ) + " }"
    return json.dumps(str(value), ensure_ascii=False)


def _dump_config(data: dict) -> str:
    lines: list[str] = []
    scalars = [(k, v) for k, v in data.items() if not isinstance(v, dict)]
    tables = [(k, v) for k, v in data.items() if isinstance(v, dict)]
    for key, value in scalars:
        lines.append(f"{_toml_key(str(key))} = {_dump_toml_value(value)}")
    for key, table in tables:
        if lines and lines[-1] != "":
            lines.append("")
        lines.append(f"[{_toml_key(str(key))}]")
        for subkey, value in table.items():
            lines.append(f"{_toml_key(str(subkey))} = {_dump_toml_value(value)}")
    return "\n".join(lines).strip() + "\n"


def _agent_model_context(entry: LegacyMiniViking):
    """按该 Agent 自己的 config.toml/secret.yaml 解析旧版宿主模型角色。"""
    import yaml

    from ..config.loader import normalize_config
    from ..config.settings import load_settings_from
    from ..model.binding import ModelBinder
    from ..model.catalog import ModelRef, from_config

    agent_dir = entry.config.parent
    secret_path = agent_dir / "secret.yaml"
    if not secret_path.is_file():
        raise ValueError(f"Agent {entry.agent_id} 缺少 secret.yaml，无法解析旧 miniviking 模型配置")
    settings = load_settings_from(entry.config)
    try:
        raw = yaml.safe_load(secret_path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError("secret.yaml 顶层必须是映射")
        config = normalize_config(raw, settings)
        if not config:
            raise ValueError("secret.yaml 没有可用渠道")
        catalog = from_config(config, settings)
        default = config.get("default") or {}
        secret_default = ModelRef(
            str(default.get("provider") or ""), str(default.get("model") or ""),
        )
        return settings, catalog, ModelBinder(catalog, settings.governance(), secret_default)
    except Exception as exc:
        if isinstance(exc, ValueError):
            raise
        raise ValueError(f"Agent {entry.agent_id} 的 secret.yaml 无法解析") from exc


def _resolve_role_model(entry: LegacyMiniViking, role_id: str, purpose: str) -> dict:
    try:
        _settings, catalog, binder = _agent_model_context(entry)
        target = binder.role(role_id)
        channel, model = catalog.require(target.primary.provider, target.primary.model_id)
    except ValueError as exc:
        raise ValueError(
            f"Agent {entry.agent_id} 的旧 miniviking {purpose}配置无法解析：{exc}"
        ) from exc
    except Exception as exc:
        raise ValueError(
            f"Agent {entry.agent_id} 的旧 miniviking {purpose}配置无法解析：{type(exc).__name__}"
        ) from exc
    api = channel.api_for(model)
    base_url = str(channel.base_url or "").strip()
    api_key = str(channel.api_key or "").strip()
    model_id = str(model.id or "").strip()
    if api and api not in _OPENAI_COMPAT_APIS:
        raise ValueError(
            f"Agent {entry.agent_id} 的旧 miniviking {purpose}模型 {channel.id}/{model_id} "
            f"使用非 OpenAI 兼容协议 {api}，无法迁移为共享引擎配置；请先改绑兼容模型或为 miniviking 配置独立模型"
        )
    if not (base_url and api_key and model_id):
        raise ValueError(
            f"Agent {entry.agent_id} 的旧 miniviking {purpose}模型配置不完整（缺少 base_url、model 或 api_key）"
        )
    dimensions = getattr(model, "dimensions", None)
    return {
        "provider": channel.id,
        "model_id": model_id,
        "api": api,
        "base_url": base_url,
        "api_key": api_key,
        "dimensions": int(dimensions) if isinstance(dimensions, int) and dimensions > 0 else 0,
    }


def _flatten_config(value, prefix: str = "") -> dict[str, object]:
    result: dict[str, object] = {}
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(item, dict):
                result.update(_flatten_config(item, path))
            else:
                result[path] = item
    return result


def config_differences(configs: Mapping[str, Mapping]) -> list[tuple[str, list[tuple[str, object]]]]:
    """返回各 Agent 配置中值不同的字段及每个 Agent 的现有值。"""
    flattened = {agent: _flatten_config(config) for agent, config in configs.items()}
    paths = sorted({path for values in flattened.values() for path in values})
    differences: list[tuple[str, list[tuple[str, object]]]] = []
    for path in paths:
        present = [
            (agent, flattened[agent][path])
            for agent in sorted(configs)
            if path in flattened[agent]
        ]
        values = [value for _, value in present]
        serialized = {json.dumps(value, sort_keys=True, ensure_ascii=False) for value in values}
        if len(serialized) <= 1 and len(present) == len(configs):
            continue
        differences.append((path, present))
    return differences


def _is_sensitive_path(path: str) -> bool:
    lowered = path.lower()
    return any(token in lowered for token in ("api_key", "token", "secret", "password"))


def _config_diff_message(configs: dict[str, dict]) -> str:
    differences = config_differences(configs)
    if not differences:
        return "各 Agent 的旧 miniviking 配置不一致，需用户确认后再迁移"
    parts: list[str] = []
    for path, present in differences:
        by_agent = dict(present)
        if _is_sensitive_path(path):
            shown = {
                agent: ("***" if by_agent.get(agent) else "（空）")
                if agent in by_agent else "（未设置）"
                for agent in sorted(configs)
            }
        elif all(agent in by_agent for agent in configs):
            shown = {
                agent: json.dumps(by_agent[agent], ensure_ascii=False)
                for agent in sorted(configs)
            }
        else:
            shown = {
                agent: json.dumps(by_agent[agent], ensure_ascii=False)
                if agent in by_agent else "（未设置）"
                for agent in sorted(configs)
            }
        detail = "；".join(f"{agent}={shown[agent]}" for agent in sorted(configs))
        parts.append(f"{path}（{detail}）")
    return "各 Agent 的旧 miniviking 配置不一致：" + "，".join(parts) + "；请先统一配置后再迁移"


def _prepare_config(entry: LegacyMiniViking) -> tuple[str, dict]:
    """把旧 miniviking config.toml 转为共享引擎可独立运行的配置。"""
    old_config = entry.data_dir / "config.toml"
    raw = _read_legacy_config(old_config)
    changed = False

    llm = dict(raw.get("llm") or {}) if isinstance(raw.get("llm"), dict) else {}
    inherit = llm.get("inherit", True)
    if not isinstance(inherit, bool):
        inherit = True
    if inherit:
        api_key = str(llm.get("api_key") or "")
        env_name = str(llm.get("api_key_env") or "MINIVIKING_API_KEY")
        if not api_key:
            api_key = os.environ.get(env_name, "")
        base_url = str(llm.get("base_url") or "").strip()
        model_id = str(llm.get("model") or "").strip()
        if base_url and model_id and api_key:
            if llm.get("inherit") is not False:
                llm["inherit"] = False
                changed = True
            if not llm.get("api_key"):
                llm["api_key"] = api_key
                changed = True
        else:
            resolved = _resolve_role_model(entry, "memory", "蒸馏")
            llm.update({
                "inherit": False,
                "provider": resolved["provider"],
                "model": resolved["model_id"],
                "base_url": resolved["base_url"],
                "api_key": resolved["api_key"],
            })
            changed = True
    if llm or "llm" in raw:
        raw["llm"] = llm

    embedding = dict(raw.get("embedding") or {}) if isinstance(raw.get("embedding"), dict) else {}
    if embedding.get("provider") == "host":
        resolved = _resolve_role_model(entry, "memory_embed", "嵌入")
        embedding.update({
            "provider": "api",
            "model": resolved["model_id"],
            "base_url": resolved["base_url"],
            "api_key": resolved["api_key"],
        })
        if resolved["dimensions"]:
            embedding["dimensions"] = resolved["dimensions"]
        raw["embedding"] = embedding
        changed = True
    elif embedding:
        raw["embedding"] = embedding

    if not changed:
        if old_config.is_file():
            return old_config.read_text(encoding="utf-8"), raw
        return "", raw
    return _dump_config(raw), raw


def migrate_entry(
    entry: LegacyMiniViking, engine_root: Path, *,
    prepared_config: Optional[tuple[str, dict]] = None,
) -> None:
    target_agent_slug = _slug(entry.agent_id, "agent")
    old_vault = entry.data_dir / "vault"
    old_agent_slug = _slug("aaa-main", "agent")
    if old_vault.is_dir():
        for user_dir in sorted(path for path in old_vault.iterdir() if path.is_dir()):
            old_agent_dirs = [path for path in user_dir.iterdir() if path.is_dir()]
            if not old_agent_dirs:
                continue
            if len(old_agent_dirs) != 1:
                raise ValueError(f"旧命名空间包含多个 Agent 目录，无法安全迁移：{user_dir}")
            old_agent_dir = old_agent_dirs[0]
            old_agent_slug = old_agent_dir.name
            target = engine_root / "vault" / "default" / user_dir.name / "agents" / target_agent_slug
            if target.exists():
                raise ValueError(f"目标命名空间已存在数据：{target}")
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(old_agent_dir, target)
    old_models = entry.data_dir / "models"
    if old_models.is_dir():
        target_models = engine_root / "models"
        target_models.mkdir(parents=True, exist_ok=True)
        for model in old_models.iterdir():
            dest = target_models / model.name
            if not dest.exists():
                if model.is_dir():
                    shutil.copytree(model, dest)
                else:
                    shutil.copy2(model, dest)
    config_text, _config_data = prepared_config or _prepare_config(entry)
    target_config = engine_root / "config.toml"
    if config_text:
        if target_config.exists():
            try:
                existing = tomllib.loads(target_config.read_text(encoding="utf-8"))
            except Exception:
                existing = None
            if existing != _config_data:
                raise ValueError("目标共享引擎配置与待迁移配置不一致，需用户确认后再迁移")
        else:
            target_config.parent.mkdir(parents=True, exist_ok=True)
            target_config.write_text(config_text, encoding="utf-8")
        try:
            target_config.chmod(0o600)
        except OSError:
            pass
    _copy_tasks(
        entry.data_dir / "state.sqlite3", engine_root / "state.sqlite3",
        target_agent_slug, old_agent_slug,
    )


def migrate_all(
    base_home: Optional[Path] = None,
    engine_root: Optional[Path] = None,
    *,
    resolve_conflict: Optional[Callable[[dict[str, dict]], Optional[dict]]] = None,
) -> list[str]:
    entries = legacy_entries(base_home)
    if not entries:
        return []
    counts = Counter(entry.data_dir.resolve() for entry in entries)
    if any(count > 1 for count in counts.values()):
        raise ValueError("多个 Agent 共用同一旧 miniviking 数据根，无法区分身份；已停止迁移")
    root = Path(engine_root) if engine_root is not None else load_engine_root()
    # 先解析旧模型配置并检查配置差异，再停止引擎或复制数据。
    prepared = {entry.agent_id: _prepare_config(entry) for entry in entries}
    configs = {entry.agent_id: prepared[entry.agent_id][1] for entry in entries}
    if len({json.dumps(value, sort_keys=True, ensure_ascii=False) for value in configs.values()}) > 1:
        if resolve_conflict is None:
            raise ValueError(_config_diff_message(configs))
        unified = resolve_conflict(configs)
        if unified is None:
            raise MigrationCancelled("已取消迁移，未修改旧数据")
        if not isinstance(unified, dict):
            raise ValueError("统一后的 miniviking 配置必须是表对象")
        text = _dump_config(unified)
        prepared = {entry.agent_id: (text, unified) for entry in entries}
    if not shutdown_engine(root):
        raise RuntimeError("共享 miniviking 引擎仍在运行，无法安全迁移")
    # 先做冲突检查，再复制，避免部分写入。
    for entry in entries:
        old_vault = entry.data_dir / "vault"
        if old_vault.is_dir():
            for user_dir in sorted(path for path in old_vault.iterdir() if path.is_dir()):
                target = root / "vault" / "default" / user_dir.name / "agents" / _slug(entry.agent_id, "agent")
                if target.exists():
                    raise ValueError(f"目标命名空间已存在数据：{target}")
    migrated: list[str] = []
    for entry in entries:
        try:
            migrate_entry(entry, root, prepared_config=prepared[entry.agent_id])
        except Exception:
            raise
        migrated.append(entry.agent_id)
    for entry in entries:
        old = entry.data_dir
        if old.is_dir():
            shutil.rmtree(old)
    _reset_index(root / "state.sqlite3")
    return migrated


def shutdown_engine(root: Path, timeout: float = 3.0) -> bool:
    """请求本地共享 miniviking 引擎优雅停止，并等待实例锁释放。"""
    from .local_ipc import EngineLock, IpcError, connect

    root = Path(root).expanduser().resolve()
    if not root.exists():
        return True
    try:
        stream = connect(root, timeout=0.5)
    except IpcError:
        stream = None
    if stream is not None:
        try:
            stream.write({"jsonrpc": "2.0", "id": 1, "method": "shutdown", "params": {}})
            stream.read()
        except Exception:
            pass
        finally:
            stream.close()
    deadline = time.monotonic() + max(float(timeout), 0.0)
    while True:
        lock = EngineLock(root)
        if lock.acquire():
            lock.release()
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def _reset_index(path: Path) -> None:
    """迁移后清空派生索引，强制共享引擎下次启动时按新 vault 全量重建。"""
    if not path.is_file():
        return
    conn = sqlite3.connect(str(path))
    try:
        with conn:
            for name in ("fts", "nodes", "embeddings_meta", "vec_items"):
                conn.execute(f"DROP TABLE IF EXISTS {name}")
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
            ).fetchone() is not None:
                conn.execute("DELETE FROM meta WHERE key IN ('schema', 'vec_dim')")
    except sqlite3.OperationalError:
        pass
    finally:
        conn.close()
