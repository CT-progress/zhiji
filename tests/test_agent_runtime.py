"""``AgentRuntime`` 主循环测试（T08）。

用脚本化的 :class:`FakeLLM` 驱动决策环，数据库用 ``tmp_path`` 下的真实 SQLite
（不 mock 仓储）——写操作的「确认前不落库、确认后才落库」只有在真库上才有意义。

覆盖设计 §3.4 的三个终止条件、§5.2 的挂起-确认-续跑、§5.3 的拒绝分支，以及
``max_repeat`` 拦截、工具异常兜底、取消、只读模式过滤、模型不支持 tools 的降级。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from zhiji.agent.events import ErrorCode, EventType
from zhiji.agent.runtime import AgentRuntime
from zhiji.agent.state import MAX_STEPS, AgentState
from zhiji.agent.tools import build_default_registry
from zhiji.agent.tools.base import Tool, ToolContext, ToolResult, ToolSpec
from zhiji.agent.tools.registry import ToolRegistry
from zhiji.errors import LLMError
from zhiji.knowledge import split_text
from zhiji.knowledge_embedding import EmbeddingUnavailable
from zhiji.llm.client import LLMReply, ToolCall
from zhiji.storage.db import Database
from zhiji.storage.doc_repository import DocRepository
from zhiji.storage.knowledge_repository import KnowledgeRepository
from zhiji.storage.note_repository import NoteRepository

#: 测试用文档：4 个段落，第 3 段含一个数字（用来验证「回答含数字」这类断言）
SAMPLE_DOC = (
    "## 周会纪要\n\n"
    "本周完成三件事：接入向量检索、补齐评测集、修复登录态过期问题。\n\n"
    "预算：本季度 120 万，比第二版方案上涨 15%。\n\n"
    "下周计划：补齐 RAG 评测指标，输出对比报告。"
)

#: 只读模式下应当出现的工具（顺序即注册顺序）
READ_ONLY_TOOL_NAMES = ["read_document", "list_notes", "read_note", "search_knowledge"]

#: 8 个工具的元数据表（设计 §3.5），逐行对照，改名或改审批属性会立刻挂测试
EXPECTED_TOOL_METADATA: list[tuple[str, str, bool]] = [
    ("read_document", "read", False),
    ("list_notes", "read", False),
    ("read_note", "read", False),
    ("search_knowledge", "read", False),
    ("update_document", "write", True),
    ("create_note", "write", True),
    ("create_todo", "write", True),
    ("import_note_to_knowledge", "write", True),
]


# ---- Fake LLM ----------------------------------------------------------


def _fake_stream(reply: LLMReply, chunks: int = 3) -> Iterator[dict[str, Any]]:
    """把一条完整回复切成若干片，模拟 ``stream_with_tools`` 的帧序列。

    刻意切成多片而不是一次吐完：如果 Runtime 忘了把增量转成 ``delta`` 事件，
    一次性吐完的假实现照样能让断言通过，测不出问题。
    """

    text = reply.content or ""
    if text:
        size = max(1, len(text) // chunks)
        for index in range(0, len(text), size):
            yield {"type": "delta", "content": text[index : index + size]}
    yield {"type": "done", "reply": reply}


class FakeLLM:
    """脚本化的 LLM：按预设序列吐 :class:`LLMReply`，并记录收到的 messages/tools。

    ``loop=True`` 时队列耗尽后**重复最后一个回复**——这是「模型永远要工具」的
    死循环场景，用来验证 Runtime 一定会收尾。
    """

    def __init__(
        self,
        replies: list[LLMReply] | None = None,
        *,
        loop: bool = False,
        final_text: str = "已停止调用工具，以下是最终答复：文档讲的是周会安排。",
        unsupported_first: bool = False,
    ) -> None:
        self._replies: list[LLMReply] = list(replies or [])
        self._loop = loop
        self._last: LLMReply | None = self._replies[-1] if self._replies else None
        self.final_text = final_text
        self.unsupported_first = unsupported_first
        #: 每次 ``complete_with_tools`` 收到的请求（messages 为深拷贝快照）
        self.calls: list[dict[str, Any]] = []
        #: 每次 ``complete``（降级 / 强制收尾）收到的 messages
        self.complete_calls: list[list[dict[str, Any]]] = []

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
            {
                "messages": [dict(item) for item in messages],
                "tools": tools,
                "tool_choice": tool_choice,
            }
        )
        if self.unsupported_first:
            self.unsupported_first = False
            raise LLMError("该模型不支持工具调用", code="TOOL_UNSUPPORTED")
        if self._replies:
            reply = self._replies.pop(0)
            if self._loop:
                self._last = reply
            return reply
        if self._loop and self._last is not None:
            return self._last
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
        """流式版本：复用 ``complete_with_tools`` 的脚本与记录，再切成增量帧。"""

        reply = self.complete_with_tools(
            messages,
            tools=tools,
            tool_choice=tool_choice,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        yield from _fake_stream(reply)

    def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        temperature: float = 0.3,
        max_tokens: int = 8000,
        response_format: dict[str, Any] | None = None,
    ) -> str:
        self.complete_calls.append([dict(item) for item in messages])
        return self.final_text


class BoomTool:
    """调用即抛异常的工具，用来验证 Runtime 的兜底不会让 run 崩掉。"""

    spec = ToolSpec(
        name="read_document",
        description=(
            "读取当前文档。何时用：需要正文事实时。何时不用：只是想看标题时。"
        ),
        parameters={
            "type": "object",
            "properties": {"mode": {"type": "string"}},
            "required": [],
            "additionalProperties": False,
        },
        side_effect="read",
    )

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        raise RuntimeError("数据库连接已断开")


def tool_call(name: str, arguments: dict[str, Any], *, call_id: str = "call_1") -> LLMReply:
    """构造一条「只要工具、不要文本」的模型回复。"""

    return LLMReply(
        content=None,
        tool_calls=[ToolCall(id=call_id, name=name, arguments=arguments)],
    )


# ---- fixtures ----------------------------------------------------------


@pytest.fixture()
def database(tmp_path: Path) -> Iterator[Database]:
    """真实 SQLite（文件库，走与生产一致的 PRAGMA 与事务路径）。"""

    db = Database(f"sqlite:///{(tmp_path / 'agent.db').as_posix()}")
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
    """一篇 4 段的示例文档。"""

    with database.session_scope() as session:
        row = DocRepository(session).create(title="周会纪要", content=SAMPLE_DOC)
        return row.id


# ---- 小工具 ------------------------------------------------------------


def _state(doc: str, **overrides: Any) -> AgentState:
    """一次 run 的初始状态；messages 里已经有一条用户消息（system 由 Runtime 补）。"""

    payload: dict[str, Any] = {
        "run_id": "run-test",
        "user_id": None,
        "doc_id": doc,
        "doc_title": "周会纪要",
        "draft_version": 3,
        "messages": [{"role": "user", "content": "这份文档讲了什么？"}],
    }
    payload.update(overrides)
    return AgentState(**payload)


def _ctx(doc: str, **overrides: Any) -> ToolContext:
    """直接调用工具时用的上下文。"""

    payload: dict[str, Any] = {
        "run_id": "run-test",
        "doc_id": doc,
        "doc_title": "周会纪要",
        "draft_version": 3,
    }
    payload.update(overrides)
    return ToolContext(**payload)


def _types(events: list[dict[str, Any]]) -> list[str]:
    return [str(event["type"]) for event in events]


def _seq(events: list[dict[str, Any]]) -> list[str]:
    """事件类型序列，**剔除流式的 ``delta``**。

    真流式上线后，每轮思考在 ``step`` 之前都会先吐一串 ``delta`` 增量帧，
    帧数随模型分片变化（与文本长度相关），不适合写进「精确序列」断言。
    这里只保留有语义的事件，用于和设计 §6 的链路对照。
    """

    return [str(event["type"]) for event in events if event["type"] != EventType.DELTA.value]


def _first(events: list[dict[str, Any]], type_name: str) -> dict[str, Any] | None:
    """按事件类型取第一条，避免被前置的 ``delta`` 帧打乱下标。"""

    return next((event for event in events if event["type"] == type_name), None)


def _doc_content(database: Database, doc: str) -> str:
    with database.session_scope() as session:
        row = DocRepository(session).get(doc)
        assert row is not None
        return row.content


def _note_count(database: Database) -> int:
    with database.session_scope() as session:
        return len(NoteRepository(session).list(limit=100))


def _runtime(llm: FakeLLM, registry: ToolRegistry) -> AgentRuntime:
    return AgentRuntime(lambda _model: llm, registry)


# ---- 只读链路 ----------------------------------------------------------


def test_readonly_chain_event_sequence(
    registry: ToolRegistry, doc_id: str
) -> None:
    """``[read_document] → 纯文本``：两步收尾，事件序列与设计 §6 一致。"""

    llm = FakeLLM(
        [
            LLMReply(
                content="我先读一下段落索引。",
                tool_calls=[ToolCall(id="c1", name="read_document", arguments={"mode": "outline"})],
            ),
            LLMReply(content="文档共 4 段，讲的是周会安排与下周计划。"),
        ]
    )
    state = _state(doc_id)
    events = list(_runtime(llm, registry).run(state))

    # 语义事件序列（不含流式 delta）。与设计 §6 的 ``[read_document] → 纯文本`` 两步收尾一致。
    assert _seq(events) == [
        EventType.STEP.value,
        EventType.TOOL_CALL.value,
        EventType.TOOL_RESULT.value,
        EventType.STEP.value,
        EventType.FINAL.value,
    ]
    assert state.step_no == 2
    tool_result = _first(events, EventType.TOOL_RESULT.value)
    assert tool_result is not None
    assert tool_result["ok"] is True
    assert tool_result["name"] == "read_document"
    final = _first(events, EventType.FINAL.value)
    assert final is not None
    assert final["status"] == "succeeded"
    assert "周会" in final["text"]
    # 工具结果已回灌进 messages，模型下一轮能看到
    assert any(message["role"] == "tool" for message in state.messages)
    # 只有一次工具调用，且没有挂起
    assert state.tool_calls_total == 1
    assert state.pending is None


def test_readonly_chain_streams_deltas_before_step(
    registry: ToolRegistry, doc_id: str
) -> None:
    """真流式：每轮 ``step`` 之前必须先有一串 ``delta``，且拼接结果等于该轮文本。

    这是 P0 缺口 1 的核心验收——后端边收边推，前端才能做真正的打字机，
    而不是等收到完整 ``step`` 再客户端逐字揭示。
    """

    llm = FakeLLM(
        [
            LLMReply(
                content="我先读一下段落索引。",
                tool_calls=[ToolCall(id="c1", name="read_document", arguments={"mode": "outline"})],
            ),
            LLMReply(content="文档共 4 段，讲的是周会安排与下周计划。"),
        ]
    )
    state = _state(doc_id)
    events = list(_runtime(llm, registry).run(state))

    # 至少有两轮思考，每轮一发 delta
    assert any(event["type"] == EventType.DELTA.value for event in events)

    # 把每个 step 之前的 delta 拼起来，必须等于该 step 的文本
    buffer = ""
    for event in events:
        if event["type"] == EventType.DELTA.value:
            buffer += event["text"]
        elif event["type"] == EventType.STEP.value:
            assert buffer == event["content"], "delta 拼接必须等于 step 文本"
            buffer = ""
    assert buffer == "", "最后一个 step 之后的 delta 必须有对应 step 收口"


def test_read_document_outline_reports_blocks(registry: ToolRegistry, doc_id: str) -> None:
    """outline 模式必须给出段落下标与字符区间，模型才能据此用 range。"""

    result = registry.get("read_document").invoke({"mode": "outline"}, _ctx(doc_id))  # type: ignore[union-attr]

    assert result.ok is True
    assert result.data["blocks"] == 4
    assert "#0" in result.content
    assert "#3" in result.content
    assert "字符 0-" in result.content


# ---- 写操作：挂起 ------------------------------------------------------


def _update_reply(new_text: str = "改写后的第一段。") -> LLMReply:
    return tool_call(
        "update_document",
        {"mode": "range", "block_start": 0, "block_end": 0, "new_text": new_text},
        call_id="c-write",
    )


def test_write_operation_suspends_without_touching_db(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """写工具首次调用只产出 diff 提案并挂起，正文一个字都不许变。"""

    llm = FakeLLM([_update_reply()])
    state = _state(doc_id)
    events = list(_runtime(llm, registry).run(state))
    types = _types(events)

    assert EventType.TOOL_CALL.value in types
    assert EventType.DIFF_PROPOSAL.value in types
    assert EventType.APPROVAL_REQUIRED.value in types
    assert types.index(EventType.DIFF_PROPOSAL.value) < types.index(
        EventType.APPROVAL_REQUIRED.value
    )
    assert types[-1] == EventType.APPROVAL_REQUIRED.value
    assert EventType.FINAL.value not in types, "挂起时不能产出 final"

    assert state.pending is not None
    assert state.pending.tool_name == "update_document"
    assert state.pending.proposal is not None
    assert state.pending.proposal["stats"]["changed_blocks"] >= 1
    assert state.pending.base_draft_version == 3
    assert state.pending.doc_id == doc_id

    proposal_event = next(
        event for event in events if event["type"] == EventType.DIFF_PROPOSAL.value
    )
    assert proposal_event["base_draft_version"] == 3
    assert proposal_event["blocks"]

    # 关键断言：库里正文完全没动
    assert _doc_content(database, doc_id) == SAMPLE_DOC


# ---- 写操作：确认 / 拒绝 ------------------------------------------------


def test_resume_approved_applies_change(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """``resume(approved=True)`` 后正文真正变更，并继续跑完给出 final。"""

    llm = FakeLLM([_update_reply()])
    runtime = _runtime(llm, registry)
    state = _state(doc_id)
    list(runtime.run(state))
    assert state.pending is not None

    events = list(runtime.resume(state, approved=True))
    types = _types(events)

    assert types[0] == EventType.TOOL_RESULT.value
    assert events[0]["ok"] is True
    assert types[-1] == EventType.FINAL.value
    assert state.pending is None
    assert state.last_applied is not None
    assert state.last_applied["tool"] == "update_document"

    content = _doc_content(database, doc_id)
    assert content.startswith("改写后的第一段。")
    assert "预算：本季度 120 万" in content, "选区外的段落必须逐字不变"


def test_resume_rejected_keeps_document(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """拒绝后正文不变，run 正常收尾，且给模型的指令是「问方向、别重试」。"""

    llm = FakeLLM([_update_reply()])
    runtime = _runtime(llm, registry)
    state = _state(doc_id)
    list(runtime.run(state))

    events = list(runtime.resume(state, approved=False))

    assert _doc_content(database, doc_id) == SAMPLE_DOC
    assert events[-1]["type"] == EventType.FINAL.value
    assert state.pending is None
    tool_messages = [
        message["content"] for message in state.messages if message["role"] == "tool"
    ]
    assert any("用户拒绝" in text for text in tool_messages)
    assert any("不要自动重试" in text for text in tool_messages)


def test_resume_rejected_tool_result_has_readable_reason(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """拒绝后 ``tool_result`` 必须带可读说明（QA 真机：``ok=False`` + ``error=None``）。

    前端 ``ToolTrace`` 会把 ``ok=False`` 的行整行标红并展示 ``error``；留空就是
    一条「没有理由的红行」。用户主动拒绝本来不是故障，所以要给一句人话，并用
    ``data.rejected`` 把「拒绝」和「工具失败」区分开（事件结构不变）。
    """

    llm = FakeLLM([_update_reply()])
    runtime = _runtime(llm, registry)
    state = _state(doc_id)
    list(runtime.run(state))

    events = list(runtime.resume(state, approved=False))
    results = [event for event in events if event["type"] == EventType.TOOL_RESULT.value]

    assert len(results) == 1, "拒绝只应产出一条 tool_result"
    result = results[0]
    assert result["ok"] is False
    assert result["error"], "error 不能为空，否则前端红行没有理由可显示"
    assert "拒绝" in result["error"]
    assert result["summary"] and "拒绝" in result["summary"]
    assert result["data"].get("rejected") is True
    # 拒绝仍然不许落库
    assert _doc_content(database, doc_id) == SAMPLE_DOC


def test_sequential_runs_reproduce_diff_proposal(
    registry: ToolRegistry, doc_id: str
) -> None:
    """故事 8/9「连续两轮」的可运行补验：同一文档未确认首轮提案时，第二轮仍能产出新 diff 提案。

    真机故事 8/9 的核心是两个独立 run 共享同一文档、各自都能拿到提案；这里用确定性
    FakeLLM 把「重新生成 = 重发同一 goal」压成可断言的单元路径：第一轮挂起、不确认，
    第二轮换一种改法再跑，两者都必须产出 ``diff_proposal``。文档状态透传由 apply 路径
    （``test_resume_approved_applies_change``）单独覆盖，此处只验证「重跑不死、有提案」。
    """

    # 第一轮：产出提案并挂起（不确认，模拟用户还在挑版本）
    llm1 = FakeLLM([_update_reply("改写后的第一段。")])
    runtime = _runtime(llm1, registry)
    state1 = _state(doc_id)
    events1 = list(runtime.run(state1))
    assert EventType.DIFF_PROPOSAL.value in _types(events1)
    assert state1.pending is not None
    assert state1.pending.proposal["stats"]["changed_blocks"] >= 1

    # 第二轮：同文档、同目标、换一种改法（前端「重新生成」= 重发同一 goal）
    llm2 = FakeLLM([_update_reply("换一种更克制的说法，第一段只留一句。")])
    state2 = _state(doc_id)
    events2 = list(_runtime(llm2, registry).run(state2))
    assert EventType.DIFF_PROPOSAL.value in _types(events2)
    assert state2.pending is not None
    assert state2.pending.proposal["stats"]["changed_blocks"] >= 1


def test_resume_without_pending_reports_conflict(
    registry: ToolRegistry, doc_id: str
) -> None:
    """没有 pending 时续跑必须报 ``RUN_STATE_CONFLICT``，而不是静默跑一轮。"""

    llm = FakeLLM([])
    state = _state(doc_id)
    events = list(_runtime(llm, registry).resume(state, approved=True))

    assert _types(events) == [EventType.ERROR.value]
    assert events[0]["code"] == ErrorCode.RUN_STATE_CONFLICT.value
    assert llm.calls == []


def test_multi_tool_calls_keep_protocol_valid_when_suspending(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """一轮里两个工具、第一个挂起：第二个必须补一条 tool 回复。

    ``assistant.tool_calls`` 里的每个 id 都必须有对应的 ``role="tool"`` 消息，否则续跑
    时 provider 直接 400，用户点了确认也写不进去。
    """

    reply = LLMReply(
        content=None,
        tool_calls=[
            ToolCall(
                id="c1",
                name="update_document",
                arguments={
                    "mode": "range",
                    "block_start": 0,
                    "block_end": 0,
                    "new_text": "改写后的第一段。",
                },
            ),
            ToolCall(
                id="c2",
                name="create_note",
                arguments={"title": "周会纪要", "content": "正文"},
            ),
        ],
    )
    llm = FakeLLM([reply])
    runtime = _runtime(llm, registry)
    state = _state(doc_id)

    list(runtime.run(state))
    assert state.pending is not None
    assert state.pending.tool_call_id == "c1"
    assert [
        message["tool_call_id"] for message in state.messages if message["role"] == "tool"
    ] == ["c2"], "未执行的工具也要有 tool 回复"

    events = list(runtime.resume(state, approved=True))
    assert [
        message["tool_call_id"] for message in state.messages if message["role"] == "tool"
    ] == ["c2", "c1"]
    assert events[-1]["type"] == EventType.FINAL.value


def test_create_note_suspends_then_creates(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """没有 diff 的写工具同样走审批：先预览（库里零笔记），确认后才落库。"""

    reply = tool_call(
        "create_note",
        {"title": "周会纪要", "content": "本周完成三件事……", "tags": ["会议"]},
        call_id="c-note",
    )
    llm = FakeLLM([reply])
    runtime = _runtime(llm, registry)
    state = _state(doc_id)

    events = list(runtime.run(state))
    types = _types(events)
    assert EventType.APPROVAL_REQUIRED.value in types
    assert EventType.DIFF_PROPOSAL.value not in types, "非 diff 工具不产出 diff_proposal"
    assert state.pending is not None
    assert state.pending.tool_name == "create_note"
    assert state.pending.proposal is None
    assert "将创建笔记" in state.pending.summary
    assert _note_count(database) == 0, "确认前绝不能落库"

    events = list(runtime.resume(state, approved=True))
    assert _note_count(database) == 1
    assert EventType.ARTIFACT.value in _types(events)
    assert events[-1]["type"] == EventType.FINAL.value

    with database.session_scope() as session:
        note = NoteRepository(session).list(limit=10)[0]
        assert note.title == "周会纪要"
        assert note.tags == "会议"


# ---- 终止条件 3：步数 / 死循环兜底 --------------------------------------


def test_dead_loop_is_bounded_by_max_steps(
    registry: ToolRegistry, doc_id: str
) -> None:
    """模型永远要工具时，run 必须在 MAX_STEPS 内强制收尾并产出 final。"""

    llm = FakeLLM(
        [tool_call("read_document", {"mode": "outline"}, call_id="c-loop")],
        loop=True,
    )
    state = _state(doc_id)
    events = list(_runtime(llm, registry).run(state))

    assert state.step_no <= MAX_STEPS
    assert events[-1]["type"] == EventType.FINAL.value
    assert events[-1]["status"] == "truncated"
    assert llm.complete_calls, "收尾必须走一次纯文本补全"
    assert any(
        message.get("content") == "请用已有信息给出最终答复，不要再调用工具。"
        for message in llm.complete_calls[-1]
    )


def test_repeat_call_blocked_on_third_attempt(
    registry: ToolRegistry, doc_id: str
) -> None:
    """同工具同参数第 3 次不执行，只回灌 ``REPEAT_BLOCKED`` 让模型换路子。"""

    same = tool_call("read_document", {"mode": "outline"}, call_id="c-repeat")
    llm = FakeLLM([same, same, same, LLMReply(content="好的，我直接回答。")])
    state = _state(doc_id)
    events = list(_runtime(llm, registry).run(state))

    blocked = [
        event
        for event in events
        if event["type"] == EventType.TOOL_RESULT.value
        and event["error"] == ErrorCode.REPEAT_BLOCKED.value
    ]
    assert len(blocked) == 1
    assert "第 3 次" in blocked[0]["summary"]
    # 前两次真的执行了
    assert state.tool_calls_total == 2
    assert events[-1]["type"] == EventType.FINAL.value


# ---- 工具异常 / 未知工具 -----------------------------------------------


def test_tool_exception_does_not_break_run(doc_id: str) -> None:
    """工具抛异常时 run 继续跑，异常转成 ``ok=False`` 的 tool_result。"""

    broken = ToolRegistry()
    broken.register(BoomTool())
    llm = FakeLLM(
        [
            tool_call("read_document", {"mode": "outline"}),
            LLMReply(content="读取失败了，我先说明情况。"),
        ]
    )
    state = _state(doc_id)
    events = list(_runtime(llm, broken).run(state))

    failed = [
        event
        for event in events
        if event["type"] == EventType.TOOL_RESULT.value and event["ok"] is False
    ]
    assert len(failed) == 1
    assert failed[0]["error"] == ErrorCode.TOOL_FAILED.value
    assert events[-1]["type"] == EventType.FINAL.value
    # 失败信息回灌给模型，它才有机会换路子
    assert any(
        message["role"] == "tool" and "工具执行失败" in message["content"]
        for message in state.messages
    )


def test_unknown_tool_is_reported_and_run_continues(
    registry: ToolRegistry, doc_id: str
) -> None:
    """模型点名一个不存在的工具：报 ``TOOL_UNSUPPORTED``，run 不崩。"""

    llm = FakeLLM(
        [
            tool_call("delete_document", {"doc_id": "x"}),
            LLMReply(content="我不能删除文档，M1 没有这个能力。"),
        ]
    )
    events = list(_runtime(llm, registry).run(_state(doc_id)))

    unsupported = [
        event
        for event in events
        if event["type"] == EventType.TOOL_RESULT.value
        and event["error"] == ErrorCode.TOOL_UNSUPPORTED.value
    ]
    assert len(unsupported) == 1
    assert events[-1]["type"] == EventType.FINAL.value


# ---- 取消 --------------------------------------------------------------


def test_cancel_before_first_step(registry: ToolRegistry, doc_id: str) -> None:
    """``is_cancelled`` 为真时立刻产出 ``final(status="cancelled")``，不调模型。"""

    llm = FakeLLM([LLMReply(content="不该被调用")])
    events = list(
        _runtime(llm, registry).run(_state(doc_id), is_cancelled=lambda: True)
    )

    assert _types(events) == [EventType.FINAL.value]
    assert events[0]["status"] == "cancelled"
    assert llm.calls == []
    assert llm.complete_calls == []


# ---- 只读模式过滤 ------------------------------------------------------


def test_write_tools_hidden_when_allow_write_false(
    registry: ToolRegistry, doc_id: str
) -> None:
    """``allow_write=False`` 时写工具**完全不出现**在 tools 列表里（硬约束）。"""

    llm = FakeLLM([LLMReply(content="只读模式，我只能给建议。")])
    state = _state(doc_id)
    list(_runtime(llm, registry).run(state, allow_write=False))

    names = [item["function"]["name"] for item in llm.calls[0]["tools"]]
    assert names == READ_ONLY_TOOL_NAMES
    assert "update_document" not in names
    assert state.allow_write is False


def test_write_tools_visible_when_allow_write_true(
    registry: ToolRegistry, doc_id: str
) -> None:
    """允许写时 8 个工具全部下发。"""

    llm = FakeLLM([LLMReply(content="可以动手。")])
    list(_runtime(llm, registry).run(_state(doc_id), allow_write=True))

    names = [item["function"]["name"] for item in llm.calls[0]["tools"]]
    assert names == [name for name, _side, _approval in EXPECTED_TOOL_METADATA]


def test_allow_write_none_follows_state(registry: ToolRegistry, doc_id: str) -> None:
    """不传 ``allow_write`` 时沿用 ``state.allow_write``（续跑时策略不能漂移）。"""

    llm = FakeLLM([LLMReply(content="好。")])
    state = _state(doc_id, allow_write=False)
    list(_runtime(llm, registry).run(state))

    names = [item["function"]["name"] for item in llm.calls[0]["tools"]]
    assert names == READ_ONLY_TOOL_NAMES


# ---- 模型不支持 tools 的降级 -------------------------------------------


def test_degrades_when_model_does_not_support_tools(
    registry: ToolRegistry, doc_id: str
) -> None:
    """首次 400 报 tools 不支持 → 降级为纯文本，不浪费步数也不报错。"""

    llm = FakeLLM([LLMReply(content="不该用上")], unsupported_first=True)
    state = _state(doc_id)
    events = list(_runtime(llm, registry).run(state))

    assert len(llm.calls) == 1, "降级后不应再带 tools 请求"
    assert llm.complete_calls, "降级后必须走纯文本补全"
    assert state.step_no == 1, "降级的那一步不该计入步数"
    assert events[-1]["type"] == EventType.FINAL.value
    assert any(
        message["role"] == "system" and "无法调用工具" in message["content"]
        for message in state.messages
    )


# ---- 工具元数据契约 ----------------------------------------------------


def test_tool_metadata_matches_design(registry: ToolRegistry) -> None:
    """8 个工具的 name / side_effect / requires_approval 与设计 §3.5 逐行一致。"""

    actual = [
        (tool.spec.name, tool.spec.side_effect, tool.spec.requires_approval)
        for tool in (registry.get(name) for name, _s, _a in EXPECTED_TOOL_METADATA)
        if isinstance(tool, Tool)
    ]
    assert actual == EXPECTED_TOOL_METADATA
    assert len(registry) == 8


def test_every_tool_description_states_when_to_use_and_when_not(
    registry: ToolRegistry,
) -> None:
    """描述是模型选对工具的唯一依据：必须写清「何时用 / 何时不用」。"""

    for name in registry.names():
        tool = registry.get(name)
        assert tool is not None
        description = tool.spec.description
        assert "何时用" in description, f"{name} 缺少「何时用」"
        assert "何时不用" in description, f"{name} 缺少「何时不用」"


# ---- 工具级边界：range 冲突（§13 第 6 条） ------------------------------


def test_update_document_conflicting_range_is_rejected(
    registry: ToolRegistry, doc_id: str
) -> None:
    """字符偏移与段落下标不一致时返回 ok=False，让模型重读而不是硬改。"""

    tool = registry.get("update_document")
    assert tool is not None
    result = tool.invoke(
        {
            "mode": "range",
            "block_start": 0,
            "block_end": 0,
            "start": 0,
            "end": 100,
            "new_text": "改写",
        },
        _ctx(doc_id),
    )

    assert result.ok is False
    assert "不一致" in (result.error or "")


def test_update_document_identical_proposal_is_rejected(
    registry: ToolRegistry, doc_id: str
) -> None:
    """提案与原文一模一样时返回 ok=False，不产生空 diff 卡片。"""

    tool = registry.get("update_document")
    assert tool is not None
    result = tool.invoke(
        {"mode": "append", "new_text": "   "},
        _ctx(doc_id),
    )
    assert result.ok is False


def test_update_document_falls_back_to_selection(
    registry: ToolRegistry, doc_id: str
) -> None:
    """没给 range 时用当前选区（PRD 故事 3/9 的「已选中这段」）。"""

    tool = registry.get("update_document")
    assert tool is not None
    ctx = _ctx(
        doc_id,
        selection={"start": 0, "end": 7, "text": "## 周会纪要", "block_index": 0, "block_count": 4},
    )
    result = tool.invoke({"mode": "range", "new_text": "## 周会纪要（改）"}, ctx)

    assert result.ok is True
    assert result.proposal is not None
    assert result.dedupe_key == f"update_document:{doc_id}"
    blocks = [block for block in result.proposal["blocks"] if block["kind"] != "equal"]
    assert len(blocks) == 1
    assert blocks[0]["old_text"] == "## 周会纪要"


def test_update_document_whole_flag_forces_full_diff_view(
    registry: ToolRegistry, doc_id: str
) -> None:
    """``whole=true`` → 全文 diff 视图（PRD §4.3 的第一个入口：用户说「重写全文」）。

    段落级替换默认走段落视图；只有显式置 ``whole``（或直接 ``mode="whole"``）才切
    全文，否则「按大纲重写一版更短的」会被渲染成一堆零散段落块。
    """

    tool = registry.get("update_document")
    assert tool is not None

    by_range = tool.invoke(
        {"mode": "range", "block_start": 0, "block_end": 0, "new_text": "## 周会纪要（改写）"},
        _ctx(doc_id),
    )
    assert by_range.ok is True and by_range.proposal is not None
    assert by_range.proposal["mode"] == "blocks", "段落级修改不该切全文视图"
    assert by_range.data["diff_mode"] == "blocks"

    whole = tool.invoke(
        {
            "mode": "range",
            "block_start": 0,
            "block_end": 0,
            "new_text": "## 周会纪要（改写）",
            "whole": True,
        },
        _ctx(doc_id),
    )
    assert whole.ok is True and whole.proposal is not None
    assert whole.proposal["mode"] == "full"
    assert whole.data["diff_mode"] == "full"

    as_string = tool.invoke(
        {
            "mode": "range",
            "block_start": 0,
            "block_end": 0,
            "new_text": "## 周会纪要（改写）",
            "whole": "true",
        },
        _ctx(doc_id),
    )
    assert as_string.ok is True and as_string.proposal is not None
    assert as_string.proposal["mode"] == "full", "模型把布尔写成字符串时也要认"

    by_mode = tool.invoke(
        {"mode": "whole", "new_text": "# 重写后的全文\n\n只剩一段。"}, _ctx(doc_id)
    )
    assert by_mode.ok is True and by_mode.proposal is not None
    assert by_mode.proposal["mode"] == "full", "整篇替换本身就是「重写全文」"

    # 追加是段落级新增，不能因为「文字多」被误判成全文重写
    appended = tool.invoke({"mode": "append", "new_text": "补充一句。"}, _ctx(doc_id))
    assert appended.ok is True and appended.proposal is not None
    assert appended.proposal["mode"] == "blocks"


# ---- 知识库工具：检索与幂等导入 ----------------------------------------

def _seed_knowledge(database: Database, *, name: str = "技术资料") -> tuple[str, str]:
    """建一个资料库 + 一份带切片的资料，返回 ``(library_id, document_id)``。"""

    text = "RAG 评测需要覆盖召回率、忠实度与答案相关性三个维度。"
    with database.session_scope() as session:
        repo = KnowledgeRepository(session)
        library = repo.create_library(name=name)
        document = repo.create_document(
            library_id=library.id,
            title="RAG 评测方法",
            filename="rag.md",
            mime_type="text/markdown",
            content_text=text,
            content_markdown=text,
            chunks=split_text(text),
        )
        return library.id, document.id


def test_search_knowledge_returns_snippet_and_source(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """检索命中时要给出片段摘要 + 资料标题 + 资料 id，模型才能引用出处。"""

    library_id, document_id = _seed_knowledge(database)
    tool = registry.get("search_knowledge")
    assert tool is not None
    result = tool.invoke({"query": "RAG 评测", "library_id": library_id}, _ctx(doc_id))

    assert result.ok is True
    assert result.data["total"] >= 1
    assert "RAG 评测方法" in result.content
    first = result.data["items"][0]
    assert first["document_id"] == document_id
    assert first["snippet"]


def test_search_knowledge_reports_zero_hit_honestly(
    registry: ToolRegistry,
    doc_id: str,
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没命中不是错误（``ok=True``），但必须明确让模型「别编」。"""

    _seed_knowledge(database)
    tool = registry.get("search_knowledge")
    assert tool is not None

    def embedding_unavailable(*args: Any, **kwargs: Any) -> list[list[float]]:
        raise EmbeddingUnavailable("embedding disabled for deterministic BM25 test")

    monkeypatch.setattr(
        "zhiji.storage.knowledge_repository.encode_texts", embedding_unavailable
    )
    result = tool.invoke({"query": "量子退火"}, _ctx(doc_id))

    assert result.ok is True
    assert result.data["total"] == 0
    assert "没有找到" in result.content
    assert "不要编造" in result.content


