"""知识库仓储：资料库、资料、切片与本地检索。"""

from __future__ import annotations

import json
import logging
import math
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import case, delete, func, select
from sqlalchemy.orm import Session

from zhiji.knowledge import parse_embedding, snippet_for, tokenize
from zhiji.knowledge_embedding import EmbeddingUnavailable, encode_texts, model_id
from zhiji.storage.scope import ANY_USER, UserScope
from zhiji.storage.tables import (
    KnowledgeChunkRow,
    KnowledgeDocumentRow,
    KnowledgeIndexBuildRow,
    KnowledgeLibraryRow,
    KnowledgePostingRow,
    KnowledgeStagedEmbeddingRow,
)

logger = logging.getLogger(__name__)
BM25_K1 = 1.2
BM25_B = 0.75
RECALL_PER_CHANNEL = 20
RRF_K = 60


class EmbeddingBuildConflict(RuntimeError):
    def __init__(self, build_id: str) -> None:
        self.build_id = build_id
        super().__init__(
            f"所选资料包含中断任务 {build_id} 的暂存向量，请先恢复该任务。"
        )


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _apply_scope(stmt, column, user_id: UserScope):
    if user_id is None:
        return stmt.where(column.is_(None))
    if user_id is not ANY_USER:
        return stmt.where(column == user_id)
    return stmt


def library_to_dict(row: KnowledgeLibraryRow) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "description": row.description,
        "color": row.color,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def document_to_dict(
    row: KnowledgeDocumentRow,
    *,
    chunk_count: int = 0,
    char_count: int = 0,
    include_content: bool = False,
) -> dict:
    payload = {
        "id": row.id,
        "library_id": row.library_id,
        "title": row.title,
        "filename": row.filename,
        "mime_type": row.mime_type,
        "size": row.size,
        "status": row.status,
        "error": row.error,
        "source_type": row.source_type,
        "source_id": row.source_id,
        "original_file_available": bool(row.original_file_key),
        "tags": json.loads(row.tags_json or "[]"),
        "chunk_count": chunk_count,
        "char_count": char_count or len(row.content_text),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }
    if include_content:
        payload["content"] = row.content_markdown or row.content_text
        payload["text"] = row.content_text
    return payload


