"""段落级 diff 引擎：后端算，前端只渲染。

设计依据 ``docs/DESIGN_DOCS_AGENT.md`` §7.3。只用标准库 ``difflib``，零新增依赖。

算法三步：

1. 按空行切段落（:func:`split_blocks`），段落级 ``SequenceMatcher`` 对齐；
2. ``replace`` 块内再跑一次字符级 ``SequenceMatcher`` → ``segments``（前端高亮用）；
3. ``equal`` 块折算成 ``omitted_lines``，前端渲染「… 省略 N 行 …」。

返回结构（前端契约，字段名不可改）::

    {
      "mode": "blocks" | "full",
      "blocks": [
        {"kind": "equal",   "old_range": [s, e], "new_range": [s, e],
         "omitted_lines": int},
        {"kind": "replace", "old_range": [s, e], "new_range": [s, e],
         "old_start": int, "new_start": int, "old_text": str, "new_text": str,
         "segments": [{"text": str, "changed": bool}]},
        {"kind": "insert" | "delete", ...同上...},
      ],
      "stats": {"changed_blocks": int, "added_chars": int, "removed_chars": int,
                "old_lines": int, "new_lines": int},
    }
"""

from __future__ import annotations

from difflib import SequenceMatcher
from typing import Any, Literal

#: 变更块数超过该阈值则整体切全文视图（设计 §12 ``DIFF_FULL_MODE_THRESHOLD``）
DIFF_FULL_MODE_THRESHOLD = 8

#: ``auto`` 按阈值自动决定；``whole`` 强制全文视图（用户点了「看全文」）
DiffMode = Literal["auto", "whole"]
BlockKind = Literal["equal", "replace", "insert", "delete"]

#: 段落分隔符：一个空行
_BLOCK_SEPARATOR = "\n\n"

#: ``SequenceMatcher`` 的 opcode tag → 块类型（``equal`` 单独处理）
_KIND_BY_TAG: dict[str, BlockKind] = {
    "replace": "replace",
    "insert": "insert",
    "delete": "delete",
}


def split_blocks(text: str) -> list[str]:
    """按空行（``\\n\\n``）切段落，统一换行符并丢弃空白段。

    丢弃空白段是有意的：``"A\\n\\n\\n\\nB"`` 与 ``"A\\n\\nB"`` 应当被判为无差异，
    否则用户多敲一个回车就会看到一整屏「变更」。
    """

    if not text:
        return []
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not normalized.strip():
        return []
    return [block for block in normalized.split(_BLOCK_SEPARATOR) if block.strip()]


def _count_lines(text: str) -> int:
    """段落文本的行数（空串算 0 行）。"""

    if not text:
        return 0
    return text.count("\n") + 1


def _char_segments(old_text: str, new_text: str) -> list[dict[str, Any]]:
    """块内字符级 diff，产出 ``segments``。

    ``segments`` 描述的是**新文本**的字符级变化（``equal`` → ``changed=False``，
    ``replace``/``insert`` → ``changed=True``）；纯删除的片段不产出 segment，
    因为被删内容已在 ``old_text`` 中完整给出（前端左列渲染）。
    """

    if not new_text:
        return []
    matcher = SequenceMatcher(None, old_text, new_text, autojunk=False)
    segments: list[dict[str, Any]] = []
    for tag, _i1, _i2, j1, j2 in matcher.get_opcodes():
        piece = new_text[j1:j2]
        if not piece:
            continue
        changed = tag != "equal"
        # 合并相邻同类片段，减少前端 span 数量（长文档下差异明显）
        if segments and segments[-1]["changed"] == changed:
            segments[-1]["text"] += piece
        else:
            segments.append({"text": piece, "changed": changed})
    return segments


def _block_entry(
    kind: BlockKind,
    old_range: tuple[int, int],
    new_range: tuple[int, int],
    old_text: str,
    new_text: str,
) -> dict[str, Any]:
    """构造一个变更块（``replace`` / ``insert`` / ``delete``）。"""

    return {
        "kind": kind,
        "old_range": [old_range[0], old_range[1]],
        "new_range": [new_range[0], new_range[1]],
        # 兼容 §6 事件表里的 old_start / new_start / old_text / new_text（0 基段落下标）
        "old_start": old_range[0],
        "new_start": new_range[0],
        "old_text": old_text,
        "new_text": new_text,
        "segments": _char_segments(old_text, new_text),
    }


def build_diff(
    old_text: str,
    new_text: str,
    *,
    mode: DiffMode = "auto",
) -> dict[str, Any]:
    """计算段落级 diff，返回可直接塞进 ``diff_proposal`` 事件的 dict。

    Args:
        old_text: 文档当前正文（**未修改**的真实内容）。
        new_text: 提案正文（工具算出的目标内容）。
        mode: ``"auto"`` 按变更块数自动决定视图；``"whole"`` 强制全文视图。

    Returns:
        ``{"mode": ..., "blocks": [...], "stats": {...}}``；空文档、完全相同、
        纯插入、纯删除都不会抛异常。
    """

    old_blocks = split_blocks(old_text)
    new_blocks = split_blocks(new_text)
    matcher = SequenceMatcher(None, old_blocks, new_blocks, autojunk=False)

    blocks: list[dict[str, Any]] = []
    changed_blocks = 0
    added_chars = 0
    removed_chars = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        old_slice = old_blocks[i1:i2]
        new_slice = new_blocks[j1:j2]
        old_span = _BLOCK_SEPARATOR.join(old_slice)
        new_span = _BLOCK_SEPARATOR.join(new_slice)

        if tag == "equal":
            blocks.append(
                {
                    "kind": "equal",
                    "old_range": [i1, i2],
                    "new_range": [j1, j2],
                    # 未变区域只给行数，前端据此渲染折叠占位
                    "omitted_lines": sum(_count_lines(block) for block in old_slice),
                }
            )
            continue

        blocks.append(
            _block_entry(_KIND_BY_TAG[tag], (i1, i2), (j1, j2), old_span, new_span)
        )
        changed_blocks += 1
        # 字数统计取块级口径：replace 计整块新旧长度，前端「+38 / −52 字」即此值
        added_chars += len(new_span)
        removed_chars += len(old_span)

    full_view = mode == "whole" or changed_blocks > DIFF_FULL_MODE_THRESHOLD

    return {
        "mode": "full" if full_view else "blocks",
        "blocks": blocks,
        "stats": {
            "changed_blocks": changed_blocks,
            "added_chars": added_chars,
            "removed_chars": removed_chars,
            "old_lines": _count_lines(old_text.replace("\r\n", "\n")),
            "new_lines": _count_lines(new_text.replace("\r\n", "\n")),
        },
    }
