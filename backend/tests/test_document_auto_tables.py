import io

import pytest
from openpyxl import Workbook

from backend.document_parse_process import parse_isolated
from backend.document_parser import parse


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "gb18030", "utf-16", "utf-16-be", "utf-32"])
@pytest.mark.parametrize("delimiter", [",", ";", "\t", "|"])
def test_csv_auto_encoding_delimiter_header_and_identity(encoding, delimiter):
    text = delimiter.join(["编号", "姓名", "金额"]) + "\r\n" + delimiter.join(["001", "张三", "120.50"]) + "\r\n"
    parsed = parse("members.csv", text.encode(encoding))
    assert [n.text for n in parsed.nodes] == ["001", "张三", "120.50"]
    assert [n.context for n in parsed.nodes] == ["编号", "姓名", "金额"]
    assert all(n.location["entity_id"] == "001" for n in parsed.nodes)
    assert parsed.quality["table_detection"]["delimiter"] == delimiter
    assert parsed.quality["table_detection"]["header"]


@pytest.mark.parametrize("text", ["Alice,Beijing\nBob,Shanghai\n", "001,30\n002,40\n", "1,2\n3,4\n"])
def test_no_header_keeps_every_row_including_first(text):
    parsed = parse("a.csv", text.encode())
    assert len(parsed.nodes) == 4
    assert parsed.nodes[0].text == text.split(",")[0]
    assert parsed.nodes[0].location["data_row"] == 1
    assert parsed.nodes[0].context == "列 1"
    assert not parsed.quality["table_detection"]["header"]


def test_csv_multiline_quotes_excel_directive_and_original_positions():
    text = 'sep=;\r\nid;name;notes\r\n001;"张三;四";"第一行\r\n第二行"\r\n002;李四;结束\r\n'
    parsed = parse("a.csv", text.encode("gb18030"))
    assert [n.text for n in parsed.nodes][:3] == ["001", "张三;四", "第一行\r\n第二行"]
    first = parsed.nodes[0]
    assert first.location["lines"] == [3, 4]
    start, end = first.location["chars"]
    assert text[start:end].startswith('001;"张三;四";')
    assert parsed.nodes[-1].location["lines"] == [5, 5]


def test_explicit_overrides_and_ambiguous_keys_remain_supported():
    raw = b"id,value\n1,2\n"
    assert parse("a.csv", raw, csv_header=False).nodes[0].text == "id"
    assert parse("a.csv", raw, csv_header=True, csv_entity_keys=["id"]).nodes[0].location["entity_id"] == "1"
    parsed = parse("a.csv", b"user_id,order_id,amount\n1,2,30\n")
    assert parsed.quality["table_detection"]["entity_keys"] == []
    composite = parse("a.csv", b"company,id,value\na,1,first\nb,1,other\na,1,last\n")
    assert composite.quality["table_detection"]["entity_keys"] == ["company", "id"]
    assert composite.nodes[0].location["entity_id"] != composite.nodes[3].location["entity_id"]


def test_ragged_rows_and_duplicate_headers_preserve_data():
    parsed = parse("a.csv", b"name,amount\nAlice,2,extra\nBob,3\n")
    assert "extra" in [n.text for n in parsed.nodes]
    assert parsed.warnings
    duplicate = parse("a.csv", b"id,id\n1,2\n")
    assert [n.text for n in duplicate.nodes] == ["id", "id", "1", "2"]


def test_isolated_csv_worker_uses_the_same_automatic_contract():
    raw = "编号;姓名\n01;王五\n".encode("gb18030")
    assert parse_isolated("a.csv", raw).dump() == parse("a.csv", raw).dump()
    assert parse_isolated("a.csv", raw, csv_header=False).dump() == parse("a.csv", raw, csv_header=False).dump()


def test_xlsx_auto_header_after_title_and_per_sheet_without_losing_cells():
    book = Workbook()
    sheet = book.active
    sheet.title = "成员"
    sheet.append(["成员导入清单"])
    sheet.append([])
    sheet.append(["编号", "姓名", "金额"])
    sheet.append(["001", "张三", 120])
    other = book.create_sheet("无表头")
    other.append(["Alice", 20])
    other.append(["Bob", 30])
    output = io.BytesIO()
    book.save(output)
    parsed = parse("a.xlsx", output.getvalue())
    assert next(n for n in parsed.nodes if n.text == "120").context == "金额"
    assert next(n for n in parsed.nodes if n.text == "Alice").context == "列 1"
    assert "成员导入清单" in [n.text for n in parsed.nodes]
    assert parsed.quality["xlsx_headers"] == {"成员": 3, "无表头": 0}
    explicit = parse("a.xlsx", output.getvalue(), xlsx_header_row=0)
    assert next(n for n in explicit.nodes if n.text == "120").context == "列 3"


async def test_chat_and_knowledge_uploads_default_to_automatic_without_form_options(client, monkeypatch):
    from sqlalchemy import select

    from backend.config import get_settings
    from backend.db import SessionLocal
    from backend.knowledge_index_models import IndexedDocument
    from backend.retrieval_sources_models import RetrievalSource

    monkeypatch.setattr(get_settings(), "document_storage_backend", "database")
    chat = (await client.post("/api/chat/conversations", json={})).json()["data"]
    raw = "编号;姓名;金额\r\n001;张三;120.50\r\n".encode("gb18030")
    response = await client.post(f"/api/chat/conversations/{chat['id']}/documents", params={"expected_version": chat["version"]},
        files={"file": ("members.csv", raw, "text/csv")})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["documents"][0]["parse_status"] == "structured"
    async with SessionLocal() as session:
        source = await session.scalar(select(RetrievalSource).where(RetrievalSource.conversation_id == chat["id"]))
        assert "张三" in source.body and "金额" in source.body
        assert source.parser_options["csv_header"] is None
        assert source.raw == raw
    response = await client.post("/api/knowledge/files", data={"title": "自动识别成员表", "version": "1", "module": "人员资料", "license": "内部资料"},
        files={"file": ("members.csv", raw, "text/csv")})
    assert response.status_code == 200, response.text
    async with SessionLocal() as session:
        source = await session.scalar(select(IndexedDocument).where(IndexedDocument.origin_id == response.json()["data"]["id"]))
        assert source.options["csv_header"] is None and source.options["xlsx_header_row"] is None
        assert parse(source.filename, source.raw, **source.options).nodes[1].text == "张三"
