"""OpenAI 兼容 LLM 客户端。"""

from __future__ import annotations

import json as _json
import os
import random
import time
from collections.abc import Iterable, Iterator
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from zhiji.errors import LLMError
from zhiji.models import LLMModelConfig

# 连接/超时错误与 429、5xx 视为可重试；退避采用“指数 + 抖动”
_MAX_RETRIES = 3
_BACKOFF_BASE_SECONDS = 0.5
_RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504, 529}

# 判定「该模型/中转不支持工具调用」需要**双条件**同时成立：
#   1. body 里提到工具能力（tool / function）——否则只是别的参数写错了；
#   2. body 里出现「不支持」的措辞。
# 早期版本把裸的 "unsupported" 当作充分条件，导致
# 「Unsupported value: 'temperature' ...」「unsupported model gpt-9」这类
# 与工具无关的 400 被误判成 TOOL_UNSUPPORTED，Runtime 于是永久降级为纯文本模式。
_TOOL_CONTEXT_KEYWORDS = ("tool", "function")
_TOOL_UNSUPPORTED_PHRASES = ("not support", "unsupported", "does not support")

# tool_choice 既可以是 "auto"/"none" 这类关键字，也可以是指定函数的对象
ToolChoice = Literal["auto", "none"] | dict[str, Any] | None


def _is_retryable_status(status_code: int) -> bool:
    return status_code in _RETRYABLE_STATUS or status_code >= 500


def _sleep_backoff(attempt: int) -> None:
    """指数退避并加入抖动，attempt 从 1 开始计数。"""

    delay = _BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
    delay += random.uniform(0, _BACKOFF_BASE_SECONDS)
    time.sleep(delay)


def _looks_like_tool_unsupported(body: str) -> bool:
    """400 响应体是否在抱怨 tools/function 不被支持。

    双条件判定：既要说的是工具（``tool`` / ``function``），又要表达了「不支持」。
    少了前一半，任何 ``unsupported xxx`` 的报错都会被误认成「模型不支持工具调用」，
    而这个误判会让 Runtime 永久降级为纯文本模式，真实错误被吞掉。
    """

    lowered = body.lower()
    mentions_tools = any(keyword in lowered for keyword in _TOOL_CONTEXT_KEYWORDS)
    if not mentions_tools:
        return False
    return any(phrase in lowered for phrase in _TOOL_UNSUPPORTED_PHRASES)


def _decode_arguments(raw: str) -> dict[str, Any]:
    """把工具参数的 JSON 字符串解析成 dict；失败时降级为 ``{"_raw": ...}``。

    降级而不是抛异常，是为了把「模型写坏了 JSON」这件事交还给模型自己纠错，
    一次坏参数不该让整个 run 崩掉。
    """

    text = raw.strip() or "{}"
    try:
        parsed: Any = _json.loads(text)
    except _json.JSONDecodeError:
        return {"_raw": text}
    if isinstance(parsed, dict):
        return parsed
    # 顶层不是对象（如数组/字符串）同样无法作为参数使用，一并降级
    return {"_raw": text}


class ToolCall(BaseModel):
    """模型请求的一次工具调用；``arguments`` 已解析为 dict。"""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    # 原始 JSON 字符串：回填 messages 时必须原样带回去，不能重新序列化
    raw_arguments: str = ""


class LLMReply(BaseModel):
    """一次非流式（或流式收尾）模型回复的统一形状。"""

    content: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage_total: int = 0
    finish_reason: str | None = None

    def as_message(self) -> dict[str, Any]:
        """转成可回填 messages 的 assistant 消息；tool_calls 必须原样保留。"""

        message: dict[str, Any] = {"role": "assistant", "content": self.content or None}
        if self.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        # 下一轮请求要带回原始字符串，解析过再 dumps 会改变模型看到的内容
                        "arguments": call.raw_arguments
                        or _json.dumps(call.arguments, ensure_ascii=False),
                    },
                }
                for call in self.tool_calls
            ]
        return message


