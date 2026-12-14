"""Structural regression corpus; not a substitute for real-model calibration."""

import io
import json
import zipfile

import pytest
from fastapi import HTTPException

from backend.chunk_builder import plan_nodes
from backend.document_parser import parse
from backend.evidence_assembly import assemble_evidence
from backend.pdf_layout import LayoutLine, reading_order
from backend.source_evidence import package_chunks


async def counts(texts):
    return [len(t) for t in texts]


def docx(parts):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        for name, value in parts.items():
            archive.writestr('word/' + name, value)
    return stream.getvalue()


def test_docx_inherited_heading_nested_grid_and_note_dependency():
    ns = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    raw = docx({'document.xml': f'''<w:document {ns}><w:body>
      <w:p><w:pPr><w:pStyle w:val="Custom"/></w:pPr><w:r><w:t>Policy</w:t></w:r></w:p>
      <w:p><w:r><w:t>Approval required</w:t><w:footnoteReference w:id="7"/></w:r></w:p>
      <w:tbl><w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/><w:vMerge w:val="restart"/></w:tcPr><w:p><w:r><w:t>Group</w:t></w:r></w:p></w:tc></w:tr>
      <w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/><w:vMerge/></w:tcPr><w:p/>
      <w:tbl><w:tr><w:tc><w:p><w:r><w:t>Nested</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:tc></w:tr></w:tbl>
      </w:body></w:document>''',
      'styles.xml': f'<w:styles {ns}><w:style w:styleId="Custom"><w:basedOn w:val="Base"/></w:style><w:style w:styleId="Base"><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style></w:styles>',
      'footnotes.xml': f'<w:footnotes {ns}><w:footnote w:id="7"><w:p><w:r><w:t>Except emergencies</w:t></w:r></w:p></w:footnote></w:footnotes>'})
    parsed = parse('a.docx', raw)
    assert parsed.nodes[0].kind == 'heading'
    rule = next(n for n in parsed.nodes if n.text == 'Approval required')
    note = next(n for n in parsed.nodes if n.kind == 'footnote')
    assert rule.relations == [{'kind': 'footnote', 'target': note.id}]
    assert next(n for n in parsed.nodes if n.text == 'Nested').location['table_path'].count('/') == 3
    assert any(n.location.get('merged_from') for n in parsed.nodes)
    assert not any('page' in n.location for n in parsed.nodes)


async def test_noncontiguous_composite_entities_and_trace_windows():
    nodes = parse('a.csv', b'company,id,value\na,1,first\nb,1,other\na,1,last\n', csv_entity_keys=['company', 'id']).nodes
    planned, _, parents = await plan_nodes(nodes, counts)
    assert len(parents) == 1
    assert planned[0].location['context_id'] == planned[2].location['context_id']
    assert 'context_id' not in planned[1].location
    raw = '\n'.join(json.dumps({'timestamp': stamp, 'service': service, 'trace_id': 'shared', 'message': value})
                    for stamp, service, value in [('2026-12-05T10:00:00Z', 'a', 'first'), ('2026-12-05T10:00:01Z', 'b', 'other'),
                    ('2026-12-05T10:00:02Z', 'a', 'last'), ('2026-12-05T10:10:00Z', 'a', 'late')])
    planned, _, parents = await plan_nodes(parse('a.jsonl', raw.encode()).nodes, counts)
    assert len(parents) == 1 and planned[0].location['context_id'] == planned[2].location['context_id']
    assert all('context_id' not in planned[i].location for i in [1, 3])
    unknown = parse('a.log', ('unknown\n' * 57).encode())
    assert len(unknown.nodes) == 3 and unknown.parse_status == 'fallback'


