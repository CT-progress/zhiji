"""M1 批次 2（T03-T08）独立 QA 验证：攻击 Runtime 与工具层的边界。

工程师的 4 个测试文件验证的是「正常路径能跑通」，本文件只做一件事：**按设计契约
硬要求逐条找反例**。覆盖的 14 类攻击：

1. 挂起时同轮还有多个 tool_calls → 协议完整性（每个 id 都要有 ``role="tool"`` 回复）；
2. 续跑后模型再要一个写工具 → 第二次仍须审批，``approved`` 不得泄漏；
3. ``state.scratchpad`` 被污染成 ``approved=True`` → 是否真的用局部副本；
4. ``max_repeat`` 边界：第 2 次放行 / 第 3 次拦截；参数只差一个空格算不算同一个；
5. token 预算耗尽 → 是否真的收尾而不是继续调工具；
6. ``max_steps`` 耗尽 → 必出 final 且协议仍然完整；
7. 工具返回 10 万字 content → 是否被 ``clip_text`` 截断；
8. ``update_document`` 的 range 越界 / 负偏移 / 反序 → 优雅失败不崩；
9. ``whole`` 模式改空文档 / 改成空字符串；
10. ``read_document(mode="full")`` 超 20000 字 → 降级 outline；
11. ``create_todo`` 批量里有一条非法 → 整体失败（原子性）；
12. ``import_note_to_knowledge`` 幂等 → 切片不翻倍；
13. 只读模式下 FakeLLM 收到的 tools 列表（写工具一个都不能在，``network`` 类要在）；
14. 取消发生在两次工具调用之间 → 协议完整性。

风格与工程师的测试文件一致：真实 SQLite（``tmp_path``）不 mock 仓储、中文 docstring、
``from __future__ import annotations`` + 类型标注。

**严格协议校验**：:class:`ScriptedLLM` 默认在每次请求前跑一遍
:func:`_protocol_gaps`，等价于真实 provider 的 400 校验——这样「续跑会不会 400」
不需要联网也能验。
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from zhiji.agent.events import ErrorCode, EventType
from zhiji.agent.prompts import LOCAL_TZ, build_agent_system_prompt
from zhiji.agent.runtime import AgentRuntime
from zhiji.agent.state import MAX_STEPS, AgentState
from zhiji.agent.tools import build_default_registry
from zhiji.agent.tools.base import (
    DOC_INLINE_LIMIT,
    TOOL_CONTENT_LIMIT,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from zhiji.agent.tools.registry import ToolRegistry
from zhiji.errors import LLMError
from zhiji.llm.client import LLMReply, ToolCall
from zhiji.storage.db import Database
from zhiji.storage.doc_repository import DocRepository
from zhiji.storage.knowledge_repository import KnowledgeRepository
from zhiji.storage.note_repository import NoteRepository, TodoRepository

#: 4 段示例文档（与工程师的测试同构，方便对照失败现象）
SAMPLE_DOC = (
    "## 周会纪要\n\n"
    "本周完成三件事：接入向量检索、补齐评测集、修复登录态过期问题。\n\n"
    "预算：本季度 120 万，比第二版方案上涨 15%。\n\n"
    "下周计划：补齐 RAG 评测指标，输出对比报告。"
)

#: 只读工具（注册顺序）
READ_TOOL_NAMES = ["read_document", "list_notes", "read_note", "search_knowledge"]
#: 写工具（``allow_write=False`` 时一个都不能出现在 tools 列表里）
WRITE_TOOL_NAMES = [
    "update_document",
    "create_note",
    "create_todo",
    "import_note_to_knowledge",
]


# ---- 协议完整性判定 ----------------------------------------------------


def _unanswered_tool_ids(messages: list[dict[str, Any]]) -> list[str]:
    """``assistant.tool_calls`` 里已经声明、但还没有 ``role="tool"`` 回复的 id。"""

    declared: list[str] = []
    answered: list[str] = []
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            for call in message.get("tool_calls") or []:
                declared.append(str(call.get("id")))
        elif role == "tool":
            answered.append(str(message.get("tool_call_id")))
    return [call_id for call_id in declared if call_id not in answered]


def _protocol_gaps(messages: list[dict[str, Any]]) -> list[str]:
    """找出 messages 里违反 OpenAI 工具调用协议的地方。

    两条规则（任一条不满足，下一轮请求就是 400）：

    1. ``assistant.tool_calls`` 里出现的每个 ``id`` 都必须有对应的 ``role="tool"`` 消息；
    2. ``role="tool"`` 消息的 ``tool_call_id`` 必须能对应上前面某条 ``assistant.tool_calls``。

    注意：挂起期间 ``pending.tool_call_id`` 暂时没有回复是**设计如此**（续跑时补上），
    所以断言挂起中的状态要用 :func:`_unanswered_tool_ids` 精确比对那一个 id。
    """

    declared: list[str] = []
    gaps: list[str] = []
    for index, message in enumerate(messages):
        role = message.get("role")
        if role == "assistant":
            for call in message.get("tool_calls") or []:
                declared.append(str(call.get("id")))
        elif role == "tool":
            call_id = str(message.get("tool_call_id"))
            if call_id not in declared:
                gaps.append(f"第 {index} 条 tool 消息的 id={call_id} 没有对应的 assistant.tool_calls")
    for call_id in _unanswered_tool_ids(messages):
        gaps.append(f"assistant.tool_calls 的 id={call_id} 没有 role=tool 回复")
    return gaps


def _tool_ids(messages: list[dict[str, Any]]) -> list[str]:
    """已回填的 ``role="tool"`` 消息 id 列表（按出现顺序）。"""

    return [str(message["tool_call_id"]) for message in messages if message["role"] == "tool"]


def _types(events: list[dict[str, Any]]) -> list[str]:
    return [str(event["type"]) for event in events]


# ---- 假模型 ------------------------------------------------------------


class ScriptedLLM:
    """按脚本吐回复的模型；``strict=True`` 时每次请求前校验协议（等价 provider 400）。

    ``complete`` 也被协议校验覆盖：强制收尾同样会把 ``state.messages`` 发给 provider，
    少一条 tool 回复照样 400。
    """

    def __init__(
        self,
        replies: list[LLMReply] | None = None,
        *,
        final_text: str = "已停止调用工具，以下是最终答复。",
        strict: bool = True,
    ) -> None:
        self._replies: list[LLMReply] = list(replies or [])
        self.final_text = final_text
        self.strict = strict
        #: 每次 ``complete_with_tools`` 的请求快照
        self.calls: list[dict[str, Any]] = []
        #: 每次 ``complete``（降级 / 强制收尾）的 messages
        self.complete_calls: list[list[dict[str, Any]]] = []

    def _check(self, messages: list[dict[str, Any]]) -> None:
        if not self.strict:
            return
        gaps = _protocol_gaps(messages)
        if gaps:
            raise LLMError("400 Bad Request: " + "；".join(gaps))

    def complete_with_tools(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = "auto",
        temperature: float = 0.3,
        max_tokens: int = 8000,
    ) -> LLMReply:
        self.calls.append(
            {"messages": [dict(item) for item in messages], "tools": tools}
        )
        self._check(messages)
        if self._replies:
            return self._replies.pop(0)
        return LLMReply(content=self.final_text)

    def stream_with_tools(
        self,
        messages: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = "auto",
        temperature: float = 0.3,
        max_tokens: int = 8000,
    ) -> Iterator[dict[str, Any]]:
        """流式版本：复用脚本与协议校验，再切成增量帧。"""

        reply = self.complete_with_tools(
            messages,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        text = reply.content or ""
        if text:
            size = max(1, len(text) // 3)
            for index in range(0, len(text), size):
                yield {"type": "delta", "content": text[index : index + size]}
        yield {"type": "done", "reply": reply}

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.3,
        max_tokens: int = 8000,
        response_format: dict[str, Any] | None = None,
    ) -> str:
        self.complete_calls.append([dict(item) for item in messages])
        self._check(messages)
        return self.final_text


def tool_call(name: str, arguments: dict[str, Any], *, call_id: str) -> LLMReply:
    """构造一条「只要工具、不要文本」的模型回复。"""

    return LLMReply(content=None, tool_calls=[ToolCall(id=call_id, name=name, arguments=arguments)])


class _HugeTool:
    """返回超长 content / 超长嵌套 data 的工具，用来验证截断真的生效。"""

    def __init__(self, chars: int, *, nested_chars: int = 0) -> None:
        self._chars = chars
        self._nested = nested_chars
        self.spec = ToolSpec(
            name="huge_output",
            description="测试用：返回超长内容。何时用：只在 QA 测试里。何时不用：生产环境不存在。",
            parameters={"type": "object", "properties": {}, "required": []},
            side_effect="read",
            max_repeat=5,
        )

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        data: dict[str, Any] = {"characters": self._chars}
        if self._nested:
            data["items"] = [{"snippet": "x" * self._nested}]
        return ToolResult.success("字" * self._chars, data=data)


class _NetworkTool:
    """``side_effect="network"`` 的工具：只读模式下**不该**被过滤掉。"""

    spec = ToolSpec(
        name="fetch_media",
        description="测试用网络工具。何时用：QA 验证过滤规则。何时不用：生产环境 M1 无此工具。",
        parameters={"type": "object", "properties": {}, "required": []},
        side_effect="network",
    )

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        return ToolResult.success("ok")


# ---- fixtures ----------------------------------------------------------


@pytest.fixture()
def database(tmp_path: Path) -> Iterator[Database]:
    """真实 SQLite 文件库（走与生产一致的 PRAGMA 与事务路径）。"""

    db = Database(f"sqlite:///{(tmp_path / 'qa.db').as_posix()}")
    db.create_all()
    try:
        yield db
    finally:
        db.dispose()


@pytest.fixture()
def registry(database: Database) -> ToolRegistry:
    """8 个业务工具的完整注册表。"""

    return build_default_registry(database.session_scope)


@pytest.fixture()
def doc_id(database: Database) -> str:
    """4 段示例文档。"""

    with database.session_scope() as session:
        return DocRepository(session).create(title="周会纪要", content=SAMPLE_DOC).id


@pytest.fixture()
def empty_doc_id(database: Database) -> str:
    """正文为空的文档。"""

    with database.session_scope() as session:
        return DocRepository(session).create(title="空白文档", content="").id


# ---- 小工具 ------------------------------------------------------------


def _state(doc: str | None, **overrides: Any) -> AgentState:
    """一次 run 的初始状态（system prompt 由 Runtime 补）。"""

    payload: dict[str, Any] = {
        "run_id": "run-qa",
        "user_id": None,
        "doc_id": doc,
        "doc_title": "周会纪要",
        "draft_version": 3,
        "messages": [{"role": "user", "content": "帮我把第一段压一压。"}],
    }
    payload.update(overrides)
    return AgentState(**payload)


def _ctx(doc: str | None, **overrides: Any) -> ToolContext:
    """直接调用工具时的上下文。"""

    payload: dict[str, Any] = {
        "run_id": "run-qa",
        "doc_id": doc,
        "doc_title": "周会纪要",
        "draft_version": 3,
    }
    payload.update(overrides)
    return ToolContext(**payload)


def _runtime(llm: ScriptedLLM, registry: ToolRegistry) -> AgentRuntime:
    return AgentRuntime(lambda _model: llm, registry)


def _doc_content(database: Database, doc: str) -> str:
    with database.session_scope() as session:
        row = DocRepository(session).get(doc)
        assert row is not None
        return row.content


def _note_count(database: Database) -> int:
    with database.session_scope() as session:
        return len(NoteRepository(session).list(limit=100))


def _todo_count(database: Database) -> int:
    with database.session_scope() as session:
        return len(TodoRepository(session).list(limit=200))


def _update_reply(new_text: str = "改写后的第一段。", *, call_id: str = "c-write") -> LLMReply:
    return tool_call(
        "update_document",
        {"mode": "range", "block_start": 0, "block_end": 0, "new_text": new_text},
        call_id=call_id,
    )


# ---- 攻击 1：挂起时同轮还有只读调用 ------------------------------------


def test_suspend_with_trailing_read_calls_keeps_protocol_valid(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """写工具挂起后，同一轮后面的只读调用也必须补 tool 回复，否则续跑直接 400。

    硬要求 7：``assistant.tool_calls`` 里每个 id 都要有对应的 ``role="tool"`` 消息。
    :class:`ScriptedLLM` 的 strict 校验会让「缺口」变成 ``LLMError``——也就是续跑时
    拿不到 final，只能拿到 error 事件。
    """

    reply = LLMReply(
        content=None,
        tool_calls=[
            ToolCall(
                id="c-write",
                name="update_document",
                arguments={
                    "mode": "range",
                    "block_start": 0,
                    "block_end": 0,
                    "new_text": "改写后的第一段。",
                },
            ),
            ToolCall(id="c-read", name="read_document", arguments={"mode": "outline"}),
            ToolCall(id="c-search", name="search_knowledge", arguments={"query": "预算"}),
        ],
    )
    llm = ScriptedLLM([reply])
    runtime = _runtime(llm, registry)
    state = _state(doc_id)

    events = list(runtime.run(state))

    assert _types(events)[-1] == EventType.APPROVAL_REQUIRED.value
    assert state.pending is not None
    assert state.pending.tool_call_id == "c-write"
    assert _unanswered_tool_ids(state.messages) == ["c-write"], (
        "挂起后除了 pending 那一个 id，其余 id 都必须有 tool 回复，否则续跑 400"
    )
    assert sorted(_tool_ids(state.messages)) == ["c-read", "c-search"], (
        "排在挂起之后的调用本轮不执行，但必须补一条 tool 回复"
    )
    assert state.tool_calls_total == 1, "未执行的只读调用不该计入工具调用总数"
    assert _doc_content(database, doc_id) == SAMPLE_DOC

    events = list(runtime.resume(state, approved=True))

    assert _types(events)[-1] == EventType.FINAL.value, (
        "续跑被协议校验拦住（等价真实 provider 400），用户点了确认也写不进去"
    )
    assert _protocol_gaps(state.messages) == []
    assert sorted(_tool_ids(state.messages)) == ["c-read", "c-search", "c-write"]


# ---- 攻击 2 / 3：approved 不得泄漏，也不得从 state 里被读出来 ----------


def test_resume_then_second_write_tool_still_requires_approval(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """确认第一个写操作后，同一 run 里第二个写工具必须重新走审批。"""

    llm = ScriptedLLM(
        [
            _update_reply(),
            tool_call(
                "create_note",
                {"title": "周会纪要", "content": "本周完成三件事……"},
                call_id="c-note",
            ),
            LLMReply(content="好的，等你确认笔记。"),
        ]
    )
    runtime = _runtime(llm, registry)
    state = _state(doc_id)

    list(runtime.run(state))
    assert state.pending is not None

    events = list(runtime.resume(state, approved=True))

    assert _types(events)[-1] == EventType.APPROVAL_REQUIRED.value, (
        "第二次写操作被免确认了：approved 从第一次续跑泄漏到了后续调用"
    )
    assert state.pending is not None
    assert state.pending.tool_call_id == "c-note"
    assert _note_count(database) == 0, "未经用户确认的笔记绝不能落库"
    assert "approved" not in state.scratchpad, "确认开关被写回了 state（等于同一 run 永久免确认）"
    assert _unanswered_tool_ids(state.messages) == ["c-note"], (
        "第二次挂起后，只有新的 pending id 允许暂时没有回复"
    )


def test_persisted_scratchpad_approval_must_not_skip_confirmation(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """``state.scratchpad`` 里残留 ``approved=True`` 时，run 必须先清掉它。

    ``state_json`` 会整份持久化（含 ``scratchpad``），续跑时从磁盘读回来。只要有任何
    一条路径把确认开关写进 state，这个 run 之后的所有写工具都会免确认——正是设计
    §3.2 第 2 条要防的事。Runtime 作为确认开关的唯一主人，应在 ``run`` 入口 strip 掉它。
    """

    llm = ScriptedLLM([_update_reply()])
    state = _state(doc_id, scratchpad={"approved": True})

    events = list(_runtime(llm, registry).run(state))

    assert EventType.APPROVAL_REQUIRED.value in _types(events), (
        "state 里残留的 approved=True 直接放行了写操作，没有任何人工确认"
    )
    assert state.pending is not None
    assert _doc_content(database, doc_id) == SAMPLE_DOC


# ---- 攻击 4：max_repeat 边界 -------------------------------------------


def test_repeat_guard_allows_second_and_blocks_third(
    registry: ToolRegistry, doc_id: str
) -> None:
    """第 2 次仍执行，第 3 次拦截（边界不能差一位）。"""

    same = tool_call("read_document", {"mode": "outline"}, call_id="c-repeat")
    llm = ScriptedLLM([same, same, same, LLMReply(content="好的，我直接回答。")])
    state = _state(doc_id)

    events = list(_runtime(llm, registry).run(state))

    blocked = [
        event
        for event in events
        if event["type"] == EventType.TOOL_RESULT.value
        and event.get("error") == ErrorCode.REPEAT_BLOCKED.value
    ]
    assert len(blocked) == 1
    assert "第 3 次" in blocked[0]["summary"]
    assert state.tool_calls_total == 2, "前两次必须真的执行"
    assert _protocol_gaps(state.messages) == []


def test_repeat_guard_treats_whitespace_variant_as_same_arguments(
    registry: ToolRegistry, doc_id: str
) -> None:
    """参数只差一个空格时，工具看到的是同一组参数（``arg_str`` 会 strip）。

    ``hash_args`` 只做 ``json.dumps`` 不归一化，模型在原地重试时随手多打一个空格
    就能绕过 ``max_repeat``，拿到完全一样的工具结果——防护形同虚设。
    """

    llm = ScriptedLLM(
        [
            tool_call("search_knowledge", {"query": "RAG 评测"}, call_id="c-1"),
            tool_call("search_knowledge", {"query": "RAG 评测"}, call_id="c-2"),
            tool_call("search_knowledge", {"query": "RAG 评测 "}, call_id="c-3"),
            LLMReply(content="好的，我直接回答。"),
        ]
    )
    state = _state(doc_id)

    events = list(_runtime(llm, registry).run(state))

    blocked = [event for event in events if event.get("error") == ErrorCode.REPEAT_BLOCKED.value]
    assert len(blocked) == 1, (
        f"多一个尾随空格就绕过了 max_repeat：实际执行了 {state.tool_calls_total} 次"
    )
    assert state.tool_calls_total == 2


# ---- 攻击 5 / 6：预算耗尽必须收尾 --------------------------------------


def _distinct_read_replies(count: int, *, usage_total: int = 0) -> list[LLMReply]:
    """每步换一组参数（避开 max_repeat），保证「模型永远要工具」。"""

    return [
        LLMReply(
            content=None,
            usage_total=usage_total,
            tool_calls=[
                ToolCall(
                    id=f"c{index}",
                    name="read_document",
                    arguments={"mode": "range", "start": index, "end": index + 1},
                )
            ],
        )
        for index in range(count)
    ]


def test_token_budget_exhaustion_stops_tool_calls(
    registry: ToolRegistry, doc_id: str
) -> None:
    """token 预算第 1 步就用尽时必须强制收尾，不能继续跑满 ``max_steps``。"""

    llm = ScriptedLLM(_distinct_read_replies(MAX_STEPS, usage_total=500))
    state = _state(doc_id, token_budget=100)

    events = list(_runtime(llm, registry).run(state))

    assert events[-1]["type"] == EventType.FINAL.value
    assert state.tool_calls_total == 1, (
        f"token 预算早已耗尽，却还执行了 {state.tool_calls_total} 次工具调用"
        f"（跑了 {state.step_no} 步、{len(llm.calls)} 轮模型请求）"
    )


def test_budget_hint_is_injected_at_most_once(
    registry: ToolRegistry, doc_id: str
) -> None:
    """预算提示只该注入一次；每步重复注入说明 ``_last_message_is`` 的判重失效了。"""

    llm = ScriptedLLM(_distinct_read_replies(MAX_STEPS, usage_total=500))
    state = _state(doc_id, token_budget=100)

    list(_runtime(llm, registry).run(state))

    hints = [
        message
        for message in state.messages
        if message.get("role") == "system" and "已达上限" in str(message.get("content"))
    ]
    assert len(hints) <= 1, f"收尾指令被重复注入 {len(hints)} 次，messages 白白膨胀"


def test_max_steps_exhaustion_always_ends_with_final(
    registry: ToolRegistry, doc_id: str
) -> None:
    """模型每步都换着参数要工具时，run 必须在 ``MAX_STEPS`` 内收尾且协议完整。"""

    replies = [
        LLMReply(
            content=None,
            tool_calls=[
                ToolCall(id=f"c{index}", name="list_notes", arguments={"q": f"关键词{index}"})
            ],
        )
        for index in range(MAX_STEPS + 3)
    ]
    llm = ScriptedLLM(replies)
    state = _state(doc_id)

    events = list(_runtime(llm, registry).run(state))

    assert state.step_no <= MAX_STEPS
    assert state.tool_calls_total == MAX_STEPS
    assert events[-1]["type"] == EventType.FINAL.value
    assert events[-1]["status"] == "truncated"
    assert llm.complete_calls, "步数耗尽必须走一次纯文本收尾"
    assert _protocol_gaps(state.messages) == []


# ---- 攻击 7：超长 content / 超长 data ----------------------------------


def test_oversized_tool_content_is_clipped_before_entering_messages(doc_id: str) -> None:
    """10 万字的工具结果不能原样灌进 messages。"""

    registry = ToolRegistry()
    registry.register(_HugeTool(TOOL_CONTENT_LIMIT * 50))
    llm = ScriptedLLM(
        [tool_call("huge_output", {}, call_id="c-big"), LLMReply(content="收到。")]
    )
    state = _state(doc_id)

    events = list(_runtime(llm, registry).run(state))

    tool_messages = [message for message in state.messages if message["role"] == "tool"]
    assert len(tool_messages) == 1
    content = str(tool_messages[0]["content"])
    assert len(content) <= TOOL_CONTENT_LIMIT + 60, f"tool 消息长度 {len(content)} 超出回灌上限"
    assert "截断" in content, "截断了却没告诉模型「你看到的不是全部」"
    result_event = next(
        event for event in events if event["type"] == EventType.TOOL_RESULT.value
    )
    assert len(result_event["summary"]) <= 200


def test_oversized_nested_data_is_clipped_in_event(doc_id: str) -> None:
    """``_public_data`` 只压顶层字符串，嵌套结构里的长字符串会撑爆 SSE 帧。

    8 个业务工具目前都很克制，但 M2 的媒体类工具会把 URL / 路径放进 ``items[]``，
    这层兜底一旦只兜顶层就等于没有。
    """

    registry = ToolRegistry()
    registry.register(_HugeTool(10, nested_chars=TOOL_CONTENT_LIMIT * 25))
    llm = ScriptedLLM(
        [tool_call("huge_output", {}, call_id="c-big"), LLMReply(content="收到。")]
    )

    events = list(_runtime(llm, registry).run(_state(doc_id)))

    result_event = next(
        event for event in events if event["type"] == EventType.TOOL_RESULT.value
    )
    payload = json.dumps(result_event["data"], ensure_ascii=False)
    assert len(payload) <= 2000, f"tool_result.data 序列化后 {len(payload)} 字，会撑爆 SSE 帧"


# ---- 攻击 8：update_document 的 range 越界 -----------------------------


@pytest.mark.parametrize(
    "args",
    [
        pytest.param({"start": 0, "end": 99999}, id="end-overflow"),
        pytest.param({"start": 50, "end": 10}, id="end-before-start"),
        pytest.param({"start": -5, "end": 10}, id="negative-start"),
        pytest.param({"start": 5, "end": 5}, id="empty-range"),
        pytest.param({"block_start": 0, "block_end": 99}, id="block-overflow"),
        pytest.param({"block_start": -1, "block_end": 0}, id="negative-block"),
        pytest.param(
            {"block_start": 0, "block_end": 0, "start": 0, "end": 99999}, id="block-vs-offset"
        ),
        pytest.param({"start": 12.0, "end": 20.0}, id="float-offsets-no-selection"),
        pytest.param({}, id="no-range-at-all"),
    ],
)
def test_update_document_rejects_bad_range_without_crashing(
    registry: ToolRegistry, doc_id: str, database: Database, args: dict[str, Any]
) -> None:
    """越界 / 反序 / 负偏移 / 缺参一律 ``ok=False``，且正文一个字都不许动。"""

    tool = registry.get("update_document")
    assert tool is not None

    result = tool.invoke({**args, "mode": "range", "new_text": "改写"}, _ctx(doc_id))

    assert result.ok is False, f"非法 range {args} 被接受了"
    assert result.error, "失败必须给出可回灌模型的原因"
    assert _doc_content(database, doc_id) == SAMPLE_DOC


def test_update_document_rejects_float_offsets_instead_of_using_selection(
    registry: ToolRegistry, doc_id: str
) -> None:
    """``start``/``end`` 不是整数时报错，**不能**静默回退到选区改错位置。

    ``arg_int`` 把 ``12.0`` 判成「未提供」，``resolve_range`` 于是走第 4 条优先级
    （回退选区）。模型想改 12-20，结果提案落在选区 0-7 上——用户点确认就改错了地方。
    模块 docstring 自己写的口径是「宁可多读一次，也不要在错的位置改写」。
    """

    tool = registry.get("update_document")
    assert tool is not None
    ctx = _ctx(
        doc_id,
        selection={
            "start": 0,
            "end": 7,
            "text": "## 周会纪要",
            "block_index": 0,
            "block_count": 4,
        },
    )

    result = tool.invoke(
        {"mode": "range", "start": 12.0, "end": 20.0, "new_text": "改写"}, ctx
    )

    assert result.ok is False, (
        "非法（非整数）偏移被静默忽略，提案落到了选区 0-7 上——模型要改的是 12-20"
    )


# ---- 攻击 9：whole / append 在空文档上 ---------------------------------


def test_update_document_whole_mode_refuses_to_blank_document(
    registry: ToolRegistry, doc_id: str
) -> None:
    """``whole`` 模式把正文改成空白串时必须拒绝（M1 没有「清空文档」这个能力）。"""

    tool = registry.get("update_document")
    assert tool is not None

    for new_text in ("", "   ", "\n\n"):
        result = tool.invoke({"mode": "whole", "new_text": new_text}, _ctx(doc_id))
        assert result.ok is False, f"whole 模式接受了空白正文 {new_text!r}"


def test_update_document_whole_and_append_on_empty_document(
    registry: ToolRegistry, empty_doc_id: str
) -> None:
    """空文档上 ``whole``/``append`` 要能正常出提案，``range`` 要优雅失败。"""

    tool = registry.get("update_document")
    assert tool is not None

    whole = tool.invoke({"mode": "whole", "new_text": "# 新正文"}, _ctx(empty_doc_id))
    assert whole.ok is True
    assert whole.proposal is not None
    assert whole.data["characters"] == len("# 新正文")

    append = tool.invoke({"mode": "append", "new_text": "第一段"}, _ctx(empty_doc_id))
    assert append.ok is True
    assert append.data["characters"] == len("第一段")

    by_range = tool.invoke(
        {"mode": "range", "block_start": 0, "block_end": 0, "new_text": "X"},
        _ctx(empty_doc_id),
    )
    assert by_range.ok is False
    assert "段落" in (by_range.error or "")


# ---- 攻击 10：read_document(full) 超长降级 -----------------------------


def test_read_document_full_degrades_over_inline_limit(
    registry: ToolRegistry, database: Database
) -> None:
    """超过 ``DOC_INLINE_LIMIT`` 时降级为 outline 并明确提示。"""

    with database.session_scope() as session:
        long_id = (
            DocRepository(session)
            .create(title="长文", content="字" * (DOC_INLINE_LIMIT + 5000))
            .id
        )

    tool = registry.get("read_document")
    assert tool is not None
    result = tool.invoke({"mode": "full"}, _ctx(long_id))

    assert result.ok is True
    assert result.data["degraded"] is True
    assert "段落索引" in result.content
    assert len(result.content) <= TOOL_CONTENT_LIMIT + 60


def test_read_document_full_truncates_medium_document_with_notice(
    registry: ToolRegistry, database: Database
) -> None:
    """2000-20000 字之间的文档走 full 时会被回灌上限截断，必须告知模型。"""

    with database.session_scope() as session:
        mid_id = DocRepository(session).create(title="中等长度", content="字" * 3000).id

    tool = registry.get("read_document")
    assert tool is not None
    result = tool.invoke({"mode": "full"}, _ctx(mid_id))

    assert result.ok is True
    assert result.data["degraded"] is False
    assert len(result.content) <= TOOL_CONTENT_LIMIT + 60
    assert "截断" in result.content


# ---- 攻击 11：create_todo 原子性 ---------------------------------------


def test_create_todo_batch_is_atomic(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """批量里有一条非法 → 整批不写（不是「写进去两条半」）。"""

    tool = registry.get("create_todo")
    assert tool is not None
    ctx = _ctx(doc_id, scratchpad={"approved": True})

    result = tool.invoke(
        {
            "items": [
                {"title": "补齐评测集"},
                {"title": "输出对比报告", "due_date": "2025-01-02"},
                {"title": "修登录态", "due_date": "下周"},
            ]
        },
        ctx,
    )

    assert result.ok is False
    assert _todo_count(database) == 0, "整批校验失败却落库了部分待办"


def test_create_todo_batch_succeeds_when_all_items_valid(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """对照组：全量合法时 3 条都落库（证明上面那条不是「永远失败」）。"""

    tool = registry.get("create_todo")
    assert tool is not None
    result = tool.invoke(
        {
            "items": [
                {"title": "补齐评测集"},
                {"title": "输出对比报告", "due_date": "2025-01-02"},
                {"title": "修登录态"},
            ]
        },
        _ctx(doc_id, scratchpad={"approved": True}),
    )

    assert result.ok is True
    assert result.data["count"] == 3
    assert _todo_count(database) == 3


# ---- 攻击 12：import_note_to_knowledge 幂等 ----------------------------


def test_import_note_to_knowledge_is_idempotent_at_chunk_level(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """连续导入两次：资料只有 1 份，切片数不翻倍。"""

    content = "向量检索用近似最近邻找相似片段。\n\n评测主要看召回率与忠实度。"
    with database.session_scope() as session:
        library_id = KnowledgeRepository(session).create_library(name="技术资料").id
        note_id = NoteRepository(session).create(title="向量检索入门", content=content).id

    tool = registry.get("import_note_to_knowledge")
    assert tool is not None
    args = {"note_id": note_id, "library_id": library_id}
    ctx = _ctx(doc_id, scratchpad={"approved": True})

    first = tool.invoke(args, ctx)
    assert first.ok is True
    assert first.data["created"] is True
    document_id = str(first.data["document_id"])
    with database.session_scope() as session:
        chunks_after_first = KnowledgeRepository(session).document_stats([document_id])[
            document_id
        ]["chunk_count"]
    assert chunks_after_first >= 1

    second = tool.invoke(args, ctx)
    assert second.ok is True
    assert second.data["created"] is False, "第二次导入又新建了一份资料"
    assert second.data["document_id"] == document_id
    with database.session_scope() as session:
        repo = KnowledgeRepository(session)
        assert len(repo.list_documents()) == 1
        chunks_after_second = repo.document_stats([document_id])[document_id]["chunk_count"]

    assert chunks_after_second == chunks_after_first, "重复导入把切片写了两遍（未先删旧切片）"


# ---- 攻击 13：只读模式的 tools 列表 ------------------------------------


def test_readonly_mode_hides_write_tools_but_keeps_network_tools(
    database: Database, doc_id: str
) -> None:
    """``allow_write=False`` 时按 ``side_effect`` 过滤，而不是按名字白名单。"""

    registry = build_default_registry(database.session_scope)
    registry.register(_NetworkTool())
    llm = ScriptedLLM([LLMReply(content="只读模式，我只能给建议。")])
    state = _state(doc_id)

    list(_runtime(llm, registry).run(state, allow_write=False))

    names = [item["function"]["name"] for item in llm.calls[0]["tools"]]
    for write_name in WRITE_TOOL_NAMES:
        assert write_name not in names, f"只读模式下写工具 {write_name} 仍出现在 tools 列表"
    assert "fetch_media" in names, "network 类工具不写用户数据，只读模式不该被过滤"
    assert names == [*READ_TOOL_NAMES, "fetch_media"]
    assert state.allow_write is False


# ---- 攻击 14：取消发生在两次工具调用之间 -------------------------------


def test_cancel_between_tool_calls_keeps_protocol_valid(
    registry: ToolRegistry, doc_id: str
) -> None:
    """取消发生在同一轮的两次工具调用之间时，剩下的 id 也必须补 tool 回复。

    硬要求 6 要求「每步都检查 ``is_cancelled``」，硬要求 7 要求「每个 id 都有 tool 回复」。
    两条同时成立才安全：直接 ``return`` 会让 ``state_json`` 里留下一组没有回复的
    ``tool_calls``，任何后续复用它发请求的地方都会 400。
    """

    reply = LLMReply(
        content=None,
        tool_calls=[
            ToolCall(id="c1", name="read_document", arguments={"mode": "outline"}),
            ToolCall(
                id="c2",
                name="read_document",
                arguments={"mode": "range", "start": 0, "end": 3},
            ),
            ToolCall(
                id="c3",
                name="read_document",
                arguments={"mode": "range", "start": 3, "end": 6},
            ),
        ],
    )
    llm = ScriptedLLM([reply])
    state = _state(doc_id)

    checks = {"n": 0}

    def cancelled() -> bool:
        """第 1 次（循环顶）放行，第 2 次（工具 c1 前）放行，之后一律取消。"""

        checks["n"] += 1
        return checks["n"] > 2

    events = list(_runtime(llm, registry).run(state, is_cancelled=cancelled))

    assert events[-1]["type"] == EventType.FINAL.value
    assert events[-1]["status"] == "cancelled"
    assert state.tool_calls_total == 1, "取消后不该继续执行工具"
    assert _protocol_gaps(state.messages) == [], (
        "取消直接 return，c2/c3 没有 role=tool 回复：state_json 里的 messages 已违反协议"
    )


# ---- 攻击 15：system prompt 里必须带「当前时间」 -----------------------
#
# 失败现象（QA 真机，PRD 故事 6）：模型正确抽出三条结论，然后停在
# 「今天是几号？我这边拿不到当前日期」，主动放弃建待办。能力不缺，缺一个事实。


def test_system_prompt_carries_current_time_and_relative_time_rule() -> None:
    """prompt 必须给出当前时间（带时区）、星期几，以及相对时间的换算规则。

    传入的是 UTC 时间，断言的是东八区结果——容器里通常是 UTC，直接渲染 UTC
    会让「明天下班前」整体偏 8 小时。
    """

    now = datetime(2025, 1, 30, 2, 15, tzinfo=UTC)  # == 北京时间 10:15
    prompt = build_agent_system_prompt(AgentState(run_id="r1"), now=now)

    assert "2025-01-30T10:15:00+08:00" in prompt
    assert "星期四" in prompt, "模型算「下周一」需要星期几"
    assert "due_date" in prompt
    assert "ISO 8601" in prompt
    assert "今天是几号" in prompt, "要明确禁止反问用户今天是几号"
    assert "明天" in prompt and "下周一" in prompt


def test_system_prompt_time_follows_injected_now() -> None:
    """时间必须是每次调用现算的，不能是模块导入时算一次（进程常驻会过期）。"""

    state = AgentState(run_id="r1")
    day_one = build_agent_system_prompt(state, now=datetime(2025, 1, 30, 9, 0, tzinfo=LOCAL_TZ))
    day_two = build_agent_system_prompt(state, now=datetime(2025, 2, 3, 9, 0, tzinfo=LOCAL_TZ))

    assert "2025-01-30" in day_one and "星期四" in day_one
    assert "2025-01-30" not in day_two
    assert "2025-02-03" in day_two and "星期一" in day_two


def test_system_prompt_default_now_is_today() -> None:
    """不传 ``now`` 时用当前时刻（老调用方签名不变）。"""

    today = datetime.now(LOCAL_TZ).date().isoformat()
    prompt = build_agent_system_prompt(AgentState(run_id="r1"))

    assert today in prompt


def test_system_prompt_regenerate_must_produce_diff_proposal() -> None:
    """「重新生成 / 换个说法」必须导向 update_document 提案，而非文字复述（s8 真实缺口）。

    真实模型在 story 8「换个更克制的说法再来一遍」时只调 read_document 后文本收尾、
    不出 diff。根因是 prompt 没把「重做/换说法」归入「必须出 diff 提案」的动作。
    这里守住这条纪律，避免回退。
    """

    state = AgentState(
        run_id="r1",
        doc_id="d1",
        selection={
            "start": 0,
            "end": 5,
            "text": "第一段。",
            "block_index": 0,
            "block_count": 4,
        },
    )
    prompt = build_agent_system_prompt(state)

    assert "重新生成" in prompt, "必须明确覆盖「重新生成」意图"
    assert "再来一遍" in prompt, "必须明确覆盖「再来一遍」意图"
    assert "update_document" in prompt, "重做仍要走 update_document 出提案"
    assert "新的" in prompt, "重做要产出「新的」提案，而不是复述"
