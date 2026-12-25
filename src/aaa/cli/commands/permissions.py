"""`/permissions`：统一权限与沙箱控制面。

单入口同时呈现 OS 沙箱实况、3 档高频场景预设与「沙箱写边界 / 审批偏好」双轴微调；
切换后立即生效并写盘成为后续启动默认。切入 `danger-full-access` 前提供一次二次确认。
"""

from __future__ import annotations

from typing import Optional

from ...boundary.policy import (
    APPROVAL_HITL,
    APPROVAL_NEVER,
    APPROVAL_ON_REQUEST,
    APPROVAL_POLICIES,
    MODE_FULL,
    MODE_READ,
    MODE_WRITE,
    MODES,
    READONLY_SUBDIRS,
)
from .. import picker
from ..state import AppState
from ..ui import APPROVAL_GLYPHS, GLYPH, SANDBOX_MODE_GLYPHS, format_permission_glyph
from .shared import _menu

_BACKEND_LABELS = {
    "seatbelt": "macOS Seatbelt",
    "bwrap": "Linux bwrap",
}

MODE_DESCRIPTIONS = {
    MODE_READ: "只读：禁写文件与受限写命令",
    MODE_WRITE: "工作区可写（推荐）：区内与 /tmp 放行，越界与只读目录需确认",
    MODE_FULL: "全权限：关闭 OS 写隔离，无路径限制",
}

APPROVAL_DESCRIPTIONS = {
    APPROVAL_HITL: "人主导：关键写与命令前均确认",
    APPROVAL_ON_REQUEST: "边界内静默（推荐）：越界、提权与危险命令才问",
    APPROVAL_NEVER: "彻底静默：不弹窗（受限模式越界硬拒；全权限交互主会话直放）",
}

PRESETS = (
    ("只读浏览", MODE_READ, APPROVAL_ON_REQUEST, "read-only · on-request · 禁写文件，适合安全审阅"),
    ("工作区协作（推荐）", MODE_WRITE, APPROVAL_ON_REQUEST, "workspace-write · on-request · 区内放行，越界/危险才问"),
    ("全权限放行", MODE_FULL, APPROVAL_ON_REQUEST, "danger-full-access · on-request · 关闭写隔离，仅危险命令确认"),
)


def sandbox_status_line(state: AppState) -> str:
    """生成沙箱实况摘要：后端可用性/降级原因、当前双轴状态（含状态条图标）与只读保护目录。"""
    approval = getattr(state, "approval", APPROVAL_ON_REQUEST)
    probe = state.sandbox_probe() if hasattr(state, "sandbox_probe") else None
    sandbox_ok = probe.available if probe is not None else True
    glyph, _ = format_permission_glyph(state.mode, approval=approval, sandbox_available=sandbox_ok)
    current = f"当前：{glyph} {state.mode} · {approval}"
    if probe is None:
        return current
    if probe.available:
        backend = _BACKEND_LABELS.get(str(probe.backend or ""), str(probe.backend or "OS 沙箱"))
        protected = " ".join(READONLY_SUBDIRS)
        return f"沙箱：{backend} 可用 · 只读保护 {protected} · {current}"
    detail = probe.reason or "平台不支持"
    hint = f"（{probe.hint}）" if probe.hint else ""
    return f"沙箱：无沙箱降级（{detail}）{hint} · {current}"


def _theme(state: AppState) -> str:
    settings = getattr(state, "settings", None)
    return str(settings.get("ui.theme")) if settings is not None else "default"


def _confirm_full_access(state: AppState) -> bool:
    return picker.confirm(
        "切换为全权限（danger-full-access）将关闭 OS 写隔离并设为后续启动默认，确认继续？",
        default=False,
        theme=_theme(state),
    ) is True


def _apply_permissions(
    state: AppState,
    *,
    mode: Optional[str] = None,
    approval: Optional[str] = None,
) -> bool:
    """按规格校验、对新进入 danger-full-access 做二次确认，然后原子生效并写盘。"""
    if mode == MODE_FULL and state.mode != MODE_FULL:
        if not _confirm_full_access(state):
            print(f"{GLYPH['dot']} 已取消切换，权限保持不变（{state.mode} · {state.approval}）。")
            return False
    try:
        if hasattr(state, "set_permissions"):
            state.set_permissions(mode=mode, approval=approval, persist=True)
        else:
            if mode is not None:
                state.set_mode(mode)
            if approval is not None:
                state.set_approval(approval)
    except ValueError as exc:
        print(f"{GLYPH['fail']} {exc}")
        return False
    print(f"{GLYPH['ok']} 权限已更新并设为默认：{state.mode} · {state.approval}")
    return True


