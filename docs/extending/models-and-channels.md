# 渠道与模型

渠道、密钥与默认模型放在 `~/.aaa/secret.yaml`，与可调设置 `config.toml` 分开：**含密钥的内容只在 secret.yaml**。

## 优先用向导

`/provide` 打开渠道编辑：填地址、密钥，探测可用模型，选择默认。它会替你处理字段、权限与回写。
手改文件也能生效，但下面这些约束必须自己守住。

## 预置平台

新建渠道先选平台：六家预置一键落协议与地址，只需补 API Key 与模型；选「自定义」走手动流程（协议 + 地址）。

| 平台（展示名，写入渠道 `name`） | 渠道 id（预填） | 协议（`api`） | Base URL |
|---|---|---|---|
| OpenAI | `openai` | `openai` | `https://api.openai.com/v1` |
| Anthropic | `anthropic` | `anthropic` | `https://api.anthropic.com` |
| Gemini | `gemini` | `gemini` | `https://generativelanguage.googleapis.com` |
| Kimi | `kimi` | `moonshot` | `https://api.moonshot.cn/v1` |
| Zhipu | `glm` | `glm` | `https://open.bigmodel.cn/api/paas/v4` |
| Zhipu Coding Plan | `zhipu-coding-plan` | `glm` | `https://open.bigmodel.cn/api/coding/paas/v4` |
| Qwen | `dashscope` | `dashscope` | `https://dashscope.aliyuncs.com/compatible-mode/v1` |
| MiniMax | `minimax` | `minimax` | `https://api.minimax.chat/v1` |
| DeepSeek | `deepseek` | `deepseek` | `https://api.deepseek.com` |
| OpenRouter | `openrouter` | `openrouter` | `https://openrouter.ai/api/v1` |
| SiliconFlow | `siliconflow` | `siliconflow` | `https://api.siliconflow.cn/v1` |
| Ollama | `ollama` | `openai-completions` | `http://localhost:11434/v1` |
| LM Studio | `lmstudio` | `openai-completions` | `http://localhost:1234/v1` |
| Unsloth | `unsloth` | `openai-completions` | `http://localhost:8888/v1` |

- 预置只填协议与地址，不猜参数；平台菜单按「厂商直连 / 聚合平台 / 本地服务」三节分组展示，末节为 `Custom（OpenAILike）`——OpenAI 兼容自定义端点，手动选协议与填地址。展示名一律品牌/产品名，不加地区括号（智谱国内品牌 zhipu、国际 z.ai），确需区分国内/国际时用渠道 id 后缀，当前都不加。`glm` 走 aaa 的最小适配类（智谱 OpenAI 兼容端点，不覆盖采样与 thinking 参数）；国外三家（`openai`/`anthropic`/`gemini`）与其余国内渠道用 Agno 对应模型类，Vendor SDK（`anthropic`、`google-genai`）随包附带。Anthropic 与 Gemini 是原生协议，模型探查不适用——探查失败照旧回落手填。智谱的按量 API 与 Coding Plan 订阅是两个渠道（`glm` 与 `zhipu-coding-plan`）——官方 Key 互不通用，订阅 Key 只在 `/api/coding/paas/v4` 生效。本地三家（Ollama、LM Studio、Unsloth）是本机 OpenAI 兼容服务：Base URL 以默认端口预填、向导中可改；Ollama 与 LM Studio 无鉴权，Key 回车用占位 `local` 即可，Unsloth 填其 Studio（Settings → API）生成的 `sk-unsloth-…`。

## 结构（v2）

```yaml
version: 2
default:
  provider: deepseek
  model: deepseek-chat
enabled_models: []
providers:
  deepseek:
    name: DeepSeek
    api: deepseek
    base_url: https://api.deepseek.com
    api_key: sk-...
    models:
      - id: deepseek-chat
        context_window: 65536
      - id: deepseek-reasoner
        context_window: 65536
        cost: {input: 2, output: 8}
```

## 字段

