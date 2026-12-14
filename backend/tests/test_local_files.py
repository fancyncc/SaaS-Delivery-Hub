import hashlib

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from backend.config import get_settings
from backend.db import SessionLocal
from backend.file_models import FileRecord, FileVersion
from backend.file_storage import LocalStorage, storage
from backend.knowledge_index_models import IndexedDocument


async def upload(client, *, key="same-upload", version=1, raw=None):
    raw = raw or ("# 项目资料\n\n本项目需要统一管理项目成员、任务和交付资料。" * 3).encode()
    return await client.post("/api/knowledge/files", headers={"Idempotency-Key": key},
        data={"title": "项目文件测试", "version": str(version), "module": "project", "license": "内部资料"},
        files={"file": ("项目资料.md", raw, "text/markdown")})


async def test_upload_download_replay_and_no_database_original(client):
    response = await upload(client)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["file_status"] == "available"
    downloaded = await client.get(data["download_url"])
    assert downloaded.status_code == 200, downloaded.text
    assert "attachment" in downloaded.headers["content-disposition"]
    assert "no-store" in downloaded.headers["cache-control"]
    assert (await upload(client)).json()["data"]["id"] == data["id"]
    assert (await upload(client, raw=b"different bytes")).status_code == 409
    async with SessionLocal() as session:
        source = await session.scalar(select(IndexedDocument).where(IndexedDocument.origin_id == data["id"]))
        assert source.raw == b"" and source.file_version_id == data["file_version_id"]
        version = await session.get(FileVersion, data["file_version_id"])
        assert hashlib.sha256(downloaded.content).hexdigest() == version.checksum
    detail = await client.get(f"/api/knowledge/{data['id']}")
    assert detail.json()["data"]["download_url"] == data["download_url"]


async def test_new_versions_keep_old_original(client):
    first = (await upload(client)).json()["data"]
    second = (await upload(client, key="version-2", version=2, raw=b"# Version two\nnew original contents")).json()["data"]
    assert first["file_id"] == second["file_id"]
    assert first["file_version_id"] != second["file_version_id"]
    assert (await client.get(first["download_url"])).status_code == 200
    assert (await client.get(f"/api/files/{first['file_id']}/download")).content == b"# Version two\nnew original contents"


async def test_corruption_is_not_hidden_by_legacy_bytes(client):
    data = (await upload(client)).json()["data"]
    async with SessionLocal() as session:
        version = await session.get(FileVersion, data["file_version_id"])
        source = await session.scalar(select(IndexedDocument).where(IndexedDocument.file_version_id == version.id))
        source.raw = storage().read(version.storage_key, version.checksum, version.file_size)
        await session.commit()
        storage().path(version.storage_key).write_bytes(b"damaged")
    response = await client.get(data["download_url"])
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "FILE_MISSING_OR_CORRUPT"


async def test_chat_original_download_and_revocation(client):
    conversation = (await client.post("/api/chat/conversations", json={})).json()["data"]
    path = f"/api/chat/conversations/{conversation['id']}/documents?expected_version={conversation['version']}"
    response = await client.post(path, headers={"Idempotency-Key": "chat-one"}, files={"file": ("notes.txt", b"Project requirements and acceptance criteria.")})
    assert response.status_code == 200, response.text
    chat = response.json()["data"]
    doc = chat["documents"][0]
    assert (await client.get(doc["download_url"])).content == b"Project requirements and acceptance criteria."
    again = await client.post(path, headers={"Idempotency-Key": "chat-one"}, files={"file": ("notes.txt", b"Project requirements and acceptance criteria.")})
    assert again.status_code == 200 and len(again.json()["data"]["documents"]) == 1
    removed = await client.delete(f"/api/chat/conversations/{chat['id']}/documents/{doc['id']}?expected_version={chat['version']}")
    assert removed.status_code == 200, removed.text
    assert (await client.get(doc["download_url"])).status_code == 404


async def test_platform_does_not_get_customer_download(client, platform_client):
    data = (await upload(client)).json()["data"]
    assert (await platform_client.get(data["download_url"])).status_code == 404


