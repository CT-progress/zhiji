"""阶段 D · 文档解析：PDF / Office 二进制提取为文本与 Markdown。"""

from __future__ import annotations

import io

import pytest

from zhiji.docparse import parse_binary_document
from zhiji.knowledge import KnowledgeImportError


def _make_pdf() -> bytes:
    # 手工构造最小 PDF，使用 ASCII 文本（UTF-16 十六进制字符串在 pypdf 中
    # 解码为乱码，因此断言也使用纯 ASCII 文本）。
    lines = ["PDF Parser Test Document", "Second line for extraction."]
    stream_parts: list[str] = ["BT /F1 12 Tf"]
    y = 720
    for line in lines:
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        stream_parts.append(f"1 0 0 1 72 {y} Tm ({escaped}) Tj")
        y -= 20
    stream_parts.append("ET")
    content = "\n".join(stream_parts).encode("latin-1")

    objects: list[bytes] = [
        b"<</Type /Catalog /Pages 2 0 R>>",
        b"<</Type /Pages /Kids [3 0 R] /Count 1>>",
        (
            b"<</Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources <</Font <</F1 5 0 R>>>> /Contents 4 0 R>>"
        ),
        b"<</Length %d>>\nstream\n%s\nendstream" % (len(content), content),
        (
            b"<</Type /Font /Subtype /Type1 /BaseFont /Helvetica "
            b"/Encoding /WinAnsiEncoding>>"
        ),
        (
            b"<</Type /FontDescriptor /FontName /Helvetica /Flags 32 "
            b"/FontBBox [-1000 -200 2000 1000] /ItalicAngle 0 /Ascent 800 "
            b"/Descent -200 /CapHeight 700 /StemV 80>>"
        ),
    ]
    output = io.BytesIO()
    output.write(b"%PDF-1.4\n")
    offsets: list[int] = []
    for index, obj in enumerate(objects, start=1):
        offsets.append(output.tell())
        output.write(f"{index} 0 obj\n".encode("latin-1"))
        output.write(obj)
        output.write(b"\nendobj\n")
    xref_pos = output.tell()
    output.write(f"xref\n0 {len(objects) + 1}\n".encode("latin-1"))
    output.write(b"0000000000 65535 f \n")
    for offset in offsets:
        output.write(f"{offset:010d} 00000 n \n".encode("latin-1"))
    output.write(
        f"trailer\n<</Size {len(objects) + 1} /Root 1 0 R>>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    )
    return output.getvalue()


def _make_docx() -> bytes:
    from docx import Document

    document = Document()
    document.add_heading("Word 解析标题", level=1)
    document.add_paragraph("Word 正文段落。")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "列A"
    table.cell(0, 1).text = "列B"
    table.cell(1, 0).text = "值1"
    table.cell(1, 1).text = "值2"
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _make_xlsx() -> bytes:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "数据表"
    sheet["A1"] = "指标"
    sheet["B1"] = "数值"
    sheet["A2"] = "吞吐"
    sheet["B2"] = "42"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _make_pptx() -> bytes:
    from pptx import Presentation

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "PPT 标题"
    slide.placeholders[1].text = "PPT 正文内容。"
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def test_parse_pdf_docx_xlsx_pptx() -> None:
    pdf = parse_binary_document("report.pdf", _make_pdf())
    assert pdf.extension == ".pdf"
    assert "PDF Parser Test Document" in pdf.text
    assert "Second line for extraction" in pdf.text
    assert pdf.markdown == pdf.text

    docx = parse_binary_document("word.docx", _make_docx())
    assert docx.extension == ".docx"
    assert "Word 正文段落" in docx.text
    assert "列A | 列B" in docx.text
    assert "值1 | 值2" in docx.text

    xlsx = parse_binary_document("sheet.xlsx", _make_xlsx())
    assert xlsx.extension == ".xlsx"
    assert "指标 | 数值" in xlsx.text
    assert "吞吐 | 42" in xlsx.text

    pptx = parse_binary_document("deck.pptx", _make_pptx())
    assert pptx.extension == ".pptx"
    assert "PPT 标题" in pptx.text
    assert "PPT 正文内容" in pptx.text


def test_parse_rejects_legacy_unsupported_and_empty() -> None:
    with pytest.raises(KnowledgeImportError):
        parse_binary_document("old.doc", b"\xd0\xcf\x11\xe0")
    with pytest.raises(KnowledgeImportError):
        parse_binary_document("image.png", b"\x89PNG\r\n\x1a\n")
    with pytest.raises(KnowledgeImportError):
        parse_binary_document("empty.pdf", b"")


def test_parse_rtf_keeps_chinese_text() -> None:
    # RTF 用 \uNNNN 表示 Unicode，这里编码"中文解析"。
    text = "中文解析"
    encoded = "".join(f"\\u{ord(ch)}?" for ch in text)
    rtf = (
        "{\\rtf1\\ansi\\deff0 {\\fonttbl {\\f0 Arial;}}"
        f"\\f0\\fs24 {encoded}\\par}}"
    ).encode("latin-1")
    parsed = parse_binary_document("note.rtf", rtf)
    assert parsed.extension == ".rtf"
    assert "中文解析" in parsed.text

