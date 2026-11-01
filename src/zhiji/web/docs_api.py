"""文档助手 API：文档 CRUD、素材取材、Markdown 导出与流式 AI 协作。"""

from __future__ import annotations

import asyncio
import json
import queue
import re
import threading
from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import quote
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from zhiji.config import ConfigManager
from zhiji.convert import markdown_to_html, markdown_to_text
from zhiji.errors import GenerationCancelledError
from zhiji.llm.client import LLMClient
from zhiji.storage import Database, TaskRepository
from zhiji.storage.doc_repository import DocRepository, doc_to_dict
from zhiji.storage.knowledge_repository import KnowledgeRepository
from zhiji.storage.note_repository import NoteRepository
from zhiji.storage.scope import ANY_USER, UserScope
from zhiji.storage.tables import TaskRow
from zhiji.tasks import TaskContext, TaskWorker

DocAction = Literal["summarize", "ask", "continue", "polish"]
DocFormat = Literal["markdown", "text", "html"]
SourceType = Literal["blank", "note", "knowledge"]
_QUEUE_EMPTY = object()


class DocCreate(BaseModel):
    title: str | None = Field(default=None, max_length=240)
    content: str = Field(default="", max_length=1_000_000)
    format: DocFormat = "markdown"
    source_type: SourceType = "blank"
    source_id: str | None = Field(default=None, max_length=36)


class DocUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=240)
    content: str | None = Field(default=None, max_length=1_000_000)
    format: DocFormat | None = None


class AssistRequest(BaseModel):
    action: DocAction
    instruction: str = Field(default="", max_length=4_000)
    content: str | None = Field(default=None, max_length=1_000_000)
    selection: str | None = Field(default=None, max_length=200_000)
    model_name: str | None = Field(default=None, max_length=120)


class DocConvertRequest(BaseModel):
    target_format: Literal["html", "text"] = "html"


class DocBatchRequest(BaseModel):
    doc_ids: list[str] = Field(default_factory=list)
    action: Literal["convert"] = "convert"
    target_format: Literal["html", "text"] = "html"


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _queue_get(target: queue.Queue, timeout: float):
    try:
        return target.get(timeout=timeout)
    except queue.Empty:
        return _QUEUE_EMPTY


def _clean_title(value: str) -> str:
    return " ".join(str(value or "").split())[:240]


def _clip(value: str, limit: int = 120_000) -> str:
    text = str(value or "")
    if len(text) <= limit:
        return text
    return text[:limit] + "\n\n[正文过长，已在当前请求中截断]"


def _build_assist_messages(
    *,
    action: DocAction,
    title: str,
    content: str,
    instruction: str,
    selection: str,
) -> list[dict]:
    system = (
        "你是知记的文档协作助手。你帮助用户阅读、总结、续写和润色中文文档。\n"
        "严格遵守：只输出用户要求的结果本身，不要解释你的工作流程，不要添加“以下是”之类的前言。\n"
        "保留原文事实与语气，不虚构文档中没有的信息；不确定时直接指出信息不足。\n"
        "输出使用 Markdown；除非任务要求，否则不要重复整篇原文。"
    )
    context = f"文档标题：{title}\n\n<document>\n{_clip(content)}\n</document>"
    if action == "summarize":
        task = (
            "请把文档整理成一份可快速阅读的摘要：先用一句话给出核心结论，再列出 3-6 个要点，"
            "最后补充需要进一步确认的问题（如果存在）。"
        )
    elif action == "ask":
        task = f"请只依据文档回答下面的问题，并明确区分文档事实与你的推断：\n{instruction.strip()}"
    elif action == "continue":
        task = (
            "请顺着文档当前的思路和语气自然续写 2-4 段。不要重复已有内容，不要写总结，"
            "直接从续写正文开始。"
        )
        if instruction.strip():
            task += f"\n续写方向：{instruction.strip()}"
    else:
        target = selection.strip() or content.strip()
        task = (
            "请润色下面的文本：保持事实、观点和段落结构不变，改善表达、衔接和节奏。"
            "只输出润色后的文本。\n\n<selection>\n"
            f"{_clip(target, 80_000)}\n</selection>"
        )
        if instruction.strip():
            task += f"\n额外要求：{instruction.strip()}"
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": f"{context}\n\n任务：\n{task}"},
    ]


