"""计价纯函数：计费输入、缓存读写与输出各乘单价，再乘峰谷乘数。

单位约定：`Cost` 的单价是「美元 / 百万 token」，`cost_of` 返回美元。
时间只用于峰谷：`off_peak.windows` 是本地的当天分钟数窗口。
缓存读不能被收两次：计价前先用 `billable_input` 从输入里扣掉已含的缓存读。
"""

from datetime import datetime
from typing import Optional

from ..model.provider import Cost

TOKENS_PER_UNIT = 1_000_000

# Agno 报的输入 token 是否已含缓存读取决于协议：OpenAI 兼容一族与 Gemini 含，Anthropic 不含。
EXCLUSIVE_INPUT_PROVIDERS = frozenset({"anthropic"})


def in_off_peak(cost: Cost, at: datetime) -> bool:
    """`at`（本地时间）是否落在低谷窗口内；窗口可跨午夜。"""
    if not cost.off_peak or not cost.off_peak.windows:
        return False
    minute = at.hour * 60 + at.minute
    for start, end in cost.off_peak.windows:
        if start == end:
            continue
        if start < end:
            if start <= minute < end:
                return True
        elif minute >= start or minute < end:  # 跨午夜
            return True
    return False


def multiplier(cost: Cost, at: datetime) -> float:
    """该时刻适用的价格乘数：低谷 0.5 这类，其余为 1。"""
    return cost.off_peak.multiplier if in_off_peak(cost, at) else 1.0


def billable_input(input_tokens: int, cache_read_tokens: int, provider: Optional[str]) -> int:
    """按输入单价计费的那部分输入。

    输入已含缓存读的协议，缓存读那部分只按缓存读单价收一次，先从输入里扣掉，否则会被收两次；
    认不出的协议按「已含」处理，因为报输入时不含缓存读的是少数。
    """
    if not cache_read_tokens or str(provider or "").lower() in EXCLUSIVE_INPUT_PROVIDERS:
        return input_tokens
    return max(input_tokens - cache_read_tokens, 0)


def cost_of(
    cost: Optional[Cost],
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    at: datetime,
) -> Optional[float]:
    """一次用量按给定价目折算成美元；无价目时返回 None（记为未定价）。

    `input_tokens` 传计费输入，即 `billable_input` 的结果：缓存读只按缓存读单价收一次。
    """
    if cost is None:
        return None
    factor = multiplier(cost, at) / TOKENS_PER_UNIT
    return (
        cost.input * input_tokens
        + cost.output * output_tokens
        + cost.cache_read * cache_read_tokens
        + cost.cache_write * cache_write_tokens
    ) * factor
