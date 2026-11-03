"""Agent API：五个端点 + SSE 驱动。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §5（调用时序）与 §6（SSE 事件协议）。

端点清单：

- ``POST /api/agent/runs``：新建一次 run 并流式返回事件（首帧 ``run_start``）；
- ``POST /api/agent/runs/{run_id}/decision``：确认 / 拒绝挂起的写操作后继续流式返回；
- ``GET  /api/agent/runs/{run_id}``：回放一次 run（run + steps + invocations）；
- ``GET  /api/agent/runs``：按会话列历史 run（M2 全局入口复用同一端点）；
- ``GET  /api/agent/config``：前端 chips 开关与步数上限。

**两条铁律**

1. **异常必须变成事件帧**：``AgentRuntime.run()`` / ``stream_with_tools()`` 抛
   ``LLMError`` 或任何异常时，先补一个 ``error`` 帧再关连接。SSE 静默断流与「正常
   结束」在前端无法区分，用户会一直卡在 loading。
2. **每次 run 结束都要落库**：成功 / 失败 / 挂起三种收尾都写 ``state_json`` +
   ``status``。挂起态写 ``waiting_approval``（不写 ``finished_at``），否则这个 run
   永远续不上；终态才写 ``finished_at``。

**为什么轨迹（steps / invocations）在 API 层记录**：Runtime 是纯决策环（批次 2 已
冻结，不带仓储依赖），它产出的事件里已经包含落库所需的全部字段。在这里把事件翻译
成行，保证「前端看到的轨迹」与「库里回放的轨迹」同源，也避免为了落库去改 Runtime
的主循环。
"""

from __future__ import annotations

import contextlib
import json
import queue
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator

from zhiji.agent.events import (
    ErrorCode,
    EventType,
    done_event,
    error_event,
    run_start_event,
    summarize,
)
from zhiji.agent.runtime import AgentRuntime, LLMProvider
from zhiji.agent.state import MAX_STEPS, AgentState, SelectionSnapshot
from zhiji.agent.tools import build_default_registry
from zhiji.config import ConfigManager
from zhiji.errors import LLMError, ZhijiError
from zhiji.llm.client import LLMClient
from zhiji.storage import Database
from zhiji.storage.agent_repository import (
    RUNNING_STATUS,
    WAITING_APPROVAL_STATUS,
    AgentRunRepository,
    AgentStepRepository,
    ToolInvocationRepository,
    invocation_to_dict,
    run_to_dict,
    step_to_dict,
)
from zhiji.storage.doc_repository import DocRepository
from zhiji.web.sse import stream_from_queue

#: 第 5 个 chip（「转成待办」）的开关。PRD §13-1 要求它可开关：默认实现 5 个、
#: 上线只改这一个常量。M1 收尾阶段正式开启，前端 `agentChips.js` 的 `TODO_CHIP_ENABLED`
#: 同步置 True（双开关一致，避免后端开、前端关的错位）。
TODO_CHIP_ENABLED = True

#: run 终态里「有结果」的那一类：``truncated`` 也算成功（模型给了答案，只是被预算截断）
_SUCCEEDED_STATUSES = frozenset({"succeeded", "truncated"})


# ---- 请求模型 ----------------------------------------------------------


class AgentRunRequest(BaseModel):
    """``POST /api/agent/runs`` 的请求体。"""

    goal: str = Field(min_length=1, max_length=4_000)
    doc_id: str | None = Field(default=None, max_length=36)
    doc_title: str = Field(default="", max_length=240)
    draft_version: int = Field(default=0, ge=0)
    selection: SelectionSnapshot | None = None
    conversation_id: str | None = Field(default=None, max_length=36)
    #: 模型名；``None`` 表示用默认模型
    model_name: str | None = Field(default=None, max_length=120)
    allow_write: bool = True
    #: 入口来源：M1 固定 ``docs``，M2 全局入口传 ``global``（表里同名字段）
    source: Literal["docs", "global"] = "docs"

    @model_validator(mode="before")
    @classmethod
    def _accept_model_alias(cls, data: Any) -> Any:
        """同时接受 ``model`` 与 ``model_name`` 两种写法（老前端 / 手工 curl 都能用）。"""

        if isinstance(data, dict) and "model" in data and "model_name" not in data:
            payload = dict(data)
            payload["model_name"] = payload.pop("model")
            return payload
        return data


