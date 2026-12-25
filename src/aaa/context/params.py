"""Context 组件的参数：历史轮数、压缩阈值、压缩预算与小模型适配档。

只提供派生规则；压缩的触发与折叠由 Agno 执行。阈值与小模型适配档同时被
`runtime/agent.py`、`insight/collect.py` 与 `cli/state.py` 共用，保证界面显示与
实际装配只有一个来源。
"""

from dataclasses import dataclass
from typing import Any, Optional, Protocol

SMALL_WINDOW_LIMIT = 32_768
MEDIUM_WINDOW_LIMIT = 65_536

SMALL_MODEL_MODE_AUTO = "auto"
SMALL_MODEL_MODE_ON = "on"
SMALL_MODEL_MODE_OFF = "off"

DEFAULT_OFFLOAD_THRESHOLD = 16_000
DEFAULT_OFFLOAD_PREVIEW = 1_200


class SettingsLike(Protocol):
    def get(self, path: str) -> Any: ...


def _setting(settings: SettingsLike, path: str, fallback: Any) -> Any:
    """兼容精简测试替身：未声明某键时退回默认值。"""
    try:
        value = settings.get(path)
    except KeyError:
        return fallback
    return fallback if value is None else value


def history_runs(settings: SettingsLike, window: Optional[int] = None) -> int:
    """保留尾轮数：折叠时最近 N 轮原文不进摘要。

    传入有效窗口时对小/中窗口封顶，避免最近 N 轮原文吃光窗口导致压无可压；
    >64k 大窗口保持配置原值。
    """
    runs = int(settings.get("context.history_runs"))
    if window is None or window <= 0:
        return runs
    if window <= SMALL_WINDOW_LIMIT:
        return min(runs, 4)
    if window <= MEDIUM_WINDOW_LIMIT:
        return min(runs, 8)
    return runs


def compaction_budget(settings: SettingsLike, window: Optional[int] = None) -> int:
    """压缩后保留的 token 预算；传入小窗口时封顶至窗口 20%（下限 1024）。"""
    budget = int(settings.get("context.compaction_budget"))
    if budget <= 0 or window is None or window <= 0:
        return budget
    return min(budget, max(1024, int(window * 0.20)))


def compact_threshold(window: int, settings: SettingsLike) -> int:
    """压缩阈值：窗口减去预留量。预留是窗口的 (1 - ratio) 与 reserve 较大者，
    但 reserve 不超过窗口 25%，防止小窗口（8k/16k）被固定预留量吃空。"""
    ratio = float(settings.get("context.threshold_ratio"))
    reserve = int(settings.get("context.threshold_reserve"))
    effective_reserve = min(reserve, int(window * 0.25))
    # Agno 要求阈值是正整数；极端极小窗口下保底返回 1。
    return max(1, window - max(int(window * (1.0 - ratio)), effective_reserve))


@dataclass(frozen=True)
class SmallModelProfile:
    """按窗口与 `model.small_model_mode` 派生的小模型适配与小窗口自适应参数。"""

    active: bool
    mode: str  # auto | on | off
    reason: str  # auto | on | off
    window: int
    tool_call_limit: Optional[int]
    offload_threshold_chars: int
    offload_preview_chars: int
    project_max_chars: int
    file_max_lines: int
    file_max_length: int
    shell_tail: int


def resolve_small_model_profile(window: int, settings: SettingsLike) -> SmallModelProfile:
    """派生小模型适配模式与小窗口 5 件套参数。

    规则：
    - `model.small_model_mode == "on"`：强制启用小模型适配模式。
    - `model.small_model_mode == "auto"`：当有效窗口 `0 < window <= threshold` 时自动启用。
    - `model.small_model_mode == "off"`：关闭工具/技能/提示词裁剪，但小窗口（≤64k）仍保留
      ResultStore 与 `AGENTS.md` 上限自适应保护。
    """
    mode = str(_setting(settings, "model.small_model_mode", SMALL_MODEL_MODE_AUTO)).strip().lower()
    if mode not in (SMALL_MODEL_MODE_AUTO, SMALL_MODEL_MODE_ON, SMALL_MODEL_MODE_OFF):
        mode = SMALL_MODEL_MODE_AUTO
    threshold = int(_setting(settings, "model.small_model_window_threshold", SMALL_WINDOW_LIMIT))
    configured_limit = int(_setting(settings, "model.small_model_tool_call_limit", 20))
    configured_project = int(_setting(settings, "project.instructions_max_chars", 8_000))
    configured_file_lines = int(_setting(settings, "tools.file_max_lines", 2_000))
    configured_file_length = int(_setting(settings, "tools.file_max_length", 200_000))
    configured_shell_tail = int(_setting(settings, "tools.shell_tail", 100))

    effective_window = int(window or 0)
    if mode == SMALL_MODEL_MODE_ON:
        active = True
        reason = SMALL_MODEL_MODE_ON
    elif mode == SMALL_MODEL_MODE_AUTO and 0 < effective_window <= threshold:
        active = True
        reason = SMALL_MODEL_MODE_AUTO
    else:
        active = False
        reason = SMALL_MODEL_MODE_OFF

    small_band = active or (0 < effective_window <= SMALL_WINDOW_LIMIT)
    medium_band = not small_band and (0 < effective_window <= MEDIUM_WINDOW_LIMIT)

    if small_band:
        offload_threshold = 4_000
        offload_preview = 600
        project_max_chars = min(configured_project, 2_000)
    elif medium_band:
        offload_threshold = 8_000
        offload_preview = 800
        project_max_chars = min(configured_project, 4_000)
    else:
        offload_threshold = DEFAULT_OFFLOAD_THRESHOLD
        offload_preview = DEFAULT_OFFLOAD_PREVIEW
        project_max_chars = configured_project

    if active:
        file_max_lines = min(configured_file_lines, 400)
        file_max_length = min(configured_file_length, 20_000)
        shell_tail = min(configured_shell_tail, 40)
        tool_call_limit = configured_limit if configured_limit > 0 else None
    else:
        file_max_lines = configured_file_lines
        file_max_length = configured_file_length
        shell_tail = configured_shell_tail
        tool_call_limit = None

    return SmallModelProfile(
        active=active,
        mode=mode,
        reason=reason,
        window=effective_window,
        tool_call_limit=tool_call_limit,
        offload_threshold_chars=offload_threshold,
        offload_preview_chars=offload_preview,
        project_max_chars=project_max_chars,
        file_max_lines=file_max_lines,
        file_max_length=file_max_length,
        shell_tail=shell_tail,
    )
