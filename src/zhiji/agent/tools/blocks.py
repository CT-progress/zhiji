"""文档段落索引与区间换算 + 共用文本小工具。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §3.5、§13 第 6 条。

**为什么不用** :func:`zhiji.agent.diff.split_blocks`：diff 只需要段落文本，而工具
还需要**字符偏移**——``update_document(range)`` 必须按偏移把新文本拼回原文，偏移
错一位就会吃掉相邻段落。这里在**原始文本**上顺序扫描一次，同时给出段落文本与
``[start, end)`` 偏移，两者永远自洽。

偏移口径：``start`` 含、``end`` 不含（Python 切片口径），与选区快照
（``SelectionSnapshot.start/end``）一致，前端不需要做换算。

:func:`one_line` / :func:`clip_one_line` 是全工具层共用的「压行 + 截断」，笔记列表
摘要与检索片段都用它——三处各写一遍必然出现「有的带省略号、有的不带」的漂移。
"""

from __future__ import annotations

from dataclasses import dataclass

from zhiji.agent.tools.base import TOOL_CONTENT_LIMIT

#: outline 模式每段展示的首字数量（设计 §3.5：每段首 60 字）
BLOCK_EXCERPT_LIMIT = 60
#: 段落极多时的压缩展示长度（否则 2000 字的回灌上限连前 20 段都装不下）
BLOCK_EXCERPT_COMPACT_LIMIT = 24

#: 段落分隔符：一个空行（与 ``diff.split_blocks`` 同口径）
_BLOCK_SEPARATOR = "\n\n"

#: 给正文留出的余量：工具结果还会被加上标题行与提示行
_OUTLINE_RESERVE = 120


@dataclass(frozen=True)
class BlockSpan:
    """一个段落在原文中的位置与内容。``index`` 是段落下标（从 0 开始）。"""

    index: int
    start: int
    end: int
    text: str


def one_line(text: str) -> str:
    """把段落压成单行，避免 outline 里出现换行打乱「一段一行」的排版。"""

    return " ".join(str(text or "").split())


def clip_one_line(text: str, limit: int) -> str:
    """压成单行后按字符截断，超出时以省略号收尾（摘要、检索片段共用）。"""

    flat = one_line(text)
    if limit <= 0 or len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip() + "…"


def block_spans(text: str) -> list[BlockSpan]:
    """按空行切段并计算每段的 ``[start, end)`` 字符偏移。

    空白段（``"A\\n\\n\\n\\nB"`` 中间那个）不产生 ``BlockSpan``，但游标照常前进，
    因此偏移始终对齐原文——否则用户在段落之间多敲一个回车，模型算出的 range
    就会偏移，改到相邻段落上。
    """

    spans: list[BlockSpan] = []
    if not text:
        return spans
    cursor = 0
    for piece in text.split(_BLOCK_SEPARATOR):
        start = cursor
        end = start + len(piece)
        cursor = end + len(_BLOCK_SEPARATOR)
        if piece.strip():
            spans.append(BlockSpan(index=len(spans), start=start, end=end, text=piece))
    return spans


def render_outline(text: str, *, title: str = "") -> str:
    """渲染段落索引：每段的段落下标、字符区间、字数与前 60 字。

    段落数多到一次装不下时，自动把每段摘要压缩到
    :data:`BLOCK_EXCERPT_COMPACT_LIMIT` 字并显式声明——宁可摘要短一点，也要让
    模型看到**全部**段落下标，否则它没法用 ``range`` 精读后面的段落。
    """

    spans = block_spans(text)
    header = f"文档《{title or '无标题'}》共 {len(spans)} 段 / {len(text)} 字。"
    if not spans:
        return f"{header}\n正文为空，没有任何段落。"

    hint = (
        '段落下标从 0 开始。精读用 read_document(mode="range", block_start=…, block_end=…)，'
        '改写用 update_document(mode="range", block_start=…, block_end=…, new_text=…)。'
    )

    rendered = ""
    for limit, compact in (
        (BLOCK_EXCERPT_LIMIT, False),
        (BLOCK_EXCERPT_COMPACT_LIMIT, True),
    ):
        lines = [header, hint]
        if compact:
            lines.append(f"（段落较多，每段只展示前 {limit} 字，全文请用 range 分段精读）")
        for span in spans:
            excerpt = one_line(span.text)
            if len(excerpt) > limit:
                excerpt = excerpt[:limit] + "…"
            lines.append(
                f"#{span.index} 字符 {span.start}-{span.end}"
                f"（{len(span.text)} 字）：{excerpt}"
            )
        rendered = "\n".join(lines)
        if len(rendered) <= TOOL_CONTENT_LIMIT - _OUTLINE_RESERVE:
            return rendered
    return rendered


def clip_head_tail(text: str, limit: int) -> str:
    """超长文本取首尾各半并标注省略量（``read_note`` 用，设计 §12）。

    取首尾而不是只取开头：笔记的结论常常在末尾，只留开头会让模型误判「笔记里没写」。
    """

    if limit <= 0 or len(text) <= limit:
        return text
    half = max(1, limit // 2)
    omitted = max(0, len(text) - half * 2)
    return f"{text[:half]}\n…（中间省略 {omitted} 字）…\n{text[-half:]}"


def span_of_blocks(spans: list[BlockSpan], first: int, last: int) -> tuple[int, int]:
    """把闭区间段落下标 ``[first, last]`` 换算成 ``[start, end)`` 字符区间。

    Raises:
        ValueError: 文档无段落、下标为负或越界时抛出；调用方转成 ``ok=False``
            回灌模型，让它重新 ``read_document(outline)`` 而不是硬改。
    """

    if not spans:
        raise ValueError("文档没有任何段落，无法按段落下标定位")
    if first < 0 or last < first:
        raise ValueError(f"段落下标非法：收到 {first}-{last}，要求 0 <= first <= last")
    if last >= len(spans):
        raise ValueError(
            f"段落下标越界：文档共 {len(spans)} 段（0-{len(spans) - 1}），收到 {first}-{last}"
        )
    return spans[first].start, spans[last].end
