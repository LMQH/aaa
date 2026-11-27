"""委派子任务的实时日志：每个子任务一个可追加的日志文件。

每次 `delegate_task` 批次在 ``~/.aaa/logs/delegation/<batch_id>/task-<n>.log``
为每个子任务预建带任务描述头部的日志，子代理的生命周期事件与每次工具调用及结果首行
逐行追加；主代理（或用户）可以在批跑期间用 `read_file` 或 `tail` 观察子任务在做什么。
路径随批结果返回。

设计约束：

- **永不抛进委派循环**：每次写入独立包裹，首次写失败即停用该写入器。
- **抗子任务崩溃**：逐写打开，不长期持有句柄。
- **纯侧信道**：只写文件，不碰消息内容与提示词缓存。
- 不做保留期清理：每批一个目录，归属与清理交由用户。
"""

import json
import logging
from pathlib import Path
from typing import Any, List, Optional, Tuple
from uuid import uuid4

logger = logging.getLogger("aaa")


def _one_line(text: str) -> str:
    """一条记录占一行：换行折叠成空格，`tail -f` 看到的每行都是一件完整的事。"""
    return " ".join(text.split())


class LiveLogWriter:
    """单个子任务的追加式日志；写失败一次即停用。"""

    def __init__(self, path: Path, goal: str) -> None:
        self.path = path
        self.disabled = False
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8") as handle:
                handle.write(f"goal: {_one_line(goal)}\n")
        except OSError:
            self.disabled = True
            logger.debug("委派实时日志创建失败：%s", path)

    def write(self, line: str) -> None:
        if self.disabled:
            return
        try:
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(_one_line(line) + "\n")
        except OSError:
            self.disabled = True
            logger.debug("委派实时日志停用：%s", self.path)

    def event(self, kind: str, detail: str = "") -> None:
        self.write(f"[{kind}]" + (f" · {detail}" if detail else ""))

    def tool_call(self, name: str, arguments: Any) -> None:
        try:
            args_text = json.dumps(arguments, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            args_text = str(arguments)
        if len(args_text) > 300:
            args_text = args_text[:297] + "..."
        self.write(f"[tool] {name} {args_text}")

    def tool_result(self, result: Any) -> None:
        lines = str(result or "").strip().splitlines()
        self.write(f"[result] {lines[0][:200] if lines else ''}")


def create_live_transcripts(tasks: List[dict], logs_root: Path) -> Tuple[Path, List[Optional[LiveLogWriter]]]:
    """为一批子任务各建一个实时日志；建失败的项为 None，对应子任务照常运行。

    返回 (批次目录, 写入器)：批次目录也用来放超预算结果的全文，不依赖写入器是否可用。
    """
    directory = logs_root / "delegation" / uuid4().hex[:12]
    writers: List[Optional[LiveLogWriter]] = []
    for index, task in enumerate(tasks):
        goal = str(task.get("input", ""))[:80] if isinstance(task, dict) else ""
        writer = LiveLogWriter(directory / f"task-{index}.log", goal)
        writers.append(None if writer.disabled else writer)
    return directory, writers