def test_import_note_to_knowledge_previews_then_is_idempotent(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """未确认时只预览；确认后落库；重复导入只更新不新增（幂等）。"""

    with database.session_scope() as session:
        repo = KnowledgeRepository(session)
        library = repo.create_library(name="技术资料")
        note = NoteRepository(session).create(
            title="向量检索入门",
            content="向量检索用近似最近邻找相似片段。\n\n评测主要看召回率。",
        )
        library_id, note_id = library.id, note.id

    tool = registry.get("import_note_to_knowledge")
    assert tool is not None
    args = {"note_id": note_id, "library_id": library_id}

    preview = tool.invoke(args, _ctx(doc_id))
    assert preview.ok is True
    assert preview.data["preview"]["chunk_count"] >= 1
    assert "等待用户确认" in preview.content
    with database.session_scope() as session:
        assert KnowledgeRepository(session).list_documents() == [], "确认前不得落库"

    applied = tool.invoke(args, _ctx(doc_id, scratchpad={"approved": True}))
    assert applied.ok is True
    assert applied.data["created"] is True
    assert applied.dedupe_key == f"import_note_to_knowledge:{note_id}:{library_id}"

    again = tool.invoke(args, _ctx(doc_id, scratchpad={"approved": True}))
    assert again.ok is True
    assert again.data["created"] is False, "同一笔记同一库重复导入必须走更新"
    assert again.data["document_id"] == applied.data["document_id"]
    with database.session_scope() as session:
        assert len(KnowledgeRepository(session).list_documents()) == 1


def test_import_note_to_knowledge_requires_library(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """缺 library_id 时不猜一个库，而是把可选库列给模型让它问用户。"""

    with database.session_scope() as session:
        note = NoteRepository(session).create(title="随手记", content="内容")
        note_id = note.id
    tool = registry.get("import_note_to_knowledge")
    assert tool is not None
    result = tool.invoke({"note_id": note_id}, _ctx(doc_id))

    assert result.ok is False
    assert "library_id" in (result.error or "")


def test_import_note_to_knowledge_accepts_library_name(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """``library_id`` 传库名也能导入（PRD 故事 2：「挂到技术分类下」）。

    工具数锁定 8 个，没有「查资料库」这一个，所以名称解析必须由这个参数自己完成；
    否则模型只能停下来问用户要 id，故事 2 直接不可达。

    同时守住幂等键口径：**用库名和用 id 必须是同一个 dedupe_key**，否则同一操作
    会被当成两次，重复预览 / 重复确认。
    """

    with database.session_scope() as session:
        library = KnowledgeRepository(session).create_library(name="技术分类")
        note = NoteRepository(session).create(
            title="向量检索入门", content="向量检索用近似最近邻找相似片段。"
        )
        library_id, note_id = library.id, note.id

    tool = registry.get("import_note_to_knowledge")
    assert tool is not None

    preview = tool.invoke({"note_id": note_id, "library_id": "技术分类"}, _ctx(doc_id))
    assert preview.ok is True, preview.error
    assert preview.data["preview"]["library_id"] == library_id
    assert preview.dedupe_key == f"import_note_to_knowledge:{note_id}:{library_id}"

    applied = tool.invoke(
        {"note_id": note_id, "library_id": "技术分类"},
        _ctx(doc_id, scratchpad={"approved": True}),
    )
    assert applied.ok is True, applied.error
    assert applied.data["created"] is True

    # 换成 id 再导一次：同一个库 → 只更新，不新增
    again = tool.invoke(
        {"note_id": note_id, "library_id": library_id},
        _ctx(doc_id, scratchpad={"approved": True}),
    )
    assert again.ok is True
    assert again.dedupe_key == preview.dedupe_key
    assert again.data["created"] is False
    assert again.data["document_id"] == applied.data["document_id"]
    with database.session_scope() as session:
        assert len(KnowledgeRepository(session).list_documents()) == 1


def test_import_note_to_knowledge_matches_library_name_loosely(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """名称匹配大小写不敏感、忽略空格，并支持包含关系。"""

    with database.session_scope() as session:
        library = KnowledgeRepository(session).create_library(name="Tech Notes")
        note = NoteRepository(session).create(title="向量检索入门", content="向量检索。")
        library_id, note_id = library.id, note.id

    tool = registry.get("import_note_to_knowledge")
    assert tool is not None

    for raw in ("technotes", "Tech  Notes", "tech"):
        result = tool.invoke(
            {"note_id": note_id, "library_id": raw},
            _ctx(doc_id, scratchpad={"approved": True}),
        )
        assert result.ok is True, f"{raw!r} 未命中：{result.error}"
        assert result.data["library_id"] == library_id


def test_import_note_to_knowledge_reports_ambiguous_library_name(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """多个库都匹配时不许自己挑一个：列出「名称 + id」让模型去问用户。"""

    with database.session_scope() as session:
        repo = KnowledgeRepository(session)
        first = repo.create_library(name="技术分类A")
        second = repo.create_library(name="技术分类B")
        note = NoteRepository(session).create(title="向量检索入门", content="向量检索。")
        note_id = note.id
        ids = (first.id, second.id)

    tool = registry.get("import_note_to_knowledge")
    assert tool is not None
    result = tool.invoke(
        {"note_id": note_id, "library_id": "技术分类"},
        _ctx(doc_id, scratchpad={"approved": True}),
    )

    assert result.ok is False
    assert "技术分类A" in (result.error or "") and "技术分类B" in (result.error or "")
    for library_id in ids:
        assert library_id in (result.error or ""), "候选必须带 id，模型才能让用户选"
    with database.session_scope() as session:
        assert KnowledgeRepository(session).list_documents() == [], "歧义时绝不能落库"


def test_import_note_to_knowledge_reports_unknown_library_name(
    registry: ToolRegistry, doc_id: str, database: Database
) -> None:
    """零命中时报「没有找到 X 对应的资料库」，并给出可用库名。"""

    _seed_knowledge(database)
    with database.session_scope() as session:
        note = NoteRepository(session).create(title="向量检索入门", content="向量检索。")
        note_id = note.id

    tool = registry.get("import_note_to_knowledge")
    assert tool is not None
    result = tool.invoke(
        {"note_id": note_id, "library_id": "运营库"},
        _ctx(doc_id, scratchpad={"approved": True}),
    )

    assert result.ok is False
    error = result.error or ""
    assert "没有找到「运营库」对应的资料库" in error
    assert "技术资料" in error, "要提示可用库名，模型才能问用户"
    with database.session_scope() as session:
        # 只有 _seed_knowledge 建的那一份，没有因为「库名对不上」而落库
        assert len(KnowledgeRepository(session).list_documents()) == 1
