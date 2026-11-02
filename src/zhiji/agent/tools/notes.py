"""笔记域工具：``list_notes`` / ``read_note``（只读）与 ``create_note``（写）。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §3.5，对应 PRD 用户故事 1 与 2。

三个工具构成一条固定的读链路：**先模糊定位（list_notes）→ 再读正文（read_note）
→ 才谈创建或导入**。``list_notes`` 故意只回 id/标题/摘要/更新时间，不带正文——
否则模型一次拿十几篇笔记的全文，上下文立刻被塞满，它反而更容易选错。
"""

from __future__ import annotations

from typing import Any

from zhiji.agent.tools.base import (
    NOTE_INLINE_LIMIT,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from zhiji.agent.tools.blocks import clip_head_tail, clip_one_line
from zhiji.agent.tools.registry import hash_args
from zhiji.agent.tools.session import (
    SessionScope,
    arg_int,
    arg_str,
    arg_str_list,
    is_approved,
)
from zhiji.storage.note_repository import NoteRepository, note_to_dict

#: ``list_notes`` 单次最多返回条数（设计 §3.5 硬上限 20）
LIST_NOTES_LIMIT = 20
#: ``list_notes`` 默认返回条数：够模型挑，又不至于把候选铺满上下文
LIST_NOTES_DEFAULT = 8
#: 列表里每条摘要的字数
_EXCERPT_LIMIT = 80


class ListNotesTool:
    """按标题/关键词模糊列出笔记，只返回定位所需的四个字段。"""

    spec = ToolSpec(
        name="list_notes",
        description=(
            "按标题或关键词模糊搜索用户的笔记，最多返回 20 条，每条只给 "
            "id / 标题 / 摘要 / 更新时间。不返回正文。\n"
            "何时用：用户用不精确的说法指代一篇笔记（如「上周那篇向量检索入门」"
            "「我记的那个周会」）时，先用它定位；命中多条时把候选标题列给用户选，"
            "拿到 id 后再用 read_note 读正文。\n"
            "何时不用：不要用它读正文（用 read_note）；不要用它查当前文档"
            "（用 read_document）；不要用它查知识库资料（用 search_knowledge）。"
            "用户已经给出明确 note_id 时直接 read_note，不用先列一遍。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "q": {
                    "type": "string",
                    "description": "标题或正文里的关键词；留空则按最近更新列出",
                },
                "tag": {"type": "string", "description": "按标签过滤（可选）"},
                "limit": {
                    "type": "integer",
                    "description": f"返回条数，默认 {LIST_NOTES_DEFAULT}，最大 {LIST_NOTES_LIMIT}",
                },
            },
            "required": [],
            "additionalProperties": False,
        },
        side_effect="read",
        max_repeat=2,
    )

    def __init__(self, sessions: SessionScope) -> None:
        self._sessions = sessions

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """执行模糊查询；异常内部降级。"""

        try:
            return self._invoke(args, ctx)
        except Exception as exc:  # noqa: BLE001 - 工具边界，绝不外抛
            return ToolResult.failure(f"列出笔记失败：{exc}")

    def _invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        query = arg_str(args, "q")
        tag = arg_str(args, "tag")
        raw_limit = arg_int(args, "limit")
        limit = LIST_NOTES_DEFAULT if raw_limit is None else raw_limit
        limit = max(1, min(limit, LIST_NOTES_LIMIT))

        with self._sessions() as session:
            rows = NoteRepository(session).list(
                q=query or None,
                tag=tag or None,
                limit=limit,
                user_id=ctx.user_id,
            )
            items = [
                {
                    "id": row.id,
                    "title": row.title or "无标题",
                    "excerpt": clip_one_line(row.content or "", _EXCERPT_LIMIT),
                    "updated_at": note_to_dict(row)["updated_at"],
                }
                for row in rows
            ]

        if not items:
            hint = f"关键词「{query}」" if query else "当前条件下"
            return ToolResult.success(
                f"没有找到匹配的笔记（{hint}）。可以换个关键词，或让用户直接给出笔记标题。",
                data={"total": 0, "items": []},
            )

        lines = [f"找到 {len(items)} 条笔记（最多列 {LIST_NOTES_LIMIT} 条，只给定位信息）："]
        for order, item in enumerate(items, start=1):
            lines.append(
                f"{order}. 《{item['title']}》 id={item['id']} "
                f"更新于 {item['updated_at'] or '未知'}\n   摘要：{item['excerpt'] or '（空）'}"
            )
        lines.append("需要正文请用 read_note(note_id=…)；命中多条时先让用户确认是哪一篇。")
        return ToolResult.success(
            "\n".join(lines),
            data={"total": len(items), "items": items},
        )


