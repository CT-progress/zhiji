"""SSE 事件协议：事件名常量、错误码、事件构造器。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §6。**这是前后端契约**：事件名与字段名
两侧硬编码同一份表，改动等于破坏协议，因此这里全部集中定义，代码里禁止裸字符串。

11 种事件：``run_start`` / ``step`` / ``delta`` / ``tool_call`` / ``tool_result`` /
``diff_proposal`` / ``approval_required`` / ``artifact`` / ``final`` / ``error`` / ``done``。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from enum import StrEnum
from typing import Any, Literal

from zhiji.agent.state import MAX_STEPS, PendingApproval

#: SSE ``tool_call.args_preview`` 上限（设计 §12）
ARGS_PREVIEW_LIMIT = 120
#: SSE ``tool_result.summary`` 上限（设计 §12）
SUMMARY_LIMIT = 160

#: 产物卡类型
ArtifactKind = Literal["note", "todo", "knowledge_doc"]
#: run 终态
FinalStatus = Literal["succeeded", "cancelled", "truncated"]


class EventType(StrEnum):
    """11 种 SSE 事件名，与 §6 表格逐行一致。"""

    RUN_START = "run_start"
    STEP = "step"
    DELTA = "delta"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    DIFF_PROPOSAL = "diff_proposal"
    APPROVAL_REQUIRED = "approval_required"
    ARTIFACT = "artifact"
    FINAL = "final"
    ERROR = "error"
    DONE = "done"


class ErrorCode(StrEnum):
    """错误码（设计 §12）。HTTP 侧映射：404 不存在/越权，409 状态冲突，422 参数非法。"""

    LLM_FAILED = "LLM_FAILED"
    TOOL_UNSUPPORTED = "TOOL_UNSUPPORTED"
    TOOL_TIMEOUT = "TOOL_TIMEOUT"
    TOOL_FAILED = "TOOL_FAILED"
    MAX_STEPS = "MAX_STEPS"
    TOKEN_BUDGET = "TOKEN_BUDGET"
    REPEAT_BLOCKED = "REPEAT_BLOCKED"
    APPROVAL_EXPIRED = "APPROVAL_EXPIRED"
    RUN_NOT_FOUND = "RUN_NOT_FOUND"
    RUN_STATE_CONFLICT = "RUN_STATE_CONFLICT"


def _as_code(code: str | ErrorCode) -> str:
    """错误码统一转字符串（``ErrorCode`` 是 ``StrEnum``，直接 str 即得值）。"""

    return code.value if isinstance(code, ErrorCode) else code


def clip_preview(text: str, limit: int) -> str:
    """截断到 ``limit`` 字符并加省略号；不改变原文语义，只控帧大小。"""

    if limit <= 0 or len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def args_preview(args: Mapping[str, Any] | None) -> str:
    """把工具参数压成单行预览（``tool_call.args_preview``，≤120 字）。"""

    payload = dict(args or {})
    try:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        raw = str(payload)
    return clip_preview(raw, ARGS_PREVIEW_LIMIT)


def summarize(text: str, limit: int = SUMMARY_LIMIT) -> str:
    """把文本压成单行摘要（``tool_result.summary``，≤160 字）。"""

    flat = " ".join(str(text).split())
    return clip_preview(flat, limit)


# ---- 事件构造器 --------------------------------------------------------
# 每个构造器只负责「字段名统一 + 截断」，不做业务判断。


def run_start_event(
    run_id: str,
    model: str,
    *,
    doc_id: str | None = None,
    draft_version: int = 0,
    max_steps: int = MAX_STEPS,
) -> dict[str, Any]:
    """``run_start``：面板状态点 → 思考中，前端记录 base 版本。"""

    return {
        "type": EventType.RUN_START.value,
        "run_id": run_id,
        "model": model,
        "doc_id": doc_id,
        "draft_version": draft_version,
        "max_steps": max_steps,
    }


def step_event(step_no: int, content: str, *, kind: Literal["llm"] = "llm") -> dict[str, Any]:
    """``step``：一轮 LLM 的文本产出（前端追加或合并 agent 气泡）。"""

    return {
        "type": EventType.STEP.value,
        "step_no": step_no,
        "kind": kind,
        "content": content,
    }


def delta_event(text: str) -> dict[str, Any]:
    """``delta``：流式文本增量（打字机）。"""

    return {"type": EventType.DELTA.value, "text": text}


def tool_call_event(
    step_no: int,
    call_id: str,
    name: str,
    args: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """``tool_call``：轨迹条新增一行，状态 ``running``。"""

    return {
        "type": EventType.TOOL_CALL.value,
        "step_no": step_no,
        "call_id": call_id,
        "name": name,
        "args_preview": args_preview(args),
    }


def tool_result_event(
    call_id: str,
    name: str,
    ok: bool,
    *,
    content: str = "",
    data: Mapping[str, Any] | None = None,
    latency_ms: int = 0,
    error: str | None = None,
) -> dict[str, Any]:
    """``tool_result``：轨迹条该行改状态，可展开看 ``data``。

    失败时 ``summary`` 取 ``error``——用户要看的是「为什么失败」，不是空内容。
    """

    return {
        "type": EventType.TOOL_RESULT.value,
        "call_id": call_id,
        "name": name,
        "ok": ok,
        "summary": summarize(content or error or ""),
        "data": dict(data or {}),
        "latency_ms": int(latency_ms),
        "error": error,
    }


def diff_proposal_event(
    call_id: str,
    doc_id: str | None,
    base_draft_version: int,
    diff: Mapping[str, Any],
) -> dict[str, Any]:
    """``diff_proposal``：面板出摘要卡 + 打开 ``DiffOverlay``。

    ``diff`` 是 :func:`zhiji.agent.diff.build_diff` 的返回值，这里只做字段摊平，
    不改结构（前端与落库的 ``proposal`` 必须完全一致，才能重放）。
    """

    return {
        "type": EventType.DIFF_PROPOSAL.value,
        "call_id": call_id,
        "doc_id": doc_id,
        "base_draft_version": base_draft_version,
        "mode": diff.get("mode", "blocks"),
        "blocks": list(diff.get("blocks") or []),
        "stats": dict(diff.get("stats") or {}),
    }


def approval_required_event(
    run_id: str,
    pending: PendingApproval | Mapping[str, Any],
) -> dict[str, Any]:
    """``approval_required``：锁定确认按钮、状态点 → 等待确认。

    ``pending`` 接受 :class:`~zhiji.agent.state.PendingApproval` 或它的
    ``model_dump()`` 结果（从 ``state_json`` 读回来的形态），只透出 UI 需要的三个字段。
    """

    if isinstance(pending, PendingApproval):
        payload: Mapping[str, Any] = pending.model_dump(mode="json")
    else:
        payload = pending
    return {
        "type": EventType.APPROVAL_REQUIRED.value,
        "run_id": run_id,
        "pending": {
            "tool_name": payload.get("tool_name", ""),
            "summary": payload.get("summary", ""),
            "base_draft_version": payload.get("base_draft_version", 0),
        },
    }


def artifact_event(kind: ArtifactKind, items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """``artifact``：产物卡片（笔记 / 待办 / 资料），可点跳转。"""

    return {
        "type": EventType.ARTIFACT.value,
        "kind": kind,
        "items": [dict(item) for item in items],
    }


def final_event(
    run_id: str,
    text: str,
    *,
    status: FinalStatus = "succeeded",
) -> dict[str, Any]:
    """``final``：状态点 → 就绪，结束 loading。"""

    return {
        "type": EventType.FINAL.value,
        "status": status,
        "text": text,
        "run_id": run_id,
    }


def error_event(
    code: str | ErrorCode,
    message: str,
    *,
    retryable: bool = False,
) -> dict[str, Any]:
    """``error``：轨迹条标红 + 一句话说明 + 「重试」按钮。"""

    return {
        "type": EventType.ERROR.value,
        "code": _as_code(code),
        "message": message,
        "retryable": retryable,
    }


def done_event(run_id: str) -> dict[str, Any]:
    """``done``：兜底收流（等价于 ``[DONE]``），前端据此关流。"""

    return {"type": EventType.DONE.value, "run_id": run_id}
