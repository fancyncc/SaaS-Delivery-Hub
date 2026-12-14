"""Release application code while freezing the existing local Docker configuration.

Private environment snapshots and database backups stay under ignored .data/backups.
No migration or infrastructure recreation is performed by this release.
"""
import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SERVICES = ("api", "worker", "indexer", "beat", "web")
TABLES = ("users", "customer_tenants", "implementation_projects", "agent_runs", "knowledge_documents",
    "approval_requests", "chat_conversations", "chat_messages", "project_memory_items")


@contextmanager
def application_release_lock(path=None):
    """Serialize local releases across worktrees before freezing any containers."""
    path = Path(path) if path is not None else Path(tempfile.gettempdir()) / "saas-agent-local-docker-release.lock"
    with path.open("a+b") as handle:
        handle.write(b"\0")
        handle.flush()
        handle.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("Another local Docker release is active; retry after it finishes") from None
        try:
            yield
        finally:
            handle.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def run(args, *, log=None):
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if log:
        Path(log).write_text(result.stdout + result.stderr, encoding="utf-8")
    if result.returncode:
        raise RuntimeError(f"Command failed ({args[0]} {args[1]}); inspect private release logs")
    return result.stdout.strip()


def inspect(names):
    return json.loads(run(["docker", "inspect", *names]))


def environment(container):
    return dict(v.split("=", 1) for v in container["Config"]["Env"] if "=" in v)


