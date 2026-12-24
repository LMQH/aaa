"""Observe Agno background runs and route their terminal records to the CLI."""

import asyncio
import json
import logging
from contextvars import Context
from pathlib import Path
from time import monotonic
from uuid import uuid4

from agno.db.sqlite import SqliteDb
from agno.run.base import RunStatus
from agno.run.concurrency import set_background_max_concurrency

from ..config.paths import DELEGATION_RUNS_FILE, WORKFLOW_RUNS_FILE

logger = logging.getLogger(__name__)
_TERMINAL = {RunStatus.completed, RunStatus.error, RunStatus.cancelled}


def _user_key(owner: tuple[str, str]) -> str:
    return json.dumps(owner, ensure_ascii=False, separators=(",", ":"))


def _public(metadata):
    """交给模型的那一份行：去掉只供账本使用的 `aaa_` 内部键。"""
    return {key: value for key, value in (metadata or {}).items() if not key.startswith("aaa_")}


def _field(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _detail_usage(details, channels):
    events = []
    for entries in (details or {}).values():
        for metrics in entries or []:
            tokens = tuple(_field(metrics, name, 0) or 0 for name in (
                "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
            ))
            if any(tokens):
                model_id = _field(metrics, "id", None)
                events.append((channels.get(model_id), model_id, *tokens, _field(metrics, "provider", None)))
    return events


def _usage_events(output, metadata):
    """终态 run 的逐模型用量 `[(渠道, 模型, 输入, 输出, 缓存读, 缓存写, 协议)]`。

    渠道按派发时记在 metadata 的 `aaa_model_channels` 解析；对不上就记 None（未定价），不猜。
    Workflow 的用量保存在 WorkflowMetrics.steps[*].metrics.details。
    """
    channels = (metadata or {}).get("aaa_model_channels") or {}
    metrics = getattr(output, "metrics", None)
    details = _field(metrics, "details", None)
    events = _detail_usage(details, channels)
    if not events:
        steps = _field(metrics, "steps", None) or {}
        for step_metrics in steps.values():
            step_run_metrics = _field(step_metrics, "metrics", None)
            if step_run_metrics is None:
                continue
            events.extend(_detail_usage(_field(step_run_metrics, "details", None), channels))
    return events


class BackgroundDelegation:
    """Agno owns execution and storage; only delivery interest is process-local."""

    def __init__(self, settings, path: Path = DELEGATION_RUNS_FILE, *, workflow_path: Path | None = None):
        set_background_max_concurrency(int(settings.get("delegation.background_max_parallel")))
        self.settings = settings
        self.path = path
        if workflow_path is None:
            workflow_path = (
                WORKFLOW_RUNS_FILE if path == DELEGATION_RUNS_FILE
                else path.with_name("workflow-runs.db")
            )
        self.workflow_path = workflow_path
        self.loop = None
        self.notify = None
        self.settled = None
        self._db = None
        self._workflow_db = None
        self._watchers = {}
        self._closed = False
        self._cancels = set()
        self._inbox = {}
        self._activity = asyncio.Event()
        self._interrupted = False

    def _database(self):
        if self._db is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._db = SqliteDb(db_file=str(self.path))
        return self._db

    def _database_for(self, kind: str = "delegation"):
        if kind == "workflow":
            if self._workflow_db is None:
                self.workflow_path.parent.mkdir(parents=True, exist_ok=True)
                self._workflow_db = SqliteDb(db_file=str(self.workflow_path))
            return self._workflow_db
        return self._database()

    def attach(self, loop, notify, settled=None):
        self.loop, self.notify, self.settled = loop, notify, settled

    def reset_wait(self):
        self._interrupted = False
        self._activity.clear()

    def interrupt_wait(self):
        self._interrupted = True
        self._activity.set()

    def take(self, owner):
        return self._inbox.pop(owner, [])

    def snapshot(self, owner):
        """后台子任务计数：运行中数与已完成待领取数（只读，供界面摘要）。"""
        return {"running": len(self._watchers), "pending": len(self._inbox.get(owner, []))}

    def wait(self, owner, timeout_ms):
        return asyncio.run_coroutine_threadsafe(
            self._wait(owner, timeout_ms / 1000), self.loop,
        ).result()

    async def _wait(self, owner, seconds):
        try:
            async with asyncio.timeout(seconds):
                while not self._interrupted and owner not in self._inbox:
                    self._activity.clear()
                    await self._activity.wait()
        except TimeoutError:
            return "timed_out", []
        if self._interrupted:
            return "interrupted", []
        return "mailbox", self.take(owner)

    async def drain(self):
        tasks = [row[2] for row in self._watchers.values()]
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=float(self.settings.get("delegation.timeout")))
        for run_id, (owner, runnable, watcher) in tuple(self._watchers.items()):
            if watcher in pending:
                self._watchers.pop(run_id)
                self._cancel(run_id, runnable, watcher)
                self._deliver(owner, {
                    "run_id": run_id, "status": "unavailable",
                    "reason": "退出前未取得子任务终态，已请求取消；不代表任务已停止",
                })

    def _deliver(self, owner, result):
        self._inbox.setdefault(owner, []).append(result)
        self._activity.set()
        if self.notify is not None:
            self.notify(owner, result)

    def _report_read_failure(self, owner, metadata, run_id):
        if self.notify is not None:
            self.notify(owner, {**_public(metadata), "status": "unavailable", "run_id": run_id})

    def submit(self, owner, metadata, runnable, text, finish, *, cleanup=None, kind="delegation"):
        """Called by the existing synchronous foreground worker; wait for the native receipt only."""
        return Context().run(
            asyncio.run_coroutine_threadsafe,
            self._submit(owner, metadata, runnable, text, finish, cleanup=cleanup, kind=kind), self.loop,
        ).result()

    @staticmethod
    def _run_cleanup(cleanup) -> None:
        if cleanup is None:
            return
        try:
            cleanup()
        except Exception:
            logger.exception("清理委派临时资源失败")

    async def _submit(self, owner, metadata, runnable, text, finish, *, cleanup=None, kind="delegation"):
        if self._closed:
            self._run_cleanup(cleanup)
            raise RuntimeError("后台委派已关闭")
        db = self._database_for(kind)
        try:
            runnable.db = db
            receipt = await runnable.arun(
                text, background=True, stream=False, session_id=uuid4().hex,
                user_id=_user_key(owner), metadata=metadata,
            )
        except BaseException:
            self._run_cleanup(cleanup)
            raise
        run_id = receipt.run_id
        if self._closed:
            try:
                await self._request_cancel(runnable, run_id)
            finally:
                self._run_cleanup(cleanup)
        else:
            prefix = "workflow" if kind == "workflow" else "delegation"
            timeout = float(self.settings.get(f"{prefix}.timeout"))
            interval = float(self.settings.get(f"{prefix}.cancel_poll"))
            task = self.loop.create_task(
                self._observe(
                    owner, runnable, run_id, metadata, finish, cleanup=cleanup,
                    db=db, timeout=timeout, interval=interval,
                )
            )
            self._watchers[run_id] = (owner, runnable, task)
        return run_id

    @staticmethod
    async def _request_cancel(runnable, run_id):
        try:
            await runnable.acancel_run(run_id)
        except Exception:
            logger.exception("请求取消后台委派失败：%s", run_id)

    async def _observe(
        self, owner, runnable, run_id, metadata, finish, *, cleanup=None,
        db=None, timeout=None, interval=None,
    ):
        db = db if db is not None else self._db
        timeout = float(timeout if timeout is not None else self.settings.get("delegation.timeout"))
        interval = float(interval if interval is not None else self.settings.get("delegation.cancel_poll"))
        started = None
        timed_out = False
        warned = False
        try:
            while True:
                try:
                    output = await asyncio.to_thread(db.get_run, run_id)
                except Exception:
                    if not warned:
                        warned = True
                        logger.exception("读取后台委派状态失败：%s", run_id)
                        self._report_read_failure(owner, metadata, run_id)
                    await asyncio.sleep(interval)
                    continue
                if output and output.status in _TERMINAL:
                    result = finish(output)
                    if timed_out:
                        result["stop_requested"] = "timeout"
                    self._deliver(owner, result)
                    if self.settled is not None:
                        # 结果已经交付：读用量再出问题，也不能落进下面「结果读取失败」的分支重复交付。
                        try:
                            self.settled(owner, _usage_events(output, metadata))
                        except Exception:
                            logger.exception("读取后台委派用量失败：%s", run_id)
                    return
                if output and output.status == RunStatus.running and started is None:
                    started = monotonic()
                if started is not None and not timed_out and monotonic() - started >= timeout:
                    timed_out = True
                    await self._request_cancel(runnable, run_id)
                await asyncio.sleep(interval)
        except Exception:
            logger.exception("读取后台委派结果失败：%s", run_id)
            self._deliver(owner, {**_public(metadata), "status": "unavailable", "run_id": run_id})
        finally:
            self._watchers.pop(run_id, None)
            self._run_cleanup(cleanup)

    def cancel_owner(self, owner=None):
        for run_id, (current, runnable, watcher) in tuple(self._watchers.items()):
            if owner is None or current == owner:
                self._cancel(run_id, runnable, watcher)

    def _cancel(self, run_id, runnable, watcher):
        if watcher.cancelling():
            return
        watcher.cancel()
        request = self.loop.create_task(self._request_cancel(runnable, run_id))
        self._cancels.add(request)
        request.add_done_callback(self._cancels.discard)

    async def close(self):
        self._closed = True
        self.interrupt_wait()
        self.cancel_owner()
        await asyncio.gather(*self._cancels)

    def dispose(self):
        """Release SQLite after the host has stopped the event loop and its workers."""
        if self._db is not None:
            self._db.db_engine.dispose()
            self._db = None
        if self._workflow_db is not None:
            self._workflow_db.db_engine.dispose()
            self._workflow_db = None

    def results(self, owner, batch_id=None):
        if not self.path.is_file():
            return []
        runs = self._database().get_runs(user_id=_user_key(owner), sort_by="created_at", sort_order="asc")
        return [run for run in runs if run.status in _TERMINAL
                and (batch_id is None or (run.metadata or {}).get("batch_id") == batch_id)]

    def workflow_results(self, owner, limit=None):
        """当前会话拥有者的 Workflow 运行记录（新的在前）。"""
        if not self.workflow_path.is_file():
            return []
        runs = self._database_for("workflow").get_runs(
            user_id=_user_key(owner), sort_by="created_at", sort_order="desc", limit=limit,
        )
        return list(runs or ())
