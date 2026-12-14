"""Deploy additive entity memory using the current containers' exact configuration."""
import argparse
import hashlib
import json
import re
import shutil
import sys
import time
import urllib.request
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.release_chat_reliability import (
    SERVICES,
    TABLES,
    application_release_lock,
    emit,
    environment,
    inspect,
    run,
)

REVISION = "0051_automatic_memory"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tag", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"entity-memory-[a-z0-9-]{1,65}", args.tag):
        raise ValueError("Invalid entity memory release tag")
    commit = run(["git", "rev-parse", "HEAD"])
    directory = ROOT / ".data/backups" / args.tag
    directory.mkdir(parents=True, exist_ok=False)
    before = inspect(["saas_agent-" + s + "-1" for s in SERVICES])
    old_revision = run(["docker", "exec", "saas_agent-api-1", "python", "-c",
        "from backend.config import get_settings;print('runtime_configuration_available')"])
    assert old_revision == "runtime_configuration_available"
    labels = before[0]["Config"]["Labels"]
    previous = Path(labels["com.docker.compose.project.config_files"].split(",")[-1])
    override = json.loads(previous.read_text(encoding="utf-8-sig"))
    rollback = json.loads(json.dumps(override))
    (directory / "containers-before.private.json").write_text(json.dumps(before), encoding="utf-8")
    api_image, web_image = "saas_agent-api:" + args.tag, "saas_agent-web:" + args.tag
    for container in before:
        service = container["Config"]["Labels"]["com.docker.compose.service"]
        frozen = environment(container)
        for configuration in (override, rollback):
            configuration["services"][service]["environment"] = dict(frozen)
            configuration["services"][service]["image"] = container["Config"]["Image"]
            configuration["services"][service]["command"] = container["Config"]["Cmd"]
        override["services"][service]["image"] = web_image if service == "web" else api_image
        for mount in override["services"][service].get("volumes", []):
            if isinstance(mount, dict) and mount.get("target") == "/workspace/platform":
                mount["source"] = str(directory / "source")
    override["services"]["api"].setdefault("healthcheck", {})["start_period"] = "60s"
    release = directory / "compose-release.private.json"
    restore = directory / "compose-rollback.private.json"
    release.write_text(json.dumps(override, indent=2), encoding="utf-8")
    restore.write_text(json.dumps(rollback, indent=2), encoding="utf-8")

    def compose(path, *command):
        return ["docker", "compose", "--project-name", "saas_agent", "--profile", "agent",
            "-f", str(ROOT / "docker-compose.yml"), "-f", str(path), *command]

    merged = json.loads(run(compose(release, "config", "--format", "json")))
    for container in before:
        service = container["Config"]["Labels"]["com.docker.compose.service"]
        if merged["services"][service]["environment"] != environment(container):
            raise RuntimeError("Runtime environment differs: " + service)
    source = directory / "source"
    archive = directory / "source.zip"
    run(["git", "archive", "--format=zip", "--output=" + str(archive), commit])
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(source)
    backend_file = directory / "Dockerfile.backend"
    backend_file.write_text(f"FROM {before[0]['Config']['Image']}\nUSER root\nCOPY backend /app/backend\nUSER app\n", encoding="utf-8")
    web_file = directory / "Dockerfile.web"
    web_context = directory / "web-context"
    shutil.copytree(ROOT / "frontend/dist", web_context / "html")
    shutil.copy2(source / "frontend/nginx.conf", web_context / "nginx.conf")
    web_file.write_text(f"FROM {before[-1]['Config']['Image']}\nCOPY html/ /usr/share/nginx/html/\nCOPY nginx.conf /etc/nginx/conf.d/default.conf\n", encoding="utf-8")
    emit("building_release", commit=commit, directory=str(directory))
    run(["docker", "build", "-f", str(backend_file), "-t", api_image, str(source)], log=directory / "backend-build.private.log")
    run(["docker", "build", "-f", str(web_file), "-t", web_image, str(web_context)], log=directory / "web-build.private.log")
    postgres = inspect(["saas_agent-postgres-1"])[0]
    pg = environment(postgres)
    owner, database = pg["POSTGRES_USER"], pg["POSTGRES_DB"]
    if not all(re.fullmatch(r"[A-Za-z0-9_]+", v) for v in (owner, database)):
        raise RuntimeError("Invalid database identifier")
    network = next(iter(before[0]["NetworkSettings"]["Networks"]))

    def sql(query, db=database):
        return run(["docker", "exec", "saas_agent-postgres-1", "psql", "-U", owner, "-d", db, "-Atc", query])

    def counts(db=database):
        return {table: int(sql("SELECT count(*) FROM " + table, db)) for table in TABLES}

    def maintenance(db, *command):
        frozen = environment(before[0])
        url = "postgresql+psycopg://" + quote(owner, safe="") + ":" + quote(pg["POSTGRES_PASSWORD"], safe="") + "@postgres:5432/" + db
        frozen.update(DATABASE_URL=url, MIGRATION_DATABASE_URL=url)
        path = directory / (db + ".maintenance.private.env")
        if any("\n" in value or "\r" in value for value in frozen.values()):
            raise RuntimeError("Runtime contains multiline environment; use structured container configuration")
        path.write_text("\n".join(key + "=" + value for key, value in frozen.items()) + "\n", encoding="utf-8")
        return run(["docker", "run", "--rm", "--network", network, "--env-file", str(path),
            "-v", str(source / "scripts") + ":/release-scripts:ro", api_image, *command], log=directory / (db + ".maintenance.private.log"))

    previous_revision = sql("SELECT version_num FROM alembic_version")
    if previous_revision not in {"0050_entity_memory", REVISION}:
        raise RuntimeError("Unexpected starting database revision: " + previous_revision)
    stopped = False
    migrated = False
    exposed = False
    verify_db = "entity_memory_verify_" + datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    try:
        current = inspect(["saas_agent-" + s + "-1" for s in SERVICES])
        if [v["Id"] for v in current] != [v["Id"] for v in before]:
            raise RuntimeError("Application containers changed during build; freeze the latest release again")
        emit("stopping_application_writers")
        run(compose(release, "stop", "-t", "180", *SERVICES), log=directory / "stop.private.log")
        stopped = True
        original = counts()
        dump = "/tmp/" + args.tag + ".dump"
        run(["docker", "exec", "saas_agent-postgres-1", "pg_dump", "-U", owner, "-d", database, "-Fc", "-f", dump])
        backup = directory / "database-before.dump"
        run(["docker", "cp", "saas_agent-postgres-1:" + dump, str(backup)])
        run(["docker", "exec", "saas_agent-postgres-1", "createdb", "-U", owner, verify_db])
        try:
            run(["docker", "exec", "saas_agent-postgres-1", "pg_restore", "-U", owner, "-d", verify_db,
                "--no-owner", "--exit-on-error", dump], log=directory / "restore.private.log")
            if counts(verify_db) != original:
                raise RuntimeError("Restored business counts differ")
            emit("checking_restored_database_migration")
            maintenance(verify_db, "python", "-m", "alembic", "upgrade", "head")
            maintenance(verify_db, "python", "-m", "backend.db_role", "grant")
            maintenance(verify_db, "python", "/release-scripts/check_entity_memory_postgres.py")
            maintenance(verify_db, "python", "-m", "alembic", "downgrade", previous_revision)
            maintenance(verify_db, "python", "-m", "alembic", "upgrade", "head")
            if counts(verify_db) != original:
                raise RuntimeError("Migration round trip changed original record counts")
        finally:
            run(["docker", "exec", "saas_agent-postgres-1", "dropdb", "-U", owner, verify_db])
        emit("migrating_application_database")
        maintenance(database, "python", "-m", "alembic", "upgrade", "head")
        migrated = True
        maintenance(database, "python", "-m", "backend.db_role", "grant")
        if sql("SELECT version_num FROM alembic_version") != REVISION:
            raise RuntimeError("Application migration revision mismatch")
        run(compose(release, "up", "-d", "--no-deps", "--no-build", "api"), log=directory / "start.private.log")
        ready_code = ("import urllib.request,urllib.error;\ntry:\n"
            " print(urllib.request.urlopen('http://localhost:8000/ready', timeout=5).read().decode())\n"
            "except urllib.error.HTTPError as e:\n print(e.read().decode())")
        for attempt in range(60):
            try:
                ready = json.loads(run(["docker", "exec", "saas_agent-api-1", "python", "-c", ready_code]))
                if ready.get("status") == "ready" and ready.get("schema_revision") == REVISION:
                    break
                with (directory / "readiness.private.log").open("a", encoding="utf-8") as log:
                    log.write(json.dumps(ready) + "\n")
            except (RuntimeError, ValueError):
                pass
            if attempt % 6 == 0:
                emit("waiting_for_api", attempt=attempt)
            time.sleep(2)
        else:
            raise RuntimeError("API readiness timed out")
        run(compose(release, "up", "-d", "--no-deps", "--no-build", "worker", "indexer", "beat"),
            log=directory / "consumers-start.private.log")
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
            raise RuntimeError("Worker or indexer unavailable")
        if counts() != original:
            raise RuntimeError("Original business counts changed before web publication")
        run(compose(release, "up", "-d", "--no-deps", "--no-build", "web"), log=directory / "web-start.private.log")
        exposed = True
        with urllib.request.urlopen("http://localhost:8080", timeout=10) as response:
            html = response.read().decode()
        assets = re.findall(r'(?:src|href)="([^\"]+\.(?:js|css))"', html)
        if len(assets) < 2:
            raise RuntimeError("Frontend assets missing")
        for asset in assets:
            with urllib.request.urlopen("http://localhost:8080" + asset, timeout=10) as response:
                content = response.read()
            if content != (web_context / "html" / asset.lstrip("/")).read_bytes():
                raise RuntimeError("Frontend asset mismatch")
        after = inspect(["saas_agent-" + s + "-1" for s in SERVICES])
        for old, new in zip(before, after, strict=True):
            if environment(old) != environment(new):
                raise RuntimeError("Runtime environment changed")
        if {v["Config"]["Image"] for v in after[:-1]} != {api_image}:
            raise RuntimeError("Backend image versions differ")
        report = {"status": "deployed", "commit": commit, "schema_revision": REVISION,
            "api_image": api_image, "web_image": web_image, "ready": ready,
            "worker_nodes": ping.count("pong"), "frontend_assets": assets,
            "runtime_configuration_preserved": True, "postgres_checks": "passed",
            "counts_before": original, "counts_after": counts(),
            "backup_sha256": hashlib.sha256(backup.read_bytes()).hexdigest()}
        (directory / "deployment-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        active = ROOT / ".data/runtime/active-release.json"
        metadata = json.loads(active.read_text(encoding="utf-8")) if active.exists() else {}
        metadata.update(release_file=str(release), rollback_file=str(restore), api_image=api_image,
            web_image=web_image, release_commit=commit, web_commit=commit, backup_dir=str(directory),
            previous_release_file=str(previous), verified_at=datetime.now(UTC).isoformat())
        active.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
        emit("deployed", url="http://localhost:8080", report=str(directory / "deployment-report.json"))
    except BaseException:
        if stopped and not exposed:
            for service in SERVICES[:-1]:
                logs = __import__("subprocess").run(["docker", "logs", "saas_agent-" + service + "-1"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace")
                (directory / (service + "-failed.private.log")).write_text(logs.stdout + logs.stderr, encoding="utf-8")
            emit("restoring_previous_application")
            run(compose(release, "stop", "-t", "60", *SERVICES), log=directory / "failed-stop.private.log")
            if migrated:
                maintenance(database, "python", "-m", "alembic", "downgrade", previous_revision)
            run(compose(restore, "up", "-d", "--no-deps", "--no-build", *SERVICES), log=directory / "rollback.private.log")
        raise


if __name__ == "__main__":
    with application_release_lock():
        main()