def _merge_tool_name(accumulated: str, piece_name: str) -> str:
    """合并 ``name`` 分片，兼容「分片下发」与「每片都发完整名字」两种 provider。

    三条分支（顺序不能换）：

    1. 来片与已累积值**完全相等**：provider 每片重复下发同一个名字，跳过，
       否则会拼成 ``read_documentread_document``（Registry 查不到 → 整轮 run 失败）；
    2. 来片以已累积值为**前缀且更长**：视为「累计下发」（如 ``search_`` →
       ``search_notes``），直接替换成更完整的名字；
    3. 其余情况：按真正的字符串分片累加（如 ``search_`` + ``notes``）。

    ``arguments`` 不能套用这套逻辑，契约要求无条件累加。
    """

    if not accumulated:
        return piece_name
    if piece_name == accumulated:
        return accumulated
    if len(piece_name) > len(accumulated) and piece_name.startswith(accumulated):
        return piece_name
    return accumulated + piece_name


def _stringify_arguments(piece_arguments: Any) -> str:
    """把 ``arguments`` 分片规整成字符串。

    OpenAI 契约里它是字符串分片，但少数 provider 直接回 JSON 对象/数组；
    那种情况下必须 ``json.dumps`` 而不是 ``str()``——``str({"q": "x"})`` 得到的是
    Python repr ``{'q': 'x'}``，既不是合法 JSON 还会降级成 ``_raw``。
    与非流式路径 :func:`_parse_completion` 的处理保持一致。
    """

    if isinstance(piece_arguments, str):
        return piece_arguments
    if isinstance(piece_arguments, (dict, list)):
        return _json.dumps(piece_arguments, ensure_ascii=False)
    return str(piece_arguments)


class ToolCallBuffer:
    """流式 tool_calls 增量累加器。

    四条铁律（写错就是线上 bug）：

    1. ``arguments`` 是字符串分片，**禁止**逐片 ``json.loads``，只在 :meth:`finish` 时解析一次；
    2. ``id`` 只在首片出现，后续分片为 None，不能覆盖已有值；
    3. ``name`` 既可能分片到达，也可能每片都带完整名字，合并规则见
       :func:`_merge_tool_name`（无脑 ``+=`` 会拼重）；
    4. 并发多工具靠 ``delta.tool_calls[i].index`` 区分，不能靠列表位置
       （不同 provider 的 index 可能不连续，例如 0 和 2）。
    """

    def __init__(self) -> None:
        self._slots: dict[int, dict[str, str]] = {}

    def feed(self, piece: dict[str, Any]) -> None:
        """喂入一个 ``delta.tool_calls[]`` 分片。"""

        index = int(piece.get("index") or 0)
        slot = self._slots.setdefault(index, {"id": "", "name": "", "arguments": ""})
        # id 只在首片出现：只在为空时写入，绝不覆盖
        if piece.get("id") and not slot["id"]:
            slot["id"] = str(piece["id"])
        function = piece.get("function")
        if not isinstance(function, dict):
            return
        if function.get("name"):
            slot["name"] = _merge_tool_name(slot["name"], str(function["name"]))
        if function.get("arguments"):
            # arguments 无条件累加：契约就是字符串分片，去重会吞掉合法内容
            slot["arguments"] += _stringify_arguments(function["arguments"])

    def finish(self) -> list[ToolCall]:
        """流结束（``[DONE]`` 或 iter 结束）时调用一次，拼装出完整调用列表。"""

        calls: list[ToolCall] = []
        for index in sorted(self._slots):
            slot = self._slots[index]
            raw = slot["arguments"].strip() or "{}"
            calls.append(
                ToolCall(
                    id=slot["id"] or f"call_{index}",
                    name=slot["name"],
                    arguments=_decode_arguments(raw),
                    raw_arguments=raw,
                )
            )
        return calls

    def reset(self) -> None:
        """清空缓冲（重试前调用，避免上一轮半截参数污染结果）。"""

        self._slots.clear()

    def __bool__(self) -> bool:
        return bool(self._slots)


