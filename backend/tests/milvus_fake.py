"""In-memory Milvus transport for offline suites; production adapter is tested separately."""
import json
import math

import pytest

from backend import vector_store


class FakeMilvus:
    def __init__(self):
        self.collections = {}

    def has_collection(self, name):
        return name in self.collections

    def upsert(self, name, data):
        self.collections.setdefault(name, {}).update({r["pk"]: dict(r) for r in data})
        return {"upsert_count": len(data)}

    def get(self, name, ids, **kwargs):
        return [dict(r) for pk, r in self.collections.get(name, {}).items() if pk in ids]

    def search(self, name, data, *, filter, limit, **kwargs):
        query = data[0]
        def cosine(row):
            vector = row["embedding"]
            return sum(a*b for a, b in zip(query, vector, strict=True)) / math.sqrt(
                sum(a*a for a in query) * sum(b*b for b in vector))
        rows = [r for r in self.collections.get(name, {}).values() if self.matches(r, filter)]
        return [[{"pk": r["pk"], "distance": cosine(r), "entity": {"chunk_id": r["chunk_id"]}}
                 for r in sorted(rows, key=lambda r: (-cosine(r), r["pk"]))[:limit]]]

    @staticmethod
    def matches(row, expression):
        return all(row[field] in json.loads(values)
                   for clause in expression.split(" and ") for field, values in [clause.split(" in ", 1)])

    def query_iterator(self, name, *, filter, **kwargs):
        pending = [dict(row) for row in self.collections[name].values() if self.matches(row, filter)]
        class Iterator:
            def next(self):
                batch = pending[:256]
                del pending[:256]
                return batch

            def close(self):
                pass
        return Iterator()

    def delete(self, name, ids):
        for pk in ids:
            self.collections[name].pop(pk, None)


@pytest.fixture(autouse=True)
def milvus_transport(monkeypatch):
    client = FakeMilvus()

    async def run(operation, dimensions, **kwargs):
        return operation(client, vector_store.collection(dimensions))

    monkeypatch.setattr(vector_store, "_run", run)
    return client