def test_storage_identity_no_overwrite_and_path_escape(tmp_path):
    backend = LocalStorage(tmp_path / "store", "test-id")
    backend.initialize()
    key = "tenants/test/immutable"
    backend.publish(key, b"first")
    backend.publish(key, b"first")
    with pytest.raises(HTTPException):
        backend.publish(key, b"second")
    assert backend.path(key).read_bytes() == b"first"
    for invalid in ("../outside", "/outside", "C:/outside", "a\\..\\outside"):
        with pytest.raises(HTTPException):
            backend.path(invalid)
    (backend.root / ".storage-id").write_text("wrong")
    with pytest.raises(HTTPException):
        backend.check()


async def test_full_disk_does_not_publish_metadata(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "document_storage_min_free_mb", 10**12)
    response = await upload(client)
    assert response.status_code == 507
    async with SessionLocal() as session:
        assert list(await session.scalars(select(FileVersion))) == []
        assert list(await session.scalars(select(FileRecord))) == []


async def test_local_original_can_be_reparsed(client, monkeypatch):
    from backend.knowledge_index import index_document

    data = (await upload(client)).json()["data"]
    import backend.knowledge_index as indexing
    async def counts(texts):
        return [len(text) for text in texts]
    async def vectors(texts, **kwargs):
        return [[1.0] + [0.0] * 1023 for _ in texts]
    monkeypatch.setattr(indexing, "token_counts", counts)
    monkeypatch.setattr(indexing, "embeddings", vectors)
    # The mock pipeline must still parse the actual local bytes before publishing.
    async with SessionLocal() as session:
        source = await session.scalar(select(IndexedDocument).where(IndexedDocument.origin_id == data["id"]))
        await index_document(session, source)
        await session.commit()
        assert source.phase in {"ready", "failed"}
        assert source.phase == "ready", source.error


async def test_parse_failure_preserves_downloadable_chat_original(client, monkeypatch):
    import backend.document_parse_process as parsing

    def fail(*args, **kwargs):
        raise HTTPException(422, "parser failed")
    monkeypatch.setattr(parsing, "parse_isolated", fail)
    conversation = (await client.post("/api/chat/conversations", json={})).json()["data"]
    response = await client.post(f"/api/chat/conversations/{conversation['id']}/documents?expected_version=1",
        files={"file": ("notes.txt", b"Original remains available when parsing fails.")})
    assert response.status_code == 200, response.text
    document = response.json()["data"]["documents"][0]
    assert document["parse_status"] == "failed"
    assert (await client.get(document["download_url"])).content == b"Original remains available when parsing fails."


async def test_quota_is_checked_before_publishing(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "document_storage_tenant_max_bytes", 10)
    response = await upload(client)
    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "FILE_QUOTA_EXCEEDED"
    assert not list(storage().root.glob("tenants/**/original"))


