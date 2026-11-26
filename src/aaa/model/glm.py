"""GLM 协议的最小适配类。

Agno 没有 zhipu/glm 模型类，故在 aaa 层补：GLM 走智谱官方 OpenAI 兼容端点
（`/api/paas/v4`），`OpenAILike` 足以承载。不覆盖 `do_sample`/`temperature`/
`top_p`/`stream`，不自造默认值；`thinking`、`reasoning_effort` 不传即官方
默认；`max_tokens` 不设，实测被默认上限截断再按模型补。协议名 `glm` 与
`deepseek`/`moonshot` 同级，映射在 `provider.API_CLASSES`。
"""

from agno.models.openai.like import OpenAILike


class GLM(OpenAILike):
    """智谱 GLM（OpenAI 兼容端点）的最小适配，见模块 docstring。"""
