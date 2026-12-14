"""Rules-mode evidence uses the governed structural planner too."""

from types import SimpleNamespace

from backend.index_content_policy import projection
from backend.knowledge import lexemes
from backend.source_chunk_builder import build_source_chunks
from backend.source_evidence import package_chunks


async def local_evidence(session, user, conversation, documents, query, limit=4):
    from backend.retrieval_sources import authorized_sources

    private = {s.origin_id: s for s in await authorized_sources(session, user.tenant_id,
        user_id=user.user_id, conversation_id=conversation.id,
        project_ids=[conversation.project_id] if conversation.project_id else []) if s.kind == 'conversation'}
    terms = set(lexemes(query).split())
    overview = any(w in query for w in ('总结', '概括', '概览', '主要内容', 'summarize', 'overview'))
    hits = []
    for doc in documents:
        decision, title, body = projection(doc['title'], doc['text'])
        if not decision.allowed:
            continue
        source = private.get(doc['id'])
        if source is None:
            source = SimpleNamespace(title=title, body=body, raw=None, filename='document.md',
                parser_options={}, nodes=[], kind='conversation' if doc['source'] == '对话附件' else 'project')
        chunks, structures, _ = await build_source_chunks(source)
        values = [{'chunk_id': f"{doc['id']}:{s['id']}:{s['location']['part']}",
                   'text': value, 'heading': heading, 'structure': s, 'ordinal': i}
                  for i, (heading, value, s) in enumerate(chunks)]
        for chunk in values:
            score = len(terms & set(lexemes(chunk['heading'] + ' ' + chunk['text'] + ' ' + chunk['structure'].get('index_context', '')).split()))
            if not score and not overview:
                continue
            package = package_chunks(chunk, values, structures)
            if package and len(package['text']) <= 16000:
                hits.append({'id': chunk['chunk_id'], 'document_id': doc['id'], 'title': title,
                    'heading': chunk['heading'], 'source': doc['source'], 'kind': 'customer_document',
                    'score': score, **package})
    hits.sort(key=lambda h: (-h['score'], h['id']))
    output, seen, selection_reasons = [], {}, {}
    for hit in hits:
        if hit['text'] not in seen:
            output.append(hit)
            seen[hit['text']] = hit['id']
        else:
            selection_reasons[hit['id']] = {"action": "merged", "reason": "DEDUP_MERGED", "merged_into": seen[hit['text']]}
        if len(output) >= limit:
            break
    from backend.retrieval_trace import record_stage
    record_stage("local_lexical_selection", hits, output,
        parameters={"backend": "rules_lexical_overlap", "limit": limit}, reasons={h["id"]: selection_reasons.get(h["id"], "LOCAL_TOP_K")
            for h in hits if h not in output})
    return output