def _parse_completion(data: dict[str, Any]) -> LLMReply:
    """把非流式 chat/completions 响应解析成 :class:`LLMReply`。

    调用方负责把 ``KeyError`` / ``IndexError`` / ``JSONDecodeError`` 转成 LLMError。
    """

    choice = data["choices"][0]
    if not isinstance(choice, dict):
        raise KeyError("choices[0] 不是对象")
    message = choice.get("message")
    if not isinstance(message, dict):
        raise KeyError("choices[0].message 缺失或不是对象")
    content = message.get("content")
    content_text = content.strip() if isinstance(content, str) else None
    if content_text == "":
        content_text = None

    tool_calls: list[ToolCall] = []
    for index, raw_call in enumerate(message.get("tool_calls") or []):
        if not isinstance(raw_call, dict):
            continue
        function = raw_call.get("function")
        if not isinstance(function, dict):
            function = {}
        raw_arguments = function.get("arguments")
        if isinstance(raw_arguments, str):
            arguments_text = raw_arguments
        elif raw_arguments:
            # 少数 provider 直接回对象而非字符串，统一转回字符串保存
            arguments_text = _json.dumps(raw_arguments, ensure_ascii=False)
        else:
            arguments_text = ""
        tool_calls.append(
            ToolCall(
                id=str(raw_call.get("id") or f"call_{index}"),
                name=str(function.get("name") or ""),
                arguments=_decode_arguments(arguments_text),
                raw_arguments=arguments_text.strip() or "{}",
            )
        )

    usage = data.get("usage") or {}
    usage_total = int(usage.get("total_tokens") or 0) if isinstance(usage, dict) else 0
    finish_reason = choice.get("finish_reason")
    return LLMReply(
        content=content_text,
        tool_calls=tool_calls,
        usage_total=usage_total,
        finish_reason=str(finish_reason) if finish_reason else None,
    )