class AgentDecisionRequest(BaseModel):
    """``POST /api/agent/runs/{run_id}/decision`` 的请求体。"""

    approved: bool = False


# ---- 轨迹记录器 --------------------------------------------------------


class _RunRecorder:
    """把 Runtime 的事件流翻译成 ``agent_steps`` / ``tool_invocations`` 行。

    只记录「结构化轨迹」，不参与决策；任何落库异常都被吞掉——轨迹缺失是遗憾，
    让用户的这次运行因为写日志失败而中断是不可接受的。
    """

    def __init__(self, database: Database, run_id: str, *, approval: str = "none") -> None:
        """构造记录器。

        Args:
            approval: 续跑时的审批结论（``approved`` / ``rejected``）。只会贴在
                **第一条** ``tool_result`` 上——那一条正是挂起时待确认的那次调用。
        """

        self._database = database
        self._run_id = run_id
        self._step_no = 0
        #: 是否已从库里读出接续点；首次 ``_append_step`` 时置真
        self._step_no_ready = False
        self._approval = approval
        #: ``call_id -> {"name": str, "step_id": str, "args_preview": str}``
        self._calls: dict[str, dict[str, str]] = {}
        #: 最近一次 ``final`` 事件的 status（``succeeded`` / ``cancelled`` / ``truncated``）
        self.final_status: str | None = None
        #: 最终答复文本（落 ``agent_runs.final_text``）
        self.final_text: str | None = None
        #: 失败原因（落 ``agent_runs.error``）
        self.error_message: str | None = None

    def record(self, event: dict[str, Any]) -> None:
        """记录一个事件；内部异常一律吞掉（见类 docstring）。"""

        try:
            self._record(event)
        except Exception:  # noqa: BLE001 - 轨迹落库失败不能打断用户的这次运行
            return

    def note_error(self, message: str) -> None:
        """记录一个「异常兜底」产生的错误（没有对应事件帧时用）。"""

        self.error_message = message

    # ---- 内部实现 ------------------------------------------------------

    def _record(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == EventType.STEP.value:
            self._append_step(
                kind="llm",
                summary=summarize(str(event.get("content") or "")),
                content=str(event.get("content") or ""),
            )
        elif kind == EventType.TOOL_CALL.value:
            row = self._append_step(
                kind="tool",
                summary=summarize(f"{event.get('name')} {event.get('args_preview')}"),
            )
            self._calls[str(event.get("call_id") or "")] = {
                "name": str(event.get("name") or ""),
                "step_id": row,
                "args_preview": str(event.get("args_preview") or ""),
            }
        elif kind == EventType.TOOL_RESULT.value:
            self._record_result(event)
        elif kind == EventType.APPROVAL_REQUIRED.value:
            pending = event.get("pending")
            summary = ""
            if isinstance(pending, dict):
                summary = summarize(str(pending.get("summary") or ""))
            self._append_step(kind="approval", summary=summary or "等待用户确认")
        elif kind == EventType.FINAL.value:
            self.final_status = str(event.get("status") or "succeeded")
            self.final_text = str(event.get("text") or "")
        elif kind == EventType.ERROR.value:
            self.error_message = str(event.get("message") or "")

    def _record_result(self, event: dict[str, Any]) -> None:
        call_id = str(event.get("call_id") or "")
        known = self._calls.pop(call_id, None) or {}
        approval = self._approval
        self._approval = "none"
        with self._database.session_scope() as session:
            ToolInvocationRepository(session).append(
                run_id=self._run_id,
                tool_name=str(event.get("name") or known.get("name") or ""),
                tool_call_id=call_id,
                step_id=known.get("step_id"),
                # Runtime 只把参数压成预览帧（完整参数可能上百 KB），这里保留预览原文
                args_json=json.dumps(
                    {"preview": known.get("args_preview", "")}, ensure_ascii=False
                ),
                result_summary=str(event.get("summary") or ""),
                ok=bool(event.get("ok")),
                error=str(event.get("error") or "") or None,
                approval=approval,
                latency_ms=int(event.get("latency_ms") or 0),
            )

    def _append_step(self, *, kind: str, summary: str, content: str | None = None) -> str:
        """追加一步并返回它的 id（工具调用要把它填进 ``tool_invocations.step_id``）。

        ``step_no`` 首次写入时从库里已有的最大值接续，而不是从 0 起算：挂起与续跑
        是两个请求、两个记录器，若各自从 1 数，同一 run 的时间轴会出现重复序号。
        """

        with self._database.session_scope() as session:
            repo = AgentStepRepository(session)
            if not self._step_no_ready:
                # 路由层已校验过 run 归属，这里只取一个聚合值，不再重复做作用域过滤
                self._step_no = repo.max_step_no(self._run_id)
                self._step_no_ready = True
            self._step_no += 1
            row = repo.append(
                run_id=self._run_id,
                step_no=self._step_no,
                kind=kind,
                summary=summary,
                content=content,
            )
            return row.id


# ---- 路由 --------------------------------------------------------------


def create_agent_router(
    database: Database,
    scope_user: Callable[[Request], str | None],
    *,
    config: ConfigManager,
    resolve_model: Callable[[ConfigManager, str | None], Any],
) -> APIRouter:
    """构建 agent 面板的路由（5 个端点）。

    Args:
        database: 库句柄；每次读写开一个短事务，与其它 API 一致。
        scope_user: 现有认证机制的作用域解析函数（``app._scope_user``）。
        config: 全局配置（取默认模型、chips 开关）。
        resolve_model: ``app._resolve_model``；签名是 ``(config, name) -> LLMModelConfig``，
            没有可用模型时抛 :class:`~zhiji.errors.LLMError`（由全局处理器转 400）。
    """

    router = APIRouter()

    # ---- 内部小工具 ----------------------------------------------------

    def _runtime() -> AgentRuntime:
        """每次请求构造一个 Runtime（无状态，注册表按库句柄新建）。"""

        registry = build_default_registry(database.session_scope)

        def factory(model_name: str | None) -> LLMProvider:
            # 模块级 ``LLMClient``：测试可以整体替换成脚本化 FakeLLM
            return LLMClient(resolve_model(config, model_name))

        return AgentRuntime(factory, registry)

    def _persist(run_id: str, scope: str | None, state: AgentState, recorder: _RunRecorder) -> None:
        """按最终状态落库：终态写 ``finished_at``，挂起只更新 ``status``。"""

        status = _final_status(state, recorder)
        with database.session_scope() as session:
            repo = AgentRunRepository(session)
            if status == WAITING_APPROVAL_STATUS:
                repo.update_state(run_id, state, status=status, user_id=scope)
            else:
                repo.finish(
                    run_id,
                    status=status,
                    state=state,
                    final_text=recorder.final_text,
                    error=recorder.error_message,
                    user_id=scope,
                )

    def _stream(
        run_id: str,
        request: Request,
        scope: str | None,
        state: AgentState,
        build_stream: Callable[[threading.Event], Iterator[dict[str, Any]]],
        recorder: _RunRecorder,
    ) -> StreamingResponse:
        """把同步生成器搬到工作线程里跑，转成 SSE 响应。

        ``error`` 兜底帧 + 收尾落库都在工作线程的 ``finally`` 里完成：无论生成器是
        正常结束、抛异常还是被取消，库里都会有一条状态正确的记录。
        """

        events: queue.Queue = queue.Queue()
        cancelled = threading.Event()

        def work() -> None:
            stream: Iterator[dict[str, Any]] | None = None
            try:
                stream = build_stream(cancelled)
                for event in stream:
                    recorder.record(event)
                    events.put(event)
            except LLMError as exc:
                # 模型层失败（含 stream_with_tools 断流）：必须让前端收到 error 帧
                message = str(exc) or "模型调用失败"
                recorder.note_error(message)
                events.put(
                    error_event(exc.code or ErrorCode.LLM_FAILED, message, retryable=True)
                )
            except Exception as exc:  # noqa: BLE001 - 任何异常都不能让 SSE 静默断掉
                message = f"运行失败：{exc}"
                recorder.note_error(message)
                events.put(error_event(ErrorCode.LLM_FAILED, message, retryable=True))
            finally:
                if stream is not None:
                    close = getattr(stream, "close", None)
                    if callable(close):
                        close()
                # 落库失败也必须正常收流：用户已经看到的事件不能因为写库异常丢掉
                with contextlib.suppress(Exception):
                    _persist(run_id, scope, state, recorder)
                events.put(done_event(run_id))
                events.put(None)

        async def event_source() -> AsyncIterator[str]:
            threading.Thread(target=work, daemon=True).start()
            async for frame in stream_from_queue(request, events, cancelled=cancelled):
                yield frame

        return StreamingResponse(
            event_source(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ---- ① 新建 run ----------------------------------------------------

    @router.post("/api/agent/runs")
    def start_run(payload: AgentRunRequest, request: Request) -> StreamingResponse:
        """新建一次 run 并流式返回事件；首帧固定是 ``run_start``。"""

        scope = scope_user(request)
        # 先解析模型：没有可用模型时直接 400，避免建出一条永远跑不起来的 run
        model = resolve_model(config, payload.model_name)
        if payload.doc_id is not None:
            with database.session_scope() as session:
                if DocRepository(session).get(payload.doc_id, user_id=scope) is None:
                    raise HTTPException(status_code=404, detail="文档不存在")

        run_id = str(uuid4())
        state = _build_state(payload, scope, run_id=run_id)
        with database.session_scope() as session:
            AgentRunRepository(session).create(
                run_id=run_id,
                user_id=scope,
                conversation_id=payload.conversation_id,
                source=payload.source,
                status=RUNNING_STATUS,
                goal=payload.goal,
                doc_id=payload.doc_id,
                doc_title=payload.doc_title,
                draft_version=payload.draft_version,
                model=model.name,
                allow_write=payload.allow_write,
                state=state,
            )

        runtime = _runtime()

        def build_stream(cancelled: threading.Event) -> Iterator[dict[str, Any]]:
            yield run_start_event(
                run_id,
                model.name,
                doc_id=state.doc_id,
                draft_version=state.draft_version,
                max_steps=state.max_steps,
            )
            yield from runtime.run(
                state,
                model_name=model.name,
                allow_write=payload.allow_write,
                is_cancelled=cancelled.is_set,
            )

        return _stream(
            run_id,
            request,
            scope,
            state,
            build_stream,
            _RunRecorder(database, run_id),
        )

    # ---- ② 确认 / 拒绝 -------------------------------------------------

    @router.post("/api/agent/runs/{run_id}/decision")
    def decide(run_id: str, payload: AgentDecisionRequest, request: Request) -> StreamingResponse:
        """确认或拒绝挂起的写操作，然后续跑同一个 run。

        状态机校验（不满足一律 409，且**不改动任何数据**）：

        - run 必须存在且属于当前作用域（否则 404）；
        - ``status`` 必须是 ``waiting_approval``；
        - ``state_json`` 里必须有 ``pending``。

        校验通过后**立刻**把状态改成 ``running``：同一份挂起提案被并发提交两次时，
        第二笔会在入口被 409 挡住，不会重复写库（幂等）。
        """

        scope = scope_user(request)
        with database.session_scope() as session:
            repo = AgentRunRepository(session)
            row = repo.get(run_id, user_id=scope)
            if row is None:
                raise HTTPException(status_code=404, detail="运行记录不存在")
            if row.status != WAITING_APPROVAL_STATUS:
                raise HTTPException(
                    status_code=409,
                    detail=f"当前状态 {row.status} 没有待确认的操作",
                )
            try:
                state = AgentState.model_validate_json(row.state_json)
            except ValueError as exc:
                raise HTTPException(
                    status_code=409, detail="运行状态已损坏，请重新发起"
                ) from exc
            if state.pending is None:
                raise HTTPException(status_code=409, detail="没有待确认的操作")
            model_name = row.model
            repo.update_state(run_id, state, status=RUNNING_STATUS, user_id=scope)

        runtime = _runtime()

        def build_stream(cancelled: threading.Event) -> Iterator[dict[str, Any]]:
            yield run_start_event(
                run_id,
                model_name or "",
                doc_id=state.doc_id,
                draft_version=state.draft_version,
                max_steps=state.max_steps,
            )
            yield from runtime.resume(
                state,
                approved=payload.approved,
                model_name=model_name,
                is_cancelled=cancelled.is_set,
            )

        return _stream(
            run_id,
            request,
            scope,
            state,
            build_stream,
            _RunRecorder(
                database, run_id, approval="approved" if payload.approved else "rejected"
            ),
        )

    # ---- ③ 回放轨迹 ----------------------------------------------------

    @router.get("/api/agent/runs/{run_id}")
    def get_run(run_id: str, request: Request) -> dict[str, Any]:
        """返回 run + steps + invocations（前端刷新后回放整条轨迹）。"""

        scope = scope_user(request)
        with database.session_scope() as session:
            row = AgentRunRepository(session).get(run_id, user_id=scope)
            if row is None:
                raise HTTPException(status_code=404, detail="运行记录不存在")
            steps = AgentStepRepository(session).list_by_run(run_id, user_id=scope)
            calls = ToolInvocationRepository(session).list_by_run(run_id, user_id=scope)
            return {
                "run": run_to_dict(row),
                "steps": [step_to_dict(item) for item in steps],
                "invocations": [invocation_to_dict(item) for item in calls],
            }

    # ---- ④ 按会话列 run ------------------------------------------------

    @router.get("/api/agent/runs")
    def list_runs(
        request: Request,
        conversation_id: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """按会话列历史 run（``conversation_id`` 省略时列当前作用域的最近 run）。"""

        scope = scope_user(request)
        with database.session_scope() as session:
            rows = AgentRunRepository(session).list_by_conversation(
                conversation_id, user_id=scope, limit=limit
            )
            return {"runs": [run_to_dict(row) for row in rows]}

    # ---- ⑤ 前端配置 ----------------------------------------------------

    @router.get("/api/agent/config")
    def agent_config() -> dict[str, Any]:
        """前端 chips 开关与步数上限。

        ``model`` 取当前默认模型名；一个模型都没配时返回 ``None``（而不是 400）——
        面板要能正常渲染出「去设置里加个模型」的引导态。
        """

        model_name: str | None = None
        try:
            model_name = resolve_model(config, None).name
        except ZhijiError:
            model_name = None
        return {
            "todo_chip": TODO_CHIP_ENABLED,
            "max_steps": MAX_STEPS,
            "model": model_name,
        }

    return router


# ---- 模块级纯函数 ------------------------------------------------------


def _build_state(payload: AgentRunRequest, scope: str | None, *, run_id: str) -> AgentState:
    """把请求体转成初始 :class:`AgentState`（含 ``messages`` 的第一条用户消息）。

    ``scope_hint`` 由选区推导：有实际选区文本就是 ``selection``，否则 ``document``。
    system prompt 不在这里拼——Runtime 的 ``_ensure_system_prompt`` 是唯一入口，
    两处都拼会出现两条 system 消息。
    """

    selection = payload.selection
    has_selection = bool(selection is not None and selection.text.strip())
    hint: Literal["selection", "document"] = "selection" if has_selection else "document"
    return AgentState(
        run_id=run_id,
        user_id=scope,
        conversation_id=payload.conversation_id,
        doc_id=payload.doc_id,
        doc_title=payload.doc_title,
        draft_version=payload.draft_version,
        selection=selection,
        scope_hint=hint,
        messages=[{"role": "user", "content": payload.goal}],
        allow_write=payload.allow_write,
    )


def _final_status(state: AgentState, recorder: _RunRecorder) -> str:
    """推导 run 的收尾状态。

    优先级：挂起 > 取消 > 失败 > 成功。挂起排第一是因为它决定「能不能续跑」，
    判错会让一个还有 ``pending`` 的 run 被写成终态，用户点确认时只能拿到 409。
    """

    if state.pending is not None:
        return WAITING_APPROVAL_STATUS
    if recorder.final_status == "cancelled":
        return "cancelled"
    if recorder.error_message:
        return "failed"
    if recorder.final_status in _SUCCEEDED_STATUSES:
        return "succeeded"
    return "failed"
