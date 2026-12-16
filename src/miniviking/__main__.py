"""`miniviking serve`：独立运行共享记忆引擎服务。"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from aaa.memory.local_ipc import IpcError


def _default_root() -> Path:
    base = Path(os.environ.get("AAA_BASE_HOME") or (Path.home() / ".aaa")).expanduser()
    return base / "engine"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="miniviking")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="运行共享 miniviking 引擎服务")
    serve.add_argument("--engine-root", type=Path, default=None, help="引擎根目录（默认 ~/.aaa/engine）")
    serve.add_argument("--idle-timeout", type=float, default=300.0, help="无客户端且无任务多久后退出（秒）")
    args = parser.parse_args(argv)
    if args.command != "serve":
        return 2
    root = args.engine_root.expanduser() if args.engine_root is not None else _default_root()
    try:
        from .service import EngineAlreadyRunning, run_server

        return run_server(root, idle_timeout=args.idle_timeout)
    except EngineAlreadyRunning as exc:
        print(f"miniviking: {exc}", file=sys.stderr)
        return 2
    except IpcError as exc:
        print(f"miniviking: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