| 字段 | 必填 | 说明 |
|---|---|---|
| `version` | 否 | 固定为 2；旧文件由程序在内存里归一，下次保存才改写 |
| `default.provider` / `default.model` | 否 | 失效时回落到第一个渠道的第一个模型 |
| `enabled_models` | 否 | 可切换范围；空列表表示全部 |
| `providers.<id>.base_url` | 是 | 去掉尾部斜杠 |
| `providers.<id>.api_key` | 是 | 明文存放，文件权限固定 0600 |
| `providers.<id>.models` | 是 | 至少一条 |
| `providers.<id>.api` | 否 | 默认 `deepseek`；换成别的值等于换一套协议实现 |
| `providers.<id>.name` | 否 | 展示名，缺省用渠道 id |
| `providers.<id>.models[].context_window` | 否 | 上下文窗口；省略时取能力字典，再没有用 `model.default_context_window` |
| `providers.<id>.models[].max_tokens` | 否 | 最大输出；省略时取能力字典 |
| `providers.<id>.models[].cost` | 否 | 价目（美元/百万 token，含 `cache_read`/`cache_write`/`off_peak`）；省略时取能力字典 |
| `providers.<id>.models[].vision` | 否 | 能否看图（`true`/`false`）；省略时取能力字典，两者都没有按看不了处理 |
| `providers.<id>.models[].max_images` | 否 | 单次请求的图片张数，覆盖全局 `images.max_per_request` |

模型条目：

- `id`（必填）：模型标识；
- `context_window`：上下文窗口；缺省或 0 时取 `model.default_context_window`；
- `cost`：可选价目，形状不合法时只丢弃价目并告警，不影响启动。

## 可切换范围

`enabled_models` 是模式列表，用 `fnmatch` 同时匹配 `渠道/模型` 与裸模型 id：

```yaml
enabled_models:
  - "deepseek/*"
  - "gpt-5*"
```

`/model`、`Ctrl-P` 循环与 `--model` 都受此限制；不在范围内的模型会提示检查 `enabled_models`。

## 失败语义

- 文件不存在：首次启动进入配置向导。
- 文件存在但解析失败、或没有任何可用渠道（缺 `base_url`、`api_key`、`models` 中任一项）：报错退出，**不覆盖原文件**。
- 单个渠道缺字段：该渠道被丢弃，其余照常。
- 写入是原子的，权限固定 0600。

## v1 兼容

旧版 `providers` 为列表时在内存里转换成 v2 映射；启动时不改用户文件，只有下次保存才落新格式。

## 生效

- 修改渠道、密钥或默认模型后重启 aaa。
- 会话中切换模型不写回 secret.yaml 的 `default`，除非显式保存。
- 切换模型会重建 Agent；不原地修改模型或 fallback 配置。

## 排查

1. `/model` 里没有某个模型：先看 `enabled_models` 是否把它排除，再看该渠道是否因缺字段被丢弃。
2. 启动报“没有可用的渠道”：检查三个必填项，或重新跑 `/provide`。
3. 鉴权失败：确认 `api_key` 与 `base_url` 属于同一服务商；`api` 的值决定协议实现。

## 模型能力字典

看图能力、上下文窗口、最大输出与单价默认来自随包的能力字典（[models.dev](https://models.dev) 的公开目录，326 家、约一万个模型，压缩后约 113 KB）。取值顺序是：上面的渠道字段声明 > 能力字典 > 默认值/未知——未知在看图上等同于看不了。

`/models refresh` 主动拉取最新目录写到 `~/.aaa/data/model_catalog.json.gz` 并重建执行体；启动不联网。刷新后打印图片能力与窗口的变化数，失败保留原字典。峰谷时段价格与单次图片张数没有外部来源，仍需手写。

目录里的平台 id 与本项目渠道 id 不一致时由 `model/capabilities.PROVIDER_ALIASES` 映射（如 `zhipu-coding-plan` → `zhipuai-coding-plan`）；目录里没有的平台（`ollama`、`unsloth`）一律未知。
