"""Original spans, non-executing parsers, and bounded explicit dependencies."""

import json

import pytest
from sqlalchemy import select

from backend.db import SessionLocal
from backend.document_parse_process import parse_isolated
from backend.document_parser import parse
from backend.document_profiles import profile
from backend.knowledge_index import index_document, index_state, register
from backend.knowledge_index_models import RetrievalUnit
from backend.models import KnowledgeDocument, Tenant


def test_html_dom_structure_entities_tables_and_no_scripts():
    raw = '<h1 id="policy">Policy</h1><p>A &amp; B must remain.</p><script>send_secret()</script><table><tr><th>ID</th><th>Limit</th></tr><tr><td>A</td><td>17</td></tr></table><pre>if x:\n    return 1</pre>'
    parsed = parse("a.html", raw.encode())
    assert not any("send_secret" in n.text for n in parsed.nodes)
    assert next(n for n in parsed.nodes if n.kind == "paragraph").text == "A & B must remain."
    assert next(n for n in parsed.nodes if n.text == "17").context == "Limit"
    assert any(n.kind == "code" and "    return 1" in n.text for n in parsed.nodes)
    assert all(n.source_spans and n.location["dom_path"] for n in parsed.nodes)
    assert parsed.parser_version == profile("a.htm")


@pytest.mark.parametrize("name,text", [
    ("a.py", "# module\nclass Service:\n    @staticmethod\n    def refresh(token):\n        try:\n            return token\n        except ValueError:\n            return None\n"),
    ("a.ts", "export class Service { refresh(token:string) { try { return token; } catch(e) { return ''; } } }"),
])
def test_code_symbols_dependencies_and_exact_original_spans(name, text):
    parsed = parse(name, text.encode())
    body = next(n for n in parsed.nodes if n.location.get("symbol") == "Service.refresh" and n.relations)
    assert body.relations[0]["kind"] == "signature"
    assert any("refresh" in n.text and n.kind == "code_signature" for n in parsed.nodes)
    for node in parsed.nodes:
        start, end = node.location["chars"]
        assert text[start:end] == node.text
        assert node.location["lines"][0] >= 1
    assert "".join(n.text for n in parsed.nodes) == text


def test_python_is_parsed_not_executed_and_syntax_fallback_is_visible(tmp_path):
    target = tmp_path / "never-created"
    parsed = parse("a.py", f"open({str(target)!r}, 'w').write('bad')".encode())
    assert not target.exists() and parsed.parse_status == "structured"
    bad = parse("a.ts", b"export function broken( {")
    assert bad.parse_status == "fallback" and bad.warnings


def test_logs_keep_trace_identity_and_complete_stack():
    text = '2026-12-05 10:00:00 ERROR trace=abc failed\nTraceback (most recent call last):\n  File "a.py", line 1\nValueError: bad\n2026-12-05 10:00:01 INFO trace=other ok\n'
    parsed = parse("a.log", text.encode())
    assert len(parsed.nodes) == 2 and parsed.nodes[0].location["has_stack"]
    assert parsed.nodes[0].location["trace_id"] == "abc"
    assert parsed.nodes[1].location["trace_id"] == "other"
    assert "ValueError: bad" in parsed.nodes[0].text
    assert "".join(n.text for n in parsed.nodes) == text
    record = {"timestamp": "2026-12-05T10:00:00Z", "level": "ERROR", "trace_id": "t1", "message": "failed"}
    assert parse("a.jsonl", json.dumps(record).encode()).nodes[0].location["trace_id"] == "t1"


def test_isolated_parser_preserves_contract_metadata():
    raw = b"def f():\n    return 1\n"
    assert parse_isolated("a.py", raw).dump() == parse("a.py", raw).dump()


async def test_index_profile_and_signature_relation_survive_stabilization(monkeypatch):
    from backend import knowledge_retrieval as pipeline

    async def counts(texts):
        return [len(t) // 4 + 1 for t in texts]

    monkeypatch.setattr("backend.knowledge_index.model_counts", counts)
    async with SessionLocal() as s:
        tenant = await s.scalar(select(Tenant).where(Tenant.slug == "legacy-demo"))
        doc = KnowledgeDocument(tenant_id=tenant.id, title="Source", version=1, module="test", source="a.py", license="test", body="")
        s.add(doc)
        await s.flush()
        source = await register(s, doc, "a.py", b"class A:\n    def f(self):\n        return 17\n")
        await index_document(s, source)
        assert source.parser_profile == profile("a.py") and index_state(source) == "ready"
        units = list(await s.scalars(select(RetrievalUnit).where(RetrievalUnit.document_id == source.id)))
        unit = next(u for u in units if "return 17" in u.text)
        core = pipeline.hit(unit, doc)
        documents = {source.id: (source, doc)}
        await pipeline.attach_identity_context(s, tenant.id, [core], documents)
        assert core["required_nodes"]
        additions = await pipeline.supplement(s, tenant.id, [core], documents)
        assert any(a["repair_relation"] == "explicit_dependency" and "def f" in a["text"] for a in additions)
        assert "def f" in unit.index_text and "def f" not in unit.text
        source.parser_profile = "py:old"
        assert index_state(source) == "stale"
