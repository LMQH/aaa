"""UI-thread run coordination and the worker-to-UI emitter bridge."""

import asyncio
import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

from ..model.transport import CancelScope
from ..tools.builtin.processes import shutdown_all_managed_jobs
from .errors import display_message
from .run import tool_summary
from .ui import GLYPH

logger = logging.getLogger(__name__)

@dataclass
class Approval:
    name: str
    args: object
    description: Optional[str]
    allow_always: bool
    ready: threading.Event
    answer: object = False
    allow_session_unsandboxed: bool = False


def interrupt_message(original: Optional[str], calls: list, text: str) -> str:
    """停止后发送的消息：把打断前的请求与已发生的工具调用拼在新指示前面。

    被取消的轮次不进入模型上下文，模型只能从这条消息知道之前要做什么、已经做了什么。
    """
    parts = [
        "<interrupted_run>上一轮运行已被用户取消，它的内容不在你的上下文里。"
        "下面是打断前的情况，请依据最后的新指示决定如何继续。</interrupted_run>"
    ]
    if original:
        parts.append(f"打断前的请求：\n{original}")
    if calls:
        lines = [f"- {tool_summary(call['name'], call['args'])}（{call['status']}）" for call in calls]
        parts.append("打断前已发生的工具调用（可能已经产生实际效果，未完成的调用结果未知）：\n" + "\n".join(lines))
    parts.append(f"新指示：\n{text}")
    return "\n\n".join(parts)


class InteractiveEmitter:
    """Workers publish events; only the UI loop renders and answers approvals."""

    def __init__(self, loop, deliver, token, session_id):
        self.loop, self.deliver, self.token, self.session_id = loop, deliver, token, session_id

    def event(self, kind, **data):
        self.loop.call_soon_threadsafe(self.deliver, self.token, kind, data, self.session_id)

    def ask_approval(self, name, args, description=None, allow_always=True, mandatory=False,
                     allow_session_unsandboxed=False):
        request = Approval(
            name, args, description, allow_always, threading.Event(),
            allow_session_unsandboxed=bool(allow_session_unsandboxed),
        )
        try:
            self.loop.call_soon_threadsafe(self.deliver, self.token, "approval", request, self.session_id)
        except RuntimeError:
            logger.exception("approval delivery failed")
            return False
        request.ready.wait()
        return request.answer

    def close(self):
        self.loop.call_soon_threadsafe(self.deliver, self.token, "close", {}, self.session_id)


