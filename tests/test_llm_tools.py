"""LLM 工具调用能力测试（全部 mock，无网络）。

覆盖 T01（``complete_with_tools`` / ``LLMReply`` / ``ToolCall``）与
T02（``ToolCallBuffer`` / ``stream_with_tools``），并顺带回归 ``complete`` /
``stream_chunks`` 的请求体没有被 ``_payload()`` 抽取改变。
"""

from __future__ import annotations

import json
from typing import Any, Self

import httpx
import pytest

from zhiji.errors import LLMError
from zhiji.llm import client as client_module
from zhiji.llm.client import LLMClient, LLMReply, ToolCall, ToolCallBuffer
from zhiji.models import LLMModelConfig


def _model() -> LLMModelConfig:
    return LLMModelConfig(
        name="t",
        base_url="https://example.com/v1",
        model="m",
        api_key="sk-test",
    )


def _client() -> LLMClient:
    return LLMClient(_model())


_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_notes",
            "description": "按关键词检索笔记",
            "parameters": {
                "type": "object",
                "properties": {"q": {"type": "string"}},
                "required": ["q"],
            },
        },
    }
]


def _completion(message: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """构造一个非流式 chat/completions 响应体。"""

    payload: dict[str, Any] = {"choices": [{"message": message}]}
    payload["choices"][0].update(extra.pop("choice", {}))
    payload.update(extra)
    return payload


def _sse(obj: Any) -> str:
    """把 chunk 序列化成 SSE 行。"""

    if isinstance(obj, str):
        return f"data: {obj}"
    return "data: " + json.dumps(obj, ensure_ascii=False)


def _text_chunk(text: str) -> str:
    return _sse({"choices": [{"delta": {"content": text}}]})


def _tool_chunk(piece: dict[str, Any]) -> str:
    return _sse({"choices": [{"delta": {"tool_calls": [piece]}}]})


class _FakeStream:
    """模拟 httpx 的流式响应上下文管理器。"""

    def __init__(self, lines: list[str], status_code: int = 200, body: bytes = b"") -> None:
        self._lines = lines
        self.status_code = status_code
        self._body = body

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc) -> bool:
        return False

    def iter_lines(self) -> Any:
        return iter(self._lines)

    def read(self) -> bytes:
        return self._body


class _FailingAfterFirstLine(_FakeStream):
    def iter_lines(self) -> Any:
        yield _text_chunk("hi")
        raise httpx.ReadError("stream interrupted")


def _install_post(monkeypatch: pytest.MonkeyPatch, response: httpx.Response) -> dict[str, Any]:
    """把 httpx.Client.post 换成固定响应，并返回用于检查请求体的记录器。"""

    seen: dict[str, Any] = {}

    def fake_post(self, url, **kwargs):
        seen["url"] = url
        seen["json"] = kwargs.get("json")
        seen["headers"] = kwargs.get("headers")
        seen["n"] = int(seen.get("n", 0)) + 1
        return response

    monkeypatch.setattr(httpx.Client, "post", fake_post)
    return seen


def _install_stream(monkeypatch: pytest.MonkeyPatch, *streams: _FakeStream) -> dict[str, Any]:
    """依次返回给定的流式响应，并记录请求体。"""

    seen: dict[str, Any] = {"n": 0, "json": None}

    def fake_stream(self, method, url, **kwargs):
        seen["json"] = kwargs.get("json")
        index = min(seen["n"], len(streams) - 1)
        seen["n"] = int(seen["n"]) + 1
        return streams[index]

    monkeypatch.setattr(httpx.Client, "stream", fake_stream)
    return seen


# --------------------------------------------------------------------------- #
# T01: ToolCall / LLMReply 数据结构
# --------------------------------------------------------------------------- #


def test_tool_call_defaults() -> None:
    call = ToolCall(id="call_1", name="search_notes")
    assert call.arguments == {}
    assert call.raw_arguments == ""


def test_as_message_without_tool_calls() -> None:
    reply = LLMReply(content="你好")
    assert reply.as_message() == {"role": "assistant", "content": "你好"}


def test_as_message_empty_content_becomes_none() -> None:
    reply = LLMReply()
    assert reply.as_message() == {"role": "assistant", "content": None}
    assert reply.tool_calls == []
    assert reply.usage_total == 0
    assert reply.finish_reason is None


