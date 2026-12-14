"""知识库 API：资料库、资料导入、混合检索与流式问答。"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import queue
import re
import threading
from collections.abc import Callable
from pathlib import Path, PurePath
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from zhiji.config import ConfigManager
from zhiji.knowledge import (
    TEXT_MIME_TYPES,
    KnowledgeImportError,
    extract_binary_document,
    extract_document_text,
    split_text,
)
from zhiji.llm.client import LLMClient
from zhiji.storage import Database
from zhiji.storage.knowledge_repository import (
    EmbeddingBuildConflict,
    KnowledgeRepository,
    document_to_dict,
    library_to_dict,
)
from zhiji.storage.note_repository import NoteRepository
from zhiji.storage.tables import KnowledgeImportRow

_QUEUE_EMPTY = object()
logger = logging.getLogger(__name__)
_active_index_builds: set[str] = set()
_active_index_builds_lock = threading.Lock()


class LibraryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str = Field(default="", max_length=1000)
    color: str = Field(default="accent", max_length=16)


class LibraryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    color: str | None = Field(default=None, max_length=16)


class DocumentImport(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    title: str | None = Field(default=None, max_length=240)
    content: str
    mime_type: str | None = Field(default=None, max_length=120)


class DocumentRename(BaseModel):
    title: str = Field(min_length=1, max_length=240)


class ImportReview(BaseModel):
    title: str = Field(min_length=1, max_length=240)
    tags: list[str] = Field(default_factory=list, max_length=30)

class NoteImport(BaseModel):
    note_id: str = Field(min_length=1, max_length=36)
    title: str | None = Field(default=None, max_length=240)
    library_id: str | None = Field(default=None, max_length=36)


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    library_id: str | None = None
    model_name: str | None = None
    top_k: int = Field(default=6, ge=1, le=12)
    tags: list[str] = Field(default_factory=list, max_length=20)
    source_type: str | None = Field(default=None, max_length=24)
    mime_type: str | None = Field(default=None, max_length=120)
    analyze_intent: bool = False


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _queue_get(target: queue.Queue, timeout: float):
    try:
        return target.get(timeout=timeout)
    except queue.Empty:
        return _QUEUE_EMPTY


def _clean_text(value: str, *, fallback: str = "") -> str:
    return " ".join(str(value or "").split()) or fallback


def _library_payload(row, stats: dict[str, int] | None = None) -> dict:
    payload = library_to_dict(row)
    payload.update(stats or {"document_count": 0, "char_count": 0})
    return payload


def _document_payload(
    row, stats: dict[str, int | str] | None = None, *, content: bool = False
) -> dict:
    values = stats or {}
    payload = document_to_dict(
        row,
        chunk_count=int(values.get("chunk_count", 0)),
        char_count=int(values.get("char_count", 0)),
        include_content=content,
    )
    payload.update({key: value for key, value in values.items() if key not in {"chunk_count", "char_count"}})
    return payload


def _build_ask_messages(question: str, sources: list[dict]) -> list[dict]:
    context = []
    for index, source in enumerate(sources, start=1):
        context.append(
            f"[{index}] 资料《{source['document']['title']}》"
            f"（资料库：{source['library']['name']}，片段 {source['chunk']['ordinal'] + 1}）\n"
            f"{source['chunk']['text']}"
        )
    system = (
        "你是知记的知识库问答助手。只依据给出的资料片段回答，不要编造资料中没有的事实。\n"
        "回答使用中文，结构清晰。引用资料时必须在句末标注对应的 [编号]，可同时引用多个编号。\n"
        "默认使用纯文本回答，不要使用 Markdown 标题、列表、表格、加粗或代码围栏；只有用户明确要求 Markdown 格式时才使用 Markdown。\n"
        "如果资料不足，明确说明“现有资料不足以回答”，并指出还需要补充什么。\n\n"
        "可用资料：\n\n"
        + "\n\n".join(context)
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": question},
    ]


def create_knowledge_router(
    database: Database,
    scope_user: Callable[[Request], str | None],
    *,
    config: ConfigManager,
    resolve_model: Callable[[ConfigManager, str | None], Any],
    original_files_dir: Path | None = None,
) -> APIRouter:
    """构建工作区③的知识库路由。"""

    router = APIRouter()
    index_build_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
    index_worker_started = False

    def page_aware_chunks(text: str, chunks: list[dict]) -> list[dict]:
        headings = list(re.finditer(r"(?m)^## 第 (\d+) 页$", text))
        if not headings:
            return chunks
        spans = [
            (match.start(), headings[index + 1].start() if index + 1 < len(headings) else len(text), int(match.group(1)))
            for index, match in enumerate(headings)
        ]
        for chunk in chunks:
            chunk["page_numbers"] = [
                page for start, end, page in spans
                if chunk["start_offset"] < end and chunk["end_offset"] > start
            ]
        return chunks

    def original_file_path(key: str | None) -> Path | None:
        if not key or original_files_dir is None or not re.fullmatch(r"[0-9a-f]{32}\.pdf", key):
            return None
        return original_files_dir / key

    def launch_index_build(build_id: str, scope) -> bool:
        nonlocal index_worker_started
        with _active_index_builds_lock:
            if build_id in _active_index_builds:
                return False
            _active_index_builds.add(build_id)

        index_build_queue.put((build_id, scope))
        if not index_worker_started:
            index_worker_started = True

            def run_queue() -> None:
                while True:
                    queued_id, queued_scope = index_build_queue.get()
                    try:
                        with database.session_scope() as session:
                            KnowledgeRepository(session).run_embedding_build(
                                queued_id, user_id=queued_scope
                            )
                    except Exception as exc:
                        logger.exception("Knowledge index task failed unexpectedly: %s", queued_id)
                        try:
                            with database.session_scope() as session:
                                build = KnowledgeRepository(session).embedding_build(
                                    queued_id, user_id=queued_scope
                                )
                                if build and build.status in {"queued", "running"}:
                                    build.status = "failed"
                                    build.error = str(exc) or "Index task exited unexpectedly"
                                    session.commit()
                        except Exception:
                            logger.exception("Could not persist index task failure: %s", queued_id)
                    finally:
                        with _active_index_builds_lock:
                            _active_index_builds.discard(queued_id)
                        index_build_queue.task_done()

            threading.Thread(target=run_queue, name="knowledge-index-queue", daemon=True).start()
        return True

    @router.post("/api/knowledge/index-builds")
    def create_index_build(payload: dict, request: Request) -> dict:
        scope = scope_user(request)
        library_id = payload.get("library_id")
        document_ids = payload.get("document_ids")
        if document_ids is not None and (not isinstance(document_ids, list) or not all(isinstance(item, str) for item in document_ids)):
            raise HTTPException(status_code=400, detail="资料选择格式无效")
        if document_ids is not None and not document_ids:
            raise HTTPException(status_code=400, detail="请至少选择一份资料")
        with database.session_scope() as session:
            repo = KnowledgeRepository(session)
            if library_id and repo.get_library(library_id, user_id=scope) is None:
                raise HTTPException(status_code=404, detail="资料库不存在")
            if document_ids is not None:
                for document_id in document_ids:
                    if repo.get_document(document_id, user_id=scope) is None:
                        raise HTTPException(status_code=404, detail="所选资料不存在")
            try:
                build = repo.start_embedding_build(
                    library_id=library_id, user_id=scope, document_ids=document_ids
                )
            except EmbeddingBuildConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if not build.total:
                raise HTTPException(status_code=409, detail="所选资料没有待构建的向量切块")
            build_id = build.id
            response = {"id": build.id, "status": build.status, "total": build.total, "completed": 0}

        launch_index_build(build_id, scope)
        return response

    @router.get("/api/knowledge/index-builds")
    def list_index_builds(request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = KnowledgeRepository(session)
            builds = repo.list_embedding_builds(user_id=scope)
            status_order = {"running": 0, "queued": 1, "failed": 2}
            builds.sort(key=lambda build: (status_order.get(build.status, 3), build.created_at))
            documents = repo.list_documents(user_id=scope)
            build_payloads = []
            for build in builds:
                selected_ids = json.loads(build.document_ids_json or "[]")
                progress_by_document = repo.embedding_build_document_progress(build, user_id=scope)
                task_documents = [
                    document for document in documents
                    if (
                        document.id in selected_ids
                        if selected_ids
                        else (not build.library_id or document.library_id == build.library_id)
                    )
                ]
                build_payloads.append({
                    "id": build.id,
                    "status": build.status,
                    "total": build.total,
                    "completed": build.completed,
                    "error": build.error,
                    "document_ids": selected_ids,
                    "document_titles": [document.title for document in task_documents],
                    "documents": [
                        {
                            "id": document.id,
                            "title": document.title,
                            "status": build.status,
                            **progress_by_document.get(document.id, {"total": 0, "completed": 0}),
                        }
                        for document in task_documents
                    ],
                    "updated_at": build.updated_at.isoformat(),
                })
            payload = {"builds": build_payloads}
        # The queue is process-local, while queued state is durable. Re-enqueue
        # after a restart in creation order when the UI resumes polling.
        queued_builds = sorted(
            (build for build in builds if build.status == "queued"),
            key=lambda build: build.created_at,
        )
        for build in queued_builds:
            launch_index_build(build.id, scope)
        return payload

    @router.get("/api/knowledge/index-builds/{build_id}")
    def get_index_build(build_id: str, request: Request) -> dict:
        with database.session_scope() as session:
            build = KnowledgeRepository(session).embedding_build(
                build_id, user_id=scope_user(request)
            )
            if build is None:
                raise HTTPException(status_code=404, detail="索引任务不存在")
            return {
                "id": build.id, "status": build.status, "model": build.model_id,
                "total": build.total, "completed": build.completed, "error": build.error,
                "document_ids": json.loads(build.document_ids_json or "[]"),
                "updated_at": build.updated_at.isoformat(),
            }

    @router.post("/api/knowledge/index-builds/{build_id}/retry")
    def retry_index_build(build_id: str, request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = KnowledgeRepository(session)
            build = repo.embedding_build(build_id, user_id=scope)
            if build is None:
                raise HTTPException(status_code=404, detail="索引任务不存在")
            with _active_index_builds_lock:
                is_active = build_id in _active_index_builds
            if build.status == "running" and is_active:
                return {
                    "id": build.id,
                    "status": build.status,
                    "total": build.total,
                    "completed": build.completed,
                    "document_ids": json.loads(build.document_ids_json or "[]"),
                }
            total = build.total
            completed = build.completed
            document_ids = json.loads(build.document_ids_json or "[]")
            build.status = "queued"
            build.error = ""
            retry_id = build.id

        launched = launch_index_build(retry_id, scope)
        return {
            "id": retry_id,
            "status": "queued" if launched else "running",
            "total": total,
            "completed": completed,
            "document_ids": document_ids,
        }

    def import_payload(row: KnowledgeImportRow) -> dict:
        return {
            "id": row.id, "library_id": row.library_id, "filename": row.filename,
            "title": row.title, "mime_type": row.mime_type, "size": row.size,
            "status": row.status, "error_code": row.error_code, "error": row.error,
            "text": row.content_text, "tags": json.loads(row.tags_json or "[]"),
            "document_id": row.document_id,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }

    @router.get("/api/knowledge/stats")
    def knowledge_stats(request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            return {"stats": KnowledgeRepository(session).stats(user_id=scope)}

    # ---- Libraries ----

    @router.get("/api/knowledge/libraries")
    def list_libraries(request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = KnowledgeRepository(session)
            rows = repo.list_libraries(user_id=scope)
            stats = repo.library_stats([row.id for row in rows], user_id=scope)
            return {
                "libraries": [
                    _library_payload(row, stats.get(row.id)) for row in rows
                ]
            }

    @router.post("/api/knowledge/libraries")
    def create_library(payload: LibraryCreate, request: Request) -> dict:
        scope = scope_user(request)
        name = _clean_text(payload.name)
        if not name:
            raise HTTPException(status_code=400, detail="资料库名称不能为空")
        with database.session_scope() as session:
            row = KnowledgeRepository(session).create_library(
                name=name,
                description=payload.description.strip(),
                color=payload.color.strip() or "accent",
                user_id=scope,
            )
            return {"library": _library_payload(row)}

    @router.get("/api/knowledge/libraries/{library_id}")
    def get_library(library_id: str, request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = KnowledgeRepository(session)
            row = repo.get_library(library_id, user_id=scope)
            if row is None:
                raise HTTPException(status_code=404, detail="资料库不存在")
            stats = repo.library_stats([row.id], user_id=scope).get(row.id)
            return {"library": _library_payload(row, stats)}

    @router.patch("/api/knowledge/libraries/{library_id}")
    def update_library(library_id: str, payload: LibraryUpdate, request: Request) -> dict:
        scope = scope_user(request)
        fields = payload.model_dump(exclude_unset=True)
        if "name" in fields:
            fields["name"] = _clean_text(fields["name"])
            if not fields["name"]:
                raise HTTPException(status_code=400, detail="资料库名称不能为空")
        if "description" in fields and fields["description"] is not None:
            fields["description"] = fields["description"].strip()
        if "color" in fields and fields["color"] is not None:
            fields["color"] = fields["color"].strip() or "accent"
        with database.session_scope() as session:
            row = KnowledgeRepository(session).update_library(
                library_id, user_id=scope, **fields
            )
            if row is None:
                raise HTTPException(status_code=404, detail="资料库不存在")
            return {"library": _library_payload(row)}

    @router.delete("/api/knowledge/libraries/{library_id}")
    def delete_library(library_id: str, request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = KnowledgeRepository(session)
            originals = repo.documents_with_originals(library_id, user_id=scope)
            keys = [row.original_file_key for row in originals]
            imports = session.scalars(
                select(KnowledgeImportRow).where(
                    KnowledgeImportRow.library_id == library_id,
                    KnowledgeImportRow.user_id == scope,
                )
            ).all()
            import_keys = [row.original_file_key for row in imports]
            if not repo.delete_library(library_id, user_id=scope):
                raise HTTPException(status_code=404, detail="资料库不存在")
        for key in keys:
            path = original_file_path(key)
            if path:
                path.unlink(missing_ok=True)
        if original_files_dir is not None:
            for key in import_keys:
                if key and re.fullmatch(r"[0-9a-f]{32}\.pdf", key):
                    (original_files_dir / f"pending-{key}").unlink(missing_ok=True)
        return {"ok": True}

    # ---- Documents ----

    @router.get("/api/knowledge/documents")
    def list_documents(request: Request, library_id: str | None = None) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = KnowledgeRepository(session)
            rows = repo.list_documents(library_id=library_id, user_id=scope)
            stats = repo.document_stats([row.id for row in rows], user_id=scope)
            library_names = {row.id: row.name for row in repo.list_libraries(user_id=scope)}
            return {
                "documents": [
                    {**_document_payload(row, stats.get(row.id)), "library_name": library_names.get(row.library_id, "")}
                    for row in rows
                ]
            }

    @router.get("/api/knowledge/libraries/{library_id}/imports")
    def list_imports(library_id: str, request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = KnowledgeRepository(session)
            if repo.get_library(library_id, user_id=scope) is None:
                raise HTTPException(status_code=404, detail="资料库不存在")
            stmt = select(KnowledgeImportRow).where(KnowledgeImportRow.library_id == library_id)
            if scope is None:
                stmt = stmt.where(KnowledgeImportRow.user_id.is_(None))
            else:
                stmt = stmt.where(KnowledgeImportRow.user_id == scope)
            rows = session.scalars(stmt.order_by(KnowledgeImportRow.created_at.desc())).all()
            return {"imports": [import_payload(row) for row in rows]}

    @router.post("/api/knowledge/libraries/{library_id}/imports")
    async def create_import(library_id: str, request: Request, filename: str = Query(...)) -> dict:
        scope = scope_user(request)
        safe_name = PurePath(filename).name
        if not safe_name:
            raise HTTPException(status_code=400, detail="文件名不能为空")
        data = await request.body()
        import_id = str(uuid4())
        extension = PurePath(safe_name).suffix.lower()
        key = f"{import_id.replace('-', '')}.pdf" if extension == ".pdf" else None
        try:
            if extension in {".txt", ".md", ".markdown", ".csv", ".json", ".html", ".htm"}:
                try:
                    raw_text = data.decode("utf-8-sig")
                except UnicodeDecodeError as exc:
                    raise KnowledgeImportError("文本编码不是 UTF-8，请另存为 UTF-8 后重试") from exc
                text, parsed_extension = extract_document_text(safe_name, raw_text)
                mime_type = mimetypes.guess_type(safe_name)[0] or TEXT_MIME_TYPES.get(parsed_extension, "text/plain")
            else:
                text, parsed_extension = extract_binary_document(safe_name, data)
                mime_type = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
            chunks = page_aware_chunks(text, split_text(text))
            if not chunks:
                raise KnowledgeImportError("未能从文件中提取可检索文本；如果是扫描版 PDF，当前版本暂不支持 OCR")
            non_space_chars = len(re.sub(r"\s", "", text))
            status = "failed" if non_space_chars < 20 else "pending"
            error_code = "low_text" if status == "failed" else ""
            error = "仅提取到少量文本，可能是扫描版文件或文件内容为空；请检查预览或更换文件" if status == "failed" else ""
            if key and original_files_dir is not None:
                original_files_dir.mkdir(parents=True, exist_ok=True)
                (original_files_dir / f"pending-{key}").write_bytes(data)
            with database.session_scope() as session:
                if KnowledgeRepository(session).get_library(library_id, user_id=scope) is None:
                    raise HTTPException(status_code=404, detail="资料库不存在")
                row = KnowledgeImportRow(
                    id=import_id, library_id=library_id, user_id=scope,
                    filename=safe_name, title=PurePath(safe_name).stem[:240],
                    mime_type=mime_type, size=len(data), content_text=text,
                    content_markdown=text, status=status, error_code=error_code,
                    error=error, original_file_key=key,
                )
                session.add(row)
                session.flush()
                return {"import": import_payload(row)}
        except Exception as exc:  # noqa: BLE001 - parser libraries expose format-specific exception types
            try:
                with database.session_scope() as session:
                    if KnowledgeRepository(session).get_library(library_id, user_id=scope) is None:
                        raise HTTPException(status_code=404, detail="资料库不存在")
                    row = KnowledgeImportRow(
                        id=import_id, library_id=library_id, user_id=scope,
                        filename=safe_name, title=PurePath(safe_name).stem[:240],
                        mime_type=mimetypes.guess_type(safe_name)[0] or "application/octet-stream",
                        size=len(data), status="failed", error_code="parse_failed", error=str(exc),
                    )
                    session.add(row)
                    session.flush()
                    return {"import": import_payload(row)}
            except Exception:
                if key and original_files_dir is not None:
                    (original_files_dir / f"pending-{key}").unlink(missing_ok=True)
                raise

    @router.patch("/api/knowledge/imports/{import_id}")
    def review_import(import_id: str, payload: ImportReview, request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            row = session.get(KnowledgeImportRow, import_id)
            if row is None or row.user_id != scope:
                raise HTTPException(status_code=404, detail="导入记录不存在")
            if row.status != "pending":
                raise HTTPException(status_code=409, detail="当前导入记录不可编辑")
            row.title = _clean_text(payload.title)[:240]
            row.tags_json = json.dumps(list(dict.fromkeys(_clean_text(tag)[:60] for tag in payload.tags if _clean_text(tag))), ensure_ascii=False)
            return {"import": import_payload(row)}

    @router.post("/api/knowledge/imports/{import_id}/confirm")
    def confirm_import(import_id: str, request: Request) -> dict:
        scope = scope_user(request)
        build_id = None
        response = None
        with database.session_scope() as session:
            row = session.get(KnowledgeImportRow, import_id)
            if row is None or row.user_id != scope:
                raise HTTPException(status_code=404, detail="导入记录不存在")
            if row.status == "indexed" and row.document_id:
                document = KnowledgeRepository(session).get_document(row.document_id, user_id=scope)
                if document is None:
                    raise HTTPException(status_code=409, detail="Indexed document has been deleted")
                return {"document": _document_payload(document), "import": import_payload(row)}
            if row.status != "pending":
                raise HTTPException(status_code=409, detail=row.error or "该资料不能确认入库")
            char_count = len(row.content_text)
            chunks = page_aware_chunks(row.content_text, split_text(row.content_text))
            if not chunks:
                raise HTTPException(status_code=400, detail="解析文本为空，无法建立索引")
            file_key = None
            if row.original_file_key and original_files_dir is not None:
                pending_path = original_files_dir / f"pending-{row.original_file_key}"
                final_path = original_files_dir / row.original_file_key
                if pending_path.exists():
                    pending_path.replace(final_path)
                if final_path.exists():
                    file_key = row.original_file_key
            document = KnowledgeRepository(session).create_document(
                library_id=row.library_id, title=row.title, filename=row.filename,
                mime_type=row.mime_type, content_text=row.content_text,
                content_markdown=row.content_markdown, chunks=chunks,
                user_id=scope, original_file_key=file_key,
                tags=json.loads(row.tags_json or "[]"),
                build_vectors=False,
            )
            row.status = "indexed"
            row.document_id = document.id
            row.content_text = ""
            row.content_markdown = ""
            try:
                build = KnowledgeRepository(session).start_embedding_build(
                    library_id=row.library_id, user_id=scope, document_ids=[document.id]
                )
            except EmbeddingBuildConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            build_id = build.id
            response = {
                "document": _document_payload(
                    document, {"chunk_count": len(chunks), "char_count": char_count}
                ),
                "import": import_payload(row),
                "index_build": {
                    "id": build.id, "status": build.status,
                    "total": build.total, "completed": build.completed,
                },
            }

        # Start only after the document, chunks, postings, and build are committed.
        if build_id:
            launch_index_build(build_id, scope)
        assert response is not None
        return response

    @router.delete("/api/knowledge/imports/{import_id}")
    def cancel_import(import_id: str, request: Request) -> dict:
        scope = scope_user(request)
        key = None
        with database.session_scope() as session:
            row = session.get(KnowledgeImportRow, import_id)
            if row is None or row.user_id != scope:
                raise HTTPException(status_code=404, detail="导入记录不存在")
            if row.status == "indexed":
                raise HTTPException(status_code=409, detail="已入库资料不能取消导入")
            key = row.original_file_key
            session.delete(row)
        if key and original_files_dir is not None:
            (original_files_dir / f"pending-{key}").unlink(missing_ok=True)
        return {"ok": True}

    @router.post("/api/knowledge/libraries/{library_id}/documents")
    def import_document(
        library_id: str, payload: DocumentImport, request: Request
    ) -> dict:
        scope = scope_user(request)
        filename = PurePath(payload.filename).name
        if not filename:
            raise HTTPException(status_code=400, detail="文件名不能为空")
        try:
            text, extension = extract_document_text(filename, payload.content)
        except KnowledgeImportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        chunks = split_text(text)
        if not chunks:
            raise HTTPException(status_code=400, detail="资料未能切分为可检索片段")
        title = _clean_text(payload.title or "", fallback=PurePath(filename).stem)
        mime_type = (
            payload.mime_type
            or TEXT_MIME_TYPES.get(extension)
            or mimetypes.guess_type(filename)[0]
            or "text/plain"
        )
        with database.session_scope() as session:
            repo = KnowledgeRepository(session)
            if repo.get_library(library_id, user_id=scope) is None:
                raise HTTPException(status_code=404, detail="资料库不存在")
            row = repo.create_document(
                library_id=library_id,
                title=title[:240],
                filename=filename,
                mime_type=mime_type,
                content_text=text,
                content_markdown=text,
                chunks=chunks,
                user_id=scope,
            )
            return {
                "document": _document_payload(
                    row,
                    {"chunk_count": len(chunks), "char_count": len(text)},
                )
            }


    @router.post("/api/knowledge/libraries/{library_id}/files")
    async def import_file(
        library_id: str, request: Request, filename: str = Query(min_length=1, max_length=255)
    ) -> dict:
        """上传 PDF / Office 二进制文档：解析成文本后建立索引。

        与文本导入共用同一切片与入库流程；原始字节只在请求内存里流转，
        不落盘（受 ``MAX_BINARY_BYTES`` 上限约束）。
        """

        from zhiji.docparse import BINARY_MIME_TYPES, MAX_BINARY_BYTES

        scope = scope_user(request)
        safe_name = PurePath(filename).name
        if not safe_name:
            raise HTTPException(status_code=400, detail="文件名不能为空")
        data = bytearray()
        size = 0
        async for chunk in request.stream():
            if not chunk:
                continue
            size += len(chunk)
            if size > MAX_BINARY_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"文件超过二进制解析上限（{MAX_BINARY_BYTES // (1024 * 1024)} MiB）",
                )
            data.extend(chunk)
        if size <= 0:
            raise HTTPException(status_code=400, detail="上传文件不能为空")
        try:
            text, extension = extract_binary_document(safe_name, bytes(data))
        except KnowledgeImportError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        chunks = page_aware_chunks(text, split_text(text)) if extension == ".pdf" else split_text(text)
        if not chunks:
            raise HTTPException(status_code=400, detail="资料未能切分为可检索片段")
        stem = PurePath(safe_name).stem
        title = _clean_text(stem) or stem

        mime_type = BINARY_MIME_TYPES.get(extension) or "application/octet-stream"
        file_key = None
        if extension == ".pdf" and original_files_dir is not None:
            file_key = f"{uuid4().hex}.pdf"
            original_files_dir.mkdir(parents=True, exist_ok=True)
            (original_files_dir / file_key).write_bytes(bytes(data))
        try:
            with database.session_scope() as session:
                repo = KnowledgeRepository(session)
                if repo.get_library(library_id, user_id=scope) is None:
                    raise HTTPException(status_code=404, detail="资料库不存在")
                row = repo.create_document(
                    library_id=library_id,
                    title=title[:240],
                    filename=safe_name,
                    mime_type=mime_type,
                    content_text=text,
                    content_markdown=text,
                    chunks=chunks,
                    user_id=scope,
                    original_file_key=file_key,
                )
                return {
                    "document": _document_payload(
                        row,
                        {"chunk_count": len(chunks), "char_count": len(text)},
                    )
                }
        except Exception:
            if file_key and original_files_dir is not None:
                (original_files_dir / file_key).unlink(missing_ok=True)
            raise

    @router.post("/api/knowledge/libraries/{library_id}/from-note")
    def import_from_note(library_id: str, payload: NoteImport, request: Request) -> dict:
        """把知记工作区的笔记自动入库到知识库（幂等）。

        同一笔记重复导入不会产生第二份资料：按 ``source_type=note`` +
        ``source_id=笔记 id`` 找到已有资料后原地替换正文与切片。
        """

        scope = scope_user(request)
        with database.session_scope() as session:
            repo = KnowledgeRepository(session)
            if repo.get_library(library_id, user_id=scope) is None:
                raise HTTPException(status_code=404, detail="资料库不存在")
            note = NoteRepository(session).get(payload.note_id, user_id=scope)
            if note is None:
                raise HTTPException(status_code=404, detail="笔记不存在")
            title = _clean_text(payload.title or "", fallback=note.title or "笔记")
            text = str(note.content or "").replace("\r\n", "\n").replace("\r", "\n").strip()
            if not text:
                raise HTTPException(status_code=400, detail="笔记内容为空，无法入库")
            chunks = split_text(text)
            if not chunks:
                raise HTTPException(status_code=400, detail="笔记未能切分为可检索片段")
            existing = repo.find_document_by_source(
                source_type="note",
                source_id=note.id,
                library_id=library_id,
                user_id=scope,
            )
            if existing is not None:
                row = repo.replace_document_content(
                    existing.id,
                    title=title[:240],
                    filename=existing.filename or f"{note.id}.md",
                    mime_type="text/markdown",
                    content_text=text,
                    content_markdown=text,
                    chunks=chunks,
                    library_id=library_id,
                    user_id=scope,
                )
                assert row is not None
                created = False
            else:
                row = repo.create_document(
                    library_id=library_id,
                    title=title[:240],
                    filename=f"{note.id}.md",
                    mime_type="text/markdown",
                    content_text=text,
                    content_markdown=text,
                    chunks=chunks,
                    user_id=scope,
                    source_type="note",
                    source_id=note.id,
                )
                created = True
            return {
                "document": _document_payload(
                    row,
                    {"chunk_count": len(chunks), "char_count": len(text)},
                ),
                "created": created,
                "note_id": note.id,
            }
    @router.get("/api/knowledge/documents/{document_id}")
    def get_document(document_id: str, request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = KnowledgeRepository(session)
            row = repo.get_document(document_id, user_id=scope)
            if row is None:
                raise HTTPException(status_code=404, detail="资料不存在")
            stats = repo.document_stats([row.id], user_id=scope).get(row.id)
            return {"document": _document_payload(row, stats, content=True)}

    @router.get("/api/knowledge/documents/{document_id}/file")
    def get_original_file(document_id: str, request: Request):
        scope = scope_user(request)
        with database.session_scope() as session:
            row = KnowledgeRepository(session).get_document(document_id, user_id=scope)
            if row is None:
                raise HTTPException(status_code=404, detail="资料不存在")
            path = original_file_path(row.original_file_key)
        if path is None or not path.is_file():
            raise HTTPException(status_code=404, detail="原始 PDF 不可用，可查看已提取文本")
        return FileResponse(
            path,
            media_type="application/pdf",
            headers={"Content-Disposition": 'inline; filename="source.pdf"'},
        )

    @router.patch("/api/knowledge/documents/{document_id}")
    def rename_document(
        document_id: str, payload: DocumentRename, request: Request
    ) -> dict:
        scope = scope_user(request)
        title = _clean_text(payload.title)
        if not title:
            raise HTTPException(status_code=400, detail="资料标题不能为空")
        with database.session_scope() as session:
            row = KnowledgeRepository(session).update_document(
                document_id, user_id=scope, title=title[:240]
            )
            if row is None:
                raise HTTPException(status_code=404, detail="资料不存在")
            return {"document": _document_payload(row)}

    @router.delete("/api/knowledge/documents/{document_id}")
    def delete_document(document_id: str, request: Request) -> dict:
        scope = scope_user(request)
        with database.session_scope() as session:
            repo = KnowledgeRepository(session)
            row = repo.get_document(document_id, user_id=scope)
            if row is None:
                raise HTTPException(status_code=404, detail="资料不存在")
            path = original_file_path(row.original_file_key)
            key = row.original_file_key
            if not repo.delete_document(document_id, user_id=scope):
                raise HTTPException(status_code=404, detail="资料不存在")
        if key and path:
            path.unlink(missing_ok=True)
        return {"ok": True}

    # ---- Search / Ask ----

    @router.get("/api/knowledge/search")
    def search(
        request: Request,
        q: str,
        library_id: str | None = None,
        document_id: str | None = None,
        limit: int = 12,
        tags: str | None = None,
        source_type: str | None = None,
        mime_type: str | None = None,
        analyze_intent: bool = False,
    ) -> dict:
        query = q.strip()
        if not query:
            raise HTTPException(status_code=400, detail="检索词不能为空")
        scope = scope_user(request)
        selected_tags = [tag.strip() for tag in (tags or "").split(",") if tag.strip()]
        intent_diagnostics: dict[str, Any] = {"status": "disabled"}
        with database.session_scope() as session:
            repo = KnowledgeRepository(session)
            if library_id and repo.get_library(library_id, user_id=scope) is None:
                raise HTTPException(status_code=404, detail="资料库不存在")
            if document_id and repo.get_document(document_id, user_id=scope) is None:
                raise HTTPException(status_code=404, detail="资料不存在")
            if analyze_intent:
                intent_diagnostics = {"status": "fallback"}
                try:
                    documents = repo.list_documents(library_id=library_id, user_id=scope)
                    known_tags = sorted(
                        {
                            str(tag)
                            for document in documents
                            for tag in json.loads(document.tags_json or "[]")
                        }
                    )
                    model = resolve_model(config, None)
                    raw_intent = LLMClient(model).complete(
                        [
                            {
                                "role": "system",
                                "content": (
                                    "只提取用户明确说出的知识库筛选条件。不要改写 query，不要推断条件。"
                                    "只返回 JSON：{\"tags\":[],\"source_type\":null,\"confidence\":0}。"
                                    "source_type 只能是 manual、note、media、doc 或 null。"
                                    f"可用标签：{json.dumps(known_tags, ensure_ascii=False)}"
                                ),
                            },
                            {"role": "user", "content": query},
                        ],
                        temperature=0,
                        max_tokens=180,
                        response_format={"type": "json_object"},
                    )
                    extracted = json.loads(raw_intent)
                    confidence = float(extracted.get("confidence", 0))
                    known_tag_keys = {tag.casefold(): tag for tag in known_tags}
                    extracted_tags = [
                        known_tag_keys[tag.casefold()]
                        for tag in extracted.get("tags", [])
                        if isinstance(tag, str) and tag.casefold() in known_tag_keys
                    ]
                    extracted_source = extracted.get("source_type")
                    if confidence >= 0.75:
                        selected_tags = selected_tags or extracted_tags
                        if not source_type and extracted_source in {
                            "manual", "note", "media", "doc"
                        }:
                            source_type = extracted_source
                        intent_diagnostics = {
                            "status": "applied",
                            "confidence": confidence,
                            "tags": selected_tags,
                            "source_type": source_type,
                        }
                    else:
                        intent_diagnostics = {
                            "status": "low_confidence",
                            "confidence": confidence,
                        }
                except Exception as exc:  # noqa: BLE001 - intent failure must not block search
                    logger.info("知识库意图分析失败，回退原查询: %s", exc)
            results = repo.search(
                query,
                library_id=library_id,
                document_id=document_id,
                limit=min(max(limit, 5), 5),
                group_by_document=True,
                user_id=scope,
                tags=selected_tags,
                source_type=source_type,
                mime_type=mime_type,
            )
            return {
                "query": query,
                "results": results,
                "count": len(results),
                "retrieval": getattr(repo, "retrieval_diagnostics", {}),
                "intent": intent_diagnostics,
            }

    @router.post("/api/knowledge/ask/stream")
    def ask_stream(payload: AskRequest, request: Request) -> StreamingResponse:
        scope = scope_user(request)
        question = payload.question.strip()
        if not question:
            raise HTTPException(status_code=400, detail="问题不能为空")
        if payload.library_id:
            with database.session_scope() as session:
                repo = KnowledgeRepository(session)
                if repo.get_library(payload.library_id, user_id=scope) is None:
                    raise HTTPException(status_code=404, detail="所选资料库不存在")

        async def event_source():
            events: queue.Queue = queue.Queue()
            cancelled = threading.Event()
            loop = asyncio.get_running_loop()

            def emit_progress(update: dict) -> None:
                events.put({"progress": update})

            def work() -> None:
                try:
                    model = resolve_model(config, payload.model_name)
                    intent: dict[str, Any] = {"status": "disabled"}
                    selected_tags = list(payload.tags)
                    selected_source = payload.source_type
                    emit_progress({
                        "stage": "intent",
                        "status": "running" if payload.analyze_intent else "skipped",
                    })

                    with database.session_scope() as session:
                        repo = KnowledgeRepository(session)
                        if payload.analyze_intent:
                            intent = {"status": "fallback"}
                            try:
                                documents = repo.list_documents(
                                    library_id=payload.library_id, user_id=scope
                                )
                                known_tags = sorted({
                                    str(tag) for document in documents
                                    for tag in json.loads(document.tags_json or "[]")
                                })
                                raw = LLMClient(model).complete(
                                    [{"role": "system", "content": (
                                        "Extract only explicit filters from the query. Return JSON "
                                        "with tags, source_type, confidence. Allowed source_type: "
                                        "manual, note, media, doc. Available tags: "
                                        + json.dumps(known_tags, ensure_ascii=False)
                                    )}, {"role": "user", "content": question}],
                                    temperature=0,
                                    max_tokens=180,
                                    response_format={"type": "json_object"},
                                )
                                parsed = json.loads(raw)
                                confidence = float(parsed.get("confidence", 0))
                                tag_lookup = {tag.casefold(): tag for tag in known_tags}
                                if confidence >= 0.75:
                                    selected_tags = selected_tags or [
                                        tag_lookup[tag.casefold()]
                                        for tag in parsed.get("tags", [])
                                        if isinstance(tag, str) and tag.casefold() in tag_lookup
                                    ]
                                    source_type = parsed.get("source_type")
                                    if not selected_source and source_type in {
                                        "manual", "note", "media", "doc"
                                    }:
                                        selected_source = source_type
                                    intent = {"status": "applied", "confidence": confidence}
                                else:
                                    intent = {
                                        "status": "low_confidence", "confidence": confidence
                                    }
                            except Exception as exc:  # noqa: BLE001
                                logger.info("Knowledge ask intent analysis failed: %s", exc)
                                intent = {"status": "fallback"}
                        emit_progress({
                            "stage": "intent", "status": "complete", "result": intent
                        })
                        sources = repo.search(
                            question,
                            library_id=payload.library_id,
                            limit=payload.top_k,
                            user_id=scope,
                            tags=selected_tags,
                            source_type=selected_source,
                            mime_type=payload.mime_type,
                            on_progress=emit_progress,
                        )
                        retrieval = getattr(repo, "retrieval_diagnostics", {})

                    if not sources:
                        events.put({"error": {"message": "没有检索到可引用的资料"}})
                        return
                    events.put({"meta": {
                        "model": model.name,
                        "sources": sources,
                        "retrieval": retrieval,
                        "intent": intent,
                    }})
                    messages = _build_ask_messages(question, sources)
                    for chunk in LLMClient(model).stream_chunks(messages):
                        if cancelled.is_set():
                            break
                        events.put({"delta": chunk})
                except Exception as exc:  # noqa: BLE001
                    events.put({"error": {"message": str(exc)}})
                finally:
                    events.put({"done": True})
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

    return router
