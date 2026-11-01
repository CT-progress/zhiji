"""阶段 D · 知识库：二进制导入（PDF / Office）与知记笔记自动入库。"""

from __future__ import annotations

import io
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from zhiji.config import ConfigManager
from zhiji.web.app import create_app

PASSWORD = "password123"


@pytest.fixture(autouse=True)
def _fast_bcrypt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZHIJI_BCRYPT_ROUNDS", "4")


@pytest.fixture()
def client(tmp_path: Path) -> Iterator[TestClient]:
    cm = ConfigManager(tmp_path / "zhiji.json")
    app = create_app(
        cm,
        data_dir=tmp_path / "data",
        secret_key="test-secret",
        require_auth=True,
    )
    with TestClient(app) as value:
        yield value


def _register_and_login(client: TestClient, username: str) -> tuple[str, str]:
    registered = client.post(
        "/api/auth/register",
        json={"username": username, "password": PASSWORD},
    )
    assert registered.status_code == 200, registered.text
    logged_in = client.post(
        "/api/auth/login",
        json={"username": username, "password": PASSWORD},
    )
    assert logged_in.status_code == 200, logged_in.text
    payload = logged_in.json()
    client.cookies.clear()
    return payload["user"]["id"], payload["token"]


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_library(client: TestClient, token: str, *, name: str = "研究资料") -> dict:
    response = client.post(
        "/api/knowledge/libraries",
        headers=_headers(token),
        json={"name": name, "description": "资料", "color": "info"},
    )
    assert response.status_code == 200, response.text
    return response.json()["library"]


def _upload_binary(client: TestClient, token: str, library_id: str, filename: str, data: bytes) -> dict:
    response = client.post(
        f"/api/knowledge/libraries/{library_id}/files",
        headers=_headers(token),
        params={"filename": filename},
        content=data,
    )
    assert response.status_code == 200, response.text
    return response.json()["document"]


