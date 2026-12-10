"""`/model info` 与 `/model refresh`：模型能力字典的查看与刷新。

刷新只在用户主动触发时联网，启动时永不联网；新字典写入用户缓存后重建执行体，
差异逐项打印——窗口变化会改变压缩时机，看不见的变化等于没有。
"""

import logging

from ...config.paths import MODEL_CATALOG_CACHE
from ...model import capabilities
from ..state import AppState
from ..ui import GLYPH

_logger = logging.getLogger(__name__)

USAGE = "用法：/model info 查看当前模型能力；/model refresh 从 models.dev 更新能力字典"

def _rows(state: AppState) -> list:
    provider, model_id = state.provider, state.model_id
    channel, model = state.catalog.require(provider, model_id)
    entry = state.catalog.entry(provider, model_id)

    vision = state.catalog.vision(provider, model_id)
    vision_label = {True: "能看", False: "看不了", None: "未知"}[vision]
    vision_source = "声明" if model.vision is not None else ("字典" if entry is not None else "未知")

    window = state.catalog.window(provider, model_id)
    window_source = "声明" if model.context_window > 0 else (
        "字典" if entry is not None and entry.context else "默认值")

    output = state.catalog.max_tokens(provider, model_id)
    output_source = "声明" if model.max_tokens else ("字典" if output else "未知")

    price = state.catalog.cost(provider, model_id)
    if price is None:
        price_text, price_source = "未知", "未知"
    else:
        price_text = f"输入 ${price.input:g} / 输出 ${price.output:g}（每百万 token）"
        price_source = "声明" if model.cost is not None else "字典"

    budget = state.catalog.max_images(provider, model_id)
    budget_source = "模型声明" if model.max_images is not None else "全局配置"

    score = state.catalog.intelligence(provider, model_id)
    if score is None:
        intel_text, intel_source = "未知", "未知"
    else:
        version = state.catalog.intel_meta().get("version")
        intel_text = f"{round(score)}"
        intel_source = f"Artificial Analysis v{version}" if version else "Artificial Analysis"

    speed = state.catalog.throughput(provider, model_id)
    if speed is None:
        speed_text, speed_source = "未知", "未知"
    else:
        speed_text, speed_source = f"{round(speed)} tok/s", "Artificial Analysis"

    latency = state.catalog.first_answer(provider, model_id)
    if latency is None:
        latency_text, latency_source = "未知", "未知"
    else:
        latency_text, latency_source = f"{latency:.0f} s", "Artificial Analysis · 含思考"

    return [
        ("看图", vision_label, vision_source),
        ("上下文窗口", f"{window:,}", window_source),
        ("最大输出", f"{output:,}" if output else "未知", output_source),
        ("价格", price_text, price_source),
        ("智能指数", intel_text, intel_source),
        ("输出速度", speed_text, speed_source),
        ("首答延迟", latency_text, latency_source),
        ("图片预算", f"{budget} 张/次", budget_source),
    ]


def _show(state: AppState) -> None:
    print(f"当前模型 {state.provider}/{state.model_id}")
    for name, value, source in _rows(state):
        print(f"  {name:<10}{value}（{source}）")
    cached = capabilities.load_cache(MODEL_CATALOG_CACHE)
    origin = "已刷新" if cached else "随包快照"
    meta = state.catalog.intel_meta()
    if meta:
        label = "Artificial Analysis"
        if meta.get("version"):
            label += f" v{meta['version']}"
        if meta.get("fetched"):
            label += f"（{meta['fetched']}）"
        origin = f"{origin} · models.dev + {label}"
    print(f"  字典来源  {origin}；/model refresh 可更新")


def _refresh(state: AppState) -> None:
    print("正在下载模型能力字典（约 6 MB，通常十几秒）…")
    try:
        payload = capabilities.fetch()
        directory = capabilities.compact(payload)
    except Exception as exc:  # 网络与格式问题都只影响本次刷新
        _logger.warning("能力字典刷新失败：%s", exc)
        print(f"{GLYPH['fail']} 刷新失败：{exc}；继续使用原字典。")
        return

    before = capabilities.load_cache(MODEL_CATALOG_CACHE) or capabilities.snapshot()
    capabilities.carry_index(before, directory)
    try:
        capabilities.write_cache(MODEL_CATALOG_CACHE, directory)
    except OSError as exc:
        _logger.warning("写能力字典缓存失败：%s", exc)
        print(f"{GLYPH['fail']} 写入失败：{exc}；继续使用原字典。")
        return

    total = sum(len(models) for models in directory["providers"].values())
    vision_changed, window_changed, samples = capabilities.diff(before, directory)
    print(f"{GLYPH['ok']} 已更新：{len(directory['providers'])} 家、{total} 个模型")
    if vision_changed or window_changed:
        print(f"  图片能力变化 {vision_changed} 个，窗口变化 {window_changed} 个")
        for line in samples:
            print(f"    {line}")
    else:
        print("  已收录模型的能力与窗口没有变化")
    state.reload_catalog()
    print("  已重建执行体，后续对话按新字典生效")


def _models_command(state: AppState, argument: str) -> None:
    arg = (argument or "").strip()
    if not arg:
        _show(state)
    elif arg == "refresh":
        _refresh(state)
    else:
        print(USAGE)
