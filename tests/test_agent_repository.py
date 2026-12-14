"""Agent 运行轨迹三张表 + 三个 Repository 的测试（T09）。

覆盖设计 §4 的建表与「挂起-续跑」核心约束：

- ``create_all()`` 建表；旧库（没有这三张表）启动时自动补表；
- ``state_json`` 完整往返（含非空 ``pending``）——续跑的唯一依据；
- 越权查询返回 ``None`` / 空列表（不能泄露别人的轨迹）；
- ``finish()`` 写 ``finished_at``，挂起态走 ``update_state()`` 而不是 ``finish()``。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import inspect

from zhiji.agent.state import AgentState, PendingApproval, SelectionSnapshot
from zhiji.storage.agent_repository import (
    AgentRunRepository,
    AgentStepRepository,
    ToolInvocationRepository,
    invocation_to_dict,
    pending_from_state_json,
    run_to_dict,
    step_to_dict,
)
from zhiji.storage.db import Database, create_database_engine
from zhiji.storage.tables import Base, UserRow

#: 三张新表的表名
AGENT_TABLES = ("agent_runs", "agent_steps", "tool_invocations")


@pytest.fixture()
def database(tmp_path: Path) -> Iterator[Database]:
    """``tmp_path`` 下的真实 SQLite（不 mock 仓储，建表与事务都要真跑）。

    ``agent_runs.user_id`` 有指向 ``users.id`` 的外键，所以先把测试用到的账号建出来。
    """

    db = Database(f"sqlite:///{(tmp_path / 'agent.db').as_posix()}")
    db.create_all()
    with db.session_scope() as session:
        for user_id in ("u1", "u2", "owner", "intruder"):
            session.add(
                UserRow(id=user_id, username=user_id, password_hash="x", is_active=True)
            )
    try:
        yield db
    finally:
        db.dispose()


def _state(**overrides: object) -> AgentState:
    """构造一个「挂起在 update_document 上」的状态，字段尽量贴近真实 run。"""

    payload: dict[str, object] = {
        "run_id": "run-1",
        "doc_id": "doc-1",
        "doc_title": "周会纪要",
        "draft_version": 17,
        "selection": SelectionSnapshot(
            start=1240, end=1386, text="我们预计在第三季度…", block_index=7, block_count=9
        ),
        "messages": [
            {"role": "system", "content": "你是知记的文档助手"},
            {"role": "user", "content": "开头那段太啰嗦了，帮我压一压"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "update_document",
                            "arguments": '{"mode":"range"}',
                        },
                    }
                ],
            },
        ],
        "step_no": 2,
        "tool_calls_total": 1,
        "tokens_used": 1234,
        "repeat_counts": {"update_document:abc123": 1},
        "scratchpad": {"_budget_hint_sent": False},
    }
    payload.update(overrides)
    return AgentState(**payload)  # type: ignore[arg-type]


def _pending() -> PendingApproval:
    return PendingApproval(
        tool_call_id="call_1",
        tool_name="update_document",
        args={"mode": "range", "range": {"start": 1240, "end": 1386}, "new_text": "Q3 目标…"},
        summary="改第 7 段，+38 / −52 字",
        proposal={
            "mode": "paragraph",
            "blocks": [{"kind": "replace", "old_start": 7, "new_start": 7}],
            "stats": {"added_chars": 38, "removed_chars": 52},
        },
        doc_id="doc-1",
        base_draft_version=17,
    )


# ---- 建表 --------------------------------------------------------------


def test_create_all_builds_agent_tables(database: Database) -> None:
    """``create_all()`` 建出三张表，并带设计要求的索引。"""

    names = set(inspect(database.engine).get_table_names())
    for table in AGENT_TABLES:
        assert table in names

    run_indexes = {item["name"] for item in inspect(database.engine).get_indexes("agent_runs")}
    assert "ix_agent_runs_user_created" in run_indexes
    step_indexes = {item["name"] for item in inspect(database.engine).get_indexes("agent_steps")}
    assert "ix_agent_steps_run_step" in step_indexes
    tool_indexes = {
        item["name"] for item in inspect(database.engine).get_indexes("tool_invocations")
    }
    assert "ix_tool_invocations_run_tool" in tool_indexes


def test_legacy_database_gets_agent_tables(tmp_path: Path) -> None:
    """旧库（只有历史表）启动时自动补出三张新表，无需手工迁移。"""

    url = f"sqlite:///{(tmp_path / 'legacy.db').as_posix()}"
    engine = create_database_engine(url)
    legacy = [
        table for table in Base.metadata.sorted_tables if table.name not in AGENT_TABLES
    ]
    Base.metadata.create_all(engine, tables=legacy)
    assert "agent_runs" not in set(inspect(engine).get_table_names())
    engine.dispose()

    upgraded = Database(url)
    try:
        upgraded.create_all()
        names = set(inspect(upgraded.engine).get_table_names())
        for table in AGENT_TABLES:
            assert table in names
        # 幂等：再跑一次不报错
        upgraded.create_all()
    finally:
        upgraded.dispose()


# ---- AgentRunRepository ------------------------------------------------


def test_create_and_get_run(database: Database) -> None:
    """``create()`` 落库后能按 id + 作用域读回，字段与入参一致。"""

    with database.session_scope() as session:
        row = AgentRunRepository(session).create(
            user_id="u1",
            conversation_id="conv-1",
            goal="这份文档讲了什么",
            doc_id="doc-1",
            doc_title="周会纪要",
            draft_version=17,
            model="测试模型",
            allow_write=True,
            state=_state(),
        )
        assert row.status == "running"
        assert row.source == "docs"
        assert row.finished_at is None
        run_id = row.id

    with database.session_scope() as session:
        fetched = AgentRunRepository(session).get(run_id, user_id="u1")
        assert fetched is not None
        assert fetched.goal == "这份文档讲了什么"
        assert fetched.doc_title == "周会纪要"
        assert fetched.step_count == 0  # create() 不覆盖计数字段，由 update_state 同步
        payload = run_to_dict(fetched)
        assert payload["id"] == run_id
        assert payload["pending"] is None
        assert payload["finished_at"] is None


def test_state_json_roundtrip_with_pending(database: Database) -> None:
    """``state_json`` 必须能完整还原（含非空 ``pending`` 与 tool_calls 消息）。"""

    state = _state()
    state.pending = _pending()

    with database.session_scope() as session:
        repo = AgentRunRepository(session)
        row = repo.create(user_id=None, goal="压一压开头", state=state)
        run_id = row.id
        repo.update_state(run_id, state, status="waiting_approval")

    with database.session_scope() as session:
        row = AgentRunRepository(session).get(run_id, user_id=None)
        assert row is not None
        assert row.status == "waiting_approval"
        assert row.step_count == 2
        assert row.tool_call_count == 1
        assert row.tokens_used == 1234
        restored = AgentState.model_validate_json(row.state_json)
        assert restored.pending is not None
        assert restored.pending.tool_name == "update_document"
        assert restored.pending.proposal == state.pending.proposal
        assert restored.pending.base_draft_version == 17
        assert restored.messages[-1]["tool_calls"][0]["id"] == "call_1"
        assert restored.selection is not None
        assert restored.selection.block_index == 7
        assert restored.repeat_counts == {"update_document:abc123": 1}
        # 对外形状只透出 pending，不透出整份 messages
        payload = run_to_dict(row)
        assert payload["pending"] is not None
        assert payload["pending"]["tool_name"] == "update_document"
        assert pending_from_state_json(row.state_json) is not None


def test_state_scope_isolation(database: Database) -> None:
    """越权读别人的 run 返回 ``None``；``ANY_USER`` 不过滤。"""

    with database.session_scope() as session:
        row = AgentRunRepository(session).create(user_id="owner", goal="私有目标", state=_state())
        run_id = row.id

    with database.session_scope() as session:
        repo = AgentRunRepository(session)
        assert repo.get(run_id, user_id="intruder") is None
        assert repo.get(run_id, user_id="owner") is not None
        # 越权写入同样无效：返回 None 而不是静默改别人的行
        assert repo.update_state(run_id, _state(step_no=9), user_id="intruder") is None
        assert repo.finish(run_id, status="succeeded", user_id="intruder") is None
        # ANY_USER 不过滤，内部维护路径仍能读到
        assert repo.get(run_id) is not None


def test_finish_writes_finished_at(database: Database) -> None:
    """``finish()`` 写终态 + ``finished_at``；非法终态直接抛错。"""

    state = _state(step_no=3, tool_calls_total=2, tokens_used=999)

    with database.session_scope() as session:
        row = AgentRunRepository(session).create(user_id="u1", goal="问答", state=state)
        run_id = row.id

    with database.session_scope() as session:
        repo = AgentRunRepository(session)
        with pytest.raises(ValueError):
            repo.finish(run_id, status="waiting_approval")
        done = repo.finish(
            run_id,
            status="succeeded",
            state=state,
            final_text="文档讲的是周会安排。",
            user_id="u1",
        )
        assert done is not None
        assert done.status == "succeeded"
        assert done.finished_at is not None
        assert done.final_text == "文档讲的是周会安排。"
        assert done.step_count == 3
        assert done.tool_call_count == 2
        assert done.tokens_used == 999


def test_list_by_conversation(database: Database) -> None:
    """按会话过滤 + 按作用域过滤，倒序返回。"""

    with database.session_scope() as session:
        repo = AgentRunRepository(session)
        repo.create(user_id="u1", conversation_id="conv-a", goal="第一条")
        repo.create(user_id="u1", conversation_id="conv-a", goal="第二条")
        repo.create(user_id="u1", conversation_id="conv-b", goal="别的会话")
        repo.create(user_id="u2", conversation_id="conv-a", goal="别人的")

    with database.session_scope() as session:
        repo = AgentRunRepository(session)
        rows = repo.list_by_conversation("conv-a", user_id="u1")
        assert len(rows) == 2
        assert {row.goal for row in rows} == {"第一条", "第二条"}
        assert len(repo.list_by_conversation("conv-a", user_id="u2")) == 1
        assert len(repo.list_by_conversation(user_id="u1")) == 3


# ---- AgentStepRepository / ToolInvocationRepository --------------------


def test_steps_and_invocations_are_scoped(database: Database) -> None:
    """步聚与调用明细按 run 升序返回，且越权读不到。"""

    with database.session_scope() as session:
        run = AgentRunRepository(session).create(user_id="u1", goal="问答")
        run_id = run.id
        steps = AgentStepRepository(session)
        first = steps.append(run_id=run_id, step_no=1, kind="llm", content="我先读一下正文")
        steps.append(run_id=run_id, step_no=2, kind="tool", summary="read_document outline")
        invocations = ToolInvocationRepository(session)
        invocations.append(
            run_id=run_id,
            step_id=first.id,
            tool_call_id="call_1",
            tool_name="read_document",
            args={"mode": "outline"},
            result_summary="9 段，共 1460 字",
            ok=True,
            latency_ms=18,
        )

    with database.session_scope() as session:
        step_rows = AgentStepRepository(session).list_by_run(run_id, user_id="u1")
        assert [row.step_no for row in step_rows] == [1, 2]
        assert step_rows[0].kind == "llm"
        assert step_to_dict(step_rows[0])["content"] == "我先读一下正文"

        tool_rows = ToolInvocationRepository(session).list_by_run(run_id, user_id="u1")
        assert len(tool_rows) == 1
        payload = invocation_to_dict(tool_rows[0])
        assert payload["tool_name"] == "read_document"
        assert payload["args"] == {"mode": "outline"}
        assert payload["latency_ms"] == 18

        # 越权：JOIN agent_runs 后按 user_id 过滤，读不到别人的轨迹
        assert AgentStepRepository(session).list_by_run(run_id, user_id="intruder") == []
        assert ToolInvocationRepository(session).list_by_run(run_id, user_id="intruder") == []


def test_invocation_args_json_is_valid_json(database: Database) -> None:
    """``args`` 序列化后必须是合法 JSON（前端直接 ``JSON.parse``）。"""

    import json

    with database.session_scope() as session:
        run = AgentRunRepository(session).create(user_id="u1", goal="问答")
        row = ToolInvocationRepository(session).append(
            run_id=run.id,
            tool_name="create_todo",
            args={"items": [{"title": "补评测集"}]},
            approval="approved",
        )
        assert json.loads(row.args_json) == {"items": [{"title": "补评测集"}]}
        assert row.approval == "approved"
