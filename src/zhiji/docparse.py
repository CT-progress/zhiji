"""二进制文档解析：PDF / DOCX / XLSX / PPTX / RTF / ODT 提取为纯文本与 Markdown。

选型：全部使用可本地运行的纯 Python 解析库（pypdf / python-docx / openpyxl /
python-pptx），不依赖 LibreOffice 或系统命令；解析不到文本的文件给出明确错误。
旧版二进制格式（.doc / .xls / .ppt）没有可靠的纯 Python 解析器，明确拒绝并提示
先另存为新格式，而不是悄悄导入空内容。
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import PurePath

from zhiji.knowledge import KnowledgeImportError, normalize_text

#: 二进制解析支持的扩展名 → (说明, 是否必须有第三方库)。
#: 二进制解析产物的 MIME 类型，入库时无需再猜。
BINARY_MIME_TYPES: dict[str, str] = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".rtf": "application/rtf",
    ".odt": "application/vnd.oasis.opendocument.text",
}

BINARY_DOCUMENT_PARSERS: dict[str, str] = {
    ".pdf": "PDF 文档",
    ".docx": "Word 文档",
    ".xlsx": "Excel 表格",
    ".pptx": "PowerPoint 演示",
    ".rtf": "RTF 富文本",
    ".odt": "OpenDocument 文本",
}
#: 明确不支持的旧版二进制格式，给用户可操作的提示。
LEGACY_EXTENSIONS = frozenset({".doc", ".xls", ".ppt"})
MAX_BINARY_BYTES = 100 * 1024 * 1024

_WORD_HTML_NS = "{http://www.w3.org/1999/xhtml}"


@dataclass(frozen=True)
class ParsedDocument:
    text: str
    markdown: str
    extension: str


class _DocxTextExtractor(HTMLParser):
    """从 Word 另存的 HTML（.doc 里偶见）抽正文；docx 正文走 XML 解析。"""

    _SKIP = frozenset({"style", "script"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in {"p", "div", "li", "br", "h1", "h2", "h3", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag in {"p", "div", "li", "h1", "h2", "h3", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)


def _require(module: str, friendly: str):
    try:
        return __import__(module)
    except ImportError as exc:  # pragma: no cover - 环境缺库的兜底提示
        raise KnowledgeImportError(
            f"解析{friendly}需要安装 {module} 依赖，请先执行: pip install {module}"
        ) from exc


def _parse_pdf(data: bytes) -> ParsedDocument:
    pypdf = _require("pypdf", "PDF")
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
    except Exception as exc:
        raise KnowledgeImportError(f"无法读取 PDF 文件: {exc}") from exc
    pages: list[str] = []
    for index, page in enumerate(reader.pages, start=1):
        try:
            content = page.extract_text() or ""
        except Exception:  # noqa: BLE001  # 单页失败不拖垮整份文件
            content = ""
        page_text = f"## 第 {index} 页\n\n{content.strip()}".rstrip()
        pages.append(page_text)
    text = "\n\n".join(pages)
    return ParsedDocument(text, text, ".pdf")


def _docx_paragraphs(data: bytes) -> tuple[list[str], list[list[str]]]:
    """返回 (正文段落, 表格行文本)；表格行以 `` | `` 连接，保序。"""

    from docx import Document

    try:
        document = Document(io.BytesIO(data))
    except Exception as exc:
        raise KnowledgeImportError(f"无法读取 Word 文档: {exc}") from exc
    paragraphs = [p.text.strip() for p in document.paragraphs if p.text.strip()]
    tables: list[list[str]] = []
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            if any(cells):
                tables.append(cells)
    return paragraphs, tables


def _parse_docx(data: bytes) -> ParsedDocument:
    paragraphs, tables = _docx_paragraphs(data)
    blocks = list(paragraphs)
    if tables:
        blocks.append("## 表格")
        for cells in tables:
            blocks.append(" | ".join(cells))
    text = normalize_text("\n".join(blocks))
    markdown = text
    return ParsedDocument(text, markdown, ".docx")


def _parse_xlsx(data: bytes) -> ParsedDocument:
    openpyxl = _require("openpyxl", "Excel")
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    except Exception as exc:
        raise KnowledgeImportError(f"无法读取 Excel 文件: {exc}") from exc
    blocks: list[str] = []
    for sheet in workbook.worksheets:
        rows: list[str] = []
        for row in sheet.iter_rows(values_only=True):
            cells = ["" if cell is None else str(cell) for cell in row]
            if any(cell.strip() for cell in cells):
                rows.append(" | ".join(cells))
        if rows:
            blocks.append(f"## {sheet.title}\n\n" + "\n".join(rows))
    text = normalize_text("\n\n".join(blocks))
    return ParsedDocument(text, text, ".xlsx")


def _parse_pptx(data: bytes) -> ParsedDocument:
    pptx = _require("pptx", "PowerPoint")
    try:
        presentation = pptx.Presentation(io.BytesIO(data))
    except Exception as exc:
        raise KnowledgeImportError(f"无法读取 PowerPoint 文件: {exc}") from exc
    blocks: list[str] = []
    for index, slide in enumerate(presentation.slides, start=1):
        parts: list[str] = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                for paragraph in shape.text_frame.paragraphs:
                    line = "".join(run.text for run in paragraph.runs).strip()
                    if line:
                        parts.append(line)
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    if any(cells):
                        parts.append(" | ".join(cells))
        if parts:
            blocks.append(f"## 第 {index} 页\n\n" + "\n".join(parts))
    text = normalize_text("\n\n".join(blocks))
    return ParsedDocument(text, text, ".pptx")


def _parse_rtf(data: bytes) -> ParsedDocument:
    """RTF：剥离控制字后保留文本；中文 Unicode 转义按 \\uNNNN 还原。"""

    try:
        raw = data.decode("latin-1", errors="ignore")
    except Exception as exc:  # pragma: no cover
        raise KnowledgeImportError(f"无法读取 RTF 文件: {exc}") from exc
    out: list[str] = []
    index = 0
    length = len(raw)
    while index < length:
        char = raw[index]
        if char == "\\":
            index += 1
            if index >= length:
                break
            marker = raw[index]
            if marker == "u":
                match = re.match(r"u(-?\d+)\??", raw[index:])
                if match:
                    code = int(match.group(1)) & 0xFFFF
                    out.append(chr(code))
                    index += match.end()
                    # RTF 的 \uN 后面通常跟一个替身字符，跳过它。
                    if index < length and raw[index] not in "\\":
                        index += 1
                    continue
            elif marker in {",", ";", ":", "{", "}", "\\", "'", '"'}:
                out.append(marker)
                index += 1
                continue
            else:
                match = re.match(r"[a-zA-Z]+-?\d*", raw[index:])
                if match:
                    index += match.end()
                    continue
        elif char in "{}":
            index += 1
        elif char == "\n" or char == "\r":
            out.append("\n")
            index += 1
        else:
            out.append(char)
            index += 1
    text = normalize_text("".join(out))
    return ParsedDocument(text, text, ".rtf")


def _parse_odt(data: bytes) -> ParsedDocument:
    """ODT：content.xml 里的 text:p / text:h 节点即正文段落。"""

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            xml = archive.read("content.xml")
    except (OSError, KeyError) as exc:
        raise KnowledgeImportError(f"无法读取 ODT 文件: {exc}") from exc
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise KnowledgeImportError(f"无法解析 ODT 内容: {exc}") from exc
    ns = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
    blocks: list[str] = []
    for element in root.iter():
        if element.tag not in {f"{ns}p", f"{ns}h"}:
            continue
        line = "".join(element.itertext()).strip()
        if line:
            blocks.append(line)
    text = normalize_text("\n".join(blocks))
    return ParsedDocument(text, text, ".odt")


_BINARY_PARSERS = {
    ".pdf": _parse_pdf,
    ".docx": _parse_docx,
    ".xlsx": _parse_xlsx,
    ".pptx": _parse_pptx,
    ".rtf": _parse_rtf,
    ".odt": _parse_odt,
}


def parse_binary_document(filename: str, data: bytes) -> ParsedDocument:
    """解析二进制文档；失败抛 ``KnowledgeImportError``。"""

    if len(data) > MAX_BINARY_BYTES:
        raise KnowledgeImportError("文件过大，单个二进制文档请控制在 100 MiB 以内")
    if not data:
        raise KnowledgeImportError("上传内容为空")
    extension = PurePath(filename).suffix.lower()
    if extension in LEGACY_EXTENSIONS:
        friendly = BINARY_DOCUMENT_PARSERS
        suggest = "、".join(sorted(friendly))
        raise KnowledgeImportError(
            f"暂不支持旧版 {extension} 格式，请先在 Office 里另存为 {suggest} 后再导入"
        )
    parser = _BINARY_PARSERS.get(extension)
    if parser is None:
        suggest = "、".join(sorted(BINARY_DOCUMENT_PARSERS))
        raise KnowledgeImportError(f"暂不支持该二进制格式，可用格式：{suggest}")
    parsed = parser(data)
    if not parsed.text:
        raise KnowledgeImportError("文件里没有可提取的文本（可能是纯图片扫描件）")
    return parsed