async def test_commit_failure_leaves_no_visible_file(client, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    commit = AsyncSession.commit
    async def fail_commit(session):
        if any(isinstance(value, FileVersion) for value in session.identity_map.values()):
            raise RuntimeError("simulated commit failure")
        return await commit(session)
    monkeypatch.setattr(AsyncSession, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        await upload(client)
    async with SessionLocal() as session:
        assert not list(await session.scalars(select(FileVersion)))
        assert not list(await session.scalars(select(IndexedDocument)))
    # The durable but unreferenced original is left for the age-gated reconciler.
    assert len(list(storage().root.glob("tenants/**/original"))) == 1


def test_production_never_initializes_a_missing_mount(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "app_env", "production")
    monkeypatch.setattr(get_settings(), "document_storage_root", str(tmp_path / "missing"))
    with pytest.raises(HTTPException):
        storage().check()
    assert not (tmp_path / "missing").exists()


def test_backup_gate_blocks_another_process(tmp_path):
    import subprocess
    import sys
    import time

    backend = LocalStorage(tmp_path / "shared", "shared-test")
    backend.initialize()
    ready, finished = tmp_path / "ready", tmp_path / "finished"
    code = """import sys
from pathlib import Path
from backend.file_storage import LocalStorage
backend=LocalStorage(sys.argv[1], 'shared-test')
Path(sys.argv[2]).touch()
with backend.gate():
    Path(sys.argv[3]).touch()
"""
    with backend.gate(exclusive=True):
        child = subprocess.Popen([sys.executable, "-c", code, str(backend.root), str(ready), str(finished)])
        try:
            deadline = time.monotonic() + 8
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert ready.exists()
            assert not finished.exists()
        except BaseException:
            child.kill()
            child.wait()
            raise
    assert child.wait(timeout=10) == 0
    assert finished.exists()


async def test_partner_can_download_project_originals_and_revocation_applies(client):
    from httpx import ASGITransport, AsyncClient

    from backend.main import app
    from backend.models import (
        ProjectCollaboration,
        ProjectMembership,
        Tenant,
        TenantMembership,
        User,
    )
    from backend.security import hash_password
    from backend.tests.test_api import project

    item = await project(client)
    owner = (await client.get("/api/auth/me")).json()["data"]
    async with SessionLocal() as session:
        tenant = Tenant(name="文件协作方", slug="file-partner")
        user = User(email="file-partner@example.com", display_name="文件协作成员",
            password_hash=hash_password("Partner12345"), account_type="customer")
        session.add_all([tenant, user])
        await session.flush()
        session.add(TenantMembership(tenant_id=tenant.id, user_id=user.id, role="tenant_member", company_role_code="company_member"))
        session.add(ProjectMembership(project_id=item["id"], tenant_id=tenant.id, user_id=user.id,
            project_role="customer_contact", primary_role_code="customer_contact", granted_by=owner["id"]))
        collaboration = ProjectCollaboration(project_id=item["id"], owner_tenant_id=owner["tenant_id"],
            tenant_id=tenant.id, status="active", invited_by=owner["id"])
        session.add(collaboration)
        await session.commit()
        collaboration_id = collaboration.id
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as partner:
        assert (await partner.post("/api/auth/login", json={"email": "file-partner@example.com", "password": "Partner12345"})).status_code == 200
        partner.headers["X-CSRF-Token"] = partner.cookies.get("saas_csrf")
        response = await partner.post("/api/knowledge/files", data={"project_id": item["id"], "title": "协作原件",
            "version": "1", "module": "project", "license": "项目内部资料"},
            files={"file": ("partner.txt", b"Shared project document original.")})
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert (await client.get(data["download_url"])).content == b"Shared project document original."
        detail = (await client.get(f"/api/knowledge/{data['id']}")).json()["data"]
        assert detail["download_url"] == data["download_url"]
        async with SessionLocal() as session:
            collaboration = await session.get(ProjectCollaboration, collaboration_id)
            collaboration.status = "revoked"
            await session.commit()
        assert (await partner.get(data["download_url"])).status_code == 404
        assert (await client.get(data["download_url"])).status_code == 200


async def test_retired_attachment_is_collected_after_grace_period(client):
    from datetime import UTC, datetime, timedelta

    from backend.file_service import cleanup_files

    chat = (await client.post("/api/chat/conversations", json={})).json()["data"]
    response = await client.post(f"/api/chat/conversations/{chat['id']}/documents?expected_version=1",
        files={"file": ("notes.txt", b"Retain until the last reference is removed.")})
    chat = response.json()["data"]
    document = chat["documents"][0]
    async with SessionLocal() as session:
        version = await session.get(FileVersion, document["file_version_id"])
        tenant, key = version.tenant_id, version.storage_key
        version.created_at = datetime.now(UTC) - timedelta(days=2)
        await session.commit()
        assert await cleanup_files(session, tenant) == 0
        assert storage().path(key).exists()
    assert (await client.delete(f"/api/chat/conversations/{chat['id']}/documents/{document['id']}?expected_version={chat['version']}")).status_code == 200
    async with SessionLocal() as session:
        assert await cleanup_files(session, tenant) == 1
        assert (await session.get(FileVersion, document["file_version_id"])).status == "deleted"
    assert not storage().path(key).exists()


async def test_orphan_reconciliation_is_age_gated_and_dry_by_default():
    import os
    import time
    from uuid import uuid4

    from backend.file_admin import reconcile

    backend = storage()
    old = backend.key(*(str(uuid4()) for _ in range(3)))
    recent = backend.key(*(str(uuid4()) for _ in range(3)))
    backend.publish(old, b"orphan")
    backend.publish(recent, b"in progress")
    stamp = time.time() - 2 * 86400
    os.utime(backend.path(old), (stamp, stamp))
    preview = await reconcile()
    assert preview["old_unreferenced_paths"] == [old]
    assert backend.path(old).exists()
    await reconcile(apply=True)
    assert not backend.path(old).exists()
    assert backend.path(recent).exists()
