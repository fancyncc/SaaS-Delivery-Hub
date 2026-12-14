"""Bounded, source-local dependency packages for private/project evidence."""

MANDATORY = {'signature', 'footnote', 'explicit_reference', 'merged_cell', 'caption', 'object_identity', 'log_continuation'}


def package_chunks(core, chunks, structures, max_parts=32):
    by_node = {}
    for chunk in chunks:
        by_node.setdefault(chunk['structure']['id'], []).append(chunk)
    nodes = {n['id']: n for n in structures}
    pending, included, visited = [core['structure']['id']], {}, set()
    while pending:
        identifier = pending.pop()
        if identifier in visited:
            continue
        visited.add(identifier)
        members = by_node.get(identifier, [])
        if not members:
            return None
        node = nodes.get(identifier, members[0]['structure'])
        parts = members[0]['structure'].get('location', {}).get('parts', 1)
        if len(members) != parts:
            return None
        for member in members:
            included[member['chunk_id']] = member
        if len(included) > max_parts:
            return None
        pending.extend(r['target'] for r in node.get('relations', []) if r.get('kind') in MANDATORY)
        pending.extend(node.get('identity_nodes', []))
    ordered = sorted(included.values(), key=lambda c: c.get('ordinal', 0))
    bodies, rendered = [], set()
    for chunk in ordered:
        identifier = chunk['structure']['id']
        if identifier in rendered:
            continue
        rendered.add(identifier)
        node = nodes.get(identifier, chunk['structure'])
        bodies.append((node.get('context', '') + '\n' if node.get('context') else '') + node['text'])
    return {'text': '\n\n'.join(bodies),
            'source_chunk_ids': [c['chunk_id'] for c in ordered],
            'source_spans': [s for c in ordered for s in c['structure'].get('source_spans', [])],
            'structure_complete': True}


async def complete_hits(session, hits, ready, max_chars=16000):
    from sqlalchemy import and_, or_, select

    from backend.retrieval_sources_models import RetrievalChunk

    wanted = {}
    for hit in hits:
        source = ready.get(hit['source_id'])
        if source is None or not hit.get('structure'):
            continue
        nodes = {n['id']: n for n in source.nodes}
        pending, visited = [hit['structure']['id']], set()
        while pending and len(visited) <= 32:
            identifier = pending.pop()
            if identifier in visited:
                continue
            visited.add(identifier)
            node = nodes.get(identifier, {})
            pending.extend(r['target'] for r in node.get('relations', []) if r.get('kind') in MANDATORY)
            pending.extend(node.get('identity_nodes', []))
        if not pending and len(visited) <= 32:
            wanted.setdefault(source.id, set()).update(visited)
    filters = [and_(RetrievalChunk.source_id == identifier,
        RetrievalChunk.tenant_id == ready[identifier].tenant_id,
        RetrievalChunk.generation == ready[identifier].generation,
        RetrievalChunk.structure['id'].as_string().in_(identifiers)) for identifier, identifiers in wanted.items()]
    rows = list(await session.scalars(select(RetrievalChunk).where(or_(*filters))
        .order_by(RetrievalChunk.ordinal).limit(32 * len(hits) + 1))) if filters else []
    grouped = {}
    for row in rows:
        source = ready[row.source_id]
        if row.tenant_id != source.tenant_id or row.generation != source.generation:
            continue
        grouped.setdefault(source.id, []).append({'chunk_id': row.id, 'text': row.body,
            'ordinal': row.ordinal, 'structure': row.structure})
    output = []
    for hit in hits:
        if not hit.get('structure'):
            # Old indexes are excluded by parser profile before reaching here.
            continue
        package = package_chunks(hit, grouped.get(hit['source_id'], []), ready[hit['source_id']].nodes)
        if package and len(package['text']) <= max_chars:
            output.append({**hit, **package})
    return output