def test_as_message_preserves_raw_arguments_string() -> None:
    raw = '{"q": "认知偏差", "limit": 5}'
    reply = LLMReply(
        tool_calls=[
            ToolCall(
                id="call_x",
                name="search_notes",
                arguments={"q": "认知偏差", "limit": 5},
                raw_arguments=raw,
            )
        ]
    )
    message = reply.as_message()
    calls = message["tool_calls"]
    assert len(calls) == 1
    assert calls[0]["id"] == "call_x"
    assert calls[0]["type"] == "function"
    assert calls[0]["function"]["name"] == "search_notes"
    # 必须原样回填，不能重新序列化
    assert calls[0]["function"]["arguments"] == raw


def test_as_message_serializes_arguments_when_raw_missing() -> None:
    reply = LLMReply(tool_calls=[ToolCall(id="c1", name="f", arguments={"a": 1})])
    raw = reply.as_message()["tool_calls"][0]["function"]["arguments"]
    assert json.loads(raw) == {"a": 1}


# --------------------------------------------------------------------------- #
# T01: complete_with_tools（非流式）
# --------------------------------------------------------------------------- #


def test_complete_with_tools_single_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_post(
        monkeypatch,
        httpx.Response(
            200,
            json=_completion(
                {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_a",
                            "type": "function",
                            "function": {"name": "search_notes", "arguments": '{"q": "x"}'},
                        }
                    ],
                },
                choice={"finish_reason": "tool_calls"},
                usage={"total_tokens": 42},
            ),
        ),
    )

    reply = _client().complete_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS)

    assert reply.content is None
    assert reply.finish_reason == "tool_calls"
    assert reply.usage_total == 42
    assert len(reply.tool_calls) == 1
    call = reply.tool_calls[0]
    assert call.id == "call_a"
    assert call.name == "search_notes"
    assert call.arguments == {"q": "x"}
    assert call.raw_arguments == '{"q": "x"}'
    # 请求体确实带上了 tools 与 tool_choice
    assert seen["json"]["tools"] == _TOOLS
    assert seen["json"]["tool_choice"] == "auto"
    assert "stream" not in seen["json"]


def test_complete_with_tools_multiple_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_post(
        monkeypatch,
        httpx.Response(
            200,
            json=_completion(
                {
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call_a",
                            "type": "function",
                            "function": {"name": "search_notes", "arguments": '{"q": "甲"}'},
                        },
                        {
                            "id": "call_b",
                            "type": "function",
                            "function": {"name": "read_note", "arguments": '{"id": 7}'},
                        },
                    ],
                },
                usage={"total_tokens": 99},
            ),
        ),
    )

    reply = _client().complete_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS)

    assert reply.content is None
    assert [call.id for call in reply.tool_calls] == ["call_a", "call_b"]
    assert [call.name for call in reply.tool_calls] == ["search_notes", "read_note"]
    assert reply.tool_calls[0].arguments == {"q": "甲"}
    assert reply.tool_calls[1].arguments == {"id": 7}
    assert reply.usage_total == 99


def test_complete_with_tools_plain_text(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_post(
        monkeypatch,
        httpx.Response(200, json=_completion({"content": "  纯文本回答  "})),
    )

    reply = _client().complete_with_tools([{"role": "user", "content": "hi"}])

    assert reply.content == "纯文本回答"
    assert reply.tool_calls == []
    # 没带 tools 时不应下发 tools / tool_choice（部分中转会直接 400）
    assert "tools" not in seen["json"]
    assert "tool_choice" not in seen["json"]


def test_complete_with_tools_bad_arguments_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_post(
        monkeypatch,
        httpx.Response(
            200,
            json=_completion(
                {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_a",
                            "type": "function",
                            "function": {"name": "search_notes", "arguments": '{"q": '},
                        }
                    ],
                }
            ),
        ),
    )

    reply = _client().complete_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS)

    call = reply.tool_calls[0]
    assert call.arguments == {"_raw": '{"q":'}
    assert call.raw_arguments == '{"q":'
    assert call.name == "search_notes"


