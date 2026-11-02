"""Agent 运行轨迹仓储：``agent_runs`` / ``agent_steps`` / ``tool_invocations``。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §4。三张表的分工：

- ``agent_runs``：一次 run 的元信息 + **完整** ``AgentState`` JSON。它是「挂起-确认-
  续跑」的唯一依据，也是 M2 断点恢复的依据；
- ``agent_steps``：可回放的时间轴（一次 LLM 调用 / 一次工具调用 / 一次审批一行）；
- ``tool_invocations``：工具调用的成本与复现明细（参数、结果摘要、审批结果、耗时）。

**归属过滤**：``agent_runs`` 自带 ``user_id``；``agent_steps`` / ``tool_invocations``
没有该列（设计如此），因此它们的读取统一 ``JOIN agent_runs`` 后按 ``user_id`` 过滤，
而不是「先查 run 再信 run_id」——后者一旦上层漏查就会越权读别人的轨迹。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from zhiji.agent.state import AgentState
from zhiji.storage.scope import ANY_USER, UserScope
from zhiji.storage.tables import AgentRunRow, AgentStepRow, ToolInvocationRow

#: run 终态：写入后不再变化，``finish()`` 只接受这些取值
TERMINAL_RUN_STATUSES = frozenset({"succeeded", "failed", "cancelled", "interrupted"})
#: 挂起态：等待人工确认，可被 ``/decision`` 续跑
WAITING_APPROVAL_STATUS = "waiting_approval"
#: 运行态
RUNNING_STATUS = "running"
#: 单次查询返回的最大行数（轨迹回放用，避免把整个 run 的历史全拉出来）
_MAX_ROWS = 1000


def _iso(value: datetime | None) -> str | None:
    """时间转 ISO 字符串；``None`` 原样返回（前端据此判断「未结束」）。"""

    return value.isoformat() if value else None


def _apply_scope(stmt, column, user_id: UserScope):
    """按用户作用域过滤查询（语义与其它 Repository 完全一致）。"""

    if user_id is None:
        return stmt.where(column.is_(None))
    if user_id is not ANY_USER:
        return stmt.where(column == user_id)
    return stmt


def _state_json(state: AgentState | None) -> str:
    """把状态序列化成落库字符串；``None`` 视为空对象。"""

    if state is None:
        return "{}"
    return state.model_dump_json()


def _load_json(raw: str | None) -> dict[str, Any]:
    """宽松解析 JSON 列；坏数据不抛异常（历史脏数据不该让读接口 500）。"""

    try:
        payload = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def pending_from_state_json(state_json: str | None) -> dict[str, Any] | None:
    """从 ``state_json`` 里取出 ``pending``（前端回放时渲染确认卡用）。"""

    pending = _load_json(state_json).get("pending")
    return pending if isinstance(pending, dict) else None


def run_to_dict(row: AgentRunRow) -> dict[str, Any]:
    """``agent_runs`` 行的对外形状。

    **刻意不返回 ``state_json``**：它含完整 ``messages``，可能上百 KB；前端回放只需要
    ``pending``（确认卡）与计数字段。
    """

    return {
        "id": row.id,
        "conversation_id": row.conversation_id,
        "source": row.source,
        "status": row.status,
        "goal": row.goal,
        "doc_id": row.doc_id,
        "doc_title": row.doc_title,
        "draft_version": row.draft_version,
        "model": row.model,
        "allow_write": row.allow_write,
        "final_text": row.final_text,
        "step_count": row.step_count,
        "tool_call_count": row.tool_call_count,
        "tokens_used": row.tokens_used,
        "error": row.error,
        "pending": pending_from_state_json(row.state_json),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "finished_at": _iso(row.finished_at),
    }


def step_to_dict(row: AgentStepRow) -> dict[str, Any]:
    """``agent_steps`` 行的对外形状。"""

    return {
        "id": row.id,
        "run_id": row.run_id,
        "step_no": row.step_no,
        "kind": row.kind,
        "summary": row.summary,
        "content": row.content,
        "latency_ms": row.latency_ms,
        "tokens": row.tokens,
        "error": row.error,
        "created_at": _iso(row.created_at),
    }


def invocation_to_dict(row: ToolInvocationRow) -> dict[str, Any]:
    """``tool_invocations`` 行的对外形状。"""

    return {
        "id": row.id,
        "run_id": row.run_id,
        "step_id": row.step_id,
        "tool_call_id": row.tool_call_id,
        "tool_name": row.tool_name,
        "args": _load_json(row.args_json),
        "result_summary": row.result_summary,
        "ok": row.ok,
        "error": row.error,
        "approval": row.approval,
        "dedupe_key": row.dedupe_key,
        "latency_ms": row.latency_ms,
        "created_at": _iso(row.created_at),
    }


class AgentRunRepository:
    """``agent_runs`` 的读写入口；所有公开方法都显式按用户作用域过滤。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    def create(
        self,
        *,
        run_id: str | None = None,
        user_id: str | None = None,
        conversation_id: str | None = None,
        source: str = "docs",
        status: str = RUNNING_STATUS,
        goal: str = "",
        doc_id: str | None = None,
        doc_title: str = "",
        draft_version: int = 0,
        model: str | None = None,
        allow_write: bool = True,
        state: AgentState | None = None,
    ) -> AgentRunRow:
        """新建一条 run 记录（``status`` 默认 ``running``）。

        Args:
            run_id: 显式指定 id；``None`` 时生成 uuid4。测试与 M2 重放会显式传。
            state: 初始状态；落成 ``state_json``，供后续挂起-续跑使用。
        """

        row = AgentRunRow(
            id=run_id or str(uuid4()),
            user_id=user_id,
            conversation_id=conversation_id,
            source=source,
            status=status,
            goal=goal,
            doc_id=doc_id,
            doc_title=doc_title,
            draft_version=draft_version,
            model=model,
            allow_write=allow_write,
            state_json=_state_json(state),
        )
        self.session.add(row)
        self.session.flush()
        return row

    def get(self, run_id: str, *, user_id: UserScope = ANY_USER) -> AgentRunRow | None:
        """按 id 取 run；不属于该用户时返回 ``None``（调用方转 404）。"""

        stmt = select(AgentRunRow).where(AgentRunRow.id == run_id)
        stmt = _apply_scope(stmt, AgentRunRow.user_id, user_id)
        return self.session.scalars(stmt).first()

    def update_state(
        self,
        run_id: str,
        state: AgentState,
        *,
        status: str | None = None,
        final_text: str | None = None,
        error: str | None = None,
        user_id: UserScope = ANY_USER,
    ) -> AgentRunRow | None:
        """把最新状态写回 ``state_json``，并同步计数字段。

        计数字段（``step_count`` / ``tool_call_count`` / ``tokens_used``）**总是**从
        ``state`` 同步：它们与 ``state_json`` 必须同源，分开写迟早会不一致。

        Args:
            status: 只覆盖传入的字段；``None`` 表示不改状态（例如运行中的快照）。
        """

        row = self.get(run_id, user_id=user_id)
        if row is None:
            return None
        row.state_json = _state_json(state)
        row.step_count = state.step_no
        row.tool_call_count = state.tool_calls_total
        row.tokens_used = state.tokens_used
        if status is not None:
            row.status = status
        if final_text is not None:
            row.final_text = final_text
        if error is not None:
            row.error = error
        self.session.flush()
        return row

    def finish(
        self,
        run_id: str,
        *,
        status: str,
        state: AgentState | None = None,
        final_text: str | None = None,
        error: str | None = None,
        user_id: UserScope = ANY_USER,
    ) -> AgentRunRow | None:
        """收尾：写终态 + ``finished_at``，并落一次最终状态。

        ``status`` 必须是 :data:`TERMINAL_RUN_STATUSES` 里的取值——挂起不是终态，
        请用 :meth:`update_state` 写 ``waiting_approval``，否则这个 run 永远续不上。
        """

        if status not in TERMINAL_RUN_STATUSES:
            raise ValueError(f"非法终态: {status!r}，挂起请用 update_state()")
        row = self.get(run_id, user_id=user_id)
        if row is None:
            return None
        if state is not None:
            row.state_json = _state_json(state)
            row.step_count = state.step_no
            row.tool_call_count = state.tool_calls_total
            row.tokens_used = state.tokens_used
        row.status = status
        if final_text is not None:
            row.final_text = final_text
        if error is not None:
            row.error = error
        row.finished_at = datetime.now(UTC)
        self.session.flush()
        return row

    def list_by_conversation(
        self,
        conversation_id: str | None = None,
        *,
        user_id: UserScope = ANY_USER,
        limit: int = 50,
        offset: int = 0,
    ) -> list[AgentRunRow]:
        """按会话列 run（``conversation_id=None`` 时列该用户的最近 run）。

        按 ``created_at`` 倒序：前端「历史 run 列表」与审计都只看最近的在前面。
        """

        stmt = select(AgentRunRow).order_by(AgentRunRow.created_at.desc(), AgentRunRow.id.desc())
        stmt = _apply_scope(stmt, AgentRunRow.user_id, user_id)
        if conversation_id is not None:
            stmt = stmt.where(AgentRunRow.conversation_id == conversation_id)
        stmt = stmt.offset(max(0, offset)).limit(max(1, min(limit, 200)))
        return list(self.session.scalars(stmt))


