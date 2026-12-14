"""``AgentState`` / SSE 事件协议 / system prompt 测试（T07）。

覆盖：状态 JSON 往返等价（含 ``pending`` 非空）、``EventType`` 11 个常量与 §6
表格一致、事件构造器字段名与截断、prompt 的选区/只读分支。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from zhiji.agent.diff import build_diff
from zhiji.agent.events import (
    ARGS_PREVIEW_LIMIT,
    SUMMARY_LIMIT,
    ErrorCode,
    EventType,
    approval_required_event,
    args_preview,
    artifact_event,
    delta_event,
    diff_proposal_event,
    done_event,
    error_event,
    final_event,
    run_start_event,
    step_event,
    tool_call_event,
    tool_result_event,
)
from zhiji.agent.prompts import build_agent_system_prompt
from zhiji.agent.state import (
    MAX_STEPS,
    TOKEN_BUDGET,
    AgentState,
    PendingApproval,
    SelectionSnapshot,
)


def _pending() -> PendingApproval:
    return PendingApproval(
        tool_call_id="call_2",
        tool_name="update_document",
        args={"mode": "range", "range": {"start": 1240, "end": 1386}},
        summary="改第 7 段，+38 / −52 字",
        proposal=build_diff("旧的第七段", "新的第七段"),
        doc_id="doc_8f2c1a",
        base_draft_version=17,
        created_at=datetime(2025, 1, 1, 12, 0, tzinfo=UTC),
    )


# ---- AgentState --------------------------------------------------------


def test_agent_state_defaults() -> None:
    state = AgentState(run_id="r1")
    assert state.max_steps == MAX_STEPS == 8
    assert state.token_budget == TOKEN_BUDGET == 60_000
    assert state.step_no == 0
    assert state.tool_calls_total == 0
    assert state.tokens_used == 0
    assert state.allow_write is True
    assert state.pending is None
    assert state.messages == []
    assert state.scratchpad == {}
    assert state.doc_id is None
    assert state.doc_title == ""
    assert state.draft_version == 0


def test_agent_state_roundtrip_without_pending() -> None:
    state = AgentState(
        run_id="r1",
        user_id="u1",
        conversation_id="c1",
        doc_id="d1",
        doc_title="Q3 增长计划",
        draft_version=17,
        selection=SelectionSnapshot(
            start=10, end=42, text="选中的一段", block_index=3, block_count=9
        ),
        scope_hint="selection",
        messages=[{"role": "user", "content": "把这段改短"}],
        step_no=2,
        tool_calls_total=1,
        tokens_used=1234,
    )
    restored = AgentState.model_validate_json(state.model_dump_json())
    assert restored == state


def test_agent_state_roundtrip_with_pending() -> None:
    state = AgentState(run_id="r1", doc_id="d1", draft_version=17, pending=_pending())
    payload = state.model_dump_json()
    restored = AgentState.model_validate_json(payload)

    assert restored == state
    assert restored.pending is not None
    assert restored.pending.tool_name == "update_document"
    assert restored.pending.proposal == build_diff("旧的第七段", "新的第七段")
    assert restored.pending.created_at == datetime(2025, 1, 1, 12, 0, tzinfo=UTC)
    # 落库前要能进 JSON（state_json 是文本列）
    assert json.loads(payload)["pending"]["base_draft_version"] == 17


def test_agent_state_helpers() -> None:
    state = AgentState(run_id="r1", step_no=8, tokens_used=60_000)
    assert state.steps_exhausted() is True
    assert state.token_budget_exhausted() is True
    assert state.waiting_approval is False

    waiting = AgentState(run_id="r2", pending=_pending())
    assert waiting.waiting_approval is True
    assert AgentState(run_id="r3", step_no=7).steps_exhausted() is False


def test_agent_state_has_selection() -> None:
    assert AgentState(run_id="r1").has_selection() is False
    blank = AgentState(run_id="r1", selection=SelectionSnapshot(text="   "))
    assert blank.has_selection() is False
    picked = AgentState(run_id="r1", selection=SelectionSnapshot(text="一段话"))
    assert picked.has_selection() is True


# ---- EventType / ErrorCode ---------------------------------------------


def test_event_type_matches_design_table() -> None:
    expected = {
        "run_start",
        "step",
        "delta",
        "tool_call",
        "tool_result",
        "diff_proposal",
        "approval_required",
        "artifact",
        "final",
        "error",
        "done",
    }
    assert {member.value for member in EventType} == expected
    assert len(EventType) == 11


def test_error_codes_match_design_table() -> None:
    expected = {
        "LLM_FAILED",
        "TOOL_UNSUPPORTED",
        "TOOL_TIMEOUT",
        "TOOL_FAILED",
        "MAX_STEPS",
        "TOKEN_BUDGET",
        "REPEAT_BLOCKED",
        "APPROVAL_EXPIRED",
        "RUN_NOT_FOUND",
        "RUN_STATE_CONFLICT",
    }
    assert {member.value for member in ErrorCode} == expected


# ---- 事件构造器 --------------------------------------------------------


def test_run_start_and_step_events() -> None:
    start = run_start_event("r1", "gpt-4o-mini", doc_id="d1", draft_version=17, max_steps=8)
    assert start == {
        "type": "run_start",
        "run_id": "r1",
        "model": "gpt-4o-mini",
        "doc_id": "d1",
        "draft_version": 17,
        "max_steps": 8,
    }
    assert step_event(1, "我先看一下选区。") == {
        "type": "step",
        "step_no": 1,
        "kind": "llm",
        "content": "我先看一下选区。",
    }
    assert delta_event("增量") == {"type": "delta", "text": "增量"}


def test_tool_call_event_truncates_args_preview() -> None:
    event = tool_call_event(1, "call_1", "read_document", {"mode": "full", "pad": "x" * 400})
    assert event["type"] == "tool_call"
    assert event["call_id"] == "call_1"
    assert event["name"] == "read_document"
    assert len(event["args_preview"]) <= ARGS_PREVIEW_LIMIT
    assert event["args_preview"].endswith("…")


def test_args_preview_keeps_short_args_intact() -> None:
    assert args_preview({"mode": "range"}) == '{"mode": "range"}'


def test_tool_result_event_fields() -> None:
    ok_event = tool_result_event(
        "call_1",
        "read_document",
        True,
        content="第 7 段 146 字",
        data={"chars": 146},
        latency_ms=18,
    )
    assert ok_event["type"] == "tool_result"
    assert ok_event["ok"] is True
    assert ok_event["summary"] == "第 7 段 146 字"
    assert ok_event["data"] == {"chars": 146}
    assert ok_event["latency_ms"] == 18
    assert ok_event["error"] is None

    failed = tool_result_event("call_2", "read_document", False, error="文档不存在")
    assert failed["ok"] is False
    assert failed["summary"] == "文档不存在"
    assert failed["error"] == "文档不存在"


def test_tool_result_summary_truncated_and_flattened() -> None:
    event = tool_result_event("c", "search_notes", True, content="行\n\n内容  " + "字" * 500)
    assert len(event["summary"]) <= SUMMARY_LIMIT
    assert "\n" not in event["summary"]


def test_diff_proposal_event_flattens_build_diff() -> None:
    diff = build_diff("第一段\n\n旧的第二段", "第一段\n\n新的第二段")
    event = diff_proposal_event("call_2", "doc_1", 17, diff)
    assert event["type"] == "diff_proposal"
    assert event["call_id"] == "call_2"
    assert event["doc_id"] == "doc_1"
    assert event["base_draft_version"] == 17
    assert event["mode"] == "blocks"
    assert event["blocks"] == diff["blocks"]
    assert event["stats"] == diff["stats"]


def test_approval_required_event_from_model_and_dict() -> None:
    pending = _pending()
    from_model = approval_required_event("r1", pending)
    assert from_model == {
        "type": "approval_required",
        "run_id": "r1",
        "pending": {
            "tool_name": "update_document",
            "summary": "改第 7 段，+38 / −52 字",
            "base_draft_version": 17,
        },
    }
    from_dict = approval_required_event("r1", pending.model_dump(mode="json"))
    assert from_dict == from_model


def test_artifact_final_error_done_events() -> None:
    artifact = artifact_event("note", [{"id": "n1", "title": "周报", "hint": "新建"}])
    assert artifact == {
        "type": "artifact",
        "kind": "note",
        "items": [{"id": "n1", "title": "周报", "hint": "新建"}],
    }

    final = final_event("r1", "改法如下", status="truncated")
    assert final == {"type": "final", "status": "truncated", "text": "改法如下", "run_id": "r1"}
    assert final_event("r1", "ok")["status"] == "succeeded"

    error = error_event(ErrorCode.TOOL_TIMEOUT, "工具超时", retryable=True)
    assert error == {
        "type": "error",
        "code": "TOOL_TIMEOUT",
        "message": "工具超时",
        "retryable": True,
    }
    # 裸字符串错误码也接受（HttpError 的 code 就是 str）
    assert error_event("LLM_FAILED", "模型挂了")["code"] == "LLM_FAILED"

    assert done_event("r1") == {"type": "done", "run_id": "r1"}


def test_all_events_are_json_serializable() -> None:
    events = [
        run_start_event("r1", "m"),
        step_event(1, "x"),
        delta_event("x"),
        tool_call_event(1, "c", "read_document", {"mode": "full"}),
        tool_result_event("c", "read_document", True, content="ok"),
        diff_proposal_event("c", "d", 0, build_diff("a", "b")),
        approval_required_event("r1", _pending()),
        artifact_event("todo", [{"id": "t1", "title": "写周报", "hint": "明天"}]),
        final_event("r1", "x"),
        error_event(ErrorCode.MAX_STEPS, "步数用尽"),
        done_event("r1"),
    ]
    for event in events:
        assert json.loads(json.dumps(event, ensure_ascii=False)) == event


# ---- system prompt -----------------------------------------------------


def test_prompt_with_selection_only_touches_selection() -> None:
    state = AgentState(
        run_id="r1",
        doc_title="Q3 增长计划",
        selection=SelectionSnapshot(
            start=10,
            end=30,
            text="我们预计在第三季度把获客成本压到 40 元以下",
            block_index=6,
            block_count=12,
        ),
        scope_hint="selection",
    )
    prompt = build_agent_system_prompt(state)
    assert "只改这段选区" in prompt
    assert "第 7 段" in prompt
    assert "共 12 段" in prompt
    assert "Q3 增长计划" in prompt
    assert "按全文处理" not in prompt


def test_prompt_without_selection_requires_declaration() -> None:
    prompt = build_agent_system_prompt(AgentState(run_id="r1"))
    assert "没有" in prompt and "按全文处理" in prompt
    assert "只改这段选区" not in prompt


def test_prompt_always_forbids_direct_write_and_fabrication() -> None:
    prompt = build_agent_system_prompt(AgentState(run_id="r1"))
    assert "update_document" in prompt
    assert "确认" in prompt
    assert "不要编造" in prompt
    assert "禁止说「已修改」" in prompt


def test_prompt_readonly_branch() -> None:
    prompt = build_agent_system_prompt(AgentState(run_id="r1", allow_write=False))
    assert "只读模式" in prompt
