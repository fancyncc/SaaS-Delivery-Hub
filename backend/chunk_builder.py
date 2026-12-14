"""Shared governed-node planning; source ownership stays with each caller."""

import re
from dataclasses import asdict

from backend.chunk_structure import pack_json, pack_paragraphs, parent_contexts
from backend.chunking import chunk_text
from backend.config import get_settings
from backend.document_parser import Node


async def split_node(node, token_counts):
    if node.kind in {"heading", "context", "object", "array", "unparsed_html", "navigation", "page_furniture"} or not node.text.strip():
        return []
    prefix = (node.context + "\n") if node.context else ""
    text = prefix + node.text
    settings = get_settings()
    if node.kind not in {"code", "code_signature", "log_event", "table", "table_record", "json_record", "json_value", "table_cell"}:
        return [value for _, value in chunk_text(text, settings.chunk_size, settings.chunk_overlap)]
    if len(text) <= settings.chunk_size and (await token_counts([text]))[0] <= (384 if node.kind in {"table_record", "json_record"} else 300):
        return [text]
    if node.kind in {"code", "code_signature", "log_event", "table"}:
        pieces = text.splitlines(keepends=True)
        if node.kind == "table" and len(pieces) > 2:
            header = "".join(pieces[:2])
            pieces = [header + p for p in pieces[2:]]
    else:
        pieces = re.split(r"(?<=[。！？.!?;；])(?=\s|[\u4e00-\u9fff])|\n\s*\n", node.text)
        pieces = [prefix + p for p in pieces if p.strip()]
    # Oversized atoms are split into original character slices, never tokenizer decoding.
    # Marked continuation parts remain one node so query-time supplementation can reconnect them.
    bounded = []
    for piece in pieces:
        while len(piece) > settings.chunk_size or (await token_counts([piece]))[0] > 384:
            node.location["requires_all_parts"] = True
            lo, hi = 1, min(len(piece), settings.chunk_size)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if (await token_counts([piece[:mid]]))[0] <= 300:
                    lo = mid
                else:
                    hi = mid - 1
            bounded.append(piece[:lo])
            piece = piece[lo:]
        if piece:
            bounded.append(piece)
    pieces = bounded
    output = []
    current = ""
    for piece in pieces:
        joined = current + ("\n" if current and node.kind not in {"code", "code_signature", "log_event", "table"} else "") + piece
        if current and (len(joined) > settings.chunk_size or (await token_counts([joined]))[0] > 300):
            output.append(current)
            current = piece
        else:
            current = joined
    if current:
        output.append(current)
    if node.kind in {"code", "code_signature", "log_event", "json_record", "table_record"} and len(output) > 1:
        node.location["requires_all_parts"] = True
    return output


async def plan_nodes(originals, count):
    table_records = {}
    for node in originals:
        if node.kind == 'table_cell':
            table_records.setdefault(node.record, []).append(node)
    packed, skipped = {}, set()
    for record, cells in table_records.items():
        text = '\n'.join((c.context + '\n' if c.context else '') + c.text for c in cells)
        wide = (await count([text]))[0] > 384
        groups, pending = [], []
        for cell in cells:
            joined = '\n'.join((c.context + '\n' if c.context else '') + c.text for c in [*pending, cell])
            if wide and pending and (await count([joined]))[0] > 300:
                groups.append(pending)
                pending = []
            pending.append(cell)
        if pending:
            groups.append(pending)
        identity_cells = [c.id for c in cells if c.context in c.location.get('entity_keys', [])]
        if not identity_cells:
            explicit = [c.id for c in cells if re.fullmatch(r'id|identifier|编号|标识', c.context, re.I)]
            identity_cells = explicit if len(explicit) == 1 else []
        for group in groups:
            first = group[0]
            packed[first.id] = Node('record-' + first.id, 'table_record',
                '\n'.join((c.context + '\n' if c.context else '') + c.text for c in group),
                {**first.location, 'columns': [c.location['column'] for c in group], 'cell_nodes': [c.id for c in group],
                 **({'field_group': True, 'source_record': record} if wide else {})},
                parent=first.parent, heading=first.heading, record=f'{record}:fields:{first.id}' if wide else record,
                section_path=first.section_path, source_spans=[span for c in group for span in c.source_spans],
                relations=[*[r for c in group for r in c.relations],
                    *[{'kind': 'object_identity', 'target': identifier} for identifier in identity_cells
                      if wide and identifier not in {c.id for c in group}]])
        skipped.update(c.id for c in cells)
    json_packed, json_skipped = await pack_json(originals, count)
    packed.update(json_packed)
    skipped.update(json_skipped)
    index_nodes = [packed[n.id] if n.id in packed else n for n in originals if n.id in packed or n.id not in skipped]
    projections = {ref: node.id for node in index_nodes
                   for ref in [*node.location.get('source_nodes', []), *node.location.get('cell_nodes', [])]}
    for node in index_nodes:
        node.relations = [{**r, 'target': projections.get(r.get('target'), r.get('target'))}
                          for r in node.relations if projections.get(r.get('target'), r.get('target')) != node.id]
    index_nodes, parents = await parent_contexts(index_nodes, count)
    index_nodes = await pack_paragraphs(index_nodes, count)
    structures = {n.id: {**asdict(n), 'source_ordinal': i} for i,n in enumerate(originals)}
    for node in [*index_nodes, *parents]:
        structures[node.id] = {**structures.get(node.id, {'derived': True}), **asdict(node)}
    from backend.evidence_context import identity_contexts
    for identifier, refs in identity_contexts(index_nodes, originals).items():
        structures[identifier]['identity_nodes'] = refs
    return index_nodes, list(structures.values()), parents