def emit(step, **values):
    print(json.dumps({"step": step, **values}), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--release", required=True, help="Existing private runtime override")
    parser.add_argument("--tag", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9-]{1,80}", args.tag):
        raise ValueError("Invalid image tag")
    commit = run(["git", "rev-parse", "HEAD"])
    directory = ROOT / ".data/backups" / ("chat-reliability-" + args.tag)
    directory.mkdir(parents=True, exist_ok=False)
    before = inspect(["saas_agent-" + s + "-1" for s in SERVICES])
    (directory / "containers-before.private.json").write_text(json.dumps(before), encoding="utf-8")
    override = json.loads(Path(args.release).read_text(encoding="utf-8-sig"))
    for container in before:
        service = container["Config"]["Labels"]["com.docker.compose.service"]
        if override["services"][service].get("image") != container["Config"]["Image"]:
            raise RuntimeError("Serving release changed; inspect the latest override before publishing")
    rollback = json.loads(json.dumps(override))
    backend_image, web_image = "saas_agent-api:" + args.tag, "saas_agent-web:" + args.tag
    postgres = inspect(["saas_agent-postgres-1"])[0]
    db_env = environment(postgres)
    owner, database = db_env["POSTGRES_USER"], db_env["POSTGRES_DB"]

    def sql(query, db=database):
        return run(["docker", "exec", postgres["Name"].lstrip("/"), "psql", "-U", owner, "-d", db, "-Atc", query])

    def counts(db=database):
        return {table: int(sql("SELECT count(*) FROM " + table, db)) for table in TABLES}

    from alembic.config import Config
    from alembic.script import ScriptDirectory
    migration_config = Config(str(ROOT / "alembic.ini"))
    migration_config.set_main_option("script_location", str(ROOT / "backend/migrations"))
    expected_revision = ScriptDirectory.from_config(migration_config).get_current_head()
    if sql("SELECT version_num FROM alembic_version") != expected_revision:
        raise RuntimeError("Serving schema differs from this isolated release; migration integration is required")

    grants = json.loads(sql("""SELECT coalesce(json_agg(t), '[]'::json) FROM (
        SELECT m.tenant_id, json_agg(m.user_id) AS user_ids
        FROM tenant_memberships m JOIN users u ON u.id=m.user_id JOIN customer_tenants t ON t.id=m.tenant_id
        WHERE m.status='active' AND u.status='active' AND u.deleted_at IS NULL AND t.deleted_at IS NULL
          AND (m.company_role_code='company_admin' OR (t.kind='personal' AND t.personal_owner_id=m.user_id))
        GROUP BY m.tenant_id) t"""))
    repository = directory / "source-repository"
    repository.mkdir()
    from backend.chat_repositories import EXCLUDED, SUFFIXES
    for relative in run(["git", "ls-files"]).splitlines():
        source = ROOT / relative
        if (source.suffix.lower() not in SUFFIXES or not source.is_file() or source.is_symlink()
                or any(p.startswith(".") or p in EXCLUDED for p in Path(relative).parts)
                or ".private." in source.name):
            continue
        destination = repository / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
    configured = [{"id": "platform-source", "name": "平台源码（只读）", "root": "/workspace/platform",
        "tenant_ids": [g["tenant_id"]], "user_ids": g["user_ids"], "project_ids": []} for g in grants]
    storage_root = next(m["Source"] for m in before[0]["Mounts"] if m["Destination"] == "/data/files")
    trace_root = Path(storage_root) / ".retrieval-traces"
    trace_root.mkdir(exist_ok=True)
    for container in before:
        service = container["Config"]["Labels"]["com.docker.compose.service"]
        service_config = override["services"][service]
        old_config = rollback["services"][service]
        frozen = environment(container)
        old_config["environment"] = dict(frozen)
        old_config["image"] = container["Config"]["Image"]
        service_config["environment"] = dict(frozen)
        service_config["image"] = web_image if service == "web" else backend_image
        if service != "web":
            service_config["environment"].update(RETRIEVAL_TRACE_STORAGE_ROOT="/data/files/.retrieval-traces",
                CHAT_REPOSITORIES=json.dumps(configured, ensure_ascii=False))
            mounts = [v for v in service_config.get("volumes", []) if v.get("target") != "/workspace/platform"]
            service_config["volumes"] = [*mounts,
                {"type": "bind", "source": str(repository), "target": "/workspace/platform", "read_only": True}]
    release_path, rollback_path = directory / "compose-release.private.json", directory / "compose-rollback.private.json"
    release_path.write_text(json.dumps(override, indent=2), encoding="utf-8")
    rollback_path.write_text(json.dumps(rollback, indent=2), encoding="utf-8")

    def compose(path, *command):
        return ["docker", "compose", "--project-name", "saas_agent", "--profile", "agent", "-f", str(ROOT / "docker-compose.yml"), "-f", str(path), *command]

    merged = json.loads(run(compose(release_path, "config", "--format", "json")))
    for container in before:
        service = container["Config"]["Labels"]["com.docker.compose.service"]
        actual = merged["services"][service]["environment"]
        for key, value in environment(container).items():
            if key not in {"RETRIEVAL_TRACE_STORAGE_ROOT", "CHAT_REPOSITORIES"} and actual.get(key) != value:
                raise RuntimeError("Frozen runtime environment mismatch: " + service + "/" + key)
    emit("configuration_frozen", grant_scopes=len(configured), directory=str(directory))
    backend_dockerfile = directory / "Dockerfile.backend"
    backend_dockerfile.write_text(f"FROM {before[0]['Config']['Image']}\nUSER root\nCOPY backend /app/backend\nUSER app\n", encoding="utf-8")
    web_dockerfile = directory / "Dockerfile.web"
    web_context = directory / "web-context"
    web_context.mkdir()
    shutil.copytree(ROOT / "frontend/dist", web_context / "html")
    shutil.copy2(ROOT / "frontend/nginx.conf", web_context / "nginx.conf")
    web_dockerfile.write_text(f"FROM {before[-1]['Config']['Image']}\nCOPY html/ /usr/share/nginx/html/\nCOPY nginx.conf /etc/nginx/conf.d/default.conf\n", encoding="utf-8")
    emit("building_backend")
    run(["docker", "build", "-f", str(backend_dockerfile), "-t", backend_image, "."], log=directory / "backend-build.private.log")
    emit("building_frontend")
    run(["docker", "build", "-f", str(web_dockerfile), "-t", web_image, str(web_context)], log=directory / "web-build.private.log")
    stopped = False
    try:
        emit("stopping_application_writers")
        stopped = True
        run(compose(release_path, "stop", "-t", "180", "web", "api", "worker", "indexer", "beat"), log=directory / "stop.private.log")
        if sql("SELECT version_num FROM alembic_version") != expected_revision:
            raise RuntimeError("Schema changed during application drain; stop this release")
        # Preserve any previous container-local receipts before replacing its layer.
        legacy = directory / "legacy-traces"
        copied = subprocess.run(["docker", "cp", "saas_agent-api-1:/app/.data/retrieval-traces", str(legacy)], capture_output=True)
        if copied.returncode == 0:
            for source in legacy.glob("*/*.json"):
                target = trace_root / source.relative_to(legacy)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists() and target.read_bytes() != source.read_bytes():
                    raise RuntimeError("Historical trace collision")
                shutil.copy2(source, target)
        before_counts = counts()
        archive = "/tmp/chat-reliability-" + args.tag + ".dump"
        emit("backing_up_database")
        run(["docker", "exec", postgres["Name"].lstrip("/"), "pg_dump", "-U", owner, "-d", database, "-Fc", "-f", archive])
        backup = directory / "database-before.dump"
        run(["docker", "cp", postgres["Name"].lstrip("/") + ":" + archive, str(backup)])
        verify_db = "chat_release_verify_" + datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        run(["docker", "exec", postgres["Name"].lstrip("/"), "createdb", "-U", owner, verify_db])
        try:
            run(["docker", "exec", postgres["Name"].lstrip("/"), "pg_restore", "-U", owner, "-d", verify_db,
                "--no-owner", "--exit-on-error", archive], log=directory / "restore.private.log")
            if counts(verify_db) != before_counts:
                raise RuntimeError("Restored database counts differ")
        finally:
            run(["docker", "exec", postgres["Name"].lstrip("/"), "dropdb", "-U", owner, verify_db])
        emit("starting_release")
        run(compose(release_path, "up", "-d", "--no-deps", "--no-build", *SERVICES), log=directory / "start.private.log")
        for attempt in range(60):
            try:
                with urllib.request.urlopen("http://localhost:8080/ready", timeout=5) as response:
                    ready = json.load(response)
                    if ready.get("status") == "ready":
                        break
            except OSError:
                pass
            if attempt % 6 == 0:
                emit("waiting_for_api", attempt=attempt)
            time.sleep(2)
        else:
            raise RuntimeError("API readiness timed out")
        for attempt in range(12):
            try:
                ping = run(["docker", "exec", "saas_agent-worker-1", "celery", "-A", "backend.worker.celery", "inspect", "ping", "--timeout", "5"])
            except RuntimeError:
                ping = ""
            if ping.count("pong") >= 2:
                break
            emit("waiting_for_workers", attempt=attempt, responding=ping.count("pong"))
            time.sleep(2)
        else:
            raise RuntimeError("Worker or indexer did not respond")
        with urllib.request.urlopen("http://localhost:8080", timeout=10) as response:
            html = response.read().decode()
        assets = re.findall(r'(?:src|href)="([^\"]+\.(?:js|css))"', html)
        if len(assets) < 2:
            raise RuntimeError("Frontend asset references missing")
        for asset in assets:
            with urllib.request.urlopen("http://localhost:8080" + asset, timeout=10) as response:
                raw = response.read()
            if hashlib.sha256(raw).digest() != hashlib.sha256((ROOT / "frontend/dist" / asset.lstrip("/")).read_bytes()).digest():
                raise RuntimeError("Frontend asset mismatch")
        after_counts = counts()
        if after_counts != before_counts:
            raise RuntimeError("Business record counts changed during release")
        deployed = inspect(["saas_agent-" + s + "-1" for s in SERVICES])
        if {c["Config"]["Image"] for c in deployed[:-1]} != {backend_image}:
            raise RuntimeError("Backend service image versions differ")
        local_sources = {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in (ROOT / "backend").rglob("*.py") if "tests" not in p.relative_to(ROOT / "backend").parts}
        code = "import hashlib,json;from pathlib import Path;print(json.dumps({str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in Path('backend').rglob('*.py') if 'tests' not in p.parts}))"
        for service in SERVICES[:-1]:
            remote = json.loads(run(["docker", "exec", "saas_agent-" + service + "-1", "python", "-c", code]))
            if any(remote.get(path) != value for path, value in local_sources.items()):
                raise RuntimeError("Deployed Python source mismatch: " + service)
        report = {"commit": commit, "status": "deployed", "backend_image": backend_image, "web_image": web_image,
            "ready": ready, "worker_nodes": ping.count("pong"), "frontend_assets": assets, "counts_before": before_counts,
            "counts_after": after_counts, "backup_sha256": hashlib.sha256(backup.read_bytes()).hexdigest(),
            "trace_root": str(trace_root), "repository_scope_count": len(configured), "runtime_configuration_preserved": True,
            "matched_backend_source_files": len(local_sources)}
        (directory / "deployment-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        emit("deployed", url="http://localhost:8080", report=str(directory / "deployment-report.json"))
    except BaseException:
        if stopped:
            emit("rolling_back_application_images")
            run(compose(rollback_path, "up", "-d", "--no-deps", "--no-build", *SERVICES), log=directory / "rollback.private.log")
        raise


if __name__ == "__main__":
    with application_release_lock():
        main()