def test_complete_with_tools_arguments_not_object_degrades(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_post(
        monkeypatch,
        httpx.Response(
            200,
            json=_completion(
                {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_a",
                            "type": "function",
                            "function": {"name": "f", "arguments": "[1, 2]"},
                        }
                    ],
                }
            ),
        ),
    )

    reply = _client().complete_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS)

    assert reply.tool_calls[0].arguments == {"_raw": "[1, 2]"}


def test_complete_with_tools_missing_usage_and_finish_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_post(
        monkeypatch,
        httpx.Response(
            200,
            json=_completion(
                {
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_a",
                            "type": "function",
                            "function": {"name": "f", "arguments": "{}"},
                        }
                    ],
                }
            ),
        ),
    )

    reply = _client().complete_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS)

    assert reply.usage_total == 0
    assert reply.finish_reason is None


def test_complete_with_tools_400_tool_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "_sleep_backoff", lambda _attempt: None)
    seen = _install_post(
        monkeypatch,
        httpx.Response(400, text='{"error": {"message": "tools is not supported"}}'),
    )

    with pytest.raises(LLMError) as excinfo:
        _client().complete_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS)

    assert excinfo.value.code == "TOOL_UNSUPPORTED"
    assert seen["n"] == 1  # 400 不重试


def test_complete_with_tools_400_other_reason_not_marked_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "_sleep_backoff", lambda _attempt: None)
    _install_post(monkeypatch, httpx.Response(400, text="invalid api key"))

    with pytest.raises(LLMError) as excinfo:
        _client().complete_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS)

    assert excinfo.value.code == "LLM_FAILED"


def test_complete_with_tools_400_without_tools_is_not_tool_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "_sleep_backoff", lambda _attempt: None)
    _install_post(monkeypatch, httpx.Response(400, text="function calling unsupported"))

    with pytest.raises(LLMError) as excinfo:
        _client().complete_with_tools([{"role": "user", "content": "hi"}])

    # 请求本来就没带 tools，不能误判成 TOOL_UNSUPPORTED
    assert excinfo.value.code == "LLM_FAILED"


def test_complete_with_tools_retries_5xx(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "_sleep_backoff", lambda _attempt: None)
    responses = [
        httpx.Response(503, text="busy"),
        httpx.Response(200, json=_completion({"content": "ok"})),
    ]
    calls = {"n": 0}

    def fake_post(self, url, **kwargs):
        calls["n"] += 1
        return responses[min(calls["n"] - 1, 1)]

    monkeypatch.setattr(httpx.Client, "post", fake_post)

    reply = _client().complete_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS)

    assert reply.content == "ok"
    assert calls["n"] == 2


def test_complete_with_tools_raises_on_malformed_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_post(monkeypatch, httpx.Response(200, json={"unexpected": True}))

    with pytest.raises(LLMError):
        _client().complete_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS)


def test_complete_with_tools_raises_when_message_is_not_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_post(monkeypatch, httpx.Response(200, json={"choices": [{"message": "oops"}]}))

    with pytest.raises(LLMError):
        _client().complete_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS)


def test_buffer_ignores_non_dict_function_piece() -> None:
    buffer = ToolCallBuffer()
    buffer.feed({"index": 0, "id": "call_a", "function": {"name": "f", "arguments": "{}"}})
    buffer.feed({"index": 0, "function": "garbage"})

    call = buffer.finish()[0]

    assert call.name == "f"
    assert call.arguments == {}


# --------------------------------------------------------------------------- #
# T02: ToolCallBuffer 单元测试
# --------------------------------------------------------------------------- #


def test_buffer_accumulates_argument_fragments() -> None:
    buffer = ToolCallBuffer()
    buffer.feed({"index": 0, "id": "call_a", "function": {"name": "f", "arguments": '{"q"'}})
    buffer.feed({"index": 0, "function": {"arguments": ': "认知"'}})
    buffer.feed({"index": 0, "function": {"arguments": "}"}})

    calls = buffer.finish()

    assert len(calls) == 1
    assert calls[0].arguments == {"q": "认知"}
    assert calls[0].raw_arguments == '{"q": "认知"}'


