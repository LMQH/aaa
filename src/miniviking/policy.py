"""用户认知按 Agent 的读取/贡献策略（引擎根 policy.toml，0600）。"""

from __future__ import annotations

import json
import os
import tempfile
import tomllib
from pathlib import Path
from typing import Optional


class Policy:
    """默认同一用户的 Agent 可读可贡献；按 Agent 可独立关闭。"""

    def __init__(self, root: Path) -> None:
        self.path = Path(root) / "policy.toml"

    def _load(self) -> Optional[dict]:
        if not self.path.exists():
            return {}
        try:
            data = tomllib.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        if "users" not in data:
            return {}
        users = data.get("users")
        return users if isinstance(users, dict) else None

    def _agent_entry(self, users: dict, account: str, user: str, agent: str) -> Optional[dict]:
        user_table = users.get(f"{account}/{user}")
        if not isinstance(user_table, dict):
            return None
        agents = user_table.get("agents")
        if not isinstance(agents, dict):
            return None
        entry = agents.get(agent)
        return entry if isinstance(entry, dict) else None

    def can_read(self, account: str, user: str, agent: str) -> bool:
        users = self._load()
        if users is None:
            return False
        entry = self._agent_entry(users, account, user, agent)
        return bool(entry.get("read", True)) if entry is not None else True

    def can_contribute(self, account: str, user: str, agent: str) -> bool:
        users = self._load()
        if users is None:
            return False
        entry = self._agent_entry(users, account, user, agent)
        return bool(entry.get("contribute", True)) if entry is not None else True

    def access(self, account: str, user: str, agent: str) -> dict:
        users = self._load()
        if users is None:
            return {"read": False, "contribute": False}
        entry = self._agent_entry(users, account, user, agent) or {}
        return {
            "read": bool(entry.get("read", True)),
            "contribute": bool(entry.get("contribute", True)),
        }

    def set_access(
        self, account: str, user: str, agent: str, *,
        read: Optional[bool] = None, contribute: Optional[bool] = None,
    ) -> dict:
        users = self._load()
        if users is None:
            raise ValueError("policy.toml 无法解析，已拒绝修改")
        user_table = users.setdefault(f"{account}/{user}", {})
        if not isinstance(user_table, dict):
            user_table = {}
            users[f"{account}/{user}"] = user_table
        agents = user_table.setdefault("agents", {})
        if not isinstance(agents, dict):
            agents = {}
            user_table["agents"] = agents
        entry = agents.get(agent)
        if not isinstance(entry, dict):
            entry = {}
        if read is not None:
            entry["read"] = bool(read)
        if contribute is not None:
            entry["contribute"] = bool(contribute)
        entry.setdefault("read", True)
        entry.setdefault("contribute", True)
        agents[agent] = entry
        self._save(users)
        return {"read": bool(entry["read"]), "contribute": bool(entry["contribute"])}

    def delete_agent(self, account: str, user: str, agent: str) -> None:
        users = self._load()
        if users is None:
            raise ValueError("policy.toml 无法解析，已拒绝修改")
        user_table = users.get(f"{account}/{user}")
        if not isinstance(user_table, dict):
            return
        agents = user_table.get("agents")
        if not isinstance(agents, dict) or agent not in agents:
            return
        agents.pop(agent, None)
        if not agents:
            user_table.pop("agents", None)
        if not user_table:
            users.pop(f"{account}/{user}", None)
        self._save(users)

    def _save(self, users: dict) -> None:
        lines = ["[users]"]
        for user_key, user_table in users.items():
            agents = user_table.get("agents") if isinstance(user_table, dict) else None
            if not isinstance(agents, dict):
                continue
            for agent, entry in agents.items():
                if not isinstance(entry, dict):
                    continue
                lines.append(f"[users.{json.dumps(user_key)}.agents.{json.dumps(agent)}]")
                lines.append(f"read = {'true' if entry.get('read', True) else 'false'}")
                lines.append(
                    f"contribute = {'true' if entry.get('contribute', True) else 'false'}"
                )
        text = "\n".join(lines) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=".policy.", dir=str(self.path.parent))
        try:
            os.chmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(temp_name, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise
