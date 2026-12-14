"""Side-index BM25. Authorization IDs are supplied by the SQL authority."""

import json

from backend.build_search import build_filter, logical_id, physical_id, validate_bulk
from backend.config import get_settings
from backend.lexical_index import client
from backend.retrieval_source_policy import POLICY_VERSION, fingerprint


def index():
    # Preserve the deployed physical index name; this suffix is a storage identity,
    # not a selectable pipeline. Renaming it would discard existing BM25 entries.
    return get_settings().opensearch_index + "-v3"


async def publish(source, units):
    async with client() as http:
        response = await http.put(
            "/" + index(),
            json={
                "mappings": {
                    "properties": {
                        "tenant_id": {"type": "keyword"},
                        "document_id": {"type": "keyword"},
                        "policy_stamp": {"type": "keyword"},
                        "build_id": {"type": "keyword"}, "chunk_id": {"type": "keyword"},
                        "lexemes": {"type": "text", "analyzer": "whitespace", "similarity": "BM25"},
                    }
                }
            },
        )
        if response.status_code != 200 and not (
            response.status_code == 400
            and response.json().get("error", {}).get("type") == "resource_already_exists_exception"
        ):
            response.raise_for_status()
        mapping = await http.put(f"/{index()}/_mapping", json={"properties": {"build_id": {"type": "keyword"}, "chunk_id": {"type": "keyword"}}})
        mapping.raise_for_status()
        lines = []
        for unit in units:
            lines.extend(
                [
                    json.dumps({"index": {"_index": index(), "_id": physical_id(unit.location.get("build_id", ""), unit.id)}}),
                    json.dumps(
                        {
                            "tenant_id": source.tenant_id,
                            "document_id": source.id,
                            "policy_stamp": fingerprint(POLICY_VERSION),
                            "lexemes": unit.lexemes,
                            "build_id": unit.location.get("build_id", ""), "chunk_id": unit.id,
                        },
                        ensure_ascii=False,
                    ),
                ]
            )
        if not lines:
            return
        response = await http.post(
            "/_bulk?refresh=wait_for",
            content="\n".join(lines) + "\n",
            headers={"Content-Type": "application/x-ndjson"},
        )
        response.raise_for_status()
        validate_bulk(response.json(), [physical_id(unit.location.get("build_id", ""), unit.id) for unit in units])


async def search(tenant_id, document_ids, query, *, limit=30, build_ids=None):
    if not document_ids:
        return []
    async with client() as http:
        response = await http.post(
            "/" + index() + "/_search",
            json={
                "size": min(max(limit, 1), 60),
                "_source": ["chunk_id"],
                "query": {
                    "bool": {
                        "filter": [
                            ({"terms": {"tenant_id": tenant_id}} if isinstance(tenant_id, list) else {"term": {"tenant_id": tenant_id}}),
                            build_filter(document_ids, build_ids, "document_id"),
                        ],
                        "must": [{"match": {"lexemes": query}}],
                    }
                },
            },
        )
        response.raise_for_status()
        return [(logical_id(h), h["_score"]) for h in response.json()["hits"]["hits"]]
