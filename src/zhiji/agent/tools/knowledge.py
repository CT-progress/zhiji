"""知识库域工具：``search_knowledge``（只读）与 ``import_note_to_knowledge``（写）。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §3.5，对应 PRD 用户故事 2 与 5。

检索**复用** :mod:`zhiji.knowledge` 的 ``score_chunk`` / ``snippet_for``，不另写一套
打分：工具检索和知识库面板检索给出不一样的结果，用户会先怀疑系统坏了。

导入走 ``source_type="note"`` + ``source_id=笔记 id`` 的幂等路径（与
``web/knowledge_api.py`` 的 ``from-note`` 同一套仓储方法），重复导入只更新不新增。

``import_note_to_knowledge`` 的 ``library_id`` **同时接受 id 与库名**：用户说的是
「挂到技术分类下」，模型手里只有库名。工具数锁定 8 个（设计 §3.5），所以不做
「查资料库」的第 9 个工具，而是让这个参数自己把名称解析成 id。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from zhiji.agent.tools.base import ToolContext, ToolResult, ToolSpec
from zhiji.agent.tools.blocks import clip_one_line
from zhiji.agent.tools.session import SessionScope, arg_int, arg_str, is_approved
from zhiji.knowledge import normalize_text, split_text
from zhiji.storage.knowledge_repository import KnowledgeRepository
from zhiji.storage.note_repository import NoteRepository
from zhiji.storage.tables import KnowledgeLibraryRow

#: 检索默认条数
SEARCH_DEFAULT_LIMIT = 5
#: 检索条数上限
SEARCH_MAX_LIMIT = 10
#: 回灌给模型的片段长度上限（比 ``snippet_for`` 默认半径略宽，够判断相关性）
_SNIPPET_LIMIT = 160
#: 单条笔记导入的字符上限，与 ``knowledge.MAX_IMPORT_CHARS`` 的意图保持一致
_NOTE_IMPORT_LIMIT = 2_000_000
#: 名称匹配时忽略的字符（半角/全角空格、制表符）：用户手打库名常带空格
_NAME_NOISE = re.compile(r"\s+")
#: 「请先问用户挂哪个库」时列几个候选
_OPTION_LIMIT = 5


def normalize_library_name(name: str) -> str:
    """资料库名称归一化：去掉所有空白 + 大小写不敏感。

    Args:
        name: 原始名称（用户口述或库里的真实名称）。

    Returns:
        可直接比较的归一化字符串。
    """

    return _NAME_NOISE.sub("", str(name or "")).casefold()


def match_libraries_by_name(
    libraries: Sequence[KnowledgeLibraryRow], raw: str
) -> list[KnowledgeLibraryRow]:
    """按名称模糊匹配资料库。

    两档匹配，避免「技术」这种短词把一堆库都命中：

    1. 归一化后**完全相等** → 直接返回（哪怕有同名库，也只在这一档里判断歧义）；
    2. 退化为**包含**关系（``needle in name``），覆盖「技术分类」对「技术分类资料」。

    Args:
        libraries: 当前作用域下的全部资料库。
        raw: 用户/模型给出的名称。

    Returns:
        命中列表（0 / 1 / 多个）；调用方据此决定是导入、报歧义还是报未找到。
    """

    needle = normalize_library_name(raw)
    if not needle:
        return []
    exact = [row for row in libraries if normalize_library_name(row.name) == needle]
    if exact:
        return exact
    return [row for row in libraries if needle in normalize_library_name(row.name)]


def format_library_options(
    libraries: Sequence[KnowledgeLibraryRow], limit: int = _OPTION_LIMIT
) -> str:
    """把候选资料库压成「《名》id=…」，让模型能原样复述给用户选。

    Args:
        libraries: 候选资料库。
        limit: 最多列几个。

    Returns:
        顿号分隔的候选串；空列表返回「（暂无资料库）」。
    """

    rows = list(libraries)[: max(1, limit)]
    return "、".join(f"《{row.name}》id={row.id}" for row in rows) or "（暂无资料库）"


def resolve_library(
    repo: KnowledgeRepository, raw: str, ctx: ToolContext
) -> KnowledgeLibraryRow | ToolResult:
    """把 ``library_id`` 参数解析成真实的资料库行。

    解析顺序（设计上「id 优先」——id 是唯一键，能查到时不该被同名库干扰）：

    1. 空参数 → ``ok=False``，附可选库名，让模型问用户；
    2. 按 id 精确查 → 命中即用；
    3. 按名称模糊匹配（见 :func:`match_libraries_by_name`）：
       唯一命中 → 用它的 id；多个命中 → ``ok=False`` + 候选列表；零命中 →
       ``ok=False`` + 「没有找到 X 对应的资料库」+ 可用库名列表。

    Args:
        repo: 知识库仓储（调用方已开好事务）。
        raw: 模型传入的 ``library_id``（可能是 id，也可能是库名）。
        ctx: 工具上下文（归属过滤用 ``user_id``）。

    Returns:
        解析成功返回资料库行；失败返回 ``ok=False`` 的 :class:`ToolResult`。
    """

    libraries = repo.list_libraries(user_id=ctx.user_id)
    if not raw:
        return ToolResult.failure(
            "缺少 library_id：请先问用户要挂到哪个资料库，再调用本工具。"
            f"当前可选：{format_library_options(libraries)}"
        )

    by_id = repo.get_library(raw, user_id=ctx.user_id)
    if by_id is not None:
        return by_id

    matches = match_libraries_by_name(libraries, raw)
    if len(matches) == 1:
        return matches[0]
    if matches:
        return ToolResult.failure(
            f"有 {len(matches)} 个资料库的名字都匹配「{raw}」，无法确定是哪一个："
            f"{format_library_options(matches, limit=10)}。"
            "请把候选列给用户，让用户选定后，用它的 id 或更完整的名称重新调用；"
            "不要自己挑一个导入。"
        )
    return ToolResult.failure(
        f"没有找到「{raw}」对应的资料库（既没有这个 id，也没有这个库名），未导入任何内容。"
        f"当前可用的资料库：{format_library_options(libraries)}。"
        "请把这些库名告诉用户，让用户确认挂到哪个库；不要自己新建资料库，"
        "也不要拿别的库凑。"
    )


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
            "用户说的是库名（如「技术分类」）就直接把库名传给 library_id，"
            "**不要反过来问用户要 id**；只有用户完全没说挂哪个库时才先问清楚；"
            "不要把当前文档导进去（M1 只支持笔记入库）；"
            "不要用它代替 create_note（先建笔记再导入是两步）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "note_id": {"type": "string", "description": "要导入的笔记 id，来自 list_notes"},
                "library_id": {
                    "type": "string",
                    "description": (
                        "目标资料库的 id 或名称（如「技术分类」「技术分类资料」），"
                        "用户说的是库名就直接传库名，工具会解析成 id；"
                        "名称对不上或有多个同名库时会返回候选，再把候选问用户"
                    ),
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
        library_arg = arg_str(args, "library_id")
        custom_title = arg_str(args, "title")

        with self._sessions() as session:
            repo = KnowledgeRepository(session)
            resolved = resolve_library(repo, library_arg, ctx)
            if isinstance(resolved, ToolResult):
                return resolved
            library = resolved
            # dedupe_key 必须用**解析后的真实 id**：同一个库用库名和用 id 调两次
            # 是同一个操作，不能被当成两次（否则幂等键失效、重复预览/重复确认）
            library_id = library.id
            dedupe_key = f"import_note_to_knowledge:{note_id}:{library_id}"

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
