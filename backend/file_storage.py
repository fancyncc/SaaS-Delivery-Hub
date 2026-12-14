"""Immutable originals on a persistent filesystem, with a cross-process backup gate."""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import stat
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from uuid import UUID, uuid4

from fastapi import HTTPException
from prometheus_client import Gauge

from backend.config import get_settings

FREE_BYTES = Gauge("local_file_storage_free_bytes", "Free bytes on the original file filesystem", ["storage_id"])
TOTAL_BYTES = Gauge("local_file_storage_total_bytes", "Total bytes on the original file filesystem", ["storage_id"])


class LocalStorage:
    def __init__(self, root: str | Path | None = None, identity: str | None = None):
        settings = get_settings()
        self.root = Path(root or settings.document_storage_root).absolute()
        self.identity = identity or settings.document_storage_id

    def initialize(self):
        self.root.mkdir(parents=True, exist_ok=True)
        if self.root.resolve() != self.root:
            raise HTTPException(503, {"code": "FILE_STORAGE_UNAVAILABLE"})
        marker = self.root / ".storage-id"
        if not marker.exists():
            temporary = self.root / f".storage-id.{uuid4()}.tmp"
            try:
                with temporary.open("x", encoding="utf-8") as handle:
                    handle.write(self.identity)
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.link(temporary, marker)
                except FileExistsError:
                    pass
                self._sync_directory(self.root)
            finally:
                temporary.unlink(missing_ok=True)
        self.check()
        (self.root / "staging").mkdir(exist_ok=True)
        # Create before enabling writes, including read-only consumers.
        (self.root / ".maintenance.lock").touch(exist_ok=True)

    def check(self):
        try:
            if self.root.resolve() != self.root:
                raise ValueError("storage root contains a symlink")
            marker = self.root / ".storage-id"
            if marker.is_symlink() or marker.read_text(encoding="utf-8").strip() != self.identity:
                raise ValueError("storage identity mismatch")
            capacity = shutil.disk_usage(self.root)
            FREE_BYTES.labels(self.identity).set(capacity.free)
            TOTAL_BYTES.labels(self.identity).set(capacity.total)
        except (OSError, ValueError):
            raise HTTPException(503, {"code": "FILE_STORAGE_UNAVAILABLE"}) from None

    @contextmanager
    def gate(self, *, exclusive=False, timeout=10.0):
        """Writers hold shared locks through SQL commit; backup holds exclusive lock."""
        self.check()
        try:
            lock_path = self.root / ".maintenance.lock"
            if lock_path.is_symlink():
                raise OSError("invalid maintenance lock")
            handle = lock_path.open("r+b")
        except OSError:
            raise HTTPException(503, {"code": "FILE_STORAGE_UNAVAILABLE"}) from None
        with handle:
            deadline = None if exclusive else time.monotonic() + timeout
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        # Windows development serializes mutations; Linux shares writers.
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
                        fcntl.flock(handle, mode | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN}:
                        raise HTTPException(503, {"code": "FILE_STORAGE_UNAVAILABLE"}) from None
                    if deadline is not None and time.monotonic() >= deadline:
                        raise HTTPException(503, {"code": "FILE_STORAGE_BUSY"}) from None
                    time.sleep(0.05)
            try:
                yield
            finally:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)

    def path(self, key: str):
        parts = PurePosixPath(key)
        if (parts.is_absolute() or not parts.parts or ".." in parts.parts
                or "\\" in key or ":" in key or "\x00" in key):
            raise HTTPException(400, {"code": "INVALID_STORAGE_KEY"})
        path = self.root.joinpath(*parts.parts)
        if path.resolve() != path or not path.is_relative_to(self.root):
            raise HTTPException(400, {"code": "INVALID_STORAGE_KEY"})
        return path

    @staticmethod
    def key(tenant_id, file_id, version_id):
        values = [str(UUID(value)) for value in (tenant_id, file_id, version_id)]
        return f"tenants/{values[0]}/files/{values[1]}/versions/{values[2]}/original"

    def publish(self, key: str, raw: bytes):
        self.check()
        if shutil.disk_usage(self.root).free < len(raw) + get_settings().document_storage_min_free_mb * 1024**2:
            raise HTTPException(507, {"code": "FILE_STORAGE_FULL"})
        destination = self.path(key)
        temporary = self.root / "staging" / f"{uuid4()}.part"
        checksum = hashlib.sha256(raw).hexdigest()
        try:
            parent = self.root
            for part in destination.relative_to(self.root).parts[:-1]:
                child = parent / part
                child.mkdir(exist_ok=True)
                self._sync_directory(parent)
                parent = child
            with temporary.open("xb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                # Atomic creation without replacement. Never fall back to os.replace().
                os.link(temporary, destination)
            except FileExistsError:
                self.read(key, checksum, len(raw))
            self._sync_directory(destination.parent)
        except HTTPException:
            raise
        except OSError:
            raise HTTPException(503, {"code": "FILE_STORAGE_WRITE_FAILED"}) from None
        finally:
            temporary.unlink(missing_ok=True)
        return checksum

    @staticmethod
    def _sync_directory(directory):
        if os.name != "nt":
            # Persist newly created directory entries all the way to the storage root.
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    def open_verified(self, key, checksum, size):
        self.check()
        handle = None
        try:
            path = self.path(key)
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            handle = os.fdopen(descriptor, "rb")
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise ValueError("file size mismatch")
            digest = hashlib.sha256()
            while block := handle.read(1024 * 1024):
                digest.update(block)
            if digest.hexdigest() != checksum:
                raise ValueError("file checksum mismatch")
            handle.seek(0)
            return handle
        except (OSError, ValueError):
            if handle:
                handle.close()
            raise HTTPException(503, {"code": "FILE_MISSING_OR_CORRUPT"}) from None

    def read(self, key, checksum, size):
        with self.open_verified(key, checksum, size) as handle:
            return handle.read()

    def delete(self, key):
        self.check()
        path = self.path(key)
        path.unlink(missing_ok=True)
        if path.parent.exists():
            self._sync_directory(path.parent)


def storage():
    value = LocalStorage()
    if get_settings().app_env != "production":
        try:
            value.initialize()
        except OSError:
            raise HTTPException(503, {"code": "FILE_STORAGE_UNAVAILABLE"}) from None
    return value


async def file_write_guard():
    """Keep file mutations and their database commits inside the backup gate."""
    import anyio

    if get_settings().document_storage_backend != "local":
        yield
        return
    gate = storage().gate()
    await anyio.to_thread.run_sync(gate.__enter__)
    try:
        yield
    finally:
        with anyio.CancelScope(shield=True):
            await anyio.to_thread.run_sync(gate.__exit__, None, None, None)
