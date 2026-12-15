"""应用家目录与文件布局。路径与文件位置只在这里定义。

- 全局根 `BASE_HOME_DIR`（默认 ~/.aaa）容纳共享角色库 `roles/` 与实例目录 `instances/`；
- 主实例 `main` 直接使用全局根，兼容既有全部数据；
- 分实例使用 `instances/<标识>/` 作为自己的完整家目录。
"""

import os
import re
from pathlib import Path

_AGENT_ID_SAFE = re.compile(r"^(?:main|[a-z0-9][a-z0-9_-]{0,31}|[1-9][0-9]*)$")

BASE_HOME_DIR = Path(os.environ.get("AAA_BASE_HOME") or (Path.home() / ".aaa")).expanduser()
AGENT_ID = os.environ.get("AAA_AGENT", "main") or "main"
if AGENT_ID == "main" or not _AGENT_ID_SAFE.fullmatch(AGENT_ID):
    HOME_DIR = BASE_HOME_DIR
else:
    HOME_DIR = BASE_HOME_DIR / "instances" / AGENT_ID

INSTANCES_DIR = BASE_HOME_DIR / "instances"
ROLES_DIR = BASE_HOME_DIR / "roles"
INSTANCE_FILE = HOME_DIR / "instance.json"

DATA_DIR = HOME_DIR / "data"
MEMORY_DATA_ROOT = HOME_DIR / "memory"
LOG_DIR = HOME_DIR / "logs"
DB_FILE = DATA_DIR / "sessions.db"
USAGE_FILE = DATA_DIR / "usage.db"
DELEGATIONS_DIR = DATA_DIR / "delegations"
DELEGATION_RUNS_FILE = DATA_DIR / "delegation-runs.db"
COMMAND_USAGE_FILE = DATA_DIR / "command_usage.json"
MODEL_CATALOG_CACHE = DATA_DIR / "model_catalog.json.gz"
TRUST_FILE = DATA_DIR / "trusted" / "repos.json"
LOG_FILE = LOG_DIR / "aaa.log"
SECRET_FILE = HOME_DIR / "secret.yaml"
CONFIG_FILE = HOME_DIR / "config.toml"
SYSTEM_PROMPT_FILE = HOME_DIR / "SYSTEM.md"
APPEND_SYSTEM_PROMPT_FILE = HOME_DIR / "APPEND_SYSTEM.md"
HISTORY_FILE = HOME_DIR / "history"
# 扩展点：自定义斜杠命令、插件（MCP）、技能、协作模式、记忆引擎、启动动画的发现目录。
COMMANDS_DIR = HOME_DIR / "commands"
EXTENSIONS_DIR = HOME_DIR / "extensions"
MODES_DIR = HOME_DIR / "modes"
ANIMATIONS_DIR = HOME_DIR / "animations"
USER_SKILLS_DEFAULT = "~/.aaa/skills, ~/.agents/skills"
SKILLS_DIRS = (HOME_DIR / "skills", Path.home() / ".agents" / "skills")
MEMORY_ENGINES_DIR = HOME_DIR / "memory_engines"
KNOWLEDGE_DATA_ROOT = HOME_DIR / "knowledge"
KNOWLEDGE_ENGINES_DIR = HOME_DIR / "knowledge_engines"
KNOWLEDGE_STORES_DIR = HOME_DIR / "knowledge_stores"
