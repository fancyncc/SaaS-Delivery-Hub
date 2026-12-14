"""BM25 candidate publication and pre-recall build filtering."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from backend import knowledge_search, source_search
from backend.build_search import build_filter


@pytest.mark.parametrize("module,field,location", [
    (source_search, "source_id", "structure"), (knowledge_search, "document_id", "location"),
])
async def test_publish_keeps_old_build_and_search_filters_exact_publication(monkeypatch, module, field, location):
    requests, physical = [], {}
    async def handle(request):
        body = json.loads(request.content) if request.content and not request.url.path.startswith("/_bulk") else None
        requests.append((request.method, request.url.path, body))
        if request.url.path.startswith("/_bulk"):
            lines = request.content.decode().splitlines()
            ids = []
            for i in range(0, len(lines), 2):
                identifier = json.loads(lines[i])["index"]["_id"]
                physical[identifier] = json.loads(lines[i + 1])
                ids.append(identifier)
            return httpx.Response(200, json={"errors": False, "items": [
                {"index": {"_id": identifier, "status": 201}} for identifier in ids]})
        if request.url.path.endswith("/_search"):
            return httpx.Response(200, json={"hits": {"hits": [
                {"_id": "build-new:permanent", "_source": {"chunk_id": "permanent"}, "_score": 1.0}]}})
        return httpx.Response(200, json={})
    @asynccontextmanager
    async def client():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://search.test") as http:
            yield http
    monkeypatch.setattr(module, "client", client)
    source = SimpleNamespace(id="source", tenant_id="tenant", generation=1)
    for build in ("build-old", "build-new", "build-new"):
        row = SimpleNamespace(id="permanent", lexemes="rule", **{location: {"build_id": build}})
        await module.publish(source, [row])
    assert set(physical) == {"build-old:permanent", "build-new:permanent"}
    assert not any(method == "DELETE" or path.endswith("_delete_by_query") for method, path, _ in requests)
    result = await module.search("tenant", ["source"], "rule", build_ids={"source": "build-new"})
    assert result == (["permanent"] if module is source_search else [("permanent", 1.0)])
    filters = requests[-1][2]["query"]["bool"]["filter"]
    assert build_filter(["source"], {"source": "build-new"}, field) in filters
    assert requests[-1][2]["size"] == 30


async def test_incomplete_bulk_response_is_not_publication(monkeypatch):
    async def handle(request):
        if request.url.path.startswith("/_bulk"):
            return httpx.Response(200, json={"errors": False, "items": []})
        return httpx.Response(200, json={})
    @asynccontextmanager
    async def client():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://search.test") as http:
            yield http
    monkeypatch.setattr(source_search, "client", client)
    with pytest.raises(HTTPException) as failure:
        await source_search.publish(SimpleNamespace(id="source", tenant_id="tenant", generation=1), [
            SimpleNamespace(id="chunk", lexemes="rule", structure={"build_id": "build"})])
    assert failure.value.detail["code"] == "INDEX_PUBLISH_INCOMPLETE"