async def test_wide_json_fields_keep_paths_and_identity_without_entire_object_dependency():
    data = {'id': 'SKU-204', **{f'field{i}': 'x' * 60 for i in range(12)}}
    planned, _, _ = await plan_nodes(parse('a.json', json.dumps(data).encode()).nodes, counts)
    groups = [n for n in planned if n.kind == 'json_record']
    assert len(groups) > 2 and len({n.record for n in groups}) == len(groups)
    assert all(n.source_spans and n.location['field_paths'] for n in groups)
    assert any(n.relations for n in groups)
    assert any('SKU-204' in n.text for n in groups)


async def test_wide_csv_groups_keep_entity_anchors_and_redact_key_metadata():
    from dataclasses import asdict

    from backend.index_content_policy import prepare_nodes

    raw = ('id,' + ','.join(f'field{i}' for i in range(10)) + '\nSKU-204,' + ','.join(['x' * 70] * 10)).encode()
    planned, structures, _ = await plan_nodes(parse('a.csv', raw, csv_entity_keys=['id']).nodes, counts)
    assert len(planned) > 2 and all(n.location.get('field_group') for n in planned)
    assert len({n.record for n in planned}) == len(planned)
    assert any(n.relations for n in planned)
    node_ids = {n['id'] for n in structures}
    assert all(r['target'] in node_ids for n in planned for r in n.relations)
    nodes = parse('a.csv', b'password,value\nplain-secret,keep\n', csv_entity_keys=['password']).nodes
    safe, _ = prepare_nodes([asdict(n) for n in nodes])
    assert 'plain-secret' not in json.dumps(safe)
    assert not any(n['location'].get('entity_id') for n in safe)
    nodes = parse('a.html', b'<table><tr><td>api_key</td><td>plain-secret</td></tr></table>').nodes
    safe, _ = prepare_nodes([asdict(n) for n in nodes])
    assert 'plain-secret' not in json.dumps(safe)


async def test_missing_transitive_dependency_and_budget_drop_entire_package():
    def hit(identifier, required=(), role='supporting', supports=()):
        return dict(id=identifier, node_id=identifier, source_chunk_ids=[identifier], document_id='d',
                    kind='code', text=identifier, location={}, required_nodes=list(required), supports=list(supports), evidence_role=role)
    core, signature = hit('core', ['sig'], 'direct'), hit('sig', ['class'], supports=['core'])
    def serialize(h):
        return h['text']
    chosen, *_ = await assemble_evidence([core, signature], 100, counts, serialize)
    assert not chosen
    anchor = hit('class', supports=['sig'])
    chosen, *_ = await assemble_evidence([core, signature, anchor], 5, counts, serialize)
    assert not chosen
    chosen, *_ = await assemble_evidence([core, signature, anchor], 100, counts, serialize)
    assert len(chosen) == 3


def test_pdf_dual_column_order_requires_sustained_wide_gutter():
    lines = [LayoutLine('left right', [40, 600-i*15, 550, 610-i*15],
             [('L' * 110 + str(i), [40, 600-i*15, 240, 610-i*15]),
              ('R' * 110 + str(i), [340, 600-i*15, 550, 610-i*15])], 10) for i in range(3)]
    ordered, changed = reading_order(lines)
    assert changed and [n.text[0] for n in ordered] == ['L'] * 3 + ['R'] * 3
    assert reading_order(lines[:2]) == (lines[:2], False)


