"""Offline file administration: python -m backend.file_admin --help.

Migration/audit require a database owner connection so RLS cannot hide originals.
Backup/restore use pg_dump/pg_restore, or the binaries in --postgres-container.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from sqlalchemy import select, text
from sqlalchemy.engine import make_url

from backend.config import get_settings
from backend.file_models import FileVersion
from backend.file_service import save_original
from backend.file_storage import storage


async def require_owner(connection):
    if connection.dialect.name == "postgresql":
        role = (await connection.execute(text(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"))).scalar()
        if not role:
            raise RuntimeError("File administration requires a maintenance role with BYPASSRLS")


async def migrate(*, apply=False, clear_raw=False):
    from backend.db import SessionLocal, engine
    from backend.knowledge_index_models import IndexedDocument
    from backend.models import KnowledgeDocument
    from backend.retrieval_sources_models import RetrievalSource

    result = {"uploaded_originals": 0, "text_backed_skipped": 0, "verified": 0, "migrated": 0}
    async with engine.connect() as connection:
        await require_owner(connection)
    async with SessionLocal() as session:
        for model in (IndexedDocument, RetrievalSource):
            ids = list(await session.scalars(select(model.id)))
            for identifier in ids:
                source = await session.scalar(select(model).where(model.id == identifier).with_for_update())
                if source is None:
                    continue
                if model is IndexedDocument:
                    document = await session.get(KnowledgeDocument, source.origin_id)
                    body_backed = (source.index_policy or {}).get("body_backed",
                        source.filename == "document.md" and not document.index_status.startswith("indexed_"))
                    if body_backed:
                        result["text_backed_skipped"] += 1
                        continue
                    scope = dict(scope_kind="knowledge", project_id=document.project_id,
                        file_id=source.lineage_id or document.id, version=document.version,
                        user_id=document.submitted_by or "legacy-maintenance")
                elif source.kind == "conversation" and source.active:
                    scope = dict(scope_kind="conversation", project_id=source.project_id,
                        conversation_id=source.conversation_id, user_id=source.owner_id)
                else:
                    continue
                if source.file_version_id:
                    value = await session.get(FileVersion, source.file_version_id)
                    storage().read(value.storage_key, value.checksum, value.file_size)
                    if source.raw:
                        if hashlib.sha256(source.raw).hexdigest() != value.checksum:
                            raise RuntimeError("Legacy and local original differ")
                        if apply and clear_raw:
                            source.raw = b"" if model is IndexedDocument else None
                    result["verified"] += 1
                elif source.raw:
                    result["uploaded_originals"] += 1
                    if apply:
                        value = await save_original(session, tenant_id=source.tenant_id,
                            origin_id=source.origin_id, filename=source.filename, raw=source.raw, **scope)
                        if value is None:
                            raise RuntimeError("Set DOCUMENT_STORAGE_BACKEND=local for migration")
                        source.file_version_id = value.id
                        if clear_raw:
                            source.raw = b"" if model is IndexedDocument else None
                        if model is RetrievalSource:
                            from backend.chat_models import ChatConversation
                            chat = await session.get(ChatConversation, source.conversation_id)
                            chat.documents = [dict(d, file_id=value.file_id, file_version_id=value.id)
                                if d["id"] == source.origin_id else d for d in chat.documents]
                        result["migrated"] += 1
                if apply:
                    await session.commit()
        if not apply:
            await session.rollback()
    return result


async def backfill(*, apply=False):
    """Restore DB originals before rolling back to an application without file support."""
    from backend.db import SessionLocal, engine
    from backend.file_service import read_original
    from backend.knowledge_index_models import IndexedDocument
    from backend.retrieval_sources_models import RetrievalSource

    async with engine.connect() as connection:
        await require_owner(connection)
    count = 0
    async with SessionLocal() as session:
        for model in (IndexedDocument, RetrievalSource):
            for source in await session.scalars(select(model).where(model.file_version_id.is_not(None)).with_for_update()):
                raw = await read_original(session, source)
                if apply:
                    source.raw = raw
                    source.file_version_id = None
                    if model is RetrievalSource and source.kind == "conversation":
                        from backend.chat_models import ChatConversation

                        chat = await session.get(ChatConversation, source.conversation_id)
                        if chat:
                            chat.documents = [{k: v for k, v in d.items() if k not in {"file_id", "file_version_id"}}
                                if d["id"] == source.origin_id else d for d in chat.documents]
                count += 1
            if apply:
                await session.commit()
    return {"apply": apply, "database_originals_restored": count}


async def manifest():
    from backend.db import SessionLocal, engine

    async with engine.connect() as connection:
        await require_owner(connection)
    rows = []
    async with SessionLocal() as session:
        for value in await session.scalars(select(FileVersion).where(FileVersion.status == "available")):
            if value.storage_id != storage().identity:
                raise RuntimeError("Storage identity mismatch")
            storage().read(value.storage_key, value.checksum, value.file_size)
            rows.append(dict(id=value.id, key=value.storage_key, checksum=value.checksum, size=value.file_size))
    return {"format": 1, "storage_id": storage().identity, "files": rows}


async def reconcile(*, apply=False):
    """Only UUID-shaped, old, unreferenced originals can be removed under the gate."""
    from backend.db import SessionLocal, engine
    from backend.file_service import cleanup_files

    async with engine.connect() as connection:
        await require_owner(connection)
    backend = storage()
    async with SessionLocal() as session:
        known = set(await session.scalars(select(FileVersion.storage_key).where(FileVersion.status != "deleted")))
    candidates = []
    cutoff = time.time() - 24 * 3600
    for path in (backend.root / "tenants").glob("*/files/*/versions/*/original"):
        relative = path.relative_to(backend.root).as_posix()
        parts = path.relative_to(backend.root).parts
        try:
            if relative != backend.key(parts[1], parts[3], parts[5]):
                continue
            safe_path = backend.path(relative)
            if relative not in known and safe_path.stat().st_mtime < cutoff:
                candidates.append(relative)
                if apply:
                    backend.delete(relative)
        except (ValueError, OSError):
            continue
    for path in (backend.root / "staging").glob("*.part"):
        if not path.is_symlink() and path.stat().st_mtime < cutoff:
            candidates.append(path.relative_to(backend.root).as_posix())
            if apply:
                path.unlink()
    if apply:
        # The outer exclusive gate already freezes mutations; avoid recursive locking.
        from backend.file_models import FileRecord

        async with SessionLocal() as session:
            tenants = list(await session.scalars(select(FileRecord.tenant_id).distinct()))
        for tenant in tenants:
            async with SessionLocal() as session:
                await cleanup_files(session, tenant, gated=False)
    return {"apply": apply, "old_unreferenced_paths": candidates}


def postgres_command(tool, args, container=None):
    url = make_url(get_settings().database_url)
    if url.get_backend_name() != "postgresql":
        raise RuntimeError("Backup/restore require PostgreSQL")
    if container:
        return ["docker", "exec", "-i", container, tool, "-U", "saas", "-d", url.database, *args], os.environ.copy()
    environment = os.environ.copy()
    environment.update(PGPASSWORD=url.password or "")
    return [tool, "-h", url.host or "localhost", "-p", str(url.port or 5432),
        "-U", url.username or "", "-d", url.database, *args], environment


def backup(destination, container):
    destination = Path(destination).absolute()
    if destination.exists() or destination.is_relative_to(storage().root):
        raise RuntimeError("Use a new backup directory outside the live file root")
    destination.mkdir(parents=True, mode=0o700)
    with storage().gate(exclusive=True):
        report = run(manifest())
        command, environment = postgres_command("pg_dump", ["--format=custom", "--no-owner"], container)
        with (destination / "database.dump").open("xb") as handle:
            subprocess.run(command, env=environment, stdout=handle, check=True)
        report["database_sha256"] = file_digest(destination / "database.dump")
        for item in report["files"]:
            target = destination / "originals" / item["key"]
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(storage().path(item["key"]), target)
            if hashlib.sha256(target.read_bytes()).hexdigest() != item["checksum"]:
                raise RuntimeError("Backup checksum mismatch")
        # This completion marker is written last. Partial backups are never restorable.
        (destination / "manifest.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"backup": str(destination), "verified_files": len(report["files"])}


async def empty_database():
    from backend.db import engine

    async with engine.connect() as connection:
        await require_owner(connection)
        return not (await connection.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' LIMIT 1"))).first()


def restore(source, container):
    source = Path(source).absolute()
    report = json.loads((source / "manifest.json").read_text(encoding="utf-8"))
    if report.get("format") != 1 or report["storage_id"] != storage().identity:
        raise RuntimeError("Backup format/storage identity mismatch")
    if file_digest(source / "database.dump") != report.get("database_sha256"):
        raise RuntimeError("Database backup checksum mismatch")
    if not run(empty_database()):
        raise RuntimeError("Restore requires an EMPTY target database")
    with storage().gate(exclusive=True):
        if (storage().root / "tenants").exists():
            raise RuntimeError("Restore requires an empty original storage")
        for item in report["files"]:
            target = storage().path(item["key"])
            source_file = source / "originals" / item["key"]
            if not source_file.resolve().is_relative_to((source / "originals").resolve()):
                raise RuntimeError("Invalid backup path")
            raw = source_file.read_bytes()
            if len(raw) != item["size"] or hashlib.sha256(raw).hexdigest() != item["checksum"]:
                raise RuntimeError("Invalid backup original")
            storage().publish(str(target.relative_to(storage().root)).replace("\\", "/"), raw)
        command, environment = postgres_command("pg_restore", ["--no-owner", "--no-acl", "--exit-on-error", "--single-transaction"], container)
        with (source / "database.dump").open("rb") as handle:
            subprocess.run(command, env=environment, stdin=handle, check=True)
        verified = run(manifest())
        if sorted(verified["files"], key=lambda row: row["id"]) != sorted(report["files"], key=lambda row: row["id"]):
            raise RuntimeError("Restored metadata does not match backup")
    return {"restored_files": len(report["files"]), "indexes": "rebuild before enabling retrieval"}


def file_digest(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def run(coroutine):
    # psycopg async requires a selector loop on Windows. Always dispose its pool.
    async def scoped():
        from backend.db import engine

        try:
            return await coroutine
        finally:
            await engine.dispose()

    if sys.platform == "win32":
        with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
            return runner.run(scoped())
    return asyncio.run(scoped())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["init", "migrate", "backfill", "audit", "reconcile", "backup", "restore"])
    parser.add_argument("--apply", action="store_true", help="Commit migration (default: dry run)")
    parser.add_argument("--clear-raw", action="store_true", help="Clear verified legacy bytes; requires --apply")
    parser.add_argument("--directory", help="Backup source/destination directory")
    parser.add_argument("--postgres-container", help="Use pg tools inside a PostgreSQL Docker container (role: saas)")
    args = parser.parse_args()
    if args.clear_raw and not args.apply:
        parser.error("--clear-raw requires --apply")
    if args.command in {"backup", "restore"} and not args.directory:
        parser.error("--directory is required")
    if args.command == "init":
        from backend.file_storage import LocalStorage

        LocalStorage().initialize()
        result = {"initialized": get_settings().document_storage_root}
    elif args.command == "migrate":
        with storage().gate(exclusive=True):
            result = run(migrate(apply=args.apply, clear_raw=args.clear_raw))
    elif args.command == "backfill":
        with storage().gate(exclusive=True):
            result = run(backfill(apply=args.apply))
    elif args.command == "audit":
        with storage().gate(exclusive=True):
            result = run(manifest())
    elif args.command == "reconcile":
        with storage().gate(exclusive=True):
            result = run(reconcile(apply=args.apply))
    elif args.command == "backup":
        result = backup(args.directory, args.postgres_container)
    else:
        result = restore(args.directory, args.postgres_container)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