def test_buffer_keeps_concurrent_indexes_apart() -> None:
    buffer = ToolCallBuffer()
    # index 不连续（0 与 2），且分片交错到达
    buffer.feed({"index": 0, "id": "call_a", "function": {"name": "first", "arguments": '{"a"'}})
    buffer.feed({"index": 2, "id": "call_b", "function": {"name": "second", "arguments": '{"b"'}})
    buffer.feed({"index": 0, "function": {"arguments": ": 1}"}})
    buffer.feed({"index": 2, "function": {"arguments": ": 2}"}})

    calls = buffer.finish()

    assert [call.id for call in calls] == ["call_a", "call_b"]
    assert [call.name for call in calls] == ["first", "second"]
    assert calls[0].arguments == {"a": 1}
    assert calls[1].arguments == {"b": 2}


def test_buffer_accumulates_name_fragments() -> None:
    buffer = ToolCallBuffer()
    buffer.feed({"index": 0, "id": "call_a", "function": {"name": "search_"}})
    buffer.feed({"index": 0, "function": {"name": "notes", "arguments": "{}"}})

    calls = buffer.finish()

    assert calls[0].name == "search_notes"


def test_buffer_keeps_id_from_first_piece_only() -> None:
    buffer = ToolCallBuffer()
    buffer.feed({"index": 0, "id": "call_a", "function": {"name": "f", "arguments": "{"}})
    buffer.feed({"index": 0, "id": None, "function": {"arguments": "}"}})
    buffer.feed({"index": 0, "function": {"arguments": ""}})

    assert buffer.finish()[0].id == "call_a"


def test_buffer_degrades_broken_arguments() -> None:
    buffer = ToolCallBuffer()
    buffer.feed({"index": 0, "id": "call_a", "function": {"name": "f", "arguments": '{"q": '}})

    call = buffer.finish()[0]

    assert call.arguments == {"_raw": '{"q":'}
    assert call.raw_arguments == '{"q":'


def test_buffer_handles_missing_arguments_and_id() -> None:
    buffer = ToolCallBuffer()
    buffer.feed({"index": 0, "function": {"name": "f"}})

    call = buffer.finish()[0]

    assert call.arguments == {}
    assert call.raw_arguments == "{}"
    assert call.id == "call_0"


def test_buffer_reset_clears_state() -> None:
    buffer = ToolCallBuffer()
    buffer.feed({"index": 0, "id": "call_a", "function": {"name": "f", "arguments": "{}"}})
    assert bool(buffer) is True

    buffer.reset()

    assert bool(buffer) is False
    assert buffer.finish() == []


# --------------------------------------------------------------------------- #
# T02: stream_with_tools（流式）
# --------------------------------------------------------------------------- #


def test_stream_with_tools_text_deltas_then_done(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_stream(
        monkeypatch,
        _FakeStream([_text_chunk("你"), _text_chunk("好"), _sse("[DONE]")]),
    )

    events = list(_client().stream_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS))

    assert events[0] == {"type": "delta", "content": "你"}
    assert events[1] == {"type": "delta", "content": "好"}
    assert events[-1]["type"] == "done"
    reply = events[-1]["reply"]
    assert isinstance(reply, LLMReply)
    assert reply.content == "你好"
    assert reply.tool_calls == []
    assert seen["json"]["stream"] is True
    assert seen["json"]["tools"] == _TOOLS


def test_stream_with_tools_accumulates_argument_fragments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    full = {"q": "认知偏差", "limit": 5}
    text = json.dumps(full, ensure_ascii=False)
    _install_stream(
        monkeypatch,
        _FakeStream(
            [
                _tool_chunk({"index": 0, "id": "call_a", "function": {"name": "search_notes"}}),
                _tool_chunk({"index": 0, "function": {"arguments": text[:6]}}),
                _tool_chunk({"index": 0, "function": {"arguments": text[6:16]}}),
                _tool_chunk({"index": 0, "function": {"arguments": text[16:]}}),
                _sse("[DONE]"),
            ]
        ),
    )

    events = list(_client().stream_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS))

    reply = events[-1]["reply"]
    assert len(reply.tool_calls) == 1
    assert reply.tool_calls[0].arguments == full
    assert reply.tool_calls[0].name == "search_notes"
    assert reply.tool_calls[0].id == "call_a"
    assert reply.content is None


