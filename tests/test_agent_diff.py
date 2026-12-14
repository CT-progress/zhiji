"""段落级 diff 引擎测试（T04）。

覆盖：单段替换 + 字符级 segments、插入/删除块、未变区折算 ``omitted_lines``、
变更块 >8 切全文视图、空文档/完全相同/纯空白差异、``stats`` 增删字数。
"""

from __future__ import annotations

from typing import Any

from zhiji.agent.diff import (
    DIFF_FULL_MODE_THRESHOLD,
    build_diff,
    split_blocks,
)


def _blocks(diff: dict[str, Any]) -> list[dict[str, Any]]:
    blocks = diff["blocks"]
    assert isinstance(blocks, list)
    return blocks


def _kinds(diff: dict[str, Any]) -> list[str]:
    return [block["kind"] for block in _blocks(diff)]


def _segments_text(block: dict[str, Any]) -> str:
    return "".join(seg["text"] for seg in block["segments"])


def _joined_new_text(block: dict[str, Any]) -> str:
    """变更块里「新文本」的还原（segments 只描述新侧，未变片段也在里面）。"""

    return _segments_text(block)


# ---- split_blocks ------------------------------------------------------


def test_split_blocks_by_blank_line() -> None:
    assert split_blocks("第一段\n\n第二段\n\n第三段") == ["第一段", "第二段", "第三段"]


def test_split_blocks_handles_empty_and_blank() -> None:
    assert split_blocks("") == []
    assert split_blocks("   ") == []
    assert split_blocks("\n\n\n") == []


def test_split_blocks_normalizes_crlf_and_keeps_inner_newline() -> None:
    text = "第一段第一行\r\n第一段第二行\r\n\r\n第二段"
    assert split_blocks(text) == ["第一段第一行\n第一段第二行", "第二段"]


# ---- 单段替换 ----------------------------------------------------------


def test_single_block_replace_produces_segments() -> None:
    old = "我们预计在第三季度把获客成本压到 40 元以下。"
    new = "Q3 目标：获客成本压到 40 元以下。"
    diff = build_diff(old, new)

    assert diff["mode"] == "blocks"
    blocks = _blocks(diff)
    assert len(blocks) == 1
    block = blocks[0]
    assert block["kind"] == "replace"
    assert block["old_range"] == [0, 1]
    assert block["new_range"] == [0, 1]
    assert block["old_text"] == old
    assert block["new_text"] == new

    segments = block["segments"]
    assert segments, "replace 块必须有字符级 segments"
    assert any(seg["changed"] for seg in segments)
    assert any(not seg["changed"] for seg in segments), "相同片段应标 changed=False"
    # segments 拼起来必须等于新文本（前端只靠它渲染新侧）
    assert _segments_text(block) == new


def test_replace_segments_merge_adjacent_same_flag() -> None:
    diff = build_diff("abcdef", "abcXYZdef")
    block = _blocks(diff)[0]
    flags = [seg["changed"] for seg in block["segments"]]
    # 相邻同标记已合并：不会出现连续两个 changed=True
    assert all(flags[i] != flags[i + 1] for i in range(len(flags) - 1))


# ---- 插入 / 删除 -------------------------------------------------------


def test_insert_block() -> None:
    old = "第一段\n\n第三段"
    new = "第一段\n\n第二段\n\n第三段"
    diff = build_diff(old, new)

    blocks = _blocks(diff)
    insert_blocks = [block for block in blocks if block["kind"] == "insert"]
    assert len(insert_blocks) == 1
    insert = insert_blocks[0]
    assert insert["old_range"] == [1, 1], "插入块的旧侧必须是空区间"
    assert insert["new_range"] == [1, 2]
    assert insert["old_text"] == ""
    assert insert["new_text"] == "第二段"
    assert insert["segments"] == [{"text": "第二段", "changed": True}]
    assert diff["stats"]["removed_chars"] == 0


def test_delete_block() -> None:
    old = "第一段\n\n第二段\n\n第三段"
    new = "第一段\n\n第三段"
    diff = build_diff(old, new)

    delete_blocks = [block for block in _blocks(diff) if block["kind"] == "delete"]
    assert len(delete_blocks) == 1
    deleted = delete_blocks[0]
    assert deleted["old_range"] == [1, 2]
    assert deleted["new_range"] == [1, 1], "删除块的新侧必须是空区间"
    assert deleted["old_text"] == "第二段"
    assert deleted["new_text"] == ""
    # 纯删除没有「新侧文本」，segments 为空；被删内容在 old_text 里
    assert deleted["segments"] == []
    assert diff["stats"]["added_chars"] == 0


def test_insert_into_empty_document() -> None:
    diff = build_diff("", "全新的一段")
    assert _kinds(diff) == ["insert"]
    assert diff["mode"] == "blocks"
    assert diff["stats"]["added_chars"] == len("全新的一段")


def test_delete_whole_document() -> None:
    diff = build_diff("将被删掉的一段", "")
    assert _kinds(diff) == ["delete"]
    assert diff["stats"]["removed_chars"] == len("将被删掉的一段")


# ---- 未变区折算 omitted_lines ------------------------------------------


