"""文档助手格式转换：轻量 Markdown → HTML。

不引入第三方渲染库，覆盖工作台文档最常用的一批 Markdown 语法：标题、段落、
粗斜体、链接、图片、行内代码、代码块、有序/无序列表、引用、分隔线与表格。
转换是逐块渲染的确定性过程，输出始终是完整 HTML 片段（不含 html/body 外壳），
便于直接粘贴进文档编辑器或作为附件导出。

不做的事情：不解析嵌套块级 Markdown（列表里的代码块、表格里的 Markdown），
不渲染原始 HTML（原样保留，避免转义破坏），也不做 XSS 消除——输出供本机
工作台使用，用户对自己粘贴的内容负责。
"""

from __future__ import annotations

import html
import re

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_HR_RE = re.compile(r"^ {0,3}((\* *){3,}|(- *){3,}|(_ *){3,})$")
_FENCE_RE = re.compile(r"^```(\w*)\s*$")
_QUOTE_RE = re.compile(r"^ {0,3}>\s?(.*)$")
_LIST_ITEM_RE = re.compile(r"^ {0,3}([-*+]|\d+[.)])\s+(.*)$")
_TABLE_ROW_RE = re.compile(r"^\s*\|")
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")


def _is_block_start(line: str) -> bool:
    """下一行是否开启了新块（标题/围栏/分隔线/引用/表格/列表项）。

    段落收集与列表续行都仰仗它：遇到这些行就必须停手，把新块交给主循环渲染，
    否则段落会吞掉列表项、引用与代码围栏。
    """

    return bool(
        _HEADING_RE.match(line)
        or _FENCE_RE.match(line)
        or _HR_RE.match(line)
        or _QUOTE_RE.match(line)
        or _TABLE_ROW_RE.match(line)
        or _LIST_ITEM_RE.match(line)
    )


def _inline(value: str) -> str:
    """行内 Markdown：代码、粗体、斜体、图片、链接、转义。"""

    text = str(value or "")
    # 先保住行内代码，防止内部的下划线/星号被误伤。
    code_spans: list[str] = []

    def _capture_code(match: re.Match[str]) -> str:
        code_spans.append(html.escape(match.group(1)))
        return f"\x00CODE{len(code_spans) - 1}\x00"

    text = re.sub(r"`([^`]+)`", _capture_code, text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"__([^_]+)__", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<em>\1</em>", text)
    text = re.sub(r"(?<!_)_([^_]+)_(?!_)", r"<em>\1</em>", text)
    text = re.sub(
        r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+&quot;([^&]*)&quot;)?\)",
        lambda m: (
            f'<img src="{html.escape(m.group(2), quote=True)}" '
            f'alt="{html.escape(m.group(1), quote=True)}" loading="lazy">'
        ),
        text,
    )
    text = re.sub(
        r"\[([^\]]+)\]\(([^)\s]+)(?:\s+&quot;([^&]*)&quot;)?\)",
        lambda m: f'<a href="{html.escape(m.group(2), quote=True)}">{m.group(1)}</a>',
        text,
    )

    def _restore_code(match: re.Match[str]) -> str:
        index = int(match.group(1))
        return f"<code>{code_spans[index]}</code>"

    return re.sub(r"\x00CODE(\d+)\x00", _restore_code, text)


def _render_list(
    lines: list[str],
    start: int,
    *,
    ordered: bool,
    start_number: int,
    tight: bool,
) -> tuple[str, int]:
    """渲染从 ``start`` 行开始的连续列表；返回 (html, 下一个未消费行下标)。

    ``start_number`` 是有序列表的起始编号（如 ``3.`` 开头时输出 ``start="3"``），
    无序列表恒为 1。
    """

    tag = "ol" if ordered else "ul"
    parts: list[str] = [f"<{tag}>"]
    if ordered and start_number and start_number != 1:
        parts[-1] = f'<{tag} start="{start_number}">'
    index = start
    while index < len(lines):
        line = lines[index]
        item_match = _LIST_ITEM_RE.match(line)
        if item_match is None:
            break
        # 列表类型变化（无序→有序 / 有序→无序）时结束当前列表，交给主循环另起。
        item_ordered = re.match(r"^\s*\d+[.)]\s+", line) is not None
        if item_ordered != ordered:
            break
        content = item_match.group(2).strip()
        index += 1
        # 收集续行（缩进的后续内容）直到下一个列表项、空行或新的块级起始。
        while index < len(lines):
            continuation = lines[index]
            if _LIST_ITEM_RE.match(continuation):
                break
            if _is_block_start(continuation):
                break
            if continuation.strip() == "":
                # 空行：紧跟在内容后，列表可能还没结束。
                if index + 1 < len(lines) and _LIST_ITEM_RE.match(lines[index + 1]):
                    index += 1
                    continue
                break
            content += " " + continuation.strip()
            index += 1
        inner = _inline(content)
        parts.append(f"<li>{inner}</li>\n" if tight else f"<li><p>{inner}</p></li>")
    parts.append(f"</{tag}>")
    return "".join(parts), index