def test_stream_with_tools_keeps_concurrent_indexes_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_stream(
        monkeypatch,
        _FakeStream(
            [
                _tool_chunk({"index": 0, "id": "call_a", "function": {"name": "first"}}),
                _tool_chunk({"index": 2, "id": "call_b", "function": {"name": "second"}}),
                _tool_chunk({"index": 0, "function": {"arguments": '{"a": 1}'}}),
                _tool_chunk({"index": 2, "function": {"arguments": '{"b": 2}'}}),
                _sse("[DONE]"),
            ]
        ),
    )

    events = list(_client().stream_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS))

    calls = events[-1]["reply"].tool_calls
    assert [call.id for call in calls] == ["call_a", "call_b"]
    assert [call.name for call in calls] == ["first", "second"]
    assert calls[0].arguments == {"a": 1}
    assert calls[1].arguments == {"b": 2}


def test_stream_with_tools_accumulates_name_fragments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_stream(
        monkeypatch,
        _FakeStream(
            [
                _tool_chunk({"index": 0, "id": "call_a", "function": {"name": "search_"}}),
                _tool_chunk({"index": 0, "function": {"name": "notes", "arguments": "{}"}}),
                _sse("[DONE]"),
            ]
        ),
    )

    events = list(_client().stream_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS))

    assert events[-1]["reply"].tool_calls[0].name == "search_notes"


def test_stream_with_tools_id_only_in_first_piece(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_stream(
        monkeypatch,
        _FakeStream(
            [
                _tool_chunk({"index": 0, "id": "call_a", "function": {"name": "f", "arguments": "{"}}),
                _tool_chunk({"index": 0, "function": {"arguments": '"k": 1}'}}),
                _sse("[DONE]"),
            ]
        ),
    )

    events = list(_client().stream_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS))

    call = events[-1]["reply"].tool_calls[0]
    assert call.id == "call_a"
    assert call.arguments == {"k": 1}


def test_stream_with_tools_flushes_without_done_sentinel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 有些 provider 直接断流，不发 [DONE]；最后一个工具不能丢
    _install_stream(
        monkeypatch,
        _FakeStream(
            [
                _text_chunk("答"),
                _tool_chunk({"index": 0, "id": "call_a", "function": {"name": "f", "arguments": "{}"}}),
            ]
        ),
    )

    events = list(_client().stream_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS))

    assert events[0] == {"type": "delta", "content": "答"}
    assert events[-1]["type"] == "done"
    reply = events[-1]["reply"]
    assert reply.content == "答"
    assert len(reply.tool_calls) == 1
    assert reply.tool_calls[0].id == "call_a"


def test_stream_with_tools_degrades_broken_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_stream(
        monkeypatch,
        _FakeStream(
            [
                _tool_chunk({"index": 0, "id": "call_a", "function": {"name": "f", "arguments": '{"q": '}}),
                _sse("[DONE]"),
            ]
        ),
    )

    events = list(_client().stream_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS))

    assert events[-1]["reply"].tool_calls[0].arguments == {"_raw": '{"q":'}


def test_stream_with_tools_reads_usage_and_finish_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_stream(
        monkeypatch,
        _FakeStream(
            [
                _text_chunk("hi"),
                _sse(
                    {
                        "choices": [{"delta": {}, "finish_reason": "stop"}],
                        "usage": {"total_tokens": 17},
                    }
                ),
                _sse("[DONE]"),
            ]
        ),
    )

    events = list(_client().stream_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS))

    reply = events[-1]["reply"]
    assert reply.usage_total == 17
    assert reply.finish_reason == "stop"