def _make_pdf() -> bytes:
    """手工构造一个含中文文本的 PDF（不依赖 reportlab）。

    使用 UTF-16BE 十六进制字面量在 content stream 中画文字，并注册一个
    Type0 / CIDFont 字体（Identity-H）以便 pypdf 能正确解码中文。
    """

    def _hex(text: str) -> str:
        return "<" + text.encode("utf-16-be").hex() + ">"

    lines = [
        "PDF 阶段 D 验收文档",
        "本文件用于验证二进制解析与入库。",
    ]
    stream_parts: list[str] = ["BT /F1 12 Tf"]
    y = 720
    for line in lines:
        stream_parts.append(f"1 0 0 1 72 {y} Tm {_hex(line)} Tj")
        y -= 20
    stream_parts.append("ET")
    content = "\n".join(stream_parts).encode("latin-1")

    objects: list[bytes] = [
        b"<</Type /Catalog /Pages 2 0 R>>",
        b"<</Type /Pages /Kids [3 0 R] /Count 1>>",
        (
            b"<</Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources <</Font <</F1 7 0 R>>>> /Contents 4 0 R>>"
        ),
        b"<</Length %d>>\nstream\n%s\nendstream" % (len(content), content),
        (
            b"<</Type /Font /Subtype /Type0 /BaseFont /Helvetica "
            b"/Encoding /Identity-H /DescendantFonts [6 0 R]>>"
        ),
        (
            b"<</Type /Font /Subtype /CIDFontType0 /BaseFont /Helvetica "
            b"/CIDSystemInfo <</Registry (Adobe) /Ordering (Identity) "
            b"/Supplement 0>> /FontDescriptor 8 0 R /DW 1000>>"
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
    from docx import Document  # type: ignore

    document = Document()
    document.add_heading("Word 阶段 D 文档", level=1)
    document.add_paragraph("这是第一段正文，验证 python-docx 提取。")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "名称"
    table.cell(0, 1).text = "值"
    table.cell(1, 0).text = "阶段"
    table.cell(1, 1).text = "D"
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _make_xlsx() -> bytes:
    from openpyxl import Workbook  # type: ignore

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "验收表"
    sheet["A1"] = "项目"
    sheet["B1"] = "状态"
    sheet["A2"] = "知识库解析"
    sheet["B2"] = "通过"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _make_pptx() -> bytes:
    from pptx import Presentation  # type: ignore

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[1])
    slide.shapes.title.text = "演示文稿"
    slide.placeholders[1].text = "阶段 D 媒体与文档功能。"
    buffer = io.BytesIO()
    presentation.save(buffer)
    return buffer.getvalue()


def test_binary_import_pdf_docx_xlsx_pptx(client: TestClient) -> None:
    _, token = _register_and_login(client, "alice")
    headers = _headers(token)
    library = _create_library(client, token)

    pdf = _upload_binary(client, token, library["id"], "report.pdf", _make_pdf())
    assert pdf["mime_type"] == "application/pdf"
    assert pdf["status"] == "indexed"
    assert pdf["char_count"] > 0
    detail = client.get(
        f"/api/knowledge/documents/{pdf['id']}", headers=headers
    )
    assert detail.status_code == 200
    assert detail.json()["document"]["char_count"] > 0

    docx = _upload_binary(client, token, library["id"], "word.docx", _make_docx())
    assert docx["mime_type"].startswith("application/vnd.openxmlformats")
    detail = client.get(
        f"/api/knowledge/documents/{docx['id']}", headers=headers
    )
    assert detail.status_code == 200
    assert "第一段正文" in detail.json()["document"]["content"]
    assert "阶段" in detail.json()["document"]["content"]

    xlsx = _upload_binary(client, token, library["id"], "sheet.xlsx", _make_xlsx())
    assert xlsx["mime_type"].startswith("application/vnd.openxmlformats")
    detail = client.get(
        f"/api/knowledge/documents/{xlsx['id']}", headers=headers
    )
    assert detail.status_code == 200
    assert "知识库解析" in detail.json()["document"]["content"]

    pptx = _upload_binary(client, token, library["id"], "deck.pptx", _make_pptx())
    assert pptx["mime_type"].startswith("application/vnd.openxmlformats")
    detail = client.get(
        f"/api/knowledge/documents/{pptx['id']}", headers=headers
    )
    assert detail.status_code == 200
    assert "演示文稿" in detail.json()["document"]["content"]

    listed = client.get("/api/knowledge/documents", headers=headers)
    assert listed.status_code == 200
    assert len(listed.json()["documents"]) == 4
    # 检索能找到二进制导入的内容
    searched = client.get("/api/knowledge/search", headers=headers, params={"q": "知识库解析"})
    assert searched.status_code == 200
    assert searched.json()["count"] >= 1


def test_binary_import_rejects_legacy_and_empty(client: TestClient) -> None:
    _, token = _register_and_login(client, "alice")
    headers = _headers(token)
    library = _create_library(client, token)

    legacy = client.post(
        f"/api/knowledge/libraries/{library['id']}/files",
        headers=headers,
        params={"filename": "old.doc"},
        content=b"\xd0\xcf\x11\xe0",
    )
    assert legacy.status_code == 400
    assert "另存" in legacy.json()["detail"]

    empty = client.post(
        f"/api/knowledge/libraries/{library['id']}/files",
        headers=headers,
        params={"filename": "blank.pdf"},
        content=b"",
    )
    assert empty.status_code == 400

    unsupported = client.post(
        f"/api/knowledge/libraries/{library['id']}/files",
        headers=headers,
        params={"filename": "image.png"},
        content=b"\x89PNG\r\n\x1a\n",
    )
    assert unsupported.status_code == 400


def test_note_auto_import_is_idempotent_and_replaces(client: TestClient) -> None:
    _, token = _register_and_login(client, "alice")
    headers = _headers(token)
    library = _create_library(client, token)

    note = client.post(
        "/api/notes",
        headers=headers,
        json={"title": "工作区笔记", "content": "这是需要自动入库的知记笔记内容。"},
    ).json()["note"]

    first = client.post(
        f"/api/knowledge/libraries/{library['id']}/from-note",
        headers=headers,
        json={"note_id": note["id"]},
    )
    assert first.status_code == 200, first.text
    payload = first.json()
    assert payload["created"] is True
    assert payload["document"]["source_type"] == "note"
    assert payload["document"]["source_id"] == note["id"]
    assert payload["document"]["mime_type"] == "text/markdown"
    first_id = payload["document"]["id"]

    # 幂等：再次导入不会新建，而是更新原资料。
    second = client.post(
        f"/api/knowledge/libraries/{library['id']}/from-note",
        headers=headers,
        json={"note_id": note["id"], "title": "更新后的标题"},
    )
    assert second.status_code == 200
    payload = second.json()
    assert payload["created"] is False
    assert payload["document"]["id"] == first_id
    assert payload["document"]["title"] == "更新后的标题"
    detail = client.get(
        f"/api/knowledge/documents/{payload['document']['id']}", headers=headers
    )
    assert detail.status_code == 200
    assert "这是需要自动入库" in detail.json()["document"]["content"]

    stats = client.get("/api/knowledge/stats", headers=headers).json()["stats"]
    assert stats["documents"] == 1
    assert stats["chunks"] >= 1


def test_note_auto_import_validation(client: TestClient) -> None:
    _, token = _register_and_login(client, "alice")
    headers = _headers(token)
    library = _create_library(client, token)

    missing_note = client.post(
        f"/api/knowledge/libraries/{library['id']}/from-note",
        headers=headers,
        json={"note_id": "not-a-note"},
    )
    assert missing_note.status_code == 404

    empty_note = client.post(
        "/api/notes",
        headers=headers,
        json={"title": "空笔记", "content": "   "},
    ).json()["note"]
    empty = client.post(
        f"/api/knowledge/libraries/{library['id']}/from-note",
        headers=headers,
        json={"note_id": empty_note["id"]},
    )
    assert empty.status_code == 400
    assert "为空" in empty.json()["detail"]