def test_extended_256_case_parser_corpus():
    # 32 distinct identifiers per format, including Unicode TS byte offsets,
    # multi-line CSV values, nested lists and interleaved explicit log metadata.
    completed = 0
    for i in range(32):
        marker = f'CASE-{i:03d}'
        cases = [
            ('a.py', f'# {marker}\nx = 1; y = 2\nclass A:\n    def f(self):\n        try:\n            return "{marker}"\n        except ValueError:\n            return None\n'),
            ('a.ts', f'// 中文 {marker}\nexport class A {{ f() {{ try {{ return "{marker}"; }} catch(e) {{ return null; }} }} }}'),
            ('a.html', f'<h1>A</h1><ul><li>{marker}<ul><li>Nested &amp; child</li></ul></li></ul><script>hidden()</script>'),
            ('a.md', f'# A\n\n```python\ndef f():\n    return "{marker}"\n```\n\n<p>{marker} &amp; more</p>\n'),
            ('a.csv', f'id,value\n{marker},"first\nsecond"\n'),
            ('a.json', json.dumps({'wrapper': [{'id': marker, 'limit': i}]})),
            ('a.jsonl', json.dumps({'timestamp': '2026-12-05T10:00:00Z', 'service': 'api', 'trace_id': marker, 'message': marker})),
            ('a.log', f'2026-12-05 10:00:00 ERROR service=api trace={marker} failed\nTraceback:\n  File "x", line 1\nValueError: bad\n'),
        ]
        for name, value in cases:
            parsed = parse(name, value.encode())
            assert parsed.parse_status == 'structured', (name, i, parsed.warnings)
            assert marker in ''.join(n.text for n in parsed.nodes)
            assert all(n.source_spans for n in parsed.nodes)
            if name.endswith(('.py', '.ts', '.log')):
                assert ''.join(n.text for n in parsed.nodes) == value
            if name.endswith('.csv'):
                assert parsed.nodes[0].location['lines'] == [2, 3]
                start, end = parsed.nodes[0].location['chars']
                assert value[start:end].startswith(marker + ',')
            if name.endswith(('.py', '.ts', '.md')):
                for node in parsed.nodes:
                    if node.location.get('chars') and node.kind.startswith('code'):
                        start, end = node.location['chars']
                        assert value[start:end] == node.text
            completed += 1
    assert completed == 256


def test_invalid_options_fail_before_parsing():
    for kwargs in [dict(csv_entity_keys=['id', 'id']), dict(csv_header=False, csv_entity_keys=['id']), dict(xlsx_header_row=-1)]:
        with pytest.raises(HTTPException) as error:
            parse('a.csv', b'id\na\n', **kwargs)
        assert error.value.status_code == 422


def test_expanded_evaluation_manifest_preserves_old_labels_and_stays_unapproved(tmp_path):
    from backend.evaluation_artifacts import corpus_fingerprint
    from backend.retrieval_evaluation import validate_manifest
    from scripts.prepare_classified_retrieval_corpus import prepare

    output = tmp_path / 'corpus'
    cases = prepare(output)
    assert len(cases) == 312 and len({c['format'] for c in cases}) == 13
    assert validate_manifest(cases) == ['independent_review_pending']
    fingerprint = corpus_fingerprint(output / 'cases.jsonl')
    assert len(fingerprint['case_ids']) == 312


async def test_private_package_reassembles_exact_code_and_blocks_missing_anchor():
    planned, structures, _ = await plan_nodes(parse('a.py', b'class A:\n    def f(self):\n        return 17\n').nodes, counts)
    values = [{'chunk_id': n.id, 'text': n.text, 'ordinal': i,
               'structure': {**n.__dict__, 'location': {**n.location, 'parts': 1}}} for i, n in enumerate(planned)]
    core = next(c for c in values if 'return 17' in c['text'])
    package = package_chunks(core, values, structures)
    assert package and 'class A:' in package['text'] and 'def f' in package['text']
    assert package_chunks(core, [core], structures) is None


async def test_compatibility_inspector_preserves_structural_package_and_budget(monkeypatch):
    from backend import inspection_evidence
    from backend.tests.test_inspection_evidence import hit, setup_pipeline

    core = {**hit('core', 'signature\n\n' + 'body' * 50), 'structure_complete': True,
            'source_chunk_ids': ['signature', 'body']}
    await setup_pipeline(monkeypatch, [core])
    result = await inspection_evidence.inspect(None, 't', 'q', [], 70, threshold=0)
    assert result['chunks'] == []
    result = await inspection_evidence.inspect(None, 't', 'q', [], 500, threshold=0)
    assert result['chunks'][0]['source_chunk_ids'] == ['signature', 'body']