class AgentStepRepository:
    """``agent_steps`` 的写入与按 run 读取。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    def append(
        self,
        *,
        run_id: str,
        step_no: int,
        kind: str = "llm",
        summary: str = "",
        content: str | None = None,
        latency_ms: int = 0,
        tokens: int = 0,
        error: str | None = None,
    ) -> AgentStepRow:
        """追加一步；``step_no`` 由调用方保证单调递增（时间轴顺序）。"""

        row = AgentStepRow(
            id=str(uuid4()),
            run_id=run_id,
            step_no=step_no,
            kind=kind,
            summary=summary,
            content=content,
            latency_ms=int(latency_ms),
            tokens=int(tokens),
            error=error,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def max_step_no(self, run_id: str, *, user_id: UserScope = ANY_USER) -> int:
        """该 run 已有的最大 ``step_no``；没有任何步骤时返回 0。

        **续跑必须用它接续**：挂起与续跑是两个 HTTP 请求，各自新建一个记录器。
        记录器若从 0 开始数，同一 run 的轨迹会出现两个「第 1 步」，
        前端按 ``step_no`` 排序回放会乱序，SSE 帧里的 ``step_no``（来自
        ``AgentState.step_no``，跨请求连续）也会与落库值对不上。
        """

        stmt = (
            select(func.max(AgentStepRow.step_no))
            .join(AgentRunRow, AgentRunRow.id == AgentStepRow.run_id)
            .where(AgentStepRow.run_id == run_id)
        )
        stmt = _apply_scope(stmt, AgentRunRow.user_id, user_id)
        return int(self.session.scalar(stmt) or 0)

    def list_by_run(
        self,
        run_id: str,
        *,
        user_id: UserScope = ANY_USER,
        limit: int = 500,
    ) -> list[AgentStepRow]:
        """按 run 列步聚，按 ``step_no`` 升序（即时间轴顺序）。

        越权防护走 ``JOIN agent_runs``：本表没有 ``user_id`` 列，直接按 ``run_id``
        查等于信任调用方，一旦某处漏查就泄露别人的轨迹。
        """

        stmt = (
            select(AgentStepRow)
            .join(AgentRunRow, AgentRunRow.id == AgentStepRow.run_id)
            .where(AgentStepRow.run_id == run_id)
            .order_by(AgentStepRow.step_no.asc(), AgentStepRow.created_at.asc())
        )
        stmt = _apply_scope(stmt, AgentRunRow.user_id, user_id)
        stmt = stmt.limit(max(1, min(limit, _MAX_ROWS)))
        return list(self.session.scalars(stmt))


class ToolInvocationRepository:
    """``tool_invocations`` 的写入与按 run 读取。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    def append(
        self,
        *,
        run_id: str,
        tool_name: str,
        tool_call_id: str = "",
        step_id: str | None = None,
        args: dict[str, Any] | None = None,
        args_json: str | None = None,
        result_summary: str = "",
        ok: bool = True,
        error: str | None = None,
        approval: str = "none",
        dedupe_key: str | None = None,
        latency_ms: int = 0,
    ) -> ToolInvocationRow:
        """追加一次工具调用明细。

        ``args`` 与 ``args_json`` 二选一：前者由调用方直接给字典（推荐），后者供已经
        序列化好的场景复用。
        """

        payload = args_json
        if payload is None:
            payload = json.dumps(args or {}, ensure_ascii=False, default=str)
        row = ToolInvocationRow(
            id=str(uuid4()),
            run_id=run_id,
            step_id=step_id,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            args_json=payload,
            result_summary=result_summary,
            ok=ok,
            error=error,
            approval=approval,
            dedupe_key=dedupe_key,
            latency_ms=int(latency_ms),
        )
        self.session.add(row)
        self.session.flush()
        return row

    def list_by_run(
        self,
        run_id: str,
        *,
        user_id: UserScope = ANY_USER,
        limit: int = 500,
    ) -> list[ToolInvocationRow]:
        """按 run 列工具调用，按时间升序；越权防护同 :meth:`AgentStepRepository.list_by_run`。"""

        stmt = (
            select(ToolInvocationRow)
            .join(AgentRunRow, AgentRunRow.id == ToolInvocationRow.run_id)
            .where(ToolInvocationRow.run_id == run_id)
            .order_by(ToolInvocationRow.created_at.asc(), ToolInvocationRow.id.asc())
        )
        stmt = _apply_scope(stmt, AgentRunRow.user_id, user_id)
        stmt = stmt.limit(max(1, min(limit, _MAX_ROWS)))
        return list(self.session.scalars(stmt))
