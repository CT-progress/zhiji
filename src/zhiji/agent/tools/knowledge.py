"""知识库域工具：``search_knowledge``（只读）与 ``import_note_to_knowledge``（写）。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §3.5，对应 PRD 用户故事 2 与 5。

检索**复用** :mod:`zhiji.knowledge` 的 ``score_chunk`` / ``snippet_for``，不另写一套
打分：工具检索和知识库面板检索给出不一样的结果，用户会先怀疑系统坏了。

导入走 ``source_type="note"`` + ``source_id=笔记 id`` 的幂等路径（与
``web/knowledge_api.py`` 的 ``from-note`` 同一套仓储方法），重复导入只更新不新增。
"""

from __future__ import annotations

from typing import Any

from zhiji.agent.tools.base import ToolContext, ToolResult, ToolSpec
from zhiji.agent.tools.blocks import clip_one_line
from zhiji.agent.tools.session import SessionScope, arg_int, arg_str, is_approved
from zhiji.knowledge import normalize_text, split_text
from zhiji.storage.knowledge_repository import KnowledgeRepository
from zhiji.storage.note_repository import NoteRepository

#: 检索默认条数
SEARCH_DEFAULT_LIMIT = 5
#: 检索条数上限
SEARCH_MAX_LIMIT = 10
#: 回灌给模型的片段长度上限（比 ``snippet_for`` 默认半径略宽，够判断相关性）
_SNIPPET_LIMIT = 160
#: 单条笔记导入的字符上限，与 ``knowledge.MAX_IMPORT_CHARS`` 的意图保持一致
_NOTE_IMPORT_LIMIT = 2_000_000


