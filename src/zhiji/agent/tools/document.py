"""文档域工具：``read_document``（只读）与 ``update_document``（写 + diff 提案）。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §3.5、§5.2、§13 第 6 条。

``update_document`` 是 M1 唯一的正文写入口，纪律有两条：

1. **绝不立即写库**：未拿到 ``scratchpad["approved"] is True`` 时只返回
   ``proposal``（:func:`zhiji.agent.diff.build_diff` 的结果），由 Runtime 挂起 run，
   用户在前端点确认后才带着 ``approved=True`` 重跑同一个工具落库；
2. **range 两种定位都支持**：``block_start``/``block_end``（段落下标，来自
   ``read_document(outline)``，模型可读）与 ``start``/``end``（字符偏移，来自选区
   快照，精确）。两者同时给出时以字符偏移为准、段落下标只做**包含性校验**，
   不一致直接 ``ok=False`` 让模型重读——宁可多读一次，也不要在错的位置改写。
"""

from __future__ import annotations

import hashlib
from typing import Any

from zhiji.agent.diff import build_diff
from zhiji.agent.tools.base import (
    DOC_INLINE_LIMIT,
    TOOL_CONTENT_LIMIT,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from zhiji.agent.tools.blocks import (
    block_spans,
    render_outline,
    span_of_blocks,
)
from zhiji.agent.tools.session import SessionScope, arg_int, arg_str, is_approved
from zhiji.storage.doc_repository import DocRepository

#: 单个工具结果里给模型的正文回灌上限（与 ``TOOL_CONTENT_LIMIT`` 同源，这里显式化意图）
_SNIPPET_NOTE = "（正文较长，此处只显示部分；需要全文请分段精读）"


class RangeError(ValueError):
    """范围参数非法。转成 ``ok=False`` 回灌模型，绝不抛给 Runtime。"""


#: 「一旦出现就必须是整数」的 range 参数名。
#:
#: 为什么要单独校验「出现过但取不到整数」：``arg_int`` 对 ``12.0`` 这类非整数
#: 返回 ``None``，``resolve_range`` 于是以为模型「没传 range」，落到「回退到选区」
#: 的第 4 条优先级——模型想改 12-20，提案却落在选区 0-7 上，用户点确认就改错了
#: 地方，而且 diff 卡片看起来完全正常。本模块的口径是「宁可多读一次，也不要在
#: 错的位置改写」，所以这种情况必须报错，而不是猜。
_RANGE_KEYS = ("start", "end", "block_start", "block_end", "block_index")

#: ``arg_bool`` 认作真的字符串（模型偶尔把布尔写成字符串）
_TRUE_WORDS = frozenset({"true", "1", "yes", "y", "on"})


def arg_bool(args: dict[str, Any], key: str) -> bool:
    """取布尔参数；容忍模型把 ``true`` 写成字符串 ``"true"`` / ``"1"``。

    Args:
        args: 工具参数。
        key: 参数名。

    Returns:
        只有明确的真值才返回 ``True``；缺省、``None``、无法解析一律 ``False``。
    """

    value = args.get(key)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().casefold() in _TRUE_WORDS
    if isinstance(value, int):
        return value != 0
    return False


def _reject_non_integer_range_args(args: dict[str, Any]) -> None:
    """range 参数出现了却不是整数 → 直接报错（不允许静默回退到选区）。

    Raises:
        RangeError: 某个 range 参数存在但无法解析成整数。
    """

    for key in _RANGE_KEYS:
        if key not in args:
            continue
        if arg_int(args, key) is None:
            raise RangeError(
                f"{key} 必须是整数（收到 {args.get(key)!r}）。"
                "字符偏移与段落下标都是整数，不接受小数、布尔或非数字字符串；"
                "请用 read_document(mode=\"outline\") 拿到的整数值重新提交，"
                "系统不会把它猜成「没传范围」再回退到选区。"
            )


def resolve_range(
    args: dict[str, Any],
    ctx: ToolContext,
    text: str,
) -> tuple[int, int]:
    """把 ``start``/``end`` 或 ``block_start``/``block_end`` 解析成 ``[start, end)``。

    优先级（§13 第 6 条）：

    0. 只要 args 里**出现**了任何一个 range 参数，它就必须是合法整数；出现了却
       取不到整数直接报错，**不进入**后面的回退逻辑（见
       :func:`_reject_non_integer_range_args`）；
    1. 两者都给出 → 以字符偏移为准，段落下标只校验「字符区间必须落在段落区间内」，
       不满足即抛 :class:`RangeError`；
    2. 只给段落下标 → 取首段 ``start`` 到末段 ``end``；
    3. 只给字符偏移 → 直接校验边界；
    4. 只给 ``block_index``（选区快照里的段落下标）→ 视为单段区间；
    5. 都没给 → 回退到当前选区（用户「已选中这段」的场景，PRD 故事 3/9）；
    6. 连选区都没有 → 报错，要求先 ``read_document(outline)`` 定位。

    Raises:
        RangeError: 参数缺失、越界或互相矛盾。
    """

    _reject_non_integer_range_args(args)

    spans = block_spans(text)
    block_start = arg_int(args, "block_start")
    block_end = arg_int(args, "block_end")
    start = arg_int(args, "start")
    end = arg_int(args, "end")
    block_index = arg_int(args, "block_index")

    if block_start is None and block_end is None and block_index is not None:
        # 只给了 block_index：它本身就是「第几段」，等价于单段区间
        block_start = block_index
        block_end = block_index

    has_blocks = block_start is not None or block_end is not None
    has_offsets = start is not None or end is not None

    if has_blocks:
        first = block_start if block_start is not None else block_end
        last = block_end if block_end is not None else block_start
        assert first is not None and last is not None  # has_blocks 已保证
        try:
            block_from, block_to = span_of_blocks(spans, first, last)
        except ValueError as exc:
            raise RangeError(str(exc)) from exc
        if has_offsets:
            if start is None or end is None:
                raise RangeError("start 与 end 必须成对给出，不能只给一个")
            if not (block_from <= start < end <= block_to):
                raise RangeError(
                    f"字符区间 {start}-{end} 不在段落 {first}-{last} 的范围 "
                    f"{block_from}-{block_to} 内，两者不一致。"
                    '请先用 read_document(mode="outline") 重新确认段落，再提交修改。'
                )
            return start, end
        return block_from, block_to

    if has_offsets:
        if start is None or end is None:
            raise RangeError("start 与 end 必须成对给出，不能只给一个")
        if start < 0 or end <= start:
            raise RangeError(f"字符区间非法：收到 {start}-{end}，要求 0 <= start < end")
        if end > len(text):
            raise RangeError(
                f"字符区间 {start}-{end} 超出正文长度 {len(text)}。"
                '请先用 read_document 重新读取正文，再提交修改。'
            )
        return start, end

    selection = ctx.selection or {}
    sel_start = selection.get("start")
    sel_end = selection.get("end")
    if (
        isinstance(sel_start, int)
        and isinstance(sel_end, int)
        and sel_end > sel_start
        and sel_end <= len(text)
    ):
        return sel_start, sel_end

    raise RangeError(
        "没有确定要处理的范围。请先用 read_document(mode=\"outline\") 拿到段落下标，"
        "再用 block_start/block_end 指定；或让用户重新选中要改的段落。"
    )


def proposal_summary(diff: dict[str, Any]) -> str:
    """把 diff 的统计压成一句人话（回灌模型 + ``pending.summary``）。"""

    stats = diff.get("stats") or {}
    return (
        f"改 {stats.get('changed_blocks', 0)} 段，"
        f"+{stats.get('added_chars', 0)} / -{stats.get('removed_chars', 0)} 字"
    )


class ReadDocumentTool:
    """读取当前文档：``outline`` / ``full`` / ``range`` 三种模式。"""

    spec = ToolSpec(
        name="read_document",
        description=(
            "读取用户当前正在编辑的文档正文。三种模式："
            "`outline` 只给段落索引（每段的段落下标、字符区间、字数与每段前 60 字）；"
            "`full` 给全文（超过 20000 字时自动降级为 outline 并提示）；"
            "`range` 精读指定段落区间，用 block_start/block_end（段落下标，闭区间）"
            "或 start/end（字符偏移，左闭右开）指定。\n"
            "何时用：用户问「这份文档讲了什么」「预算是多少」这类需要正文事实的问题；"
            "准备改写任何一段之前必须先读；要引用原文时必须先读。\n"
            "何时不用：不要用它查知识库资料（用 search_knowledge），不要用它找笔记"
            "（用 list_notes / read_note）。只知道标题或字数时用 outline 就够，"
            "不要整篇 full；还没确定要改哪一段时也不要用 full——先 outline 定位，"
            "再 range 精读。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["outline", "full", "range"],
                    "description": "outline=段落索引，full=全文，range=指定区间精读",
                },
                "block_start": {
                    "type": "integer",
                    "description": "range 模式的起始段落下标（从 0 开始，含）",
                },
                "block_end": {
                    "type": "integer",
                    "description": "range 模式的结束段落下标（含），单段时与 block_start 相同",
                },
                "start": {
                    "type": "integer",
                    "description": "range 模式的起始字符偏移（左闭），通常来自选区",
                },
                "end": {
                    "type": "integer",
                    "description": "range 模式的结束字符偏移（右开），通常来自选区",
                },
            },
            "required": ["mode"],
            "additionalProperties": False,
        },
        side_effect="read",
    )

    def __init__(self, sessions: SessionScope) -> None:
        self._sessions = sessions

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """执行读取；任何异常都在内部降级为 ``ok=False``。"""

        try:
            return self._invoke(args, ctx)
        except RangeError as exc:
            return ToolResult.failure(f"读取范围有误：{exc}")
        except Exception as exc:  # noqa: BLE001 - 工具边界，绝不外抛
            return ToolResult.failure(f"读取文档失败：{exc}")

    def _invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        doc_id = arg_str(args, "doc_id") or ctx.doc_id
        if not doc_id:
            return ToolResult.failure("当前没有打开文档，无法读取正文。")

        mode = arg_str(args, "mode") or "outline"
        if mode not in {"outline", "full", "range"}:
            return ToolResult.failure(
                f"未知的读取模式 {mode!r}，只支持 outline / full / range。"
            )

        with self._sessions() as session:
            row = DocRepository(session).get(doc_id, user_id=ctx.user_id)
            if row is None:
                return ToolResult.failure(f"文档不存在或无权访问：{doc_id}")
            text = row.content or ""
            title = row.title or ctx.doc_title

        spans = block_spans(text)
        base_data: dict[str, Any] = {
            "doc_id": doc_id,
            "title": title,
            "mode": mode,
            "characters": len(text),
            "blocks": len(spans),
        }

        if mode == "outline":
            return ToolResult.success(
                render_outline(text, title=title),
                data=base_data,
            )

        if mode == "full":
            if len(text) > DOC_INLINE_LIMIT:
                return ToolResult.success(
                    f"文档较长（{len(text)} 字，超过 {DOC_INLINE_LIMIT} 字的整篇上限），"
                    "我先给出段落索引；需要精读哪几段请告诉我，再用 mode=\"range\" 读取。\n\n"
                    + render_outline(text, title=title),
                    data={**base_data, "degraded": True},
                )
            if not text.strip():
                return ToolResult.success(
                    f"文档《{title}》当前正文为空。",
                    data={**base_data, "degraded": False},
                )
            # 回灌上限（TOOL_CONTENT_LIMIT）小于整篇上限时，明确告诉模型「你看到的不是全部」
            tail = f"\n\n{_SNIPPET_NOTE}" if len(text) > TOOL_CONTENT_LIMIT else ""
            return ToolResult.success(
                f"文档《{title}》全文（{len(text)} 字）：\n\n{text}{tail}",
                data={**base_data, "degraded": False},
            )

        start, end = resolve_range(args, ctx, text)
        excerpt = text[start:end]
        header = (
            f"文档《{title}》字符 {start}-{end}（{len(excerpt)} 字，"
            f"共 {len(spans)} 段）："
        )
        return ToolResult.success(
            f"{header}\n\n{excerpt}",
            data={**base_data, "start": start, "end": end},
        )