def create_docs_router(
    database: Database,
    scope_user: Callable[[Request], str | None],
    *,
    config: ConfigManager,
    resolve_model: Callable[[ConfigManager, str | None], Any],
    resolve_worker: Callable[[], TaskWorker],
) -> APIRouter:
    """构建工作区④的文档助手路由。"""

    router = APIRouter()

    @router.get("/api/docs/stats")
    def docs_stats(request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            return {"stats": DocRepository(session).stats(user_id=scope)}

    @router.get("/api/docs/sources")
    def list_sources(request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            return {"sources": DocRepository(session).source_options(user_id=scope)}

    @router.get("/api/docs")
    def list_docs(request: Request, q: str | None = None) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            rows = DocRepository(session).list(q=q, user_id=scope)
            return {"documents": [doc_to_dict(row) for row in rows]}

    @router.post("/api/docs")
    def create_doc(payload: DocCreate, request: Request) -> dict:
        scope = scope_user(request)
        title = _clean_title(payload.title or "") or "无标题文档"
        content = payload.content
        source_id = None
        with database.session_scope() as session:
            if payload.source_type == "note":
                if not payload.source_id:
                    raise HTTPException(status_code=400, detail="请选择来源笔记")
                source = NoteRepository(session).get(payload.source_id, user_id=scope)
                if source is None:
                    raise HTTPException(status_code=404, detail="来源笔记不存在")
                title = _clean_title(payload.title or "") or _clean_title(source.title) or "无标题文档"
                content = source.content or ""
                source_id = source.id
            elif payload.source_type == "knowledge":
                if not payload.source_id:
                    raise HTTPException(status_code=400, detail="请选择知识库资料")
                source_doc = KnowledgeRepository(session).get_document(
                    payload.source_id, user_id=scope
                )
                if source_doc is None:
                    raise HTTPException(status_code=404, detail="来源资料不存在")
                title = (
                    _clean_title(payload.title or "")
                    or _clean_title(source_doc.title)
                    or "无标题文档"
                )
                content = source_doc.content_markdown or source_doc.content_text or ""
                source_id = source_doc.id
            row = DocRepository(session).create(
                title=title,
                content=content,
                format=payload.format,
                source_type=payload.source_type,
                source_id=source_id,
                user_id=scope,
            )
            return {"document": doc_to_dict(row, include_content=True)}

    @router.get("/api/docs/{doc_id}")
    def get_doc(doc_id: str, request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            row = DocRepository(session).get(doc_id, user_id=scope)
            if row is None:
                raise HTTPException(status_code=404, detail="文档不存在")
            return {"document": doc_to_dict(row, include_content=True)}

    @router.put("/api/docs/{doc_id}")
    def update_doc(doc_id: str, payload: DocUpdate, request: Request) -> dict:
        scope = scope_user(request)
        fields = payload.model_dump(exclude_unset=True)
        if "title" in fields:
            fields["title"] = _clean_title(fields["title"] or "") or "无标题文档"
        with database.session_scope() as session:
            row = DocRepository(session).update(doc_id, user_id=scope, **fields)
            if row is None:
                raise HTTPException(status_code=404, detail="文档不存在")
            return {"document": doc_to_dict(row, include_content=True)}

    @router.delete("/api/docs/{doc_id}")
    def delete_doc(doc_id: str, request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            if not DocRepository(session).delete(doc_id, user_id=scope):
                raise HTTPException(status_code=404, detail="文档不存在")
            return {"ok": True}

    @router.get("/api/docs/{doc_id}/export")
    def export_doc(
        doc_id: str,
        request: Request,
        target_format: Literal["markdown", "text", "html"] | None = None,
    ) -> Response:
        scope = scope_user(request)
        with database.session_scope() as session:
            row = DocRepository(session).get(doc_id, user_id=scope)
            if row is None:
                raise HTTPException(status_code=404, detail="文档不存在")
            title = row.title or "文档"
            content = row.content or ""
            doc_format = target_format or row.format
            if doc_format == "html":
                content = markdown_to_html(content)
        safe = re.sub(r'[\\/:*?"<>|\s]+', "-", title).strip(".-") or "document"
        suffix = {".markdown": ".md", "markdown": ".md", "text": ".txt", "html": ".html"}.get(doc_format, ".md")
        filename = safe + suffix
        media_type = {
            "markdown": "text/markdown",
            "text": "text/plain",
            "html": "text/html",
        }.get(doc_format, "text/plain")
        disposition = (
            'attachment; filename="document.md"; '
            f"filename*=UTF-8''{quote(filename)}"
        )
        return Response(
            content=content,
            media_type=f"{media_type}; charset=utf-8",
            headers={"Content-Disposition": disposition},
        )

    @router.post("/api/docs/{doc_id}/assist/stream")
    def assist_stream(
        doc_id: str, payload: AssistRequest, request: Request
    ) -> StreamingResponse:
        scope = scope_user(request)
        with database.session_scope() as session:
            row = DocRepository(session).get(doc_id, user_id=scope)
            if row is None:
                raise HTTPException(status_code=404, detail="文档不存在")
            title = row.title
            stored_content = row.content or ""
        content = payload.content if payload.content is not None else stored_content
        if not content.strip():
            raise HTTPException(status_code=400, detail="文档还是空的，请先写一点内容")
        if payload.action == "ask" and not payload.instruction.strip():
            raise HTTPException(status_code=400, detail="请输入要问文档的问题")
        if payload.action == "polish" and not (payload.selection or "").strip() and not content.strip():
            raise HTTPException(status_code=400, detail="没有可润色的文本")

        model = resolve_model(config, payload.model_name)
        messages = _build_assist_messages(
            action=payload.action,
            title=title,
            content=content,
            instruction=payload.instruction,
            selection=payload.selection or "",
        )

        async def event_source():
            events: queue.Queue = queue.Queue()
            cancelled = threading.Event()
            loop = asyncio.get_running_loop()

            def work() -> None:
                try:
                    events.put({"meta": {"model": model.name, "action": payload.action}})
                    for chunk in LLMClient(model).stream_chunks(messages):
                        if cancelled.is_set():
                            break
                        events.put({"delta": chunk})
                    events.put({"done": True})
                except Exception as exc:  # noqa: BLE001
                    events.put({"error": {"message": str(exc)}})
                    events.put({"done": True})
                finally:
                    events.put(None)

            threading.Thread(target=work, daemon=True).start()
            try:
                while True:
                    if await request.is_disconnected():
                        cancelled.set()
                        break
                    item = await loop.run_in_executor(None, _queue_get, events, 0.5)
                    if item is _QUEUE_EMPTY:
                        continue
                    if item is None:
                        break
                    yield _sse(item)
            finally:
                cancelled.set()

        return StreamingResponse(
            event_source(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ---- 批处理与异步转换（阶段 D） -------------------------------------
    DOC_CONVERT_TASK_TYPE = "doc.convert"

    def _task_public(row: TaskRow) -> dict:
        def _iso(value) -> str | None:
            return value.isoformat() if value is not None else None

        try:
            result = json.loads(row.result_json) if row.result_json else None
        except json.JSONDecodeError:
            result = None
        return {
            "id": row.id,
            "type": row.type,
            "status": row.status,
            "priority": row.priority,
            "progress": row.progress,
            "payload": json.loads(row.payload_json or "{}"),
            "result": result,
            "error": row.error,
            "created_at": _iso(row.created_at),
            "updated_at": _iso(row.updated_at),
            "started_at": _iso(row.started_at),
            "finished_at": _iso(row.finished_at),
            "parent_id": row.parent_id,
        }

    def _batch_tasks(session, batch_id: str, *, user_id: UserScope) -> list[TaskRow]:
        stmt = (
            select(TaskRow)
            .where(TaskRow.parent_id == batch_id)
            .order_by(TaskRow.created_at, TaskRow.id)
        )
        if user_id is None:
            stmt = stmt.where(TaskRow.user_id.is_(None))
        elif user_id is not ANY_USER:
            stmt = stmt.where(TaskRow.user_id == user_id)
        return list(session.scalars(stmt))

    def _batch_summary(tasks: list[TaskRow]) -> dict:
        summary = {
            "total": len(tasks),
            "pending": 0,
            "running": 0,
            "succeeded": 0,
            "failed": 0,
            "cancelled": 0,
        }
        for task in tasks:
            status = task.status
            if status in summary:
                summary[status] += 1
        done = summary["succeeded"] + summary["failed"] + summary["cancelled"]
        summary["progress"] = round(done * 100 / summary["total"]) if summary["total"] else 0
        return summary

    def _install_handlers(active: TaskWorker) -> None:
        """把文档转换处理器注册进 worker（幂等，setdefault 不覆盖）。"""

        def convert_handler(context: TaskContext) -> dict[str, Any]:
            payload = context.payload
            doc_id = str(payload.get("doc_id") or "")
            target_format = str(payload.get("target_format") or "html")
            batch_id = str(payload.get("batch_id") or "")
            if not doc_id or target_format not in {"html", "text"}:
                raise ValueError("文档转换任务参数不完整")
            context.report(5)
            with database.session_scope() as session:
                source = DocRepository(session).get(doc_id, user_id=context.user_id)
                if source is None:
                    raise ValueError("文档不存在或无权访问")
                title = source.title or "文档"
                content = source.content or ""
            if context.is_cancelled():
                raise GenerationCancelledError("文档转换已取消")
            context.report(30)
            if target_format == "html":
                converted = markdown_to_html(content)
            else:
                converted = markdown_to_text(content)
            if context.is_cancelled():
                raise GenerationCancelledError("文档转换已取消")
            context.report(70)
            with database.session_scope() as session:
                repo = DocRepository(session)
                existing = repo.find_conversion(
                    source_id=doc_id,
                    format=target_format,
                    batch_id=batch_id,
                    user_id=context.user_id,
                )
                if existing is not None:
                    return {
                        "document": doc_to_dict(existing, include_content=True),
                        "reused": True,
                    }
                row = repo.create(
                    title=f"{title}（{target_format}）",
                    content=converted,
                    format=target_format,
                    source_type="conversion",
                    source_id=doc_id,
                    batch_id=batch_id or None,
                    user_id=context.user_id,
                )
                document = doc_to_dict(row, include_content=True)
            context.report(100)
            context.emit(
                {
                    "stage": "done",
                    "document_id": document["id"],
                    "format": target_format,
                    "message": "转换完成",
                }
            )
            return {"document": document}

        active.handlers.setdefault(DOC_CONVERT_TASK_TYPE, convert_handler)

    def _get_worker() -> TaskWorker:
        active = resolve_worker()
        _install_handlers(active)
        return active

    @router.post("/api/docs/{doc_id}/convert")
    def convert_doc(
        doc_id: str, payload: DocConvertRequest, request: Request
    ) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            row = DocRepository(session).get(doc_id, user_id=scope)
            if row is None:
                raise HTTPException(status_code=404, detail="文档不存在")
        worker = _get_worker()
        batch_id = str(uuid4())
        task_id = worker.submit(
            task_type=DOC_CONVERT_TASK_TYPE,
            payload={"doc_id": doc_id, "target_format": payload.target_format, "batch_id": batch_id},
            user_id=scope,
            parent_id=batch_id,
        )
        with database.session_scope() as session:
            task = TaskRepository(session).get(task_id, user_id=scope)
            return {"batch_id": batch_id, "task": _task_public(task)}

    @router.post("/api/docs/batch")
    def batch_convert(payload: DocBatchRequest, request: Request) -> dict:
        scope = scope_user(request)
        doc_ids = [str(item).strip() for item in payload.doc_ids if str(item).strip()]
        if not doc_ids:
            raise HTTPException(status_code=400, detail="请至少选择一篇文档")
        with database.session_scope() as session:
            repo = DocRepository(session)
            for doc_id in doc_ids:
                if repo.get(doc_id, user_id=scope) is None:
                    raise HTTPException(status_code=404, detail=f"文档不存在: {doc_id}")
        worker = _get_worker()
        batch_id = str(uuid4())
        task_ids: list[str] = []
        for doc_id in doc_ids:
            task_id = worker.submit(
                task_type=DOC_CONVERT_TASK_TYPE,
                payload={
                    "doc_id": doc_id,
                    "target_format": payload.target_format,
                    "batch_id": batch_id,
                },
                user_id=scope,
                parent_id=batch_id,
            )
            task_ids.append(task_id)
        with database.session_scope() as session:
            tasks = [TaskRepository(session).get(tid, user_id=scope) for tid in task_ids]
            return {
                "batch_id": batch_id,
                "tasks": [_task_public(task) for task in tasks if task is not None],
                "summary": _batch_summary([task for task in tasks if task is not None]),
            }

    @router.get("/api/docs/batches/{batch_id}")
    def batch_status(batch_id: str, request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            tasks = _batch_tasks(session, batch_id, user_id=scope)
            if not tasks:
                raise HTTPException(status_code=404, detail="批处理不存在")
            return {
                "batch_id": batch_id,
                "tasks": [_task_public(task) for task in tasks],
                "summary": _batch_summary(tasks),
            }

    @router.post("/api/docs/batches/{batch_id}/run")
    def batch_retry(batch_id: str, request: Request) -> dict:
        scope = scope_user(request)
        worker = _get_worker()
        with database.session_scope() as session:
            tasks = _batch_tasks(session, batch_id, user_id=scope)
            if not tasks:
                raise HTTPException(status_code=404, detail="批处理不存在")
            retried: list[str] = []
            for task in tasks:
                if task.status in {"failed", "cancelled"}:
                    TaskRepository(session).requeue(task.id, reason="batch_retry")
                    retried.append(task.id)
        if retried:
            worker.wake()
        return {"batch_id": batch_id, "retried": retried, "count": len(retried)}

    @router.delete("/api/docs/batches/{batch_id}/artifacts")
    def batch_delete_artifacts(batch_id: str, request: Request) -> dict:
        scope = scope_user(request)
        deleted: list[str] = []
        with database.session_scope() as session:
            repo = DocRepository(session)
            rows = repo.list(batch_id=batch_id, user_id=scope)
            for row in rows:
                if (
                    row.source_type == "conversion"
                    and row.batch_id == batch_id
                    and repo.delete(row.id, user_id=scope)
                ):
                    deleted.append(row.id)
        return {"batch_id": batch_id, "deleted": deleted, "count": len(deleted)}

    return router