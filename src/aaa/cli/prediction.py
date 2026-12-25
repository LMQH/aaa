"""输入框下一句预测：提示词、回复清洗与 ghost text 自动建议。"""

from __future__ import annotations

from typing import Callable, List, Optional

from agno.models.message import Message
from prompt_toolkit.auto_suggest import AutoSuggest, Suggestion
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document

from ..config.loader import is_local_base_url

NO_PREDICTION = "NO_PREDICTION"
MAX_PREDICTION_CHARS = 500

PREDICTION_SYSTEM = (
    "你负责预测终端对话里用户接下来最可能发送的一条消息。"
    "只输出这条消息本身，不加解释、不加引号、不用列表；"
    f"无法合理预测或信息不足时只输出 {NO_PREDICTION}。"
    "预测应简短、具体，并与最近对话的下一步需求自然衔接。"
)

PREDICTION_INSTRUCTION = (
    "根据以上对话，预测用户接下来最可能发送的一条消息。"
    f"只输出消息正文；无法预测时只输出 {NO_PREDICTION}。"
)


def should_skip_prediction(
    *,
    small_model_active: bool,
    main_base_url: Optional[str],
    tiny_base_url: Optional[str],
) -> bool:
    """避免输入预测与本地单槽推理服务或小模型主对话抢 GPU 槽位。

    - 若小模型适配模式激活，且 `tiny` 未独立指向非本地快模型，则跳过预测；
    - 若主对话与 `tiny` 指向同一个本地端点（localhost / 127.0.0.1 等），同样跳过预测；
    - 若用户已将 `tiny` 独立绑到外部非本地模型，即使主对话是小模型/本地模型仍正常运行预测。
    """
    tiny_local = is_local_base_url(tiny_base_url)
    if small_model_active and tiny_local:
        return True
    if tiny_local and is_local_base_url(main_base_url):
        if (main_base_url or "").rstrip("/").lower() == (tiny_base_url or "").rstrip("/").lower():
            return True
    return False


def prediction_messages(history) -> List[Message]:
    messages: List[Message] = [Message(role="system", content=PREDICTION_SYSTEM)]
    messages.extend(history or [])
    messages.append(Message(role="user", content=PREDICTION_INSTRUCTION))
    return messages


def clean_prediction(text: str) -> Optional[str]:
    """清洗模型输出为单条可行输入预测；不适合展示时返回 None。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    candidate = ""
    for line in raw.splitlines():
        line = line.strip().lstrip("-*•").strip()
        if not line:
            continue
        candidate = line
        break
    if not candidate:
        return None
    if candidate.startswith("```") or candidate.endswith("```"):
        candidate = candidate.strip("`").strip()
    if len(candidate) >= 2 and (
        (candidate[0] == candidate[-1] and candidate[0] in "\"'`")
        or (candidate[0] == "\u201c" and candidate[-1] == "\u201d")
    ):
        candidate = candidate[1:-1].strip()
    if not candidate or NO_PREDICTION in candidate or len(candidate) > MAX_PREDICTION_CHARS:
        return None
    if "$$" in candidate:
        return None
    return candidate


class PredictionStore:
    """UI 线程持有的当前预测；与当前会话/轮次绑定，过期后自动失效。"""

    def __init__(self) -> None:
        self._text: Optional[str] = None
        self._session_id: Optional[str] = None

    def clear(self, *, session_id: Optional[str] = None) -> None:
        if session_id is not None and self._session_id != session_id:
            return
        self._text = None
        self._session_id = None

    def set(self, text: str, *, session_id: str) -> None:
        self._text = text
        self._session_id = session_id

    def current(self, *, session_id: str) -> Optional[str]:
        if self._session_id != session_id:
            return None
        return self._text

    def suggestion_suffix(self, document: Document, *, session_id: str) -> Optional[str]:
        prediction = self.current(session_id=session_id)
        if not prediction:
            return None
        text = document.text
        if "\n" in text or document.cursor_position != len(text):
            return None
        if prediction == text:
            return None
        if not prediction.startswith(text):
            return None
        suffix = prediction[len(text):]
        return suffix or None


def apply_prediction_suggestion(
    buffer: Buffer, store: PredictionStore, *, session_id: str,
) -> bool:
    """预测匹配当前文档前缀时写为 buffer.suggestion（覆盖历史建议）；不匹配保留现状。"""
    suffix = store.suggestion_suffix(buffer.document, session_id=session_id)
    if not suffix:
        return False
    buffer.suggestion = Suggestion(suffix)
    return True


class PredictionAutoSuggest(AutoSuggest):
    """模型预测优先于本地历史建议；当前输入是预测前缀时显示剩余部分。"""

    def __init__(
        self,
        store: PredictionStore,
        history: Optional[AutoSuggest] = None,
        session_id_getter: Optional[Callable[[], str]] = None,
    ) -> None:
        self.store = store
        self.history = history
        self.session_id_getter = session_id_getter or (lambda: "")

    def get_suggestion(self, buffer: Buffer, document: Document) -> Optional[Suggestion]:
        suffix = self.store.suggestion_suffix(document, session_id=self.session_id_getter())
        if suffix:
            return Suggestion(suffix)
        if self.history is not None:
            return self.history.get_suggestion(buffer, document)
        return None
