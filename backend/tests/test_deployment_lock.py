"""A second worktree must not freeze or change containers during a release."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.release_chat_reliability import application_release_lock


def test_other_process_cannot_release_until_owner_exits(tmp_path):
    path = str(tmp_path / "release.lock")
    code = ("from scripts.release_chat_reliability import application_release_lock; "
        f"\nwith application_release_lock({path!r}): print('acquired')")
    root = Path(__file__).resolve().parents[2]
    with application_release_lock(path):
        blocked = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=10)
        assert blocked.returncode != 0
        assert "Another local Docker release is active" in blocked.stderr
        assert "acquired" not in blocked.stdout
    available = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=10)
    assert available.returncode == 0 and available.stdout.strip() == "acquired"


async def test_verification_rejects_stale_override_before_login_or_recreation(tmp_path, monkeypatch):
    from scripts import verify_chat_reliability_deployment as verification
    from scripts.release_chat_reliability import SERVICES

    release = tmp_path / "stale.json"
    release.write_text(json.dumps({"services": {s: {"image": "old"} for s in SERVICES}}))
    monkeypatch.setattr(sys, "argv", ["verify", "--release", str(release), "--output", str(tmp_path / "report.json"),
        "--credentials", str(tmp_path / "missing-credentials.json"), "--recreate-api"])
    monkeypatch.setattr(verification, "inspect", lambda names: [{"Config": {"Image": "new"}} for _ in names])
    with pytest.raises(RuntimeError, match="Live release changed"):
        await verification.main()