class KnowledgeRepository:
    """所有读写都显式接收用户作用域，跨用户资料一律视为不存在。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    @staticmethod
    def _search_text(row: KnowledgeChunkRow) -> str:
        return f"{row.heading_path}\n{row.text}" if row.heading_path else row.text

    def _index_chunk(self, row: KnowledgeChunkRow) -> None:
        terms = Counter(tokenize(self._search_text(row)))
        token_count = sum(terms.values())
        if terms:
            self.session.add_all(
                KnowledgePostingRow(
                    chunk_id=row.id,
                    user_id=row.user_id,
                    term=term,
                    frequency=frequency,
                    token_count=token_count,
                )
                for term, frequency in terms.items()
            )

    def start_embedding_build(
        self, *, library_id: str | None, user_id: UserScope, document_ids: list[str] | None = None
    ) -> KnowledgeIndexBuildRow:
        current_model = model_id()
        stmt = select(KnowledgeChunkRow.id).join(
            KnowledgeDocumentRow, KnowledgeDocumentRow.id == KnowledgeChunkRow.document_id
        )
        stmt = _apply_scope(stmt, KnowledgeChunkRow.user_id, user_id)
        stmt = _apply_scope(stmt, KnowledgeDocumentRow.user_id, user_id)
        if library_id:
            stmt = stmt.where(KnowledgeDocumentRow.library_id == library_id)
        if document_ids is not None:
            stmt = stmt.where(KnowledgeDocumentRow.id.in_(document_ids))
        stmt = stmt.where(
            (func.coalesce(KnowledgeChunkRow.embedding_model, "") != current_model)
            | (func.coalesce(KnowledgeChunkRow.embedding_json, "[]") == "[]")
        )
        failed_build_stmt = select(KnowledgeIndexBuildRow).join(
            KnowledgeStagedEmbeddingRow,
            KnowledgeStagedEmbeddingRow.build_id == KnowledgeIndexBuildRow.id,
        ).where(
            KnowledgeIndexBuildRow.status == "failed",
            KnowledgeIndexBuildRow.model_id == current_model,
            KnowledgeStagedEmbeddingRow.chunk_id.in_(stmt),
        )
        failed_build_stmt = _apply_scope(
            failed_build_stmt, KnowledgeIndexBuildRow.user_id, user_id
        )
        conflicting_build = self.session.scalars(failed_build_stmt).first()
        if conflicting_build is not None:
            raise EmbeddingBuildConflict(conflicting_build.id)

        total = int(self.session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        max_chunk_id = int(self.session.scalar(select(func.max(KnowledgeChunkRow.id)).where(
            KnowledgeChunkRow.id.in_(stmt)
        )) or 0)
        row = KnowledgeIndexBuildRow(
            id=str(uuid4()),
            user_id=None if user_id is ANY_USER else user_id,
            library_id=library_id,
            document_ids_json=json.dumps(document_ids or []),
            model_id=current_model,
            status="queued",
            total=total,
            max_chunk_id=max_chunk_id,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def embedding_build(self, build_id: str, *, user_id: UserScope) -> KnowledgeIndexBuildRow | None:
        stmt = select(KnowledgeIndexBuildRow).where(KnowledgeIndexBuildRow.id == build_id)
        stmt = _apply_scope(stmt, KnowledgeIndexBuildRow.user_id, user_id)
        return self.session.scalars(stmt).first()

    def list_embedding_builds(
        self, *, user_id: UserScope, limit: int = 40
    ) -> list[KnowledgeIndexBuildRow]:
        stmt = select(KnowledgeIndexBuildRow).where(
            KnowledgeIndexBuildRow.status.in_(("queued", "running", "failed"))
        )
        stmt = _apply_scope(stmt, KnowledgeIndexBuildRow.user_id, user_id)
        stmt = stmt.order_by(
            KnowledgeIndexBuildRow.created_at.desc(), KnowledgeIndexBuildRow.id.desc()
        ).limit(limit)
        return list(self.session.scalars(stmt))

    def embedding_build_document_progress(
        self, build: KnowledgeIndexBuildRow, *, user_id: UserScope
    ) -> dict[str, dict[str, int]]:
        """Return staged and remaining vector chunks grouped by source document."""
        staged_on = (
            (KnowledgeStagedEmbeddingRow.chunk_id == KnowledgeChunkRow.id)
            & (KnowledgeStagedEmbeddingRow.build_id == build.id)
        )
        stmt = (
            select(
                KnowledgeChunkRow.document_id,
                func.count(KnowledgeChunkRow.id),
                func.coalesce(
                    func.sum(case((KnowledgeStagedEmbeddingRow.chunk_id.is_not(None), 1), else_=0)),
                    0,
                ),
            )
            .join(KnowledgeDocumentRow, KnowledgeDocumentRow.id == KnowledgeChunkRow.document_id)
            .outerjoin(KnowledgeStagedEmbeddingRow, staged_on)
            .where(KnowledgeChunkRow.id <= build.max_chunk_id)
            .where(
                (func.coalesce(KnowledgeChunkRow.embedding_model, "") != build.model_id)
                | (func.coalesce(KnowledgeChunkRow.embedding_json, "[]") == "[]")
            )
            .group_by(KnowledgeChunkRow.document_id)
        )
        stmt = _apply_scope(stmt, KnowledgeChunkRow.user_id, user_id)
        stmt = _apply_scope(stmt, KnowledgeDocumentRow.user_id, user_id)
        if build.library_id:
            stmt = stmt.where(KnowledgeDocumentRow.library_id == build.library_id)
        document_ids = json.loads(build.document_ids_json or "[]")
        if document_ids:
            stmt = stmt.where(KnowledgeDocumentRow.id.in_(document_ids))
        return {
            document_id: {"total": int(total), "completed": int(completed)}
            for document_id, total, completed in self.session.execute(stmt)
        }

    def fail_interrupted_embedding_builds(self) -> int:
        """Mark running builds interrupted by a previous process."""
        builds = self.session.scalars(
            select(KnowledgeIndexBuildRow).where(
                KnowledgeIndexBuildRow.status == "running"
            )
        ).all()
        if not builds:
            return 0

        now = datetime.now(UTC)
        for build in builds:
            build.status = "failed"
            build.error = "服务关闭或重启时构建被中断，可重新构建未完成资料。"
            build.updated_at = now
        self.session.commit()
        return len(builds)

    def _embedding_build_pending_ids(self, build, build_id: str, *, user_id: UserScope):
        stmt = (
            select(KnowledgeChunkRow.id)
            .join(KnowledgeDocumentRow, KnowledgeDocumentRow.id == KnowledgeChunkRow.document_id)
            .where(KnowledgeChunkRow.id.not_in(
                select(KnowledgeStagedEmbeddingRow.chunk_id).where(
                    KnowledgeStagedEmbeddingRow.build_id == build_id
                )
            ))
            .where(KnowledgeChunkRow.id <= build.max_chunk_id)
        )
        stmt = _apply_scope(stmt, KnowledgeChunkRow.user_id, user_id)
        stmt = _apply_scope(stmt, KnowledgeDocumentRow.user_id, user_id)
        if build.library_id:
            stmt = stmt.where(KnowledgeDocumentRow.library_id == build.library_id)
        document_ids = json.loads(build.document_ids_json or "[]")
        if document_ids:
            stmt = stmt.where(KnowledgeDocumentRow.id.in_(document_ids))
        return stmt.where(
            (func.coalesce(KnowledgeChunkRow.embedding_model, "") != build.model_id)
            | (func.coalesce(KnowledgeChunkRow.embedding_json, "[]") == "[]")
        )

    def run_embedding_build(self, build_id: str, *, user_id: UserScope, batch_size: int = 4) -> None:
        build = self.embedding_build(build_id, user_id=user_id)
        if build is None or build.status == "completed":
            return
        if not build.max_chunk_id and build.total:
            build.max_chunk_id = int(
                self.session.scalar(select(func.max(KnowledgeChunkRow.id))) or 0
            )
        staged_count = int(self.session.scalar(
            select(func.count()).select_from(KnowledgeStagedEmbeddingRow).where(
                KnowledgeStagedEmbeddingRow.build_id == build_id
            )
        ) or 0)
        pending_count = int(self.session.scalar(
            select(func.count()).select_from(
                self._embedding_build_pending_ids(build, build_id, user_id=user_id).subquery()
            )
        ) or 0)
        # Another queued task may have indexed these chunks while this build waited.
        # Refresh the denominator from staged work plus chunks still needing vectors.
        build.total = staged_count + pending_count
        build.completed = staged_count
        build.status = "running"
        build.error = ""
        build.updated_at = datetime.now(UTC)
        self.session.commit()
        try:
            while True:
                build = self.embedding_build(build_id, user_id=user_id)
                if build is None:
                    raise RuntimeError(f"索引任务不存在：{build_id}")
                stmt = (
                    select(KnowledgeChunkRow)
                    .where(KnowledgeChunkRow.id.in_(
                        self._embedding_build_pending_ids(build, build_id, user_id=user_id)
                    ))
                    .order_by(KnowledgeChunkRow.id)
                    .limit(batch_size)
                )
                chunks = list(self.session.scalars(stmt))
                if not chunks:
                    break
                vectors = encode_texts([self._search_text(chunk) for chunk in chunks])
                self.session.add_all(
                    KnowledgeStagedEmbeddingRow(
                        chunk_id=chunk.id,
                        build_id=build_id,
                        model_id=build.model_id,
                        embedding_json=json.dumps(vector),
                    )
                    for chunk, vector in zip(chunks, vectors)
                )
                build.completed += len(chunks)
                build.updated_at = datetime.now(UTC)
                self.session.commit()
            build = self.embedding_build(build_id, user_id=user_id)
            if build is None:
                raise RuntimeError(f"索引任务不存在：{build_id}")
            staged_count = self.session.scalar(
                select(func.count()).select_from(KnowledgeStagedEmbeddingRow).where(
                    KnowledgeStagedEmbeddingRow.build_id == build_id
                )
            ) or 0
            if staged_count != build.total:
                raise RuntimeError(f"索引切片数量变化：预期 {build.total}，暂存 {staged_count}")
            staged = self.session.scalars(
                select(KnowledgeStagedEmbeddingRow).where(
                    KnowledgeStagedEmbeddingRow.build_id == build_id
                )
            )
            for item in staged:
                chunk = self.session.get(KnowledgeChunkRow, item.chunk_id)
                if chunk is not None:
                    chunk.embedding_json = item.embedding_json
                    chunk.embedding_model = item.model_id
                    self.session.execute(
                        delete(KnowledgePostingRow).where(
                            KnowledgePostingRow.chunk_id == chunk.id
                        )
                    )
                    self._index_chunk(chunk)
            self.session.execute(
                delete(KnowledgeStagedEmbeddingRow).where(
                    KnowledgeStagedEmbeddingRow.build_id == build_id
                )
            )
            build.status = "completed"
            build.completed = build.total
            build.updated_at = datetime.now(UTC)
            self.session.commit()
        except Exception as exc:
            self.session.rollback()
            build = self.embedding_build(build_id, user_id=user_id)
            if build:
                build.status = "failed"
                build.error = str(exc)
                build.updated_at = datetime.now(UTC)
                self.session.commit()
            raise

    @staticmethod
    def _encode_chunks(chunks: list[dict]) -> tuple[list[list[float]], str]:
        try:
            return encode_texts([chunk.get("search_text", chunk["text"]) for chunk in chunks]), model_id()
        except EmbeddingUnavailable as exc:
            logger.warning("知识库向量索引暂不可用，资料仍建立 BM25 索引: %s", exc)
            return [[] for _ in chunks], ""

    def list_libraries(self, *, user_id: UserScope = ANY_USER) -> list[KnowledgeLibraryRow]:
        stmt = select(KnowledgeLibraryRow).order_by(
            KnowledgeLibraryRow.updated_at.desc(), KnowledgeLibraryRow.created_at.desc()
        )
        stmt = _apply_scope(stmt, KnowledgeLibraryRow.user_id, user_id)
        return list(self.session.scalars(stmt))

    def get_library(
        self, library_id: str, *, user_id: UserScope = ANY_USER
    ) -> KnowledgeLibraryRow | None:
        stmt = select(KnowledgeLibraryRow).where(KnowledgeLibraryRow.id == library_id)
        stmt = _apply_scope(stmt, KnowledgeLibraryRow.user_id, user_id)
        return self.session.scalars(stmt).first()

    def create_library(
        self,
        *,
        name: str,
        description: str = "",
        color: str = "accent",
        user_id: str | None = None,
    ) -> KnowledgeLibraryRow:
        row = KnowledgeLibraryRow(
            id=str(uuid4()),
            user_id=user_id,
            name=name,
            description=description,
            color=color,
        )
        self.session.add(row)
        self.session.flush()
        return row

    def update_library(
        self, library_id: str, *, user_id: UserScope = ANY_USER, **fields
    ) -> KnowledgeLibraryRow | None:
        row = self.get_library(library_id, user_id=user_id)
        if row is None:
            return None
        for key in ("name", "description", "color"):
            if key in fields and fields[key] is not None:
                setattr(row, key, fields[key])
        row.updated_at = datetime.now(UTC)
        self.session.flush()
        return row

    def delete_library(self, library_id: str, *, user_id: UserScope = ANY_USER) -> bool:
        row = self.get_library(library_id, user_id=user_id)
        if row is None:
            return False
        document_ids = select(KnowledgeDocumentRow.id).where(
            KnowledgeDocumentRow.library_id == row.id
        )
        self.session.execute(
            delete(KnowledgeChunkRow).where(KnowledgeChunkRow.document_id.in_(document_ids))
        )
        self.session.execute(
            delete(KnowledgeDocumentRow).where(KnowledgeDocumentRow.library_id == row.id)
        )
        self.session.delete(row)
        self.session.flush()
        return True

    def list_documents(
        self,
        *,
        library_id: str | None = None,
        user_id: UserScope = ANY_USER,
    ) -> list[KnowledgeDocumentRow]:
        stmt = select(KnowledgeDocumentRow).order_by(
            KnowledgeDocumentRow.updated_at.desc(), KnowledgeDocumentRow.created_at.desc()
        )
        stmt = _apply_scope(stmt, KnowledgeDocumentRow.user_id, user_id)
        if library_id:
            stmt = stmt.where(KnowledgeDocumentRow.library_id == library_id)
        return list(self.session.scalars(stmt))

    def documents_with_originals(
        self, library_id: str, *, user_id: UserScope = ANY_USER
    ) -> list[KnowledgeDocumentRow]:
        stmt = select(KnowledgeDocumentRow).where(
            KnowledgeDocumentRow.library_id == library_id,
            KnowledgeDocumentRow.original_file_key.is_not(None),
        )
        stmt = _apply_scope(stmt, KnowledgeDocumentRow.user_id, user_id)
        return list(self.session.scalars(stmt))

    def get_document(
        self, document_id: str, *, user_id: UserScope = ANY_USER
    ) -> KnowledgeDocumentRow | None:
        stmt = select(KnowledgeDocumentRow).where(KnowledgeDocumentRow.id == document_id)
        stmt = _apply_scope(stmt, KnowledgeDocumentRow.user_id, user_id)
        return self.session.scalars(stmt).first()

    def find_document_by_source(
        self,
        *,
        source_type: str,
        source_id: str,
        library_id: str | None = None,
        user_id: UserScope = ANY_USER,
    ) -> KnowledgeDocumentRow | None:
        """按回流来源查资料；笔记 / 文档自动入库的幂等入口。"""

        stmt = select(KnowledgeDocumentRow).where(
            KnowledgeDocumentRow.source_type == source_type,
            KnowledgeDocumentRow.source_id == source_id,
        )
        if library_id:
            stmt = stmt.where(KnowledgeDocumentRow.library_id == library_id)
        stmt = _apply_scope(stmt, KnowledgeDocumentRow.user_id, user_id)
        return self.session.scalars(stmt).first()

    def create_document(
        self,
        *,
        library_id: str,
        title: str,
        filename: str,
        mime_type: str,
        content_text: str,
        content_markdown: str,
        chunks: list[dict],
        user_id: str | None = None,
        source_type: str = "manual",
        source_id: str | None = None,
        original_file_key: str | None = None,
        tags: list[str] | None = None,
        build_vectors: bool = True,
    ) -> KnowledgeDocumentRow:
        row = KnowledgeDocumentRow(
            id=str(uuid4()),
            library_id=library_id,
            user_id=user_id,
            title=title,
            filename=filename,
            mime_type=mime_type,
            size=len(content_text.encode("utf-8")),
            content_text=content_text,
            content_markdown=content_markdown,
            status="indexed",
            error="",
            source_type=source_type,
            source_id=source_id,
            original_file_key=original_file_key,
            tags_json=json.dumps(tags or [], ensure_ascii=False),
        )
        self.session.add(row)
        self.session.flush()
        if build_vectors:
            vectors, vector_model = self._encode_chunks(chunks)
        else:
            vectors, vector_model = [[] for _ in chunks], ""
        chunk_rows = [
            KnowledgeChunkRow(
                document_id=row.id,
                user_id=user_id,
                ordinal=chunk["ordinal"],
                text=chunk["text"],
                embedding_json=json.dumps(vectors[index]),
                embedding_model=vector_model if vectors[index] else "",
                char_count=chunk["char_count"],
                start_offset=chunk["start_offset"],
                end_offset=chunk["end_offset"],
                page_numbers_json=json.dumps(chunk.get("page_numbers", [])),
                heading_path=chunk.get("heading_path", ""),
            )
            for index, chunk in enumerate(chunks)
        ]
        self.session.add_all(chunk_rows)
        self.session.flush()
        for chunk_row in chunk_rows:
            self._index_chunk(chunk_row)
        self.session.flush()
        return row

    def replace_document_content(
        self,
        document_id: str,
        *,
        title: str | None = None,
        filename: str | None = None,
        mime_type: str | None = None,
        content_text: str,
        content_markdown: str,
        chunks: list[dict],
        library_id: str | None = None,
        user_id: UserScope = ANY_USER,
    ) -> KnowledgeDocumentRow | None:
        """幂等入库的更新路径：换正文、换切片，可选换标题与所在库。"""

        row = self.get_document(document_id, user_id=user_id)
        if row is None:
            return None
        self.session.execute(
            delete(KnowledgeChunkRow).where(KnowledgeChunkRow.document_id == row.id)
        )
        if title is not None:
            row.title = title
        if filename is not None:
            row.filename = filename
        if mime_type is not None:
            row.mime_type = mime_type
        if library_id is not None:
            row.library_id = library_id
        row.content_text = content_text
        row.content_markdown = content_markdown
        row.size = len(content_text.encode("utf-8"))
        row.status = "indexed"
        row.error = ""
        row.updated_at = datetime.now(UTC)
        vectors, vector_model = self._encode_chunks(chunks)
        chunk_rows = [
            KnowledgeChunkRow(
                document_id=row.id,
                user_id=row.user_id,
                ordinal=chunk["ordinal"],
                text=chunk["text"],
                embedding_json=json.dumps(vectors[index]),
                embedding_model=vector_model if vectors[index] else "",
                char_count=chunk["char_count"],
                start_offset=chunk["start_offset"],
                end_offset=chunk["end_offset"],
                page_numbers_json=json.dumps(chunk.get("page_numbers", [])),
                heading_path=chunk.get("heading_path", ""),
            )
            for index, chunk in enumerate(chunks)
        ]
        self.session.add_all(chunk_rows)
        self.session.flush()
        for chunk_row in chunk_rows:
            self._index_chunk(chunk_row)
        self.session.flush()
        return row

    def update_document(
        self, document_id: str, *, user_id: UserScope = ANY_USER, title: str | None = None
    ) -> KnowledgeDocumentRow | None:
        row = self.get_document(document_id, user_id=user_id)
        if row is None:
            return None
        if title is not None:
            row.title = title
        row.updated_at = datetime.now(UTC)
        self.session.flush()
        return row

    def delete_document(self, document_id: str, *, user_id: UserScope = ANY_USER) -> bool:
        row = self.get_document(document_id, user_id=user_id)
        if row is None:
            return False
        self.session.execute(
            delete(KnowledgeChunkRow).where(KnowledgeChunkRow.document_id == row.id)
        )
        self.session.delete(row)
        self.session.flush()
        return True

    def document_stats(
        self, document_ids: list[str], *, user_id: UserScope = ANY_USER
    ) -> dict[str, dict[str, int | str]]:
        if not document_ids:
            return {}
        stmt = (
            select(
                KnowledgeChunkRow.document_id,
                func.count(KnowledgeChunkRow.id),
                func.coalesce(func.sum(KnowledgeChunkRow.char_count), 0),
                func.count(KnowledgeChunkRow.id).filter(
                    KnowledgeChunkRow.embedding_model == model_id(),
                    KnowledgeChunkRow.embedding_json != "[]",
                ),
            )
            .where(KnowledgeChunkRow.document_id.in_(document_ids))
            .group_by(KnowledgeChunkRow.document_id)
        )
        stmt = _apply_scope(stmt, KnowledgeChunkRow.user_id, user_id)
        rows = self.session.execute(stmt).all()
        result: dict[str, dict[str, int | str]] = {
            document_id: {
                "chunk_count": int(count), "char_count": int(chars),
                "vector_chunk_count": int(vector_count),
                "vector_status": "ready" if vector_count == count else "missing",
            }
            for document_id, count, chars, vector_count in rows
        }
        for document_id in document_ids:
            result.setdefault(document_id, {
                "chunk_count": 0,
                "char_count": 0,
                "vector_chunk_count": 0,
                "vector_status": "missing",
                "bm25_chunk_count": 0,
                "bm25_status": "missing",
            })
        postings_stmt = (
            select(KnowledgeChunkRow.document_id, func.count(func.distinct(KnowledgePostingRow.chunk_id)))
            .join(KnowledgePostingRow, KnowledgePostingRow.chunk_id == KnowledgeChunkRow.id)
            .where(KnowledgeChunkRow.document_id.in_(document_ids))
            .group_by(KnowledgeChunkRow.document_id)
        )
        postings_stmt = _apply_scope(postings_stmt, KnowledgeChunkRow.user_id, user_id)
        for document_id, indexed_count in self.session.execute(postings_stmt):
            if document_id in result:
                result[document_id]["bm25_chunk_count"] = int(indexed_count)
        for values in result.values():
            values.setdefault("bm25_chunk_count", 0)
            values["bm25_status"] = "ready" if values["bm25_chunk_count"] == values["chunk_count"] else "missing"

        builds = self.session.scalars(
            select(KnowledgeIndexBuildRow)
            .where(KnowledgeIndexBuildRow.model_id == model_id())
            .where(KnowledgeIndexBuildRow.status.in_(("queued", "running", "failed")))
            .order_by(KnowledgeIndexBuildRow.updated_at.desc())
        ).all()
        docs = {doc.id: doc for doc in self.list_documents(user_id=user_id) if doc.id in document_ids}
        for build in builds:
            selected_ids = json.loads(build.document_ids_json or "[]")
            for document_id in document_ids:
                if document_id not in result or "index_build_status" in result[document_id]:
                    continue
                if build.status == "failed" and result[document_id]["vector_status"] == "ready":
                    continue
                if selected_ids:
                    applies = document_id in selected_ids
                elif build.library_id:
                    applies = bool(docs.get(document_id) and docs[document_id].library_id == build.library_id)
                else:
                    applies = True
                if applies:
                    result[document_id]["index_build_status"] = build.status
                    result[document_id]["index_build_error"] = build.error
                    result[document_id]["index_build_id"] = build.id
                    result[document_id]["index_build_completed"] = build.completed
                    result[document_id]["index_build_total"] = build.total
        return result

    def library_stats(
        self, library_ids: list[str], *, user_id: UserScope = ANY_USER
    ) -> dict[str, dict[str, int]]:
        if not library_ids:
            return {}
        stmt = (
            select(
                KnowledgeDocumentRow.library_id,
                func.count(func.distinct(KnowledgeDocumentRow.id)),
                func.coalesce(func.sum(KnowledgeChunkRow.char_count), 0),
            )
            .outerjoin(
                KnowledgeChunkRow,
                KnowledgeChunkRow.document_id == KnowledgeDocumentRow.id,
            )
            .where(KnowledgeDocumentRow.library_id.in_(library_ids))
            .group_by(KnowledgeDocumentRow.library_id)
        )
        stmt = _apply_scope(stmt, KnowledgeDocumentRow.user_id, user_id)
        return {
            library_id: {"document_count": int(docs), "char_count": int(chars)}
            for library_id, docs, chars in self.session.execute(stmt)
        }

    def stats(self, *, user_id: UserScope = ANY_USER) -> dict[str, int]:
        library_stmt = select(func.count(KnowledgeLibraryRow.id))
        library_stmt = _apply_scope(library_stmt, KnowledgeLibraryRow.user_id, user_id)
        document_stmt = select(func.count(KnowledgeDocumentRow.id))
        document_stmt = _apply_scope(document_stmt, KnowledgeDocumentRow.user_id, user_id)
        chunk_stmt = select(
            func.count(KnowledgeChunkRow.id),
            func.coalesce(func.sum(KnowledgeChunkRow.char_count), 0),
        )
        chunk_stmt = _apply_scope(chunk_stmt, KnowledgeChunkRow.user_id, user_id)
        chunk_count, char_count = self.session.execute(chunk_stmt).one()
        return {
            "libraries": int(self.session.scalar(library_stmt) or 0),
            "documents": int(self.session.scalar(document_stmt) or 0),
            "chunks": int(chunk_count or 0),
            "characters": int(char_count or 0),
        }

    def search(
        self,
        query: str,
        *,
        library_id: str | None = None,
        document_id: str | None = None,
        limit: int = 12,
        group_by_document: bool = False,
        user_id: UserScope = ANY_USER,
        tags: list[str] | None = None,
        source_type: str | None = None,
        mime_type: str | None = None,
        on_progress: Callable[[dict], None] | None = None,
    ) -> list[dict]:
        if on_progress:
            on_progress({"stage": "filter", "status": "running"})
        base = (
            select(KnowledgeChunkRow.id)
            .join(
                KnowledgeDocumentRow,
                KnowledgeDocumentRow.id == KnowledgeChunkRow.document_id,
            )
            .join(
                KnowledgeLibraryRow,
                KnowledgeLibraryRow.id == KnowledgeDocumentRow.library_id,
            )
        )
        base = _apply_scope(base, KnowledgeChunkRow.user_id, user_id)
        base = _apply_scope(base, KnowledgeDocumentRow.user_id, user_id)
        base = _apply_scope(base, KnowledgeLibraryRow.user_id, user_id)
        if library_id:
            base = base.where(KnowledgeDocumentRow.library_id == library_id)
        if document_id:
            base = base.where(KnowledgeChunkRow.document_id == document_id)
        if source_type:
            base = base.where(KnowledgeDocumentRow.source_type == source_type)
        if mime_type:
            base = base.where(KnowledgeDocumentRow.mime_type == mime_type)
        if tags:
            docs_stmt = select(KnowledgeDocumentRow.id, KnowledgeDocumentRow.tags_json)
            docs_stmt = _apply_scope(docs_stmt, KnowledgeDocumentRow.user_id, user_id)
            if library_id:
                docs_stmt = docs_stmt.where(KnowledgeDocumentRow.library_id == library_id)
            if document_id:
                docs_stmt = docs_stmt.where(KnowledgeDocumentRow.id == document_id)
            if source_type:
                docs_stmt = docs_stmt.where(KnowledgeDocumentRow.source_type == source_type)
            required_tags = {tag.strip().casefold() for tag in tags if tag.strip()}
            allowed_ids = [
                document_id
                for document_id, raw_tags in self.session.execute(docs_stmt)
                if required_tags.issubset(
                    {str(tag).casefold() for tag in json.loads(raw_tags or "[]")}
                )
            ]
            if not allowed_ids:
                if on_progress:
                    on_progress({"stage": "filter", "status": "complete", "candidate_chunks": 0})
                    on_progress({"stage": "bm25", "status": "skipped", "candidates": 0})
                    on_progress({"stage": "vector", "status": "skipped", "candidates": 0})
                    on_progress({"stage": "fusion", "status": "complete", "candidates": 0, "method": "rrf", "rrf_k": RRF_K})
                return []
            base = base.where(KnowledgeChunkRow.document_id.in_(allowed_ids))

        total_chunks, avg_length = self.session.execute(
            select(
                func.count(KnowledgeChunkRow.id),
                func.coalesce(func.avg(KnowledgeChunkRow.char_count), 1.0),
            ).where(KnowledgeChunkRow.id.in_(base))
        ).one()
        if not total_chunks:
            if on_progress:
                on_progress({"stage": "filter", "status": "complete", "candidate_chunks": 0})
                on_progress({"stage": "bm25", "status": "skipped", "candidates": 0})
                on_progress({"stage": "vector", "status": "skipped", "candidates": 0})
                on_progress({"stage": "fusion", "status": "complete", "candidates": 0, "method": "rrf", "rrf_k": RRF_K})
            return []
        if on_progress:
            on_progress({
                "stage": "filter", "status": "complete", "candidate_chunks": int(total_chunks)
            })

        query_terms = list(dict.fromkeys(tokenize(query)))
        bm25_scores: dict[int, float] = {}
        matched_terms: dict[int, list[str]] = {}
        if on_progress:
            on_progress({"stage": "bm25", "status": "running"})
        if query_terms:
            postings_stmt = (
                select(
                    KnowledgePostingRow.chunk_id,
                    KnowledgePostingRow.term,
                    KnowledgePostingRow.frequency,
                    KnowledgePostingRow.token_count,
                )
                .join(KnowledgeChunkRow, KnowledgeChunkRow.id == KnowledgePostingRow.chunk_id)
                .join(KnowledgeDocumentRow, KnowledgeDocumentRow.id == KnowledgeChunkRow.document_id)
                .join(KnowledgeLibraryRow, KnowledgeLibraryRow.id == KnowledgeDocumentRow.library_id)
                .where(KnowledgePostingRow.term.in_(query_terms), KnowledgeChunkRow.id.in_(base))
            )
            postings_stmt = _apply_scope(postings_stmt, KnowledgeChunkRow.user_id, user_id)
            postings_stmt = _apply_scope(postings_stmt, KnowledgeDocumentRow.user_id, user_id)
            postings_stmt = _apply_scope(postings_stmt, KnowledgeLibraryRow.user_id, user_id)
            posting_rows = list(self.session.execute(postings_stmt))
            df = Counter(term for _chunk_id, term, _freq, _length in posting_rows)
            for chunk_id, term, frequency, token_count in posting_rows:
                inverse_frequency = math.log(
                    1.0 + (total_chunks - df[term] + 0.5) / (df[term] + 0.5)
                )
                norm = frequency + BM25_K1 * (
                    1.0 - BM25_B + BM25_B * token_count / max(1.0, float(avg_length))
                )
                bm25_scores[chunk_id] = bm25_scores.get(chunk_id, 0.0) + (
                    inverse_frequency * frequency * (BM25_K1 + 1.0) / norm
                )
                matched_terms.setdefault(chunk_id, []).append(term)

        channel_limit = max(RECALL_PER_CHANNEL, min(limit * 3, 60))
        bm25_ranked = sorted(
            bm25_scores, key=lambda chunk_id: bm25_scores[chunk_id], reverse=True
        )[:channel_limit]
        if on_progress:
            on_progress({"stage": "bm25", "status": "complete", "candidates": len(bm25_ranked)})
        vector_ranked: list[int] = []
        vector_scores: dict[int, float] = {}
        if on_progress:
            on_progress({"stage": "vector", "status": "running"})
        try:
            query_vector = encode_texts([query], is_query=True)[0]
        except EmbeddingUnavailable as exc:
            logger.info("语义召回暂不可用，使用 BM25 结果: %s", exc)
            query_vector = []
        if query_vector:
            vector_stmt = select(KnowledgeChunkRow).where(
                KnowledgeChunkRow.embedding_model == model_id(),
                KnowledgeChunkRow.embedding_json != "[]",
                KnowledgeChunkRow.id.in_(base),
            )
            for chunk in self.session.scalars(vector_stmt):
                vector = parse_embedding(chunk.embedding_json)
                if len(vector) != len(query_vector):
                    continue
                vector_scores[chunk.id] = sum(a * b for a, b in zip(query_vector, vector))
            vector_ranked = sorted(
                vector_scores, key=lambda chunk_id: vector_scores[chunk_id], reverse=True
            )[
                :channel_limit
            ]
        self.retrieval_diagnostics = {
            "model": model_id(),
            "vector_enabled": bool(query_vector),
            "vector_candidates": len(vector_ranked),
            "bm25_candidates": len(bm25_ranked),
        }
        if on_progress:
            on_progress({
                "stage": "vector",
                "status": "complete" if query_vector else "fallback",
                "model": model_id(),
                "candidates": len(vector_ranked),
            })

        fused: dict[int, float] = {}
        channels: dict[int, dict[str, int | None]] = {}
        for channel, ranked in (("bm25_rank", bm25_ranked), ("vector_rank", vector_ranked)):
            for rank, chunk_id in enumerate(ranked, start=1):
                fused[chunk_id] = fused.get(chunk_id, 0.0) + 1.0 / (RRF_K + rank)
                channels.setdefault(chunk_id, {"bm25_rank": None, "vector_rank": None})[
                    channel
                ] = rank
        if not fused:
            if on_progress:
                on_progress({"stage": "fusion", "status": "complete", "candidates": 0})
            return []

        maximum = 2.0 / (RRF_K + 1)
        ranked_ids = sorted(fused, key=lambda chunk_id: fused[chunk_id], reverse=True)
        if on_progress:
            on_progress({
                "stage": "fusion", "status": "complete", "candidates": len(ranked_ids),
                "method": "rrf", "rrf_k": RRF_K,
            })
        rows_stmt = (
            select(KnowledgeChunkRow, KnowledgeDocumentRow, KnowledgeLibraryRow)
            .join(KnowledgeDocumentRow, KnowledgeDocumentRow.id == KnowledgeChunkRow.document_id)
            .join(KnowledgeLibraryRow, KnowledgeLibraryRow.id == KnowledgeDocumentRow.library_id)
            .where(KnowledgeChunkRow.id.in_(ranked_ids))
        )
        rows_by_id = {
            chunk.id: (chunk, document, library)
            for chunk, document, library in self.session.execute(rows_stmt)
        }
        results: list[dict] = []
        for chunk_id in ranked_ids:
            chunk, document, library = rows_by_id[chunk_id]
            title_terms = set(tokenize(document.title))
            score = fused[chunk_id] / maximum
            if any(term in title_terms for term in matched_terms.get(chunk_id, [])):
                score = min(1.0, score + 0.025)
            results.append(
                {
                    "score": round(score, 6),
                    "retrieval": {
                        "bm25_rank": channels[chunk_id]["bm25_rank"],
                        "vector_rank": channels[chunk_id]["vector_rank"],
                    },
                    "matched_terms": matched_terms.get(chunk_id, [])[:8],
                    "snippet": snippet_for(chunk.text, query),
                    "chunk": {
                        "id": chunk.id,
                        "ordinal": chunk.ordinal,
                        "text": chunk.text,
                        "start_offset": chunk.start_offset,
                        "end_offset": chunk.end_offset,
                        "page_numbers": json.loads(chunk.page_numbers_json or "[]"),
                        "heading_path": chunk.heading_path,
                    },
                    "document": {
                        "id": document.id,
                        "title": document.title,
                        "filename": document.filename,
                        "mime_type": document.mime_type,
                        "source_type": document.source_type,
                        "tags": json.loads(document.tags_json or "[]"),
                    },
                    "library": {
                        "id": library.id,
                        "name": library.name,
                        "color": library.color,
                    },
                }
            )
        if group_by_document:
            grouped: dict[str, dict] = {}
            for item in results:
                grouped.setdefault(item["document"]["id"], item)
            results = list(grouped.values())
        return results[: max(1, min(limit, 50))]
