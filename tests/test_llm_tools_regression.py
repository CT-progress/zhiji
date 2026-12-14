"""批次 1 修复（BUG-1 / BUG-2）的回归护栏。

``tests/test_llm_tools.py`` 是 QA 的独立验证基线，断言一行未改；
这里单独放置修复时新增的用例，既不影响那份基线的用例数，也能独立运行。
"""

from __future__ import annotations

import json

import httpx
import pytest
from test_llm_tools import (
    _TOOLS,
    _client,
    _FakeStream,
    _install_post,
    _install_stream,
    _sse,
    _tool_chunk,
)

from zhiji.errors import LLMError
from zhiji.llm import client as client_module
from zhiji.llm.client import ToolCallBuffer

# --------------------------------------------------------------------------- #
# BUG-1：重复下发的 name 不能拼成 read_documentread_document
# --------------------------------------------------------------------------- #


def test_buffer_replaces_cumulative_name_piece() -> None:
    """name 分片以已累积值为前缀且更长时视为「累计下发」，直接替换而非累加。"""

    buffer = ToolCallBuffer()
    buffer.feed({"index": 0, "id": "call_a", "function": {"name": "search_"}})
    buffer.feed({"index": 0, "function": {"name": "search_notes", "arguments": "{}"}})

    assert buffer.finish()[0].name == "search_notes"


def test_buffer_still_accumulates_genuine_name_fragments() -> None:
    """真正的字符串分片（非前缀关系）仍要累加，修复不能把正常分片也吃掉。"""

    buffer = ToolCallBuffer()
    buffer.feed({"index": 0, "id": "call_a", "function": {"name": "read_"}})
    buffer.feed({"index": 0, "function": {"name": "docu"}})
    buffer.feed({"index": 0, "function": {"name": "ment", "arguments": "{}"}})

    assert buffer.finish()[0].name == "read_document"


def test_stream_with_tools_keeps_repeated_full_name_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """流式路径同一场景：每片都带完整 name，最终只能保留一份。"""

    _install_stream(
        monkeypatch,
        _FakeStream(
            [
                _tool_chunk({"index": 0, "id": "call_a", "function": {"name": "read_document"}}),
                _tool_chunk(
                    {"index": 0, "function": {"name": "read_document", "arguments": '{"id"'}}
                ),
                _tool_chunk(
                    {"index": 0, "function": {"name": "read_document", "arguments": ": 1}"}}
                ),
                _sse("[DONE]"),
            ]
        ),
    )

    events = list(_client().stream_with_tools([{"role": "user", "content": "x"}], tools=_TOOLS))
    reply = events[-1]["reply"]

    assert [call.name for call in reply.tool_calls] == ["read_document"]
    assert reply.tool_calls[0].arguments == {"id": 1}


# --------------------------------------------------------------------------- #
# 一致性：流式路径的 arguments 分片若是 JSON 对象，必须 dumps 而不是 str()
# --------------------------------------------------------------------------- #


def test_stream_with_tools_serializes_dict_arguments_piece(monkeypatch: pytest.MonkeyPatch) -> None:
    """provider 直接回 JSON 对象而非字符串分片时，与非流式路径行为一致。

    ``str({"q": "x"})`` 得到 Python repr ``{'q': 'x'}``：既不是合法 JSON，
    还会让参数降级成 ``_raw``，等于把工具参数弄丢。
    """

    _install_stream(
        monkeypatch,
        _FakeStream(
            [
                _tool_chunk(
                    {
                        "index": 0,
                        "id": "call_a",
                        "function": {"name": "search_notes", "arguments": {"q": "认知"}},
                    }
                ),
                _sse("[DONE]"),
            ]
        ),
    )

    events = list(_client().stream_with_tools([{"role": "user", "content": "x"}], tools=_TOOLS))
    call = events[-1]["reply"].tool_calls[0]

    assert call.arguments == {"q": "认知"}
    assert call.raw_arguments == '{"q": "认知"}'
    assert json.loads(call.raw_arguments) == {"q": "认知"}


def test_stream_with_tools_serializes_list_arguments_piece(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """数组形态的 arguments 分片同样要 dumps；顶层非对象按契约降级为 _raw。"""

    _install_stream(
        monkeypatch,
        _FakeStream(
            [
                _tool_chunk(
                    {
                        "index": 0,
                        "id": "call_a",
                        "function": {"name": "search_notes", "arguments": [1, 2]},
                    }
                ),
                _sse("[DONE]"),
            ]
        ),
    )

    events = list(_client().stream_with_tools([{"role": "user", "content": "x"}], tools=_TOOLS))
    call = events[-1]["reply"].tool_calls[0]

    assert call.raw_arguments == "[1, 2]"
    assert call.arguments == {"_raw": "[1, 2]"}


# --------------------------------------------------------------------------- #
# BUG-2：TOOL_UNSUPPORTED 必须双条件命中
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "body",
    [
        "tools is not supported",
        "This model does not support tools",
        "function calling is not supported for this model",
        "tools unsupported",
        "This endpoint does not support function calling",
    ],
    ids=[
        "tools-not-supported",
        "model-does-not-support",
        "function-not-supported",
        "tools-unsupported",
        "endpoint-function-calling",
    ],
)
def test_looks_like_tool_unsupported_hits_real_messages(body: str) -> None:
    """双条件判定不能收得过窄：线上真实文案必须仍然命中。"""

    assert client_module._looks_like_tool_unsupported(body) is True


@pytest.mark.parametrize(
    "body",
    [
        "Unsupported value: 'temperature' does not support 0.3 with this model.",
        "unsupported parameter: presence_penalty",
        "unsupported model gpt-9",
        "invalid api key",
        "This model does not support vision input",
    ],
    ids=["temperature", "presence-penalty", "model-name", "api-key", "vision"],
)
def test_looks_like_tool_unsupported_rejects_unrelated_400(body: str) -> None:
    """与工具无关的「不支持」类 400 一律不能判成 TOOL_UNSUPPORTED。"""

    assert client_module._looks_like_tool_unsupported(body) is False


@pytest.mark.parametrize(
    "body",
    ["unsupported model gpt-9", '{"error": {"message": "unsupported parameter: top_p"}}'],
    ids=["model-name", "top-p"],
)
def test_complete_with_tools_400_unrelated_unsupported_is_llm_failed(
    monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    """非流式：模型名/参数配错只是普通失败，不能触发永久降级为纯文本。"""

    monkeypatch.setattr(client_module, "_sleep_backoff", lambda _attempt: None)
    seen = _install_post(monkeypatch, httpx.Response(400, text=body))

    with pytest.raises(LLMError) as excinfo:
        _client().complete_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS)

    assert excinfo.value.code == "LLM_FAILED"
    assert seen["n"] == 1  # 400 不重试


@pytest.mark.parametrize(
    "body",
    [
        "unsupported model gpt-9",
        '{"error": {"message": "Unsupported value: temperature does not support 0.3"}}',
    ],
    ids=["model-name", "temperature"],
)
def test_stream_with_tools_400_unrelated_unsupported_is_llm_failed(
    monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    """流式：同一判定，不能因为别的原因触发 TOOL_UNSUPPORTED 降级。"""

    monkeypatch.setattr(client_module, "_sleep_backoff", lambda _attempt: None)
    seen = _install_stream(monkeypatch, _FakeStream([], status_code=400, body=body.encode("utf-8")))

    with pytest.raises(LLMError) as excinfo:
        list(_client().stream_with_tools([{"role": "user", "content": "x"}], tools=_TOOLS))

    assert excinfo.value.code == "LLM_FAILED"
    assert seen["n"] == 1