class ReadNoteTool:
    """按 note_id 读取笔记正文，超长取首尾。"""

    spec = ToolSpec(
        name="read_note",
        description=(
            f"按 note_id 读取一篇笔记的正文（超过 {NOTE_INLINE_LIMIT} 字时给首尾各半并标注省略量）。\n"
            "何时用：已经从 list_notes 拿到 note_id，需要把笔记内容整理进当前文档、"
            "总结成新笔记、或导入知识库时。\n"
            "何时不用：不要在没有 note_id 时猜一个 id 调用（先用 list_notes 定位）；"
            "不要用它读当前正在编辑的文档（用 read_document）；"
            "不要为了「多了解一点」把不相关的笔记也读一遍。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "note_id": {"type": "string", "description": "笔记 id，来自 list_notes"},
            },
            "required": ["note_id"],
            "additionalProperties": False,
        },
        side_effect="read",
        max_repeat=2,
    )

    def __init__(self, sessions: SessionScope) -> None:
        self._sessions = sessions

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """执行读取；异常内部降级。"""

        try:
            return self._invoke(args, ctx)
        except Exception as exc:  # noqa: BLE001 - 工具边界，绝不外抛
            return ToolResult.failure(f"读取笔记失败：{exc}")

    def _invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        note_id = arg_str(args, "note_id")
        if not note_id:
            return ToolResult.failure("缺少 note_id：请先用 list_notes 定位笔记。")

        with self._sessions() as session:
            row = NoteRepository(session).get(note_id, user_id=ctx.user_id)
            if row is None:
                return ToolResult.failure(f"笔记不存在或无权访问：{note_id}")
            payload = note_to_dict(row)

        content = str(payload["content"] or "")
        body = clip_head_tail(content, NOTE_INLINE_LIMIT)
        header = (
            f"笔记《{payload['title'] or '无标题'}》"
            f"（{len(content)} 字，更新于 {payload['updated_at'] or '未知'}，"
            f"标签：{payload['tags'] or '无'}）："
        )
        return ToolResult.success(
            f"{header}\n\n{body or '（正文为空）'}",
            data={
                "note_id": payload["id"],
                "title": payload["title"],
                "characters": len(content),
                "tags": payload["tags"],
                "truncated": len(content) > NOTE_INLINE_LIMIT,
            },
        )


class CreateNoteTool:
    """新建一篇独立笔记，不改动当前文档。"""

    spec = ToolSpec(
        name="create_note",
        description=(
            "新建一篇独立笔记（标题 + 正文 + 可选标签），正文由你自己撰写后传入，"
            "**不会修改当前文档**。\n"
            "何时用：用户说「整理成一篇笔记」「存成笔记」「另存一份」时；"
            "或需要把当前文档的结论沉淀成独立笔记时。\n"
            "何时不用：如果用户要的是在当前文档里插入或改写内容，用 update_document；"
            "如果用户要把已有笔记导入知识库，用 import_note_to_knowledge；"
            "不要为了一段两句话的临时结论建笔记。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "笔记标题，简洁具体"},
                "content": {"type": "string", "description": "笔记正文（Markdown 全文）"},
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选标签，如 [\"会议\", \"周会\"]",
                },
            },
            "required": ["title", "content"],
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
            return ToolResult.failure(f"创建笔记失败：{exc}")

    def _invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        title = arg_str(args, "title")
        content = str(args.get("content") or "")
        tags = ",".join(arg_str_list(args, "tags"))
        if not title:
            return ToolResult.failure("缺少标题：请给出一个简洁具体的笔记标题。")
        if not content.strip():
            return ToolResult.failure("笔记正文为空：请把要保存的内容完整写进 content。")

        scope_key = ctx.conversation_id or ctx.run_id
        dedupe_key = f"create_note:{scope_key}:{hash_args({'title': title})}"

        if not is_approved(ctx):
            return ToolResult.success(
                f"将创建笔记《{title}》：正文 {len(content)} 字，"
                f"标签：{tags or '无'}。等待用户确认（不要声称已创建）。",
                data={
                    "preview": {
                        "title": title,
                        "characters": len(content),
                        "tags": tags,
                    }
                },
                dedupe_key=dedupe_key,
            )

        with self._sessions() as session:
            row = NoteRepository(session).create(
                title=title[:200],
                content=content,
                tags=tags[:500],
                user_id=ctx.user_id,
            )
            note_id = row.id

        return ToolResult.success(
            f"已创建笔记《{title}》（id={note_id}，{len(content)} 字）。",
            data={
                "note_id": note_id,
                "title": title,
                "characters": len(content),
                "applied": True,
                "artifact": {
                    "kind": "note",
                    "items": [{"id": note_id, "title": title, "characters": len(content)}],
                },
            },
            dedupe_key=dedupe_key,
        )