def test_stream_with_tools_ignores_malformed_events(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_stream(
        monkeypatch,
        _FakeStream(
            [
                "event: ping",
                "data: not-json",
                'data: {"choices": []}',
                _text_chunk("ok"),
                _sse("[DONE]"),
            ]
        ),
    )

    events = list(_client().stream_with_tools([{"role": "user", "content": "hi"}], tools=_TOOLS))

    assert [event for event in events if event["type"] == "delta"] == [
        {"type": "delta", "content": "ok"}
    ]
    assert events[-1]["reply"].content == "ok"


def test_stream_with_tools_retries_before_first_delta(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "_sleep_backoff", lambda _attempt: None)
    attempts = {"n": 0}

    def fake_stream(self, method, url, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ConnectError("boom")
        return _FakeStream([_text_chunk("hi"), _sse("[DONE]")])

    monkeypatch.setattr(httpx.Client, "stream", fake_stream)

    events = list(_client().stream_with_tools([{"role": "user", "content": "x"}], tools=_TOOLS))

    assert events[0] == {"type": "delta", "content": "hi"}
    assert events[-1]["reply"].content == "hi"
    assert attempts["n"] == 2


def test_stream_with_tools_does_not_retry_after_first_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client_module, "_sleep_backoff", lambda _attempt: None)
    calls = {"n": 0}

    def fake_stream(self, method, url, **kwargs):
        calls["n"] += 1
        return _FailingAfterFirstLine([])

    monkeypatch.setattr(httpx.Client, "stream", fake_stream)

    stream = _client().stream_with_tools([{"role": "user", "content": "x"}], tools=_TOOLS)
    assert next(stream) == {"type": "delta", "content": "hi"}
    with pytest.raises(LLMError):
        next(stream)
    assert calls["n"] == 1


def test_stream_with_tools_gives_up_after_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "_sleep_backoff", lambda _attempt: None)

    def fake_stream(self, method, url, **kwargs):
        raise httpx.ConnectError("boom")

    monkeypatch.setattr(httpx.Client, "stream", fake_stream)

    with pytest.raises(LLMError):
        list(_client().stream_with_tools([{"role": "user", "content": "x"}], tools=_TOOLS))


def test_stream_with_tools_400_tool_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "_sleep_backoff", lambda _attempt: None)
    seen = _install_stream(
        monkeypatch,
        _FakeStream([], status_code=400, body=b'{"error": "tools unsupported"}'),
    )

    with pytest.raises(LLMError) as excinfo:
        list(_client().stream_with_tools([{"role": "user", "content": "x"}], tools=_TOOLS))

    assert excinfo.value.code == "TOOL_UNSUPPORTED"
    assert seen["n"] == 1


def test_stream_with_tools_missing_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    model = LLMModelConfig(name="t", base_url="https://example.com/v1", model="m", api_key="")
    with pytest.raises(LLMError):
        list(LLMClient(model).stream_with_tools([{"role": "user", "content": "x"}]))


# --------------------------------------------------------------------------- #
# 回归：complete / stream_chunks 的对外行为未被 _payload() 抽取改变
# --------------------------------------------------------------------------- #


def test_complete_payload_shape_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_post(monkeypatch, httpx.Response(200, json=_completion({"content": "ok"})))

    assert _client().complete([{"role": "user", "content": "hi"}]) == "ok"

    payload = seen["json"]
    assert payload == {
        "model": "m",
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.3,
        "max_tokens": 8000,
    }
    assert "stream" not in payload
    assert "tools" not in payload
    assert seen["url"] == "https://example.com/v1/chat/completions"


def test_complete_passes_response_format(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_post(monkeypatch, httpx.Response(200, json=_completion({"content": "ok"})))

    _client().complete(
        [{"role": "user", "content": "hi"}],
        temperature=0,
        max_tokens=16,
        response_format={"type": "json_object"},
    )

    payload = seen["json"]
    assert payload["temperature"] == 0
    assert payload["max_tokens"] == 16
    assert payload["response_format"] == {"type": "json_object"}


def test_stream_chunks_payload_shape_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_stream(
        monkeypatch,
        _FakeStream([_text_chunk("hi"), _sse("[DONE]")]),
    )

    assert list(_client().stream_chunks([{"role": "user", "content": "x"}])) == ["hi"]

    payload = seen["json"]
    assert payload["stream"] is True
    assert payload["model"] == "m"
    assert "tools" not in payload
    assert "tool_choice" not in payload


def test_complete_retries_429(monkeypatch: pytest.MonkeyPatch) -> None:
    """既有 429 重试语义必须保持。"""

    monkeypatch.setattr(client_module, "_sleep_backoff", lambda _attempt: None)
    calls = {"n": 0}

    def fake_post(self, url, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="rate limited")
        return httpx.Response(200, json=_completion({"content": "ok"}))

    monkeypatch.setattr(httpx.Client, "post", fake_post)

    assert _client().complete([{"role": "user", "content": "hi"}]) == "ok"
    assert calls["n"] == 2
