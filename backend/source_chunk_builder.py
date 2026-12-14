"""Use the same structural planner under source-specific ownership and policy."""

import asyncio
import re
from collections import Counter
from dataclasses import asdict

from fastapi import HTTPException

from backend.chunk_builder import plan_nodes, split_node
from backend.chunk_identity import text_hash
from backend.chunk_structure import stabilize_nodes
from backend.config import get_settings
from backend.document_parse_process import parse_isolated
from backend.document_parser import Node, parse
from backend.index_content_policy import prepare_nodes, prepare_text


async def counts(texts):
    if get_settings().rag_mode == 'real':
        from backend.retrieval_models import token_counts

        return await token_counts(texts)
    return [len(re.findall(r'[\u4e00-\u9fff]|\w+|[^\w\s]', text)) for text in texts]


async def build_source_chunks(source, original_raw=None):
    original_raw = original_raw if original_raw is not None else source.raw
    has_original = original_raw is not None
    raw = original_raw if has_original else source.body.encode('utf-8')
    filename = source.filename if has_original else 'document.md'
    parsed = await asyncio.to_thread(parse_isolated if has_original else parse,
                                   filename, raw, **(source.parser_options or {}))
    decision = prepare_text(source.title + '\n' + '\n'.join(n.text for n in parsed.nodes))
    if not decision.allowed:
        raise HTTPException(422, {'code': 'INDEX_CONTENT_DENIED', 'reason': decision.reason, 'state': decision.state})
    safe, _ = prepare_nodes([asdict(n) for n in parsed.nodes])
    parsed.nodes = [Node(**n) for n in safe]
    if source.kind == 'conversation' and not has_original:
        parsed.parse_status = 'legacy_extracted'
        parsed.warnings.append('旧附件仅有提取文本；原格式位置不可恢复，请重新上传以恢复结构定位')
        for node in parsed.nodes:
            node.source_spans = [{'basis': 'legacy_extracted', 'projection_location': node.location.copy()}]
    previous = source.nodes or []
    if not previous:
        occurrences = Counter()
        for node in parsed.nodes:
            key = text_hash(repr((node.kind, node.heading, node.context, node.text)))[:24]
            previous.append({**asdict(node), 'id': f'n-{key}-{occurrences[key]}'})
            occurrences[key] += 1
    stabilize_nodes(parsed.nodes, previous)
    planned, structures, _ = await plan_nodes(parsed.nodes, counts)
    by_id = {n['id']: n for n in structures}
    chunks = []
    for node in planned:
        pieces = await split_node(node, counts)
        by_id[node.id]['location'] = node.location.copy()
        for part, value in enumerate(pieces):
            chunks.append((node.heading, value, {**asdict(node), 'location': {
                **node.location, 'part': part, 'parts': len(pieces)}}))
    if not chunks:
        raise HTTPException(422, '无可索引的正文单元')
    return chunks, structures, parsed