def test_unchanged_region_becomes_omitted_lines() -> None:
    old_blocks = [f"保持不变的第 {i} 段" for i in range(6)]
    new_blocks = list(old_blocks)
    new_blocks[3] = "被改写的一段"
    diff = build_diff("\n\n".join(old_blocks), "\n\n".join(new_blocks))

    blocks = _blocks(diff)
    assert _kinds(diff) == ["equal", "replace", "equal"]
    head, changed, tail = blocks
    assert head["omitted_lines"] == 3
    assert tail["omitted_lines"] == 2
    assert head["old_range"] == [0, 3]
    assert tail["new_range"] == [4, 6]
    assert changed["kind"] == "replace"
    # equal 块不带 segments / 不带正文，只有行数
    assert "segments" not in head
    assert "old_text" not in head
    assert diff["stats"]["changed_blocks"] == 1


def test_omitted_lines_counts_multiline_block() -> None:
    old = "第一段第一行\n第一段第二行\n\n要改的段"
    new = "第一段第一行\n第一段第二行\n\n改完的段"
    diff = build_diff(old, new)
    head = _blocks(diff)[0]
    assert head["kind"] == "equal"
    assert head["omitted_lines"] == 2


# ---- 全文视图切换 ------------------------------------------------------


def _alternating_doc(changed: int) -> tuple[str, str]:
    """构造 ``changed`` 个「改一段 / 留一段」交替的文档。"""

    old_parts: list[str] = []
    new_parts: list[str] = []
    for i in range(changed):
        old_parts.append(f"锚点{i}段")
        new_parts.append(f"锚点{i}段")
        old_parts.append(f"旧内容{i}")
        new_parts.append(f"新内容{i}")
    return "\n\n".join(old_parts), "\n\n".join(new_parts)


def test_changed_blocks_over_threshold_switch_to_full_mode() -> None:
    old, new = _alternating_doc(DIFF_FULL_MODE_THRESHOLD + 1)
    diff = build_diff(old, new)
    assert diff["stats"]["changed_blocks"] == DIFF_FULL_MODE_THRESHOLD + 1
    assert diff["mode"] == "full"


def test_changed_blocks_at_threshold_stays_blocks_mode() -> None:
    old, new = _alternating_doc(DIFF_FULL_MODE_THRESHOLD)
    diff = build_diff(old, new)
    assert diff["stats"]["changed_blocks"] == DIFF_FULL_MODE_THRESHOLD
    assert diff["mode"] == "blocks"


def test_explicit_whole_mode_forces_full_view() -> None:
    diff = build_diff("一段旧文字", "一段新文字", mode="whole")
    assert diff["mode"] == "full"
    assert diff["stats"]["changed_blocks"] == 1


def test_whole_mode_on_identical_text_does_not_crash() -> None:
    diff = build_diff("一样的内容", "一样的内容", mode="whole")
    assert diff["mode"] == "full"
    assert diff["stats"]["changed_blocks"] == 0


# ---- 边界：空文档 / 完全相同 / 纯空白差异 ------------------------------


def test_both_empty_documents() -> None:
    diff = build_diff("", "")
    assert diff["mode"] == "blocks"
    assert diff["blocks"] == []
    assert diff["stats"] == {
        "changed_blocks": 0,
        "added_chars": 0,
        "removed_chars": 0,
        "old_lines": 0,
        "new_lines": 0,
    }


def test_identical_documents() -> None:
    text = "第一段\n\n第二段\n\n第三段"
    diff = build_diff(text, text)
    assert diff["stats"]["changed_blocks"] == 0
    assert _kinds(diff) == ["equal"]
    assert _blocks(diff)[0]["omitted_lines"] == 3
    assert diff["mode"] == "blocks"


def test_whitespace_only_difference_is_not_a_change() -> None:
    diff = build_diff("第一段\n\n第二段", "第一段\n\n\n\n第二段")
    assert diff["stats"]["changed_blocks"] == 0, "多余空行不应产生变更块"


def test_inner_whitespace_difference_is_a_change() -> None:
    diff = build_diff("获客成本压到40元", "获客成本压到 40 元")
    assert diff["stats"]["changed_blocks"] == 1
    block = _blocks(diff)[0]
    assert block["kind"] == "replace"
    assert any(seg["changed"] for seg in block["segments"])


# ---- stats -------------------------------------------------------------


def test_stats_counts_added_and_removed_chars() -> None:
    old = "aaaa"
    new = "aa"
    diff = build_diff(old, new)
    assert diff["stats"]["changed_blocks"] == 1
    assert diff["stats"]["removed_chars"] == 4
    assert diff["stats"]["added_chars"] == 2


def test_stats_old_and_new_lines() -> None:
    old = "第一段\n第一段第二行\n\n第二段"
    new = "第一段\n\n第二段"
    diff = build_diff(old, new)
    assert diff["stats"]["old_lines"] == 4
    assert diff["stats"]["new_lines"] == 3


def test_stats_accumulate_over_multiple_changed_blocks() -> None:
    old, new = _alternating_doc(3)
    diff = build_diff(old, new)
    assert diff["stats"]["changed_blocks"] == 3
    assert diff["stats"]["added_chars"] == sum(len(f"新内容{i}") for i in range(3))
    assert diff["stats"]["removed_chars"] == sum(len(f"旧内容{i}") for i in range(3))
