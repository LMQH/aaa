"""aaa 包入口：在导入任何路径常量前解析 `--agent`，决定当前实例根目录。"""

import os
import re
import sys

_AGENT_ID = re.compile(r"^(?:main|[a-z0-9][a-z0-9_-]{0,31}|[1-9][0-9]*)$")


def _early_agent(argv):
    for index, arg in enumerate(argv):
        if arg == "--agent" and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith("--agent="):
            return arg.split("=", 1)[1]
    return None


_agent = _early_agent(sys.argv[1:])
if _agent:
    if not _AGENT_ID.fullmatch(_agent):
        os.environ["AAA_AGENT_INVALID"] = _agent
    else:
        os.environ.pop("AAA_AGENT_INVALID", None)
        os.environ["AAA_AGENT"] = _agent
