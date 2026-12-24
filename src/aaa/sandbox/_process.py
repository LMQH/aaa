"""子进程等待与协作式取消：超时/取消都终止整个进程组并回收管道。"""

from __future__ import annotations

import subprocess
import threading
from typing import Any, Callable, Optional, Tuple

CANCEL_POLL_SECONDS = 0.05


def communicate_with_cancel(
    process: subprocess.Popen,
    *,
    timeout: Optional[float],
    cancel_check: Optional[Callable[[], bool]] = None,
    kill: Callable[[subprocess.Popen], None],
    poll_interval: float = CANCEL_POLL_SECONDS,
    input: Any = None,
) -> Tuple[Any, Any, Optional[str]]:
    """等待进程结束；返回 `(stdout, stderr, state)`，state 为 None / "cancelled" / "timeout"。

    取消检查在独立守护线程中按短间隔轮询，避免 `communicate(timeout=...)` 阻塞期间
    收不到用户的停止请求；命中时调用 `kill` 终止子进程树，主线程随后回收管道和退出码。
    取消与超时同时发生时以 cancelled 为先。
    """
    cancelled = threading.Event()
    done = threading.Event()
    watcher: Optional[threading.Thread] = None

    if cancel_check is not None:
        def watch() -> None:
            while not done.wait(poll_interval):
                try:
                    if not cancel_check():
                        continue
                except Exception:
                    return
                if process.poll() is None:
                    cancelled.set()
                    try:
                        kill(process)
                    except Exception:
                        pass
                return

        watcher = threading.Thread(target=watch, name="aaa-cancel-watch", daemon=True)
        watcher.start()

    try:
        try:
            stdout, stderr = process.communicate(input=input, timeout=timeout)
        except subprocess.TimeoutExpired:
            if cancelled.is_set():
                stdout, stderr = process.communicate()
                return stdout, stderr, "cancelled"
            try:
                kill(process)
            except Exception:
                pass
            stdout, stderr = process.communicate()
            return stdout, stderr, "cancelled" if cancelled.is_set() else "timeout"
        return stdout, stderr, "cancelled" if cancelled.is_set() else None
    finally:
        done.set()
        if watcher is not None:
            watcher.join(timeout=1.0)
