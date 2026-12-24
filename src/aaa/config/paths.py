"""应用家目录与文件布局。路径与文件位置只在这里定义。

- 全局根 `BASE_HOME_DIR`（默认 ~/.aaa）下，Agent 体系集中在 `agent/`；
- `agent/agents/<标识>/` 是每个 Agent 的完整家目录；
- `agent/roles/` 是跨 Agent 共享角色库，`agent/agents.json` 保存注册表、编号计数与 Main Agent 指针。
"""

import json
import os
import re
from pathlib import Path

DEFAULT_AGENT_ID = "amaterasu"
_AGENT_ID_SAFE = re.compile(r"^(?:[a-z0-9][a-z0-9_-]{0,31}|[1-9][0-9]*)$")

BASE_HOME_DIR = Path(os.environ.get("AAA_BASE_HOME") or (Path.home() / ".aaa")).expanduser()
AGENT_ROOT_DIR = BASE_HOME_DIR / "agent"
AGENTS_DIR = AGENT_ROOT_DIR / "agents"
ROLES_DIR = AGENT_ROOT_DIR / "roles"
AGENTS_REGISTRY_FILE = AGENT_ROOT_DIR / "agents.json"


def _read_default_agent_id() -> str:
    try:
        data = json.loads(AGENTS_REGISTRY_FILE.read_text(encoding="utf-8"))
        default = data.get("default") if isinstance(data, dict) else None
    except (OSError, ValueError):
        default = None
    if isinstance(default, str) and default != "main" and _AGENT_ID_SAFE.fullmatch(default):
        return default
    return DEFAULT_AGENT_ID


AGENT_ID = os.environ.get("AAA_AGENT") or _read_default_agent_id()
if AGENT_ID == "main" or not _AGENT_ID_SAFE.fullmatch(AGENT_ID):
    HOME_DIR = AGENTS_DIR / DEFAULT_AGENT_ID
else:
    HOME_DIR = AGENTS_DIR / AGENT_ID

DATA_DIR = HOME_DIR / "data"
MEMORY_DATA_ROOT = HOME_DIR / "memory"
ENGINE_ROOT_DIR = BASE_HOME_DIR / "engine"
ENGINE_CLIENT_FILE = BASE_HOME_DIR / "engine-client.toml"
LOG_DIR = HOME_DIR / "logs"
DB_FILE = DATA_DIR / "sessions.db"
USAGE_FILE = DATA_DIR / "usage.db"
DELEGATIONS_DIR = DATA_DIR / "delegations"
DELEGATION_RUNS_FILE = DATA_DIR / "delegation-runs.db"
WORKFLOWS_DIR = DATA_DIR / "workflows"
WORKFLOW_RUNS_FILE = DATA_DIR / "workflow-runs.db"
COMMAND_USAGE_FILE = DATA_DIR / "command_usage.json"
MODEL_CATALOG_CACHE = DATA_DIR / "model_catalog.json.gz"
TRUST_FILE = DATA_DIR / "trusted" / "repos.json"
LOG_FILE = LOG_DIR / "aaa.log"
SECRET_FILE = HOME_DIR / "secret.yaml"
CONFIG_FILE = HOME_DIR / "config.toml"
SYSTEM_PROMPT_FILE = HOME_DIR / "SYSTEM.md"
APPEND_SYSTEM_PROMPT_FILE = HOME_DIR / "APPEND_SYSTEM.md"
HISTORY_FILE = HOME_DIR / "history"
# 扩展点：自定义斜杠命令、插件（MCP）、技能、工作模式、记忆引擎、启动动画的发现目录。
COMMANDS_DIR = HOME_DIR / "commands"
EXTENSIONS_DIR = HOME_DIR / "extensions"
MODES_DIR = HOME_DIR / "modes"
ANIMATIONS_DIR = HOME_DIR / "animations"
# 默认只读取当前 Agent 自己的 skills/；跨 Agent 公共技能目录须显式配置。
USER_SKILLS_DEFAULT = "self"
SKILLS_DIRS = (HOME_DIR / "skills",)
MEMORY_ENGINES_DIR = HOME_DIR / "memory_engines"
MEMORY_SERVICES_DIR = BASE_HOME_DIR / "memory_services"
KNOWLEDGE_DATA_ROOT = HOME_DIR / "knowledge"
KNOWLEDGE_ENGINES_DIR = HOME_DIR / "knowledge_engines"
KNOWLEDGE_STORES_DIR = HOME_DIR / "knowledge_stores"