class LLMClient:
    """针对单个模型配置的 OpenAI 兼容 chat/completions 客户端。"""

    def __init__(self, model: LLMModelConfig, timeout: float = 120.0) -> None:
        self.model = model
        self.timeout = timeout

    @property
    def api_key(self) -> str:
        return self.model.api_key or os.getenv("LLM_API_KEY", "")

    def _endpoint(self) -> str:
        return self.model.base_url.rstrip("/") + "/chat/completions"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    def _payload(
        self,
        messages: list[dict],
        *,
        temperature: float = 0.3,
        max_tokens: int = 8000,
        response_format: dict | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: ToolChoice = None,
        stream: bool = False,
    ) -> dict[str, Any]:
        """统一构造请求体；四个方法共用，避免参数漂移。"""

        payload: dict[str, Any] = {
            "model": self.model.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        if response_format:
            payload["response_format"] = response_format
        if tools:
            payload["tools"] = tools
            # 只有真的带工具时才下发 tool_choice：部分中转 provider 对
            # 「没有 tools 却有 tool_choice」直接返回 400
            if tool_choice:
                payload["tool_choice"] = tool_choice
        if stream:
            payload["stream"] = True
        return payload

    def complete(
        self,
        messages: list[dict],
        *,
        temperature: float = 0.3,
        max_tokens: int = 8000,
        response_format: dict | None = None,
    ) -> str:
        if not self.api_key:
            raise LLMError("模型 api_key 未配置", hint="请在 Web 配置页或 .env 中填写")
        payload = self._payload(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
        )
        headers = self._headers()
        attempt = 0
        while True:
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    response = client.post(self._endpoint(), json=payload, headers=headers)
                if response.status_code >= 400:
                    if _is_retryable_status(response.status_code) and attempt < _MAX_RETRIES:
                        attempt += 1
                        _sleep_backoff(attempt)
                        continue
                    raise LLMError(
                        f"LLM 接口返回 {response.status_code}: {response.text[:200]}"
                    )
                data = response.json()
                return data["choices"][0]["message"]["content"].strip()
            except httpx.HTTPError as exc:
                if attempt < _MAX_RETRIES:
                    attempt += 1
                    _sleep_backoff(attempt)
                    continue
                raise LLMError(f"无法连接 LLM 服务: {exc}") from exc
            except (KeyError, IndexError, _json.JSONDecodeError) as exc:
                raise LLMError(f"LLM 响应格式异常: {exc}") from exc

    def complete_with_tools(
        self,
        messages: list[dict],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: ToolChoice = "auto",
        temperature: float = 0.3,
        max_tokens: int = 8000,
    ) -> LLMReply:
        """带工具的非流式补全。

        模型不支持 tools 时抛 ``LLMError(code="TOOL_UNSUPPORTED")``，调用方据此
        降级为纯文本模式（用户会配各种中转模型，这条分支必须存在）。
        """

        if not self.api_key:
            raise LLMError("模型 api_key 未配置", hint="请在 Web 配置页或 .env 中填写")
        payload = self._payload(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            tool_choice=tool_choice,
        )
        headers = self._headers()
        attempt = 0
        while True:
            try:
                with httpx.Client(timeout=self.timeout) as client:
                    response = client.post(self._endpoint(), json=payload, headers=headers)
                if response.status_code >= 400:
                    body = response.text
                    tool_unsupported = (
                        response.status_code == 400
                        and bool(tools)
                        and _looks_like_tool_unsupported(body)
                    )
                    if tool_unsupported:
                        raise LLMError(
                            f"该模型不支持工具调用: {body[:200]}",
                            hint="可在配置中换用支持 function calling 的模型",
                            code="TOOL_UNSUPPORTED",
                        )
                    if _is_retryable_status(response.status_code) and attempt < _MAX_RETRIES:
                        attempt += 1
                        _sleep_backoff(attempt)
                        continue
                    raise LLMError(f"LLM 接口返回 {response.status_code}: {body[:200]}")
                data = response.json()
                return _parse_completion(data)
            except httpx.HTTPError as exc:
                if attempt < _MAX_RETRIES:
                    attempt += 1
                    _sleep_backoff(attempt)
                    continue
                raise LLMError(f"无法连接 LLM 服务: {exc}") from exc
            except (KeyError, IndexError, _json.JSONDecodeError) as exc:
                raise LLMError(f"LLM 响应格式异常: {exc}") from exc

    def test_connection(self) -> str:
        return self.complete(
            [{"role": "user", "content": "请回复 OK"}],
            temperature=0,
            max_tokens=8,
        )

    def stream_chunks(
        self,
        messages: list[dict],
        *,
        temperature: float = 0.3,
        max_tokens: int = 8000,
        response_format: dict | None = None,
    ) -> Iterable[str]:
        """流式返回 OpenAI 兼容接口的增量文本。"""

        if not self.api_key:
            raise LLMError("模型 api_key 未配置", hint="请在 Web 配置页或 .env 中填写")
        payload = self._payload(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=response_format,
            stream=True,
        )
        headers = self._headers()
        attempt = 0
        while True:
            # 已开始向调用方吐出内容后不再重试，避免重复输出
            started = False
            try:
                with (
                    httpx.Client(timeout=self.timeout, follow_redirects=True) as client,
                    client.stream(
                        "POST", self._endpoint(), json=payload, headers=headers
                    ) as response,
                ):
                    if response.status_code >= 400:
                        body = response.read().decode("utf-8", errors="replace")
                        if _is_retryable_status(response.status_code) and attempt < _MAX_RETRIES:
                            attempt += 1
                            _sleep_backoff(attempt)
                            continue
                        raise LLMError(f"LLM 接口返回 {response.status_code}: {body[:200]}")
                    for line in response.iter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            return
                        try:
                            delta = _json.loads(data)["choices"][0]["delta"].get("content", "")
                        except (KeyError, IndexError, _json.JSONDecodeError):
                            continue
                        if delta:
                            started = True
                            yield delta
                    return
            except httpx.HTTPError as exc:
                if not started and attempt < _MAX_RETRIES:
                    attempt += 1
                    _sleep_backoff(attempt)
                    continue
                raise LLMError(f"无法连接 LLM 服务: {exc}") from exc

    def stream_with_tools(
        self,
        messages: list[dict],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: ToolChoice = "auto",
        temperature: float = 0.3,
        max_tokens: int = 8000,
    ) -> Iterator[dict[str, Any]]:
        """带工具的流式补全。

        产出的事件：

        - ``{"type": "delta", "content": str}``：文本增量，可直接推给前端；
        - ``{"type": "done", "reply": LLMReply}``：流结束，一次性给出拼装好的完整回复。

        沿用现有 ``started`` 语义：一旦收到过任何增量（文本或工具分片）就不再重试，
        避免重复输出 / 工具参数被喂两遍。``[DONE]`` 与「iter 自然结束」都会 flush 缓冲。
        """

        if not self.api_key:
            raise LLMError("模型 api_key 未配置", hint="请在 Web 配置页或 .env 中填写")
        payload = self._payload(
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
            tools=tools,
            tool_choice=tool_choice,
            stream=True,
        )
        headers = self._headers()
        attempt = 0
        while True:
            started = False
            buffer = ToolCallBuffer()
            content_parts: list[str] = []
            usage_total = 0
            finish_reason: str | None = None
            try:
                with (
                    httpx.Client(timeout=self.timeout, follow_redirects=True) as client,
                    client.stream(
                        "POST", self._endpoint(), json=payload, headers=headers
                    ) as response,
                ):
                    if response.status_code >= 400:
                        body = response.read().decode("utf-8", errors="replace")
                        tool_unsupported = (
                            response.status_code == 400
                            and bool(tools)
                            and _looks_like_tool_unsupported(body)
                        )
                        if tool_unsupported:
                            raise LLMError(
                                f"该模型不支持工具调用: {body[:200]}",
                                hint="可在配置中换用支持 function calling 的模型",
                                code="TOOL_UNSUPPORTED",
                            )
                        if _is_retryable_status(response.status_code) and attempt < _MAX_RETRIES:
                            attempt += 1
                            _sleep_backoff(attempt)
                            continue
                        raise LLMError(f"LLM 接口返回 {response.status_code}: {body[:200]}")
                    for line in response.iter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            break
                        try:
                            chunk = _json.loads(raw)
                        except _json.JSONDecodeError:
                            continue
                        if not isinstance(chunk, dict):
                            continue
                        usage = chunk.get("usage")
                        if isinstance(usage, dict) and usage.get("total_tokens"):
                            usage_total = int(usage["total_tokens"])
                        try:
                            choice = chunk["choices"][0]
                        except (KeyError, IndexError):
                            continue
                        if not isinstance(choice, dict):
                            continue
                        if choice.get("finish_reason"):
                            finish_reason = str(choice["finish_reason"])
                        delta = choice.get("delta") or {}
                        if not isinstance(delta, dict):
                            continue
                        # 工具分片先收进 buffer：arguments 是字符串分片，绝不能逐片解析
                        for piece in delta.get("tool_calls") or []:
                            if isinstance(piece, dict):
                                buffer.feed(piece)
                                started = True
                        text = delta.get("content")
                        if isinstance(text, str) and text:
                            started = True
                            content_parts.append(text)
                            yield {"type": "delta", "content": text}
                    # [DONE] 或 iter 结束都要 flush，否则会丢掉最后一个工具
                    reply = LLMReply(
                        content="".join(content_parts) or None,
                        tool_calls=buffer.finish(),
                        usage_total=usage_total,
                        finish_reason=finish_reason,
                    )
                    yield {"type": "done", "reply": reply}
                    return
            except httpx.HTTPError as exc:
                if not started and attempt < _MAX_RETRIES:
                    attempt += 1
                    _sleep_backoff(attempt)
                    continue
                raise LLMError(f"无法连接 LLM 服务: {exc}") from exc