def _permissions_menu(state: AppState) -> None:
    """统一权限控制面：顶部沙箱实况 + 3 档快捷预设 + 2 项独立双轴微调。"""
    while True:
        current_approval = getattr(state, "approval", APPROVAL_ON_REQUEST)
        items = [
            picker.Item(None, "快捷档位（选中即切换并设为启动默认）", header=True),
        ]
        default_val = ("axis", "mode")
        for label, mode_val, approval_val, desc in PRESETS:
            token = ("preset", mode_val, approval_val)
            if state.mode == mode_val and current_approval == approval_val:
                default_val = token
            icon = SANDBOX_MODE_GLYPHS.get(mode_val, GLYPH["mode"])
            items.append(picker.Item(token, f"{icon} {label}", desc))
        items.append(picker.Item(None, "自定义双轴（单项微调并设为启动默认）", header=True))
        mode_icon = SANDBOX_MODE_GLYPHS.get(state.mode, GLYPH["mode"])
        approval_icon = APPROVAL_GLYPHS.get(current_approval, "")
        approval_tag = f"{approval_icon} {current_approval}".strip()
        items.append(picker.Item(
            ("axis", "mode"),
            f"沙箱写边界  [{mode_icon} {state.mode}]",
            MODE_DESCRIPTIONS.get(state.mode, ""),
        ))
        items.append(picker.Item(
            ("axis", "approval"),
            f"审批偏好  [{approval_tag}]",
            APPROVAL_DESCRIPTIONS.get(current_approval, ""),
        ))

        picked = _menu(
            state,
            "权限与沙箱",
            items,
            default=default_val,
            subtitle=sandbox_status_line(state),
        )
        if picked in (picker.BACK, picker.ABORT) or not isinstance(picked, tuple):
            return
        kind = picked[0]
        if kind == "preset":
            _apply_permissions(state, mode=picked[1], approval=picked[2])
            return
        if kind == "axis" and picked[1] == "mode":
            chosen = _menu(
                state,
                "沙箱写边界（切换即设为默认）",
                [
                    picker.Item(
                        mode,
                        f"{SANDBOX_MODE_GLYPHS.get(mode, GLYPH['mode'])} {mode}",
                        MODE_DESCRIPTIONS.get(mode, ""),
                    )
                    for mode in MODES
                ],
                default=state.mode,
                subtitle=sandbox_status_line(state),
            )
            if chosen in (picker.BACK, picker.ABORT):
                continue
            _apply_permissions(state, mode=str(chosen))
            return
        if kind == "axis" and picked[1] == "approval":
            chosen = _menu(
                state,
                "审批偏好（切换即设为默认）",
                [
                    picker.Item(
                        item,
                        f"{APPROVAL_GLYPHS[item]} {item}" if APPROVAL_GLYPHS.get(item) else item,
                        APPROVAL_DESCRIPTIONS.get(item, ""),
                    )
                    for item in APPROVAL_POLICIES
                ],
                default=current_approval,
                subtitle=sandbox_status_line(state),
            )
            if chosen in (picker.BACK, picker.ABORT):
                continue
            _apply_permissions(state, approval=str(chosen))
            return


def _permissions_command(state: AppState, argument: str) -> None:
    """`/permissions [写边界|审批偏好 ...]`：无参打开统一面板，带参直达修改并设为默认。"""
    if not argument:
        _permissions_menu(state)
        return
    tokens = argument.split()
    target_mode: Optional[str] = None
    target_approval: Optional[str] = None
    for token in tokens:
        if token in MODES:
            target_mode = token
        elif token in APPROVAL_POLICIES:
            target_approval = token
        else:
            valid = " / ".join([*MODES, *APPROVAL_POLICIES])
            print(f"未知权限参数：{token}（可选：{valid}）")
            return
    _apply_permissions(state, mode=target_mode, approval=target_approval)
