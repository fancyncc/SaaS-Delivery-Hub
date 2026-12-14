"""Separate source evidence from embedding input and reuse only compatible vectors."""

import hashlib
import json
from collections import defaultdict, deque
from difflib import SequenceMatcher
from uuid import uuid4

CHUNK_SCHEMA = 4
CHILD_TOKENS = 300
ATOM_TOKENS = 384
PARENT_TOKENS = 1536


def text_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def embedding_fingerprint(settings):
    # Reranker changes do not invalidate document embeddings. Endpoints and
    # credentials are deliberately absent from persisted metadata.
    spec = {key: getattr(settings, key) for key in (
        "embedding_mode", "embedding_model", "embedding_local_model",
        "embedding_revision", "embedding_dimensions", "embedding_max_length",
    )}
    return text_hash(json.dumps({**spec, "normalization": "l2"}, sort_keys=True))


def index_text(title, heading, content):
    context = list(dict.fromkeys(value.strip() for value in (title, heading) if value.strip()))
    return "\n".join([*context, content])


async def bounded_index_text(title, heading, content, count, limit):
    """Trim context before evidence; never let a model silently truncate evidence."""
    # The token-count service excludes special tokens. Leave room for the
    # embedding tokenizer's sequence framing as well as the textual input.
    limit = max(1, limit - 8)
    context = index_text(title, heading, "").rstrip()
    if (await count([content]))[0] > limit:
        from fastapi import HTTPException

        raise HTTPException(422, "正文片段超过 Embedding 模型窗口，请增大窗口或减小分块")
    if (await count([index_text(title, heading, content)]))[0] <= limit:
        return index_text(title, heading, content)
    lo, hi = 0, len(context)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        candidate = context[:mid] + "\n" + content
        if (await count([candidate]))[0] <= limit:
            lo = mid
        else:
            hi = mid - 1
    return context[:lo] + "\n" + content if lo else content


def stable_keys(items, previous, *, key, identifier):
    """Match unchanged items first, then one-for-one edits in the same scope.

    Equal text in different headings is not the same item. Duplicate occurrences
    consume distinct IDs; insertion never changes the identities after it.
    """
    old = defaultdict(deque)
    for item in previous:
        old[key(item)].append(identifier(item))
    output, used = [], set()
    for item in items:
        matches = old[key(item)]
        value = matches.popleft() if matches else None
        output.append(value)
        if value:
            used.add(value)
    # Reuse a changed item's logical identity only when aligned by equal anchors
    # and its structural scope still agrees. Ambiguous replacements get new IDs.
    before, after = [key(item) for item in previous], [key(item) for item in items]
    # Match unique logical IDs, not repeated text keys (which make difflib
    # quadratic for long tables containing many identical cell values).
    matcher = SequenceMatcher(a=[identifier(item) for item in previous],
                              b=[value or ("new", i) for i, value in enumerate(output)], autojunk=False)
    for tag, a, b, c, d in matcher.get_opcodes():
        if tag != "replace" or b - a != d - c:
            continue
        for oi, ni in zip(range(a, b), range(c, d), strict=True):
            value = identifier(previous[oi])
            if output[ni] is None and value not in used and before[oi][:-1] == after[ni][:-1]:
                output[ni] = value
                used.add(value)
    return [value or uuid4().hex for value in output]


async def reuse_embeddings(items, previous, fingerprint, embed, *, batch_size=16):
    """Caller supplies rows belonging to this authorized source only."""
    cached = {text_hash(row.index_text): row.embedding for row in previous
              if row.embedding is not None and row.index_text
              and row.embedding_fingerprint == fingerprint}
    missing = {}
    reused = 0
    for row in items:
        row.content_hash = text_hash(getattr(row, "text", getattr(row, "body", "")))
        row.embedding_fingerprint = fingerprint
        digest = text_hash(row.index_text)
        if digest in cached:
            row.embedding = cached[digest]
            reused += 1
        else:
            missing.setdefault(digest, []).append(row)
    pending = list(missing)
    for start in range(0, len(pending), batch_size):
        batch = pending[start:start + batch_size]
        vectors = await embed([missing[digest][0].index_text for digest in batch])
        if len(vectors) != len(batch):
            raise ValueError("Embedding batch length mismatch")
        for digest, vector in zip(batch, vectors, strict=True):
            for row in missing[digest]:
                row.embedding = vector
    return {"embeddings_reused": reused, "embeddings_computed": len(pending)}
