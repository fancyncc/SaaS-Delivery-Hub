from uuid import uuid4

import pytest
from fastapi import HTTPException

from backend.file_storage import LocalStorage


def test_original_survives_reopening_and_cannot_be_overwritten(tmp_path):
    backend = LocalStorage(tmp_path / "files", "instance-one")
    backend.initialize()
    key = backend.key(*(str(uuid4()) for _ in range(3)))
    checksum = backend.publish(key, b"retained original")
    reopened = LocalStorage(backend.root, "instance-one")
    assert reopened.read(key, checksum, 17) == b"retained original"
    with pytest.raises(HTTPException):
        reopened.publish(key, b"replacement")
    assert reopened.read(key, checksum, 17) == b"retained original"


def test_wrong_mount_identity_and_corrupt_file_are_rejected(tmp_path):
    backend = LocalStorage(tmp_path / "files", "instance-one")
    backend.initialize()
    key = backend.key(*(str(uuid4()) for _ in range(3)))
    checksum = backend.publish(key, b"original")
    backend.path(key).write_bytes(b"modified")
    with pytest.raises(HTTPException) as corrupt:
        backend.read(key, checksum, 8)
    assert corrupt.value.detail["code"] == "FILE_MISSING_OR_CORRUPT"
    with pytest.raises(HTTPException):
        LocalStorage(backend.root, "instance-two").check()


def test_storage_key_cannot_escape_root(tmp_path):
    backend = LocalStorage(tmp_path / "files", "instance-one")
    backend.initialize()
    for key in ("../outside", "/outside", "C:/outside", "a\\..\\outside", "bad\x00path"):
        with pytest.raises(HTTPException):
            backend.path(key)


def test_failed_publication_removes_partial_file(tmp_path, monkeypatch):
    backend = LocalStorage(tmp_path / "files", "instance-one")
    backend.initialize()
    key = backend.key(*(str(uuid4()) for _ in range(3)))
    def failed_sync(descriptor):
        raise OSError("simulated filesystem failure")
    monkeypatch.setattr("backend.file_storage.os.fsync", failed_sync)
    with pytest.raises(HTTPException):
        backend.publish(key, b"partial")
    assert not backend.path(key).exists()
    assert not list((backend.root / "staging").iterdir())


def test_unwritable_backup_gate_reports_storage_unavailable(tmp_path, monkeypatch):
    from pathlib import Path

    backend = LocalStorage(tmp_path / "files", "instance-one")
    backend.initialize()
    original_open = Path.open
    def readonly(path, *args, **kwargs):
        if path.name == ".maintenance.lock":
            raise PermissionError("read-only storage")
        return original_open(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", readonly)
    with pytest.raises(HTTPException) as failure, backend.gate():
        pytest.fail("An unwritable gate must reject a mutation")
    assert failure.value.status_code == 503


def test_backup_returns_retryable_error_to_a_waiting_writer(tmp_path):
    backend = LocalStorage(tmp_path / "files", "instance-one")
    backend.initialize()
    with backend.gate(exclusive=True):
        with pytest.raises(HTTPException) as failure, backend.gate(timeout=0.05):
            pytest.fail("A writer entered an exclusive backup")
    assert failure.value.detail["code"] == "FILE_STORAGE_BUSY"
