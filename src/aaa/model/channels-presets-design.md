# 渠道预置 — 功能计划（第一批：国内四家 + 两家聚合商）

状态：待实施（2026-11-25 立项）。验收后机制与不变量并入 `src/aaa/model/DESIGN.md`，本文件删除。

## 目标

让 `/provide` 向导能一键新建六家主流渠道，免手填协议与地址；实现全部复用 Agno 现成模型类，只有 GLM 由 aaa 补一个最小适配类。

## 站点与命名

- **所有站点平铺**：一个站点一个渠道，不做国内/国际的层级或二级选择。
- 展示名统一 `品牌 (地区)`：国内站 `(China)`、国际站 `(International)`，单一全球站点不加后缀。
- 渠道 id 按 `[a-z0-9][a-z0-9_-]*`，地区用后缀区分（如 `kimi` / `kimi-intl`）。
- 第一批只落国内站；国际站以后按同一规则追加独立预置，不改本次结构。

## 预置表

| id | 展示名（写入渠道 `name`） | 协议（`api`） | 实现 | base_url |
|---|---|---|---|---|
| `kimi` | Kimi (China) | `moonshot` | Agno `MoonShot` | `https://api.moonshot.cn/v1` |
| `glm` | Z.AI (China) | `glm` | aaa 自建 `GLM(OpenAILike)` | `https://open.bigmodel.cn/api/paas/v4` |
| `dashscope` | Qwen (China) | `dashscope` | Agno `DashScope` | `https://dashscope.aliyuncs.com/compatible-mode/v1` |
| `minimax` | MiniMax (China) | `minimax` | Agno `MiniMax` | `https://api.minimax.chat/v1` |
| `openrouter` | OpenRouter | `openrouter` | Agno `OpenRouter` | `https://openrouter.ai/api/v1` |
| `siliconflow` | SiliconFlow (China) | `siliconflow` | Agno `Siliconflow` | `https://api.siliconflow.cn/v1` |

端点已核对（2026-11-25）：OpenRouter `/models` 公开 200，其余五家 401（端点存在、要 key）。

非范围：国际站预置、其余原生协议（Anthropic、Gemini 等）、云 IAM（AWS/Vertex/Azure）、订阅 OAuth、分协议探测。

## 契约

```python
@dataclass(frozen=True)
class ProviderPreset:
    id: str
    label: str      # 展示名，形如 "Kimi (China)"；新建渠道时写入 name
    api: str        # 协议名，必须在 API_CLASSES 里
    base_url: str   # https、无尾斜杠
    note: str = ""  # 备选地址等短说明，仅展示

PRESETS: Tuple[ProviderPreset, ...]
def preset_for(preset_id: str) -> Optional[ProviderPreset]
```

不变量：

- 六个 id 唯一且满足渠道 id 规则；`base_url` 为 https、无尾斜杠；每个 `api` 都在 `API_CLASSES` 里。
- 五家必须落在各自专用协议上，不得退到 `openai-completions`；`glm` 是唯一例外，指向 aaa 的 `GLM` 类。
- `label` 带 `(China)` 或 `(International)`，除非该平台只有单一全球站点。
- 预置只填配置，构造仍只走 `build_model`；不自建 HTTP 客户端、重试或流式。

## 向导

- 新建渠道先问「平台」：六个预置 + `自定义`。
- 选预置：渠道 id 默认预填 `preset.id`，跳过「协议」与「Base URL」两步，落盘 `name=preset.label`。
- 选 `自定义`：走现有流程（协议菜单 + 手填地址）。
- 配置落盘形状不变（v2），不引入新字段；`probe_models` 不改——六家都暴露 OpenAI `/models`，失败沿用「手填模型」回退。

## GLM 适配依据（官方文档，2026-11-25 核对）

来源 <https://docs.bigmodel.cn/cn/guide/start/concept-param>（同 URL 加 `.md` 取 markdown）。

OpenAI 兼容接口 `/api/paas/v4` 的核心参数：`do_sample`（默认 `true`）、`temperature` 与 `top_p`（二选一）、`max_tokens`、`stream`、`thinking`（默认 `{"type":"enabled"}`，GLM-4.5 起）、`reasoning_effort`（默认 `max`，GLM-5.2 起）。

官方事实：GLM-5.3 系列强制开启 thinking，GLM-4.7、GLM-4.5V 强制思考；`max_tokens` 默认与上限依模型（GLM-4.6/4.5 系列默认 65536、上限 98304–131072；GLM-4 系列上限 4095；GLM-4.6v 默认 16384）；上下文窗口含输入与输出。

本批决定：`GLM` 不覆盖 `do_sample`/`temperature`/`top_p`/`stream`，不自造默认值；`thinking`、`reasoning_effort` 不暴露为配置，不传即官方默认；`max_tokens` 不设，实测被默认上限截断再按模型补；协议名 `glm` 与 `deepseek`/`moonshot` 同级。

## 改动清单

1. `src/aaa/model/provider.py`：`ProviderPreset`、`PRESETS`、`preset_for`；`API_CLASSES` 增 `moonshot`/`glm`/`dashscope`/`minimax`/`openrouter`/`siliconflow` 六条映射。
2. `src/aaa/model/glm.py`：`GLM(OpenAILike)` 最小适配类，docstring 说明「Agno 无 zhipu/glm，故在 aaa 层补」。
3. `src/aaa/cli/commands.py`：`configure` 增加平台选择；`_edit_channel(..., preset=None)` 跳过协议与地址两步并写入 `name`；`_ask_channel_id` 支持默认值；`API_LABELS` 补六条中文标签。
4. `docs/extending/models-and-channels.md`：新增「预置平台」表与向导说明（验收后补）。
5. `tests/test_channels_presets.py`：表不变量、`preset_for`、`build_model` 类型、向导行为。

## 测试计划

- 单测：六条预置；id 唯一且合法；`api` 在 `API_CLASSES` 内；`base_url` 形状；`label` 命名约定。
- 单测：`build_model` 对每个预置协议构造出对应类（不联网，只查类型；`glm` 为 aaa 的 `GLM`）。
- 单测：`_edit_channel` 带预置时不再询问「协议」与「Base URL」（mock 询问函数并断言调用集合），产出字段 = 预置的 `api`/`base_url`/`name` + 输入的 key/models。
- PTY：向导选「Kimi (China)」→ 假 key → 探测失败 → 手填模型 → 保存后 `secret.yaml` 的 `api=moonshot`、`base_url` 正确、`name=Kimi (China)`、权限 0600。
- 回归：`./tests/run.sh` 与 ruff。

## 验收

- PTY 完整走一遍「预置 → 保存」，落盘字段正确、权限 0600；
- `./tests/run.sh` 全过、ruff 全过；
- 已有自定义渠道流程不受影响。
- 通过后：机制与不变量并入 `src/aaa/model/DESIGN.md`，用法表进 `docs/extending/models-and-channels.md`，删除本文件。

## 风险

- Agno 专用类名与行为随版本变（`MoonShot` 大小写、`Siliconflow` 小写 f）：映射集中一处，升级改一行，单测兜底。
- 六家地址可能变更：表集中一处。
- GLM 的厂商差异（thinking 参数等）目前未知，`GLM` 类先只做最小适配，不猜测实现。
- 各家 `/models` 实现差异：失败回退手填，已有行为。
- 渠道 id 预填可能与已有渠道重名：沿用现有校验提示改名。