def _render_table(lines: list[str], start: int) -> tuple[str, int]:
    """渲染第一段连续的管道表格；返回 (html, 下一个未消费行下标)。"""

    header = [cell.strip() for cell in lines[start].strip().strip("|").split("|")]
    if start + 1 >= len(lines):
        return "", start
    separator = lines[start + 1]
    if not _TABLE_SEP_RE.match(separator):
        return "", start
    alignment: list[str] = []
    for cell in separator.strip().strip("|").split("|"):
        cell = cell.strip()
        if cell.startswith(":") and cell.endswith(":"):
            alignment.append(' style="text-align:center"')
        elif cell.endswith(":"):
            alignment.append(' style="text-align:right"')
        elif cell.startswith(":"):
            alignment.append(' style="text-align:left"')
        else:
            alignment.append("")
    rows: list[str] = ["<table>", "<thead><tr>"]
    for index, cell in enumerate(header):
        align = alignment[index] if index < len(alignment) else ""
        rows.append(f"<th{align}>{_inline(cell)}</th>")
    rows.append("</tr></thead><tbody>")
    index = start + 2
    while index < len(lines):
        line = lines[index]
        if not _TABLE_ROW_RE.match(line):
            break
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        rows.append("<tr>")
        for cell_index, cell_value in enumerate(cells):
            align = alignment[cell_index] if cell_index < len(alignment) else ""
            rows.append(f"<td{align}>{_inline(cell_value)}</td>")
        rows.append("</tr>")
        index += 1
    rows.append("</tbody></table>")
    return "".join(rows), index


def markdown_to_html(markdown: str) -> str:
    """把 Markdown 转成 HTML 片段；空输入返回空字符串。"""

    source = str(markdown or "").replace("\r\n", "\n").replace("\r", "\n")
    if not source.strip():
        return ""
    lines = source.split("\n")
    blocks: list[str] = []
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]

        # 空行：直接跳过，不产出空段落。
        if not line.strip():
            index += 1
            continue

        # 代码围栏
        fence = _FENCE_RE.match(line)
        if fence:
            code_lines: list[str] = []
            index += 1
            while index < total and _FENCE_RE.match(lines[index]) is None:
                code_lines.append(lines[index])
                index += 1
            index += 1  # 跳过收尾围栏
            language = html.escape(fence.group(1) or "")
            lang_attr = f' class="language-{language}"' if language else ""
            body = html.escape("\n".join(code_lines))
            blocks.append(f"<pre><code{lang_attr}>{body}</code></pre>")
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            blocks.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
            index += 1
            continue

        if _HR_RE.match(line):
            blocks.append("<hr>")
            index += 1
            continue

        quote: list[str] = []
        while index < total and _QUOTE_RE.match(lines[index]):
            match = _QUOTE_RE.match(lines[index])
            assert match is not None
            quote.append(match.group(1))
            index += 1
        if quote:
            body = markdown_to_html("\n".join(quote))
            blocks.append(f"<blockquote>{body}</blockquote>")
            continue

        if _TABLE_ROW_RE.match(line):
            table_html, index = _render_table(lines, index)
            if table_html:
                blocks.append(table_html)
                continue

        list_match = _LIST_ITEM_RE.match(line)
        if list_match:
            ordered_match = re.match(r"^\s*(\d+)[.)]\s+(.*)$", line)
            ordered = ordered_match is not None
            start_number = int(ordered_match.group(1)) if ordered_match else 1
            html_block, index = _render_list(
                lines,
                index,
                ordered=ordered,
                start_number=start_number,
                tight=True,
            )
            blocks.append(html_block)
            continue

        # 普通段落：收集到空行或下一个块级起始为止。
        paragraph: list[str] = [line]
        index += 1
        while index < total:
            candidate = lines[index]
            if not candidate.strip():
                break
            if _is_block_start(candidate):
                break
            paragraph.append(candidate)
            index += 1
        blocks.append(f"<p>{_inline(' '.join(paragraph))}</p>")

    return "\n\n".join(blocks)


def markdown_to_text(markdown: str) -> str:
    """把 Markdown 转成纯文本：去掉排版符号，保留内容与段落结构。

    与 ``markdown_to_html`` 互补，用于「复杂格式转换」里的文本抽取
    （如把成稿的 Markdown 文档落成纯文本附件）。
    """

    source = str(markdown or "").replace("\r\n", "\n").replace("\r", "\n")
    if not source.strip():
        return ""
    lines: list[str] = []
    in_fence = False
    for raw in source.split("\n"):
        line = raw.rstrip()
        if not in_fence and _FENCE_RE.match(line):
            in_fence = True
            continue
        if in_fence:
            if _FENCE_RE.match(line):
                in_fence = False
                continue
            lines.append(line)
            continue
        if _TABLE_SEP_RE.match(line):
            continue
        if _HR_RE.match(line):
            lines.append("")
            continue
        text = line
        text = re.sub(r"^#{1,6}\s+", "", text)
        text = re.sub(r"^ {0,3}>\s?", "", text)
        text = re.sub(r"^ {0,3}(?:[-*+]|\d+[.)])\s+", "", text)
        if _TABLE_ROW_RE.match(text):
            cells = [cell.strip() for cell in text.strip().strip("|").split("|")]
            text = " | ".join(cells)
        text = re.sub(r"`([^`]+)`", r"\1", text)
        text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
        text = re.sub(r"__([^_]+)__", r"\1", text)
        text = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"\1", text)
        text = re.sub(r"(?<!_)_([^_]+)_(?!_)", r"\1", text)
        text = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+[^)]*)?\)", r"\1", text)
        text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)(?:\s+[^)]*)?\)", r"\1", text)
        lines.append(text.rstrip())

    # 合并连续空行为最多一行，保持块之间的可读分隔。
    output: list[str] = []
    blank = 0
    for line in lines:
        if not line.strip():
            blank += 1
            if blank == 1:
                output.append("")
        else:
            blank = 0
            output.append(line.rstrip())
    return "\n".join(output).strip()
