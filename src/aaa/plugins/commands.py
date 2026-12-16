"""自定义斜杠命令：`~/.aaa/commands/<name>.md` 与项目级 `.aaa/commands/`。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List

from ._base import COMMAND_NAME, _pairs


@dataclass(frozen=True)
class CustomCommand:
    name: str
    path: Path
    template: str
    source: str = "user"


def discover_commands(dirs) -> List[CustomCommand]:
    out: List[CustomCommand] = []
    for d, source in _pairs(dirs):
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.md")):
            if not COMMAND_NAME.fullmatch(f.stem):
                continue
            try:
                text = f.read_text(encoding="utf-8")
            except OSError:
                continue
            out.append(CustomCommand(f.stem, f, text, source))
    return out
