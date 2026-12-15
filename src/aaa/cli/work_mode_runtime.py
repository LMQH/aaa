"""自定义工作模式生命周期：模式提出请求，宿主掌握批准、授权与续跑。"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Dict, Optional

from ..config.paths import DB_FILE
from ..config.settings import BY_PATH
from ..extensions.protocol import WorkModeContext, WorkModeDecision, WorkModeRuntime
from ..sessions import work_modes as store
from ..sessions.goals import Goal
from ..sessions.work_modes import WorkModeState
from . import goal

_HOST_KEYS = frozenset({
    "_pending_contract", "_approved_contract", "_mode_config", "_resume_input",
    "_entry_prompt", "turns", "turns_total", "idle_turns",
})
_APPROVAL = "等待用户在 /work 中批准契约"
_CHANGED = "工作模式配置已变更，请重新提交任务审批或解除旧记录"


def _spec(state, mode_id):
    if mode_id in ("default", "plan", "goal"):
        return None
    getter = getattr(state, "work_mode_spec", None)
    spec = getter(mode_id) if callable(getter) else None
    if isinstance(getattr(spec, "runtime", None), WorkModeRuntime) and getattr(spec, "enabled", True):
        return spec
    return None


def _limit(state, runtime):
    if runtime.max_turns is not None:
        return runtime.max_turns
    settings = getattr(state, "settings", None)
    value = settings.get("goal.max_turns") if settings is not None else None
    return value if type(value) is int and value > 0 else BY_PATH["goal.max_turns"].default


def _config_id(spec, limit):
    runtime = spec.runtime
    instructions = getattr(spec, "instructions", "")
    if callable(instructions):
        instructions = getattr(instructions, "__qualname__", type(instructions).__qualname__)
    config = (
        getattr(spec, "source", ""), str(getattr(spec, "path", "")), instructions,
        getattr(spec, "name", ""), getattr(spec, "description", ""),
        getattr(spec, "badge", ""), getattr(spec, "order", None),
        limit, runtime.judge_prompt, runtime.continuation_prompt, runtime.require_contract,
        runtime.contract_fields, runtime.completion_marker, runtime.no_progress_turns,
    )
    return hashlib.sha256(repr(config).encode()).hexdigest()


def work_mode_matches(state, item: WorkModeState) -> bool:
    """审批面板和恢复入口使用同一份声明身份，不能把旧批准套到同名的新模式上。"""
    spec = _spec(state, item.mode_id)
    return spec is not None and item.data.get("_mode_config") == _config_id(spec, _limit(state, spec.runtime))


def _result(item, notice=None, prompt=None):
    return {"state": item, "notice": notice, "next": prompt}


def _pause(item, reason):
    return replace(item, status=store.STATUS_PAUSED, run_authorized=False, pause_reason=reason)


def _runnable(item):
    return (item.status == store.STATUS_ACTIVE and item.run_authorized
            and item.available and not item.blockers)


class _Lifecycle:
    """一次宿主事件的状态快照。慢回调/判定返回后，已被控制动作替换的快照不能写回。"""

    def __init__(self, state, spec, session_id, mode_id, db_file, user_text=""):
        self.state = state
        self.active_mode = state.work_mode
        self.active_session = getattr(state, "session_id", None)
        self.spec = spec
        self.runtime = spec.runtime
        self.db_file = db_file
        self.limit = _limit(state, self.runtime)
        self.config_id = _config_id(spec, self.limit)
        self.original = store.load(session_id, mode_id, db_file)
        self.item = self.original or WorkModeState(session_id=session_id, mode_id=mode_id,
                                                   data={"_mode_config": self.config_id})
        self.user_text = user_text
        self.summary = {}
        self.transcript = ""

    @property
    def matches(self):
        return self.item.data.get("_mode_config") == self.config_id

    def context(self):
        return WorkModeContext(
            mode_id=self.item.mode_id, session_id=self.item.session_id,
            user_text=self.user_text, transcript=self.transcript,
            assistant_text=str(self.summary.get("content") or ""),
            state=deepcopy(self.item.data), blockers=self.item.blockers, max_turns=self.limit,
            tool_log=tuple(deepcopy(self.summary.get("tool_log") or ())),
        )

    def invoke(self, hook):
        callback = getattr(self.runtime, hook)
        if callback is None:
            return None
        try:
            decision = callback(self.context())
            if decision is None:
                return None
            if not isinstance(decision, WorkModeDecision):
                raise TypeError("生命周期回调返回类型非法")
            if not isinstance(decision.prompt, str) or not isinstance(decision.reason, str):
                raise TypeError("工作模式指令与原因必须为文本")
            if (not isinstance(decision.blockers, (tuple, list))
                    or any(not isinstance(b, str) or not b.strip() for b in decision.blockers)):
                raise ValueError("阻塞原因必须为非空文本")
            if decision.state_patch:
                patch = {k: v for k, v in decision.state_patch.items() if k not in _HOST_KEYS}
                json.dumps(patch, allow_nan=False)
                self.item = replace(self.item, data={**self.item.data, **patch})
            return decision
        except Exception as exc:
            return WorkModeDecision("pause", reason=f"{hook} 异常：{exc}")

    def apply(self, decision):
        if decision is None:
            return
        item = self.item
        action = decision.action
        reason = decision.reason or action
        if action == "continue" and not decision.blockers:
            return
        if action == "complete" and _runnable(item):
            self.item = replace(item, status=store.STATUS_COMPLETED, run_authorized=False, pause_reason="")
            return
        if action == "request_approval":
            data = dict(item.data)
            data.pop("_approved_contract", None)
            data["_pending_contract"] = decision.prompt or reason
            item = replace(item, data=data)
            reason = _APPROVAL
        if action == "continue":
            action = "needs_user"
            reason = decision.reason or decision.blockers[0]
        blockers = decision.blockers or ((reason,) if action in ("needs_user", "blocked") else ())
        for blocker in blockers:
            item = store.add_blocker(item, blocker)
        self.item = replace(item, status=store.STATUS_PAUSED, pause_reason=reason,
                            run_authorized=item.run_authorized and action == "needs_user")

    def stale(self):
        latest = store.load(self.item.session_id, self.item.mode_id, self.db_file)
        if (latest != self.original or self.state.work_mode != self.active_mode
                or getattr(self.state, "session_id", None) != self.active_session
                or not work_mode_matches(self.state, self.item)):
            return _result(_pause(self.item, "本轮工作模式控制已失效"))
        return None

    def finish(self, prompt=None, *, reason="", notify=True):
        stale = self.stale()
        if stale:
            return stale
        notice = None
        if self.item.status == store.STATUS_COMPLETED:
            notice = f"工作模式 {self.item.mode_id} 已完成：{reason or '任务完成'}"
            hook = "on_finish"
        elif self.item.status == store.STATUS_PAUSED:
            why = self.item.pause_reason or (self.item.blockers[0] if self.item.blockers else "请显式继续")
            notice = f"工作模式 {self.item.mode_id} 已暂停：{why}"
            hook = "on_pause"
        else:
            hook = None
        if (notify and hook and getattr(self.runtime, hook) is not None
                and (not self.original or self.original.status != self.item.status)):
            self.invoke(hook)  # 收尾仅接受数据补丁，不允许回调撤销完成或暂停。
            stale = self.stale()
            if stale:
                return stale
        if self.item != self.original:
            with store.control_lock:
                stale = self.stale()
                if stale:
                    return stale
                self.item = store.save(self.item, self.db_file)
        return _result(self.item, notice, prompt if _runnable(self.item) else None)

    def enter(self):
        decision = self.invoke("on_entry")
        self.apply(decision)
        if decision and decision.prompt and _runnable(self.item):
            self.item = replace(self.item, data={**self.item.data, "_entry_prompt": decision.prompt})

    def guard(self, *, prepare=False):
        item = self.item
        if item.status in (store.STATUS_COMPLETED, store.STATUS_STOPPED):
            return _result(item, "工作模式任务已结束，不能继续")
        if not item.available:
            return _result(_pause(item, "工作模式不可用"), "工作模式不可用，不能继续")
        if not self.matches:
            if not (prepare and self.user_text and self.runtime.require_contract and not item.blockers):
                if item.status == store.STATUS_ACTIVE:
                    self.item = store.save(_pause(item, _CHANGED), self.db_file)
                return _result(self.item, _CHANGED)
            # 声明变化后只允许真实输入提出新草案，不沿用旧批准或模式数据。
            self.item = item = replace(item, data={"_mode_config": self.config_id})
        if item.data.get("_pending_contract") or (self.runtime.require_contract and not item.data.get("_approved_contract")):
            if prepare and self.user_text and item.blockers and self.runtime.on_user_message:
                self.user_message()
                self.item = _pause(self.item, _APPROVAL)
                return self.finish()
            if prepare and self.user_text and not item.data.get("_pending_contract"):
                draft = self.contract()
                self.item = replace(item, data={**item.data, "_pending_contract": draft})
            self.item = _pause(self.item, _APPROVAL if self.item.data.get("_pending_contract") else "请先提交用户任务")
            return self.finish()
        if not _runnable(item):
            if item.status == store.STATUS_ACTIVE:
                self.item = replace(item, status=store.STATUS_PAUSED)
            if not (prepare and self.user_text and item.blockers):
                return self.finish()
        return None

    def contract(self):
        runtime = self.runtime
        instructions = getattr(self.spec, "instructions", "")
        if callable(instructions):
            instructions = self.state.work_mode_prompt(self.item.mode_id)
        lines = [f"用户任务：\n{self.user_text}", f"工作模式 {self.item.mode_id} 指令：\n{instructions}",
                 f"运行要求：用户批准后开始，每次授权最多 {self.limit} 轮。"]
        for label, value in (("契约要求", runtime.contract_fields), ("判定条件", runtime.judge_prompt),
                             ("完成标记", runtime.completion_marker), ("续跑指令", runtime.continuation_prompt)):
            if value:
                lines.append(f"{label}：{value}")
        if runtime.no_progress_turns:
            lines.append(f"连续 {runtime.no_progress_turns} 轮无工具调用时暂停。")
        return "\n".join(lines)

    def continuation(self, decision):
        return ((decision.prompt if decision else "") or self.runtime.continuation_prompt
                or f"继续按工作模式 {self.item.mode_id} 推进当前任务。")

    def probe(self):
        condition = self.runtime.judge_prompt
        if self.item.data.get("_approved_contract"):
            condition += "\n" + self.item.data["_approved_contract"]
        return Goal(condition=condition, token_budget=1, max_turns=1,
                    last_reason="\n".join(self.item.blockers))

    def user_message(self):
        decision = self.invoke("on_user_message")
        if self.item.blockers:
            if self.runtime.on_user_message is None and self.runtime.judge_prompt:
                if goal.judge_blocker_clearance(self.state, self.probe(), self.user_text, {}) is True:
                    decision = WorkModeDecision("continue")
            if decision is not None and decision.action == "continue":
                self.item = store.set_blockers(self.item, decision.blockers)
                if not self.item.blockers:
                    if self.item.run_authorized:
                        self.item = replace(self.item, status=store.STATUS_ACTIVE, pause_reason="")
                    else:
                        reply = "\n".join(filter(None, (self.user_text, decision.prompt)))
                        self.item = replace(self.item, pause_reason="阻塞已解除，请显式继续",
                                            data={**self.item.data, "_resume_input": reply})
        self.apply(decision)
        return decision


def prepare_work_mode_turn(state, session_id: str, user_text: str = "", *, db_file: Path = DB_FILE) -> Optional[Dict]:
    """发送前只处理真实输入，再执行本轮准备；next 仅是本轮附加指令。"""
    mode_id = getattr(state, "work_mode", "default")
    spec = _spec(state, mode_id)
    if spec is None:
        return None
    run = _Lifecycle(state, spec, session_id, mode_id, db_file, user_text)
    if run.original is None:
        if not user_text:
            return _result(_pause(run.item, "没有可续跑的任务"))
        if run.runtime.on_entry is not None:
            run.enter()
            if not _runnable(run.item):
                return run.finish()
            stale = run.stale()
            if stale:
                return stale
    blocked = run.guard(prepare=True)
    if blocked:
        return blocked
    if run.item.data.get("turns", 0) >= run.limit and not run.item.blockers:
        run.item = _pause(run.item, f"达到轮次上限（{run.limit}）")
        return run.finish()
    prompts = []
    if user_text:
        decision = run.user_message()
        if not _runnable(run.item):
            return run.finish(reason=decision.reason if decision else "")
        if decision and decision.prompt:
            prompts.append(decision.prompt)
        if run.runtime.on_user_message and run.runtime.before_turn:
            stale = run.stale()
            if stale:
                return stale
    if run.item.data.get("_entry_prompt"):
        data = dict(run.item.data)
        prompts.insert(0, data.pop("_entry_prompt"))
        run.item = replace(run.item, data=data)
    decision = run.invoke("before_turn")
    run.apply(decision)
    if decision and decision.prompt:
        prompts.append(decision.prompt)
    return run.finish("\n".join(prompts) or None, reason=decision.reason if decision else "")


def _declarative_judge(run):
    if not callable(getattr(run.state, "resolved_judge_target", None)):
        return WorkModeDecision("pause", reason="声明式判定需要配置 judge 模型类型")
    try:
        result = goal.judge_goal(run.state, run.probe(), run.transcript)
    except Exception as exc:
        return WorkModeDecision("pause", reason=f"声明式判定失败：{exc}")
    action = {"met": "complete", "continue": "continue", "needs_user": "needs_user",
              "blocked": "blocked"}.get(result.verdict, "pause")
    return WorkModeDecision(action, reason=result.reason or action)


def advance_work_mode_runtime(
    state, session_id: str, summary: Dict, user_text: str = "", *, db_file: Path = DB_FILE,
) -> Optional[Dict]:
    """回合末不再分派用户输入，失败/中断不调用模式判定，不复活已解除记录。"""
    mode_id = getattr(state, "work_mode", "default")
    spec = _spec(state, mode_id)
    if spec is None:
        return None
    run = _Lifecycle(state, spec, session_id, mode_id, db_file, user_text)
    if run.original is None:
        return None
    blocked = run.guard()
    if blocked:
        return blocked
    data = dict(run.item.data)
    data["turns"] = data.get("turns", 0) + 1
    data["turns_total"] = data.get("turns_total", 0) + 1
    run.item = replace(run.item, data=data)
    if summary.get("cancelled") or summary.get("interrupted") or summary.get("error"):
        run.item = _pause(run.item, "运行失败" if summary.get("error") else "本轮已中断")
        return run.finish()
    data["idle_turns"] = 0 if summary.get("tool_log") else data.get("idle_turns", 0) + 1
    run.summary = summary
    run.transcript = goal.format_turn_transcript(summary, user_text)
    decision = run.invoke("after_turn")
    if run.runtime.judge_prompt and (decision is None or (decision.action == "continue" and not decision.blockers)):
        stale = run.stale()
        if stale:
            return stale
        judged = _declarative_judge(run)
        if decision is None or judged.action != "continue":
            decision = judged
    run.apply(decision)
    if data["turns"] >= run.limit and run.item.status != store.STATUS_COMPLETED:
        run.item = _pause(run.item, f"达到轮次上限（{run.limit}）")
    prompt = run.continuation(decision) if decision and decision.action == "continue" else None
    return run.finish(prompt, reason=decision.reason if decision else "")


def notify_work_mode_switch(
    state, previous: str, target: str, session_id: str, *, db_file: Path = DB_FILE,
) -> None:
    """切走撤权；首次进入才初始化，切回既有任务绝不视为继续。"""
    spec = _spec(state, previous)
    if spec is not None:
        run = _Lifecycle(state, spec, session_id, previous, db_file)
        if run.original and run.item.status in (store.STATUS_ACTIVE, store.STATUS_PAUSED):
            run.item = _pause(run.item, "切换工作模式")
            if run.matches and run.item.available:
                run.invoke("on_switch")
                run.finish(notify=False)
            else:
                store.save(run.item, db_file)
    spec = _spec(state, target)
    if spec is None:
        return
    run = _Lifecycle(state, spec, session_id, target, db_file)
    if run.original is not None:
        if run.item.status == store.STATUS_ACTIVE or (run.item.status == store.STATUS_PAUSED and run.item.run_authorized):
            store.save(_pause(run.item, "切换工作模式"), db_file)
        return
    run.enter()
    run.finish()


def notify_work_mode_action(
    state, mode_id: str, action: str, session_id: str, *, db_file: Path = DB_FILE,
) -> Optional[Dict]:
    """控制动作由宿主先落库；只有已获授权的 resume 可请求继续。"""
    hook = {"pause": "on_pause", "resume": "on_resume", "stop": "on_finish", "clear": "on_finish"}.get(action)
    spec = _spec(state, mode_id)
    if hook is None or spec is None:
        return None
    run = _Lifecycle(state, spec, session_id, mode_id, db_file)
    if run.original is None:
        return None
    if action != "resume":
        if run.matches and run.item.available:
            run.invoke(hook)
            return run.finish(notify=False)
        return None
    blocked = run.guard()
    if blocked:
        return blocked
    if mode_id != state.work_mode:
        run.item = _pause(run.item, "请先切入相应工作模式")
        return run.finish()
    data = dict(run.item.data)
    if data.get("turns", 0) >= run.limit:
        data["turns"] = 0
    if run.runtime.no_progress_turns and data.get("idle_turns", 0) >= run.runtime.no_progress_turns:
        data["idle_turns"] = 0
    run.item = replace(run.item, data=data)
    decision = run.invoke(hook)
    run.apply(decision)
    reply = run.item.data.pop("_resume_input", "") if _runnable(run.item) else ""
    prompt = "\n".join(filter(None, (reply, run.continuation(decision))))
    return run.finish(prompt, reason=decision.reason if decision else "")


def render_work_mode_status(state, mode_id: str, session_id: str, *, db_file: Path = DB_FILE):
    """只向仍可用、声明一致的模式提供状态快照。"""
    spec = _spec(state, mode_id)
    if spec is None or spec.runtime.render_status is None:
        return []
    run = _Lifecycle(state, spec, session_id, mode_id, db_file)
    if not run.original or not run.matches or not run.item.available:
        return []
    try:
        return [str(line) for line in (run.runtime.render_status(run.context()) or [])]
    except Exception:
        return []