class SearchKnowledgeTool:
    """在知识库中做关键词 + 向量混合检索。"""

    spec = ToolSpec(
        name="search_knowledge",
        description=(
            "在用户的知识库里按关键词与向量混合检索资料片段，返回片段摘要、"
            "相关度、所属资料标题与 id。\n"
            "何时用：用户问「知识库里有没有讲过 X」「找找我收藏的资料里怎么说」时；"
            "或需要引用外部资料来补充当前文档时（先检索，有命中再改文档）。\n"
            "何时不用：不要用它查当前文档内容（用 read_document）；不要用它找笔记"
            "（用 list_notes / read_note）；没有命中时要如实告诉用户「知识库里没有」，"
            "不要拿通用知识冒充资料原文。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索关键词或一句话问题"},
                "library_id": {
                    "type": "string",
                    "description": "限定某个资料库 id；不传则搜全部",
                },
                "limit": {
                    "type": "integer",
                    "description": f"返回条数，默认 {SEARCH_DEFAULT_LIMIT}，最大 {SEARCH_MAX_LIMIT}",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        side_effect="read",
        max_repeat=2,
    )

    def __init__(self, sessions: SessionScope) -> None:
        self._sessions = sessions

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """执行检索；异常内部降级。"""

        try:
            return self._invoke(args, ctx)
        except Exception as exc:  # noqa: BLE001 - 工具边界，绝不外抛
            return ToolResult.failure(f"知识库检索失败：{exc}")

    def _invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = arg_str(args, "query")
        if not query:
            return ToolResult.failure("缺少 query：请给出要检索的关键词或问题。")
        library_id = arg_str(args, "library_id") or None
        raw_limit = arg_int(args, "limit")
        limit = SEARCH_DEFAULT_LIMIT if raw_limit is None else raw_limit
        limit = max(1, min(limit, SEARCH_MAX_LIMIT))

        with self._sessions() as session:
            hits = KnowledgeRepository(session).search(
                query,
                library_id=library_id,
                limit=limit,
                user_id=ctx.user_id,
            )

        if not hits:
            return ToolResult.success(
                f"知识库里没有找到与「{query}」相关的内容。"
                "请如实告知用户未命中，不要编造资料内容。",
                data={"total": 0, "items": [], "query": query},
            )

        items: list[dict[str, Any]] = []
        lines = [f"知识库检索「{query}」命中 {len(hits)} 条（按相关度排序）："]
        for order, hit in enumerate(hits, start=1):
            document = hit.get("document") or {}
            library = hit.get("library") or {}
            chunk = hit.get("chunk") or {}
            snippet = clip_one_line(
                str(hit.get("snippet") or chunk.get("text") or ""), _SNIPPET_LIMIT
            )
            items.append(
                {
                    "document_id": document.get("id"),
                    "document_title": document.get("title"),
                    "library_id": library.get("id"),
                    "library_name": library.get("name"),
                    "chunk_id": chunk.get("id"),
                    "ordinal": chunk.get("ordinal"),
                    "score": hit.get("score"),
                    "snippet": snippet,
                }
            )
            lines.append(
                f"{order}. 相关度 {hit.get('score')} · 《{document.get('title') or '未命名资料'}》"
                f"（资料 id={document.get('id')}，库：{library.get('name') or '未分类'}）\n"
                f"   片段 #{chunk.get('ordinal')}：{snippet}"
            )
        lines.append("引用时请说明来自哪份资料；不要改动原文中的数字与结论。")
        return ToolResult.success(
            "\n".join(lines),
            data={"total": len(items), "items": items, "query": query},
        )


class ImportNoteToKnowledgeTool:
    """把笔记导入知识库并切片索引（幂等）。"""

    spec = ToolSpec(
        name="import_note_to_knowledge",
        description=(
            "把一篇笔记导入指定资料库并切片索引，返回切片数。"
            "幂等：同一篇笔记导入同一个库只会更新那份资料，不会产生第二份。\n"
            "何时用：用户说「把这篇笔记导进知识库」「挂到 XX 分类下」时。\n"
            "何时不用：不要在没有 note_id 时猜 id（先用 list_notes 定位）；"
            "不要在没有 library_id 时猜一个库（先问用户要挂到哪个库）；"
            "不要把当前文档导进去（M1 只支持笔记入库）；"
            "不要用它代替 create_note（先建笔记再导入是两步）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "note_id": {"type": "string", "description": "要导入的笔记 id，来自 list_notes"},
                "library_id": {
                    "type": "string",
                    "description": "目标资料库 id；用户未指定时先问清楚再调用",
                },
                "title": {
                    "type": "string",
                    "description": "资料标题；不传则用笔记标题",
                },
            },
            "required": ["note_id", "library_id"],
            "additionalProperties": False,
        },
        side_effect="write",
        requires_approval=True,
        max_repeat=2,
    )

    def __init__(self, sessions: SessionScope) -> None:
        self._sessions = sessions

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """预览或落库；异常内部降级。"""

        try:
            return self._invoke(args, ctx)
        except Exception as exc:  # noqa: BLE001 - 工具边界，绝不外抛
            return ToolResult.failure(f"笔记导入知识库失败：{exc}")

    def _invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        note_id = arg_str(args, "note_id")
        if not note_id:
            return ToolResult.failure("缺少 note_id：请先用 list_notes 定位要导入的笔记。")
        library_id = arg_str(args, "library_id")
        custom_title = arg_str(args, "title")
        dedupe_key = f"import_note_to_knowledge:{note_id}:{library_id or 'unset'}"

        with self._sessions() as session:
            repo = KnowledgeRepository(session)
            if not library_id:
                libraries = repo.list_libraries(user_id=ctx.user_id)[:5]
                options = "、".join(f"《{row.name}》id={row.id}" for row in libraries) or "（暂无资料库）"
                return ToolResult.failure(
                    "缺少 library_id：请先问用户要挂到哪个资料库，再调用本工具。"
                    f"当前可选：{options}"
                )
            library = repo.get_library(library_id, user_id=ctx.user_id)
            if library is None:
                return ToolResult.failure(f"资料库不存在或无权访问：{library_id}")

            note = NoteRepository(session).get(note_id, user_id=ctx.user_id)
            if note is None:
                return ToolResult.failure(f"笔记不存在或无权访问：{note_id}")

            text = normalize_text(note.content or "")
            if not text:
                return ToolResult.failure("笔记正文为空，无法建立索引。请先补全笔记内容。")
            if len(text) > _NOTE_IMPORT_LIMIT:
                return ToolResult.failure(
                    f"笔记过长（{len(text)} 字，上限 {_NOTE_IMPORT_LIMIT} 字），暂不支持导入。"
                )
            chunks = split_text(text)
            if not chunks:
                return ToolResult.failure("笔记未能切分为可检索片段，请检查内容格式。")

            title = (custom_title or note.title or "笔记")[:240]
            existing = repo.find_document_by_source(
                source_type="note",
                source_id=note.id,
                library_id=library_id,
                user_id=ctx.user_id,
            )
            if not is_approved(ctx):
                action = "更新已有资料" if existing is not None else "新建资料"
                return ToolResult.success(
                    f"将把笔记《{note.title or '无标题'}》导入资料库《{library.name}》"
                    f"（{action}，预计 {len(chunks)} 个切片）。等待用户确认（不要声称已导入）。",
                    data={
                        "preview": {
                            "note_id": note.id,
                            "note_title": note.title,
                            "library_id": library_id,
                            "library_name": library.name,
                            "chunk_count": len(chunks),
                            "mode": "update" if existing is not None else "create",
                        }
                    },
                    dedupe_key=dedupe_key,
                )

            if existing is not None:
                row = repo.replace_document_content(
                    existing.id,
                    title=title,
                    filename=existing.filename or f"{note.id}.md",
                    mime_type="text/markdown",
                    content_text=text,
                    content_markdown=text,
                    chunks=chunks,
                    library_id=library_id,
                    user_id=ctx.user_id,
                )
                created = False
            else:
                row = repo.create_document(
                    library_id=library_id,
                    title=title,
                    filename=f"{note.id}.md",
                    mime_type="text/markdown",
                    content_text=text,
                    content_markdown=text,
                    chunks=chunks,
                    user_id=ctx.user_id,
                    source_type="note",
                    source_id=note.id,
                )
                created = True

            if row is None:  # 理论上不可达：existing 刚查到，replace 不应返回 None
                return ToolResult.failure("导入失败：目标资料在写入过程中消失，请重试。")
            document_id = row.id

        verb = "新建" if created else "更新"
        return ToolResult.success(
            f"已{verb}资料《{title}》（id={document_id}），切了 {len(chunks)} 块。",
            data={
                "document_id": document_id,
                "library_id": library_id,
                "chunk_count": len(chunks),
                "created": created,
                "applied": True,
                "artifact": {
                    "kind": "knowledge_doc",
                    "items": [
                        {
                            "id": document_id,
                            "title": title,
                            "chunk_count": len(chunks),
                            "library_id": library_id,
                        }
                    ],
                },
            },
            dedupe_key=dedupe_key,
        )
