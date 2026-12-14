"""BM25 for unified sources; only explicitly authorized source IDs are searched."""
import json

from fastapi import HTTPException

from backend.build_search import build_filter, logical_id, physical_id, validate_bulk
from backend.config import get_settings
from backend.lexical_index import client


class SearchResults(list):
    """Backward-compatible IDs with the adapter's actual BM25 scores attached."""
    def __init__(self, hits):
        entries = [(logical_id(hit), hit.get("_score")) for hit in hits]
        super().__init__(dict.fromkeys(key for key, _ in entries))
        self.scores = {}
        for key, score in entries:
            self.scores.setdefault(key, score)


def index():
    return get_settings().opensearch_index + "-sources"


async def publish(source, chunks):
    async with client() as http:
        response = await http.put(f"/{index()}", json={"mappings": {"properties": {
            "tenant_id": {"type": "keyword"}, "source_id": {"type": "keyword"},
            "generation": {"type": "integer"}, "build_id": {"type": "keyword"}, "chunk_id": {"type": "keyword"},
            "lexemes": {"type": "text", "analyzer": "whitespace", "similarity": "BM25"}}}})
        if response.status_code != 200:
            if response.status_code != 400 or response.json().get("error", {}).get("type") != "resource_already_exists_exception":
                response.raise_for_status()
        mapping = await http.put(f"/{index()}/_mapping", json={"properties": {"build_id": {"type": "keyword"}, "chunk_id": {"type": "keyword"}}})
        mapping.raise_for_status()
        lines = []
        for chunk in chunks:
            lines.extend([json.dumps({"index": {"_index": index(), "_id": physical_id(chunk.structure.get("build_id", ""), chunk.id)}}),
                          json.dumps({"tenant_id": source.tenant_id, "source_id": source.id,
                              "generation": source.generation, "lexemes": chunk.lexemes,
                              "build_id": chunk.structure.get("build_id", ""), "chunk_id": chunk.id}, ensure_ascii=False)])
        if lines:
            response = await http.post("/_bulk?refresh=wait_for", content="\n".join(lines) + "\n",
                headers={"Content-Type": "application/x-ndjson"})
            response.raise_for_status()
            validate_bulk(response.json(), [physical_id(chunk.structure.get("build_id", ""), chunk.id) for chunk in chunks])


async def search(tenant_id, source_ids, query, *, build_ids=None):
    if not source_ids:
        return []
    async with client() as http:
        response = await http.post(f"/{index()}/_search", json={"size": 30, "_source": ["chunk_id"],
            "query": {"bool": {"filter": [({"terms": {"tenant_id": tenant_id}} if isinstance(tenant_id, list) else {"term": {"tenant_id": tenant_id}}),
                build_filter(source_ids, build_ids, "source_id")], "must": [{"match": {"lexemes": query}}]}}})
        response.raise_for_status()
        try:
            identifiers = [logical_id(hit) for hit in response.json()["hits"]["hits"]]
            if not all(isinstance(value, str) for value in identifiers):
                raise ValueError("invalid identifiers")
            return SearchResults(response.json()["hits"]["hits"])
        except (KeyError, TypeError, ValueError):
            raise HTTPException(502, {"code": "INDEX_RESPONSE_INVALID"}) from None