class UpdateDocumentTool:
    """修改当前文档正文：只产出 diff 提案，确认后才落库。"""

    spec = ToolSpec(
        name="update_document",
        description=(
            "修改用户当前文档的正文，并生成 diff 预览供用户确认。三种模式："
            "`range` 替换指定区间（用 block_start/block_end 段落下标，或 start/end "
            "字符偏移，必须来自选区或 read_document 的段落索引）；"
            "`append` 在文末追加；"
            "`whole` 整篇替换（仅当用户明确说「重写全文」时才用）。"
            "new_text 必须是你写好的**完整最终文本**，不要写占位符。\n"
            "用户说「按大纲重写一版」「整篇重写」「全部重写」这类整篇重写时，"
            "把 whole 置 true，diff 才会走全文视图；段落级修改不要置。\n"
            "何时用：用户要求改写、压缩、扩写、润色、插入或删除正文内容时。\n"
            "何时不用：不要用它改标题（M1 不支持）；不要把内容存成笔记（用 "
            "create_note）；不要在没读过正文、没确认段落下标的情况下凭猜测定 range。"
            "**它不会立即写库**——返回 diff 后由用户点确认，系统才会落库，"
            "所以你绝不能说「已修改」。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["range", "append", "whole"],
                    "description": (
                        "range=替换区间，append=文末追加，"
                        "whole=整篇替换（用户明确说重写全文时用，同时把 whole 置 true）"
                    ),
                },
                "new_text": {
                    "type": "string",
                    "description": "替换/追加后的完整文本（Markdown），不要写占位符",
                },
                "block_start": {
                    "type": "integer",
                    "description": "range 模式的起始段落下标（从 0 开始，含）",
                },
                "block_end": {
                    "type": "integer",
                    "description": "range 模式的结束段落下标（含）",
                },
                "start": {
                    "type": "integer",
                    "description": "range 模式的起始字符偏移（左闭），通常来自选区",
                },
                "end": {
                    "type": "integer",
                    "description": "range 模式的结束字符偏移（右开），通常来自选区",
                },
                "whole": {
                    "type": "boolean",
                    "description": (
                        "整篇重写时置 true（PRD §4.3：用户明确说「重写全文」→ 全文 diff 视图）。"
                        "段落级修改、局部润色、追加都不要置，保持段落级 diff"
                    ),
                },
            },
            "required": ["mode", "new_text"],
            "additionalProperties": False,
        },
        side_effect="write",
        requires_approval=True,
        max_repeat=2,
    )

    def __init__(self, sessions: SessionScope) -> None:
        self._sessions = sessions

    def invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        """计算提案或（已确认时）落库；异常一律内部降级。"""

        try:
            return self._invoke(args, ctx)
        except RangeError as exc:
            return ToolResult.failure(f"修改范围有误：{exc}")
        except Exception as exc:  # noqa: BLE001 - 工具边界，绝不外抛
            return ToolResult.failure(f"生成修改提案失败：{exc}")

    def _invoke(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        doc_id = arg_str(args, "doc_id") or ctx.doc_id
        if not doc_id:
            return ToolResult.failure("当前没有打开文档，无法修改正文。")

        mode = arg_str(args, "mode") or "range"
        if mode not in {"range", "append", "whole"}:
            return ToolResult.failure(
                f"未知的修改模式 {mode!r}，只支持 range / append / whole。"
            )
        if "new_text" not in args:
            return ToolResult.failure("缺少 new_text：请给出改写后的完整文本。")
        new_text = str(args.get("new_text") or "")

        with self._sessions() as session:
            repo = DocRepository(session)
            row = repo.get(doc_id, user_id=ctx.user_id)
            if row is None:
                return ToolResult.failure(f"文档不存在或无权访问：{doc_id}")
            old_text = row.content or ""
            title = row.title or ctx.doc_title

            if mode == "whole":
                if not new_text.strip():
                    return ToolResult.failure("whole 模式不允许把正文清空；请给出完整的新正文。")
                updated = new_text
            elif mode == "append":
                if not new_text.strip():
                    return ToolResult.failure("append 模式的新增内容不能为空。")
                if old_text.strip():
                    updated = f"{old_text.rstrip()}\n\n{new_text.strip()}"
                else:
                    updated = new_text.strip()
            else:
                start, end = resolve_range(args, ctx, old_text)
                updated = f"{old_text[:start]}{new_text}{old_text[end:]}"

            if updated == old_text:
                return ToolResult.failure(
                    "提案与原文完全一致，没有产生任何修改。请调整改写内容，或直接回答用户。"
                )

            # PRD §4.3：全文 diff 只有两个入口——用户明确说「重写全文」（模型置
            # ``whole``，或直接走 ``mode="whole"`` 整篇替换），或变更块数 > 8
            # （``build_diff`` 自己判）。段落级修改一律留在段落视图。
            whole_view = arg_bool(args, "whole") or mode == "whole"
            diff = build_diff(old_text, updated, mode="whole" if whole_view else "auto")
            summary = proposal_summary(diff)
            dedupe_key = f"update_document:{doc_id}"

            if not is_approved(ctx):
                return ToolResult.success(
                    "已生成修改提案，等待用户确认（不要声称已修改）。"
                    f"{summary}。",
                    data={
                        "doc_id": doc_id,
                        "base_draft_version": ctx.draft_version,
                        "mode": mode,
                        "diff_mode": diff.get("mode"),
                        "characters": len(updated),
                        "stats": dict(diff.get("stats") or {}),
                    },
                    proposal=diff,
                    dedupe_key=dedupe_key,
                )

            repo.update(doc_id, user_id=ctx.user_id, content=updated)
            digest = hashlib.sha256(updated.encode("utf-8")).hexdigest()[:12]
            return ToolResult.success(
                f"已写入文档《{title}》，正文 {len(updated)} 字（{mode} 模式，{summary}）。",
                data={
                    "doc_id": doc_id,
                    "base_draft_version": ctx.draft_version,
                    "mode": mode,
                    "diff_mode": diff.get("mode"),
                    "applied": True,
                    "characters": len(updated),
                    "sha": digest,
                    "stats": dict(diff.get("stats") or {}),
                },
                dedupe_key=dedupe_key,
            )
