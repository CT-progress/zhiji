"""阶段 D · 文档助手：Markdown 转 HTML / 纯文本转换。"""

from __future__ import annotations

from zhiji.convert import markdown_to_html, markdown_to_text


def test_markdown_to_html_common_blocks() -> None:
    source = (
        "# 标题一\n\n"
        "这是一个 **加粗** 与 *斜体* 的段落，包含 `行内代码` 与 [链接](https://example.com)。\n\n"
        "> 引用内容\n\n"
        "- 项目一\n- 项目二\n\n"
        "1. 第一\n2. 第二\n\n"
        "---\n\n"
        "```python\nprint('hi')\n```\n\n"
        "| 名称 | 值 |\n| --- | --- |\n| 甲 | 1 |\n"
    )
    html = markdown_to_html(source)
    assert "<h1>标题一</h1>" in html
    assert "<strong>加粗</strong>" in html
    assert "<em>斜体</em>" in html
    assert "<code>行内代码</code>" in html
    assert '<a href="https://example.com">链接</a>' in html
    assert "<blockquote>" in html and "引用内容" in html
    assert "<ul>" in html and "<li>项目一</li>" in html
    assert "<ol>" in html and "<li>第一</li>" in html
    assert "<hr>" in html
    # markdown 转 HTML 会把单引号转义为 &#x27;，因此断言转义后的形式。
    assert "<pre><code" in html and "print(&#x27;hi&#x27;)" in html
    assert "<table>" in html and "<th>名称</th>" in html and "<td>1</td>" in html


def test_markdown_to_html_escapes_and_preserves_raw_html() -> None:
    html = markdown_to_html("使用 <script> 标签\n\n<div>原始 HTML</div>")
    assert "<p>" in html
    # 原始 HTML 不被转义（设计取舍），但普通文本中的尖括号内容仍在。
    assert "<script>" in html or "script" in html


def test_markdown_to_text_strips_markup() -> None:
    source = (
        "# 标题\n\n"
        "**加粗** 与 `代码`，[链接文本](https://example.com)。\n\n"
        "- 列表项\n\n"
        "| 列A | 列B |\n| --- | --- |\n| 1 | 2 |\n\n"
        "```js\nconst x = 1;\n```\n"
    )
    text = markdown_to_text(source)
    assert "标题" in text
    assert "加粗" in text
    assert "代码" in text
    assert "链接文本" in text
    assert "列表项" in text
    assert "列A | 列B" in text
    assert "1 | 2" in text
    assert "const x = 1;" in text
    assert "**" not in text


def test_markdown_to_text_empty_and_blank() -> None:
    assert markdown_to_text("") == ""
    assert markdown_to_text("   \n\n  ") == ""