class Controller:
    """All state except the documented run handle is owned by the UI loop."""

    def __init__(self, state, loop, refresh: Callable, dispatch: Callable, invalidate: Callable, render=None,
                 usage: Optional[Callable] = None):
        self.state, self.loop = state, loop
        self.render = render
        self.refresh, self.dispatch, self.invalidate = refresh, dispatch, invalidate
        self.usage = usage
        self.queue = deque()
        self.queue_paused = False
        self.handle = None
        self.token = 0
        self.session_id = None
        self.phase = "idle"
        self.approval = None
        self.shutdown = False
        self.done = asyncio.Event()
        self.done.set()
        self.after_stop: Optional[tuple] = None
        self.current_text: Optional[str] = None
        self.tool_calls: list = []
        # 运行态摘要：本轮启动单调时间戳、活跃工具、思考进度与系统活动标签（活动行显示用）。
        # stage 是轮内展示状态机：互斥、由事件显式迁移（见 _track_tools），活动行只读状态名。
        self.started_at: Optional[float] = None
        self.work_started_at: Optional[float] = None
        self.approval_started_at: Optional[float] = None
        self.stage: str = "idle"
        self.current_tool: Optional[str] = None
        self.current_activity: Optional[str] = None
        self.thinking_tokens: int = 0
        self.reply_done: bool = False
        self.background = getattr(state, "background_delegation", None)
        self.background_paused = False
        self.start_background = None
        # 计划审查：plan_review 由 REPL 注入（轮末摘要 → PlanProposal 或 None）；
        # plan_proposal 是当前挂起的四选一面板内容，关闭即清空。
        self.plan_review = None
        self.plan_proposal = None
        # 目标与自定义模式共用空闲调度，续跑请求绑定来源会话和模式。
        self.goal_next: Optional[tuple[str, str, str]] = None
        self.goal_start = None
        self.goal_delay_seconds = 0.0
        # 轮次结束回调（刷新 HUD 后、回到空闲时）：供输入预测与空闲回顾在 UI 线程调度。
        self.turn_done = None
        # 宿主发起的上下文压缩（切模型 handoff / 轮前预检 / 手动 /compact）：不可取消的
        # 前台后台任务；期间 busy 为真、活动行显示压缩文案、普通输入排队。
        self.compaction_started_at: Optional[float] = None

    def elapsed_seconds(self) -> int:
        """本轮已耗时的整数秒；空闲为 0。"""
        if self.started_at is None or self.handle is None:
            return 0
        return int(time.monotonic() - self.started_at)

    def compaction_elapsed_seconds(self) -> int:
        """当前宿主压缩任务已耗时的整数秒；未压缩为 0。"""
        if self.compaction_started_at is None:
            return 0
        return int(time.monotonic() - self.compaction_started_at)

    def background_counts(self) -> Optional[dict]:
        """后台委派快照：运行中数与已完成待领取数；无后台时返回 None。"""
        if self.background is None:
            return None
        try:
            return self.background.snapshot(self.state.delegation_owner)
        except Exception:
            logger.exception("reading background delegation counts failed")
            return None

    def receive_background(self, owner, result):
        if self.shutdown or owner != self.state.delegation_owner:
            return
        status = {"completed": "已完成", "error": "失败", "cancelled": "已取消",
                  "unavailable": "结果读取失败"}.get(result.get("status"), str(result.get("status")))
        if result.get("kind") == "workflow":
            print(f"{GLYPH['dot']} 后台 Workflow {result.get('workflow', '?')} {status}")
        else:
            print(f"{GLYPH['dot']} 后台任务 {result['batch_id']}/{result['index'] + 1} {status}")
        self._wake_background()
        self.redraw()

    def receive_usage(self, owner, events):
        """后台子任务终态的逐模型用量：只并入当前会话的状态条累计。"""
        if self.usage is None or self.shutdown or owner != self.state.delegation_owner:
            return
        try:
            self.usage(events)
        except Exception:
            logger.exception("merging delegated usage failed")

    def _wake_background(self):
        if (self.background is not None and self.start_background is not None
                and not self.busy and not self.shutdown and not self.background_paused
                and (not self.queue or self.queue_paused)):
            results = self._take_background()
            if results:
                self.start_background(results)

    def background_on_input(self):
        if not self.background_paused:
            return None
        return self._take_background()

    def _take_background(self):
        return self.background.take(self.state.delegation_owner) if self.background is not None else []

    def clear_background(self, previous_owner):
        if self.background is not None:
            self.background.take(previous_owner)
        self.background_paused = False

    @property
    def compacting(self) -> bool:
        return self.compaction_started_at is not None

    @property
    def busy(self):
        return self.handle is not None or self.compacting

    def redraw(self):
        try:
            self.invalidate()
        except Exception:
            logger.exception("interactive redraw failed")

    def start(self, worker, text=None, *, user_turn=False):
        if self.background is not None:
            self.background.reset_wait()
        self.token += 1
        token = self.token
        handle = {
            "run_id": None,
            "cancel_requested": False,
            "cancel_gentle": False,
            "cancel_native": False,
            "cancel_scope": CancelScope(),
        }
        self.after_stop = None
        self.current_text = text
        self.tool_calls = []
        self.started_at = time.monotonic()
        self.work_started_at = self.started_at
        self.stage = "starting"
        self.current_tool = None
        self.current_activity = None
        self.thinking_tokens = 0
        self.reply_done = False
        self.goal_next = None
        self.goal_delay_seconds = 0.0
        self.handle = handle
        self.session_id = self.state.session_id
        self.phase = "starting"
        self.done.clear()
        emitter = InteractiveEmitter(self.loop, self.deliver, token, self.session_id)
        self.loop.create_task(self._run(worker, emitter, handle, token, user_turn))
        self.redraw()

    def start_compaction(self, worker, on_done):
        """在后台线程执行一次不可取消的宿主压缩任务。

        `worker()` 返回 Agno `CompactionResult`；`on_done(result, error)` 在 UI 线程调用，
        排在压缩任务结束之后、自动派发排队消息之前（可在此启动预检延后的本轮）。
        """
        if self.busy or self.shutdown:
            return False
        self.compaction_started_at = time.monotonic()
        self.phase = "compacting"
        self.done.clear()
        self.redraw()

        async def _run_compaction() -> None:
            result = None
            error = None
            try:
                result = await asyncio.to_thread(worker)
            except Exception as exc:
                error = exc
                logger.exception("foreground compaction failed")
            self.compaction_started_at = None
            if self.phase == "compacting":
                self.phase = "idle"
            if self.shutdown:
                self.done.set()
                self.redraw()
                return
            try:
                on_done(result, error)
            except Exception:
                logger.exception("compaction completion callback failed")
            if not self.shutdown and not self.busy and not self.queue_paused and self.queue:
                self._dispatch_queue_head()
            if not self.shutdown and not self.busy:
                self._wake_background()
            if not self.busy:
                self.done.set()
            self.redraw()

        self.loop.create_task(_run_compaction())
        return True

    async def _run(self, worker, emitter, handle, token, user_turn):
        summary = {"error": True}
        try:
            try:
                summary = await asyncio.to_thread(worker, emitter, handle)
            except Exception as exc:
                logger.exception("interactive run failed")
                print(f"{GLYPH['fail']} 运行失败：{exc}")
            if token != self.token:
                return
            self.answer(False)
            if self.state.session_id == self.session_id:
                try:
                    self.refresh(summary)
                except Exception:
                    logger.exception("refreshing run summary failed")
                    print(f"{GLYPH['fail']} 更新运行状态失败，请查看日志。")
        finally:
            if token == self.token:
                if summary.get("error") or summary.get("cancelled") or summary.get("interrupted") or handle["cancel_requested"]:
                    self.queue_paused = True
                    self.background_paused = True
                elif user_turn:
                    self.background_paused = False
                self.answer(False)
                self.handle = None
                self.stage = "idle"
                self.current_tool = None
                self.current_activity = None
                self.thinking_tokens = 0
                self.reply_done = False
                self.phase = "idle"
                self.done.set()
        healthy = not (
            summary.get("error") or summary.get("cancelled")
            or summary.get("interrupted") or handle["cancel_requested"]
        )
        delayed_goal = [False]

        def finish_idle() -> None:
            """只有本轮不会立刻续跑、面板挂起或继续排队时才通知空闲。"""
            if self.turn_done is None:
                return
            if (self.shutdown or token != self.token or self.busy or self.queue
                    or self.plan_proposal is not None or delayed_goal[0]):
                return
            try:
                self.turn_done(summary, bool(user_turn), healthy)
            except Exception:
                logger.exception("turn completion callback failed")

        held, self.after_stop = self.after_stop, None
        if held is not None:
            if self.shutdown or self.state.session_id != held[1]:
                self.queue.appendleft(held)
            elif summary.get("cancelled"):
                self._send_after_stop(interrupt_message(self.current_text, self.tool_calls, held[0]), held)
                finish_idle()
                return
            elif not (summary.get("error") or summary.get("interrupted")):
                # 取消来得太晚，运行已正常完成：按普通消息发出。
                self._send_after_stop(held[0], held)
                finish_idle()
                return
            else:
                # 取消未确认或运行出错：退回队首，沿用队列暂停规则。
                self.queue.appendleft(held)
        if summary.get("error") or summary.get("cancelled") or summary.get("interrupted") or handle["cancel_requested"]:
            self.queue_paused = True
            self.goal_next = None
            if self.queue:
                print(f"{GLYPH['dot']} 队列已暂停；切回所属会话后用 Alt+Up 取回。")
            finish_idle()
            return
        reviewable = (token == self.token and self.state.session_id == self.session_id
                      and not summary.get("error") and not summary.get("cancelled")
                      and not summary.get("interrupted") and not handle["cancel_requested"])
        if self.plan_review is not None and reviewable:
            try:
                proposal = self.plan_review(summary)
            except Exception:
                logger.exception("plan review parsing failed")
                proposal = None
            if proposal is not None:
                # 审查面板优先于排队消息：暂停 FIFO，面板关闭后按选择恢复或保留。
                self.queue_paused = True
                self.plan_proposal = proposal
                self.state.active_plan_proposal = proposal
                self.redraw()
                return
        if not self.shutdown and not self.queue_paused and self.queue:
            self._dispatch_queue_head()
            self.redraw()
            if self.busy:
                finish_idle()
                return
        self._wake_background()
        if (not self.shutdown and not self.busy and self.goal_next is not None
                and not self.queue):
            next_text, self.goal_next = self.goal_next, None
            delay = max(0.0, float(self.goal_delay_seconds))
            self.goal_delay_seconds = 0.0
            if self.goal_start is not None:
                if delay > 0:
                    delayed_goal[0] = True
                    self.loop.call_later(delay, self._start_delayed_goal, next_text, self.token)
                else:
                    self.goal_start(next_text)
        finish_idle()

    def _start_delayed_goal(self, text: tuple[str, str, str], token: int) -> None:
        """延迟重试到期时仅在此前没有新轮/排队/关闭时启动，避免覆盖用户操作。"""
        if self.shutdown or self.busy or self.queue or self.token != token:
            return
        if self.goal_start is not None:
            self.goal_start(text)

    def _dispatch_queue_head(self) -> bool:
        """派发队首一条排队消息；跨会话或派发失败则暂停队列。"""
        if not self.queue:
            return False
        text, session_id = self.queue.popleft()
        if session_id != self.state.session_id:
            self.queue.appendleft((text, session_id))
            self.queue_paused = True
            print(f"{GLYPH['fail']} 队列属于其他会话，已暂停。")
            return False
        try:
            self.dispatch(text, True)
        except Exception as exc:
            self.queue.appendleft((text, session_id))
            self.queue_paused = True
            logger.exception("queued command dispatch failed")
            print(f"{GLYPH['fail']} 队列已暂停：{exc}")
            return False
        return True

    def resume_queue(self) -> None:
        """恢复队列 FIFO 自动派发（计划面板选「继续规划」后调用）。"""
        if self.shutdown:
            return
        self.queue_paused = False
        self._dispatch_queue_head()
        self.redraw()
        if not self.busy:
            self._wake_background()

    def deliver(self, token, kind, data, session_id=None):
        if (token != self.token or not self.busy or
                (session_id is not None and session_id != self.session_id) or
                self.state.session_id != self.session_id):
            if kind == "approval":
                data.ready.set()
            return
        if kind == "approval":
            if self.handle["cancel_requested"] or self.shutdown:
                data.ready.set()
                return
            try:
                if self.render is not None:
                    try:
                        self.render.preview_approval(
                            data.name, data.args, data.description,
                            allow_session_unsandboxed=bool(getattr(data, "allow_session_unsandboxed", False)),
                        )
                    except TypeError:
                        self.render.preview_approval(data.name, data.args, data.description)
                    print("审批待处理：↑↓ 选择，Enter 确认，Esc 拒绝。")
                else:
                    if data.description:
                        print(f"{GLYPH['dot']} 批次概览\n{data.description}")
                    detail = json.dumps(data.args, ensure_ascii=False, default=str) if data.args is not None else ""
                    print(f"? {data.name} {detail}\n审批待处理：↑↓ 选择，Enter 确认，Esc 拒绝。")
                self.approval = data
                self.phase = "approval"
                self.invalidate()
                self.approval_started_at = time.monotonic()
            except Exception:
                logger.exception("approval presentation failed; rejecting")
                self.approval = None
                self.phase = "running"
                data.ready.set()
        elif kind == "close":
            if self.render is not None:
                self.render.close()
            else:
                print()
        else:
            self._track_tools(kind, data)
            if self.render is not None:
                self.render.event(kind, **data)
            elif kind == "content":
                print(str(data.get("text", "")), end="", flush=True)
            elif kind == "tool_start":
                print(f"\n  {GLYPH['dot']} {tool_summary(data['tool'], data.get('args'))}")
            elif kind in ("tool_done", "tool_error"):
                mark = GLYPH['ok'] if kind == "tool_done" else GLYPH['fail']
                print(f"\n  {mark} {data['tool']} {data['duration']:.1f}s {data.get('error') or ''}")
            elif kind == "error":
                print(f"\n  {GLYPH['fail']} {display_message(data.get('message'), data.get('error_type'), data.get('error_id'))}")
            elif kind == "cancelled":
                print(f"\n  {GLYPH['fail']} 已取消")
        if self.phase == "starting" and self.handle["run_id"]:
            self.phase = "running"
        self.redraw()

    def answer(self, answer):
        if self.approval is not None:
            request, self.approval = self.approval, None
            if self.approval_started_at is not None:
                if self.work_started_at is not None:
                    self.work_started_at += time.monotonic() - self.approval_started_at
                self.approval_started_at = None
            request.answer = answer
            request.ready.set()
            if self.phase == "approval":
                self.phase = "running"
            self.redraw()

    def _cancel_background_work(self) -> None:
        """彻底停止的一部分：取消当前会话的后台委派/Workflow 与受管后台进程。"""
        if self.background is not None:
            self.background.interrupt_wait()
            cancel_owner = getattr(self.background, "cancel_owner", None)
            if cancel_owner is not None:
                try:
                    cancel_owner(getattr(self.state, "delegation_owner", None))
                except Exception:
                    logger.exception("cancelling background delegations failed")
        try:
            shutdown_all_managed_jobs()
        except Exception:
            logger.exception("stopping managed background jobs failed")

    def _abort_cancel_scope(self) -> None:
        """中止当前轮次在途的模型 HTTP 连接（跨线程仅 shutdown socket，不 close FD）。"""
        scope = self.handle.get("cancel_scope") if self.handle is not None else None
        if scope is not None:
            try:
                scope.abort()
            except Exception:
                logger.exception("aborting active model cancel scope failed")

    def stopping_label(self) -> str:
        """停止阶段的活动行文案：区分温和插话、工具终止与模型断连。"""
        if self.handle is not None and self.handle.get("cancel_gentle"):
            if self.stage == "tooling" and self.current_tool:
                return f"等待 {self.current_tool} 结束后打断并发送…（Esc 立即打断）"
            return "等待当前步骤结束后打断并发送…（Esc 立即打断）"
        if self.stage == "tooling":
            return f"正在停止（终止 {self.current_tool or '工具'}）…"
        if self.stage in ("prefill", "thinking", "streaming"):
            return "正在停止（断开模型连接）…"
        return "正在停止…"

    def cancel(self):
        """立即打断：直接请求原生取消；温和插话挂起时升级为立即打断。"""
        if not self.busy or self.compacting:
            return
        self._cancel_background_work()
        if self.handle["cancel_requested"]:
            if self.handle.get("cancel_gentle"):
                # 温和插话等不到工具结束（或用户改了主意）：升级为立即打断。
                self.handle["cancel_gentle"] = False
                self._abort_cancel_scope()
                self._request_native_cancel()
                print(f"{GLYPH['dot']} 已升级为立即打断，等待运行结束…")
                self.redraw()
            else:
                self._abort_cancel_scope()
            return
        self.handle["cancel_requested"] = True
        self.phase = "stopping"
        self.answer(False)
        self._abort_cancel_scope()
        self._request_native_cancel()
        print(f"{GLYPH['dot']} 已请求停止，等待运行结束…")
        self.redraw()

    def _request_native_cancel(self):
        """请求原生取消；run id 未捕获时不标记，由 worker 在捕获点补发。"""
        self._abort_cancel_scope()
        run_id = self.handle["run_id"]
        if run_id is None:
            return
        self.handle["cancel_native"] = True
        try:
            self.state.runnable.cancel_run(run_id=run_id)
        except Exception as exc:
            logger.exception("native cancellation request failed")
            print(f"{GLYPH['fail']} 取消请求失败：{exc}；仍在等待运行结束。")

    def request_exit(self):
        self.shutdown = True
        self.cancel()

    def _track_tools(self, kind, data):
        """事件显式驱动轮内阶段迁移（stage），活动行只读状态名；thinking_tokens 为服务端口径轮级累计。"""
        if kind == "model_start":
            # 请求已发出、尚无任何流式块：上游预填充（含服务端排队），TTFT 窗口。
            self.stage = "prefill"
            self.current_activity = None
        elif kind == "reasoning_start":
            self.stage = "thinking"
            self.current_activity = None
        elif kind == "reasoning_delta":
            if self.stage != "streaming":
                self.stage = "thinking"
        elif kind == "reasoning_tokens":
            # 服务端口径的推理词元数（ModelRequestCompletedEvent 逐请求上报），轮内累计。
            tokens = data.get("tokens")
            if isinstance(tokens, int):
                self.thinking_tokens += tokens
        elif kind == "activity_start":
            self.stage = "activity"
            self.current_activity = str(data.get("label") or "") or None
        elif kind == "activity_done":
            self.current_activity = None
            # 轮末活动（压缩/记忆/hook）结束后：回复已流出过则进入收尾，否则回到模型处理。
            self.stage = "wrapping" if self.reply_done else "thinking"
        elif kind == "content":
            self.stage = "streaming"
            self.current_activity = None
            self.reply_done = True
        elif kind == "tool_start":
            self.stage = "tooling"
            self.current_tool = str(data.get("tool", "")) or None
            self.tool_calls.append({
                "name": str(data.get("tool", "")), "args": data.get("args"),
                "call_id": data.get("call_id"), "status": "未完成",
            })
        elif kind in ("tool_done", "tool_error"):
            # 工具结果已回传：模型进入下一响应处理（思考或正文），等事件显式迁移。
            self.stage = "thinking"
            self.current_tool = None
            call_id = data.get("call_id")
            for call in reversed(self.tool_calls):
                if call["status"] == "未完成" and call["name"] == str(data.get("tool", "")):
                    if call_id is not None and call["call_id"] not in (None, call_id):
                        continue
                    call["status"] = "出错" if kind == "tool_error" or data.get("error") else "完成"
                    break

    def _send_after_stop(self, text, held):
        """发送停止后发送的消息；派发失败则退回队首并暂停队列。"""
        try:
            self.dispatch(text, True)
        except Exception as exc:
            self.queue.appendleft(held)
            self.queue_paused = True
            logger.exception("stop-then-send dispatch failed")
            print(f"{GLYPH['fail']} 打断后的消息未能发送，已放回队列：{exc}")
        self.redraw()

    def stop_and_send(self, text):
        """温和插话：登记「停止后发送」，等当前工具结束后打断，随即带着现场发出。

        已有插话挂起时转为排队；压缩任务期间改为普通排队；空闲或退出流程返回 False。
        """
        if not self.busy or self.shutdown:
            return False
        if self.compacting:
            self.enqueue(text)
            return True
        self._cancel_background_work()
        if self.handle["cancel_requested"] and self.handle.get("cancel_gentle"):
            # 已有插话挂起：后续消息排队，插话轮结束后自动执行。
            self.enqueue(text)
            return True
        already_stopping = self.handle["cancel_requested"]
        self.after_stop = (text, self.state.session_id)
        self.handle["cancel_requested"] = True
        self.handle["cancel_gentle"] = not already_stopping
        self.phase = "stopping"
        self.answer(False)
        if already_stopping:
            print(f"{GLYPH['dot']} 运行确认取消后立即发送。")
        else:
            print(f"{GLYPH['dot']} 已请求插话，当前工具结束后打断并发送；Esc 可立即打断。")
        self.redraw()
        return True

    def enqueue(self, text):
        if (self.busy and self.phase == "stopping" and not self.shutdown
                and not self.handle.get("cancel_gentle")):
            self.stop_and_send(text)
            return
        if not self.queue:
            self.queue_paused = False
        self.queue.append((text, self.state.session_id))
        print(f"{GLYPH['dot']} 已排队（当前 {len(self.queue)} 条）")
        self.redraw()

    def take_queued(self, session_id):
        for index in range(len(self.queue) - 1, -1, -1):
            text, owner = self.queue[index]
            if owner == session_id:
                del self.queue[index]
                if not self.queue:
                    self.queue_paused = False
                self.redraw()
                return text
        return None
