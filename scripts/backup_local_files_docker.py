"""Pair pg_dump with immutable originals under the application's Linux backup gate.

Run on the Docker host. The maintenance env file must contain an owner/BYPASSRLS
DATABASE_URL and DOCUMENT_STORAGE_ROOT=/data/files, with the correct storage ID.
Secrets remain in the env file and are never emitted in command output.
"""

import argparse
import json
import subprocess
import sys
from pathlib import Path

HOLDER = r'''
import json, shutil, sys
from pathlib import Path
from sqlalchemy.engine import make_url
from backend.config import get_settings
from backend.file_admin import file_digest, manifest, run
from backend.file_storage import storage

destination=Path('/backup')
with storage().gate(exclusive=True):
    report=run(manifest())
    print(json.dumps({'event':'locked','database':make_url(get_settings().database_url).database}),flush=True)
    if sys.stdin.readline().strip()!='DUMP_COMPLETE':
        raise RuntimeError('Database backup did not complete')
    report['database_sha256']=file_digest(destination/'database.dump')
    for item in report['files']:
        target=destination/'originals'/item['key']
        target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(storage().path(item['key']),target)
        if target.stat().st_size!=item['size'] or file_digest(target)!=item['checksum']:
            raise RuntimeError('Original backup integrity check failed')
    (destination/'manifest.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({'event':'complete','files':len(report['files'])}),flush=True)
'''

RESTORER = r'''
import hashlib,json,sys
from pathlib import Path
from sqlalchemy.engine import make_url
from backend.config import get_settings
from backend.file_admin import empty_database,file_digest,manifest,run
from backend.file_storage import LocalStorage,storage

backup=Path('/backup')
report=json.loads((backup/'manifest.json').read_text(encoding='utf-8'))
if report.get('format')!=1 or report['storage_id']!=get_settings().document_storage_id:
    raise RuntimeError('Backup format or storage identity mismatch')
if file_digest(backup/'database.dump')!=report.get('database_sha256'):
    raise RuntimeError('Database archive checksum mismatch')
LocalStorage().initialize()
with storage().gate(exclusive=True):
    if not run(empty_database()) or (storage().root/'tenants').exists():
        raise RuntimeError('Restore requires an empty database and original storage')
    for item in report['files']:
        source=(backup/'originals'/item['key']).resolve()
        storage().path(item['key'])
        if not source.is_relative_to((backup/'originals').resolve()):
            raise RuntimeError('Invalid original path')
        raw=source.read_bytes()
        if len(raw)!=item['size'] or hashlib.sha256(raw).hexdigest()!=item['checksum']:
            raise RuntimeError('Original checksum mismatch')
        storage().publish(item['key'],raw)
    print(json.dumps({'event':'restore_ready','database':make_url(get_settings().database_url).database}),flush=True)
    if sys.stdin.readline().strip()!='RESTORE_COMPLETE':
        raise RuntimeError('Database restore did not complete')
    verified=run(manifest())
    if sorted(verified['files'],key=lambda r:r['id'])!=sorted(report['files'],key=lambda r:r['id']):
        raise RuntimeError('Restored metadata differs from backup')
    print(json.dumps({'event':'complete','files':len(report['files'])}),flush=True)
'''


def backup(*, image, maintenance_env_file, data_root, directory, database,
           postgres_container, postgres_user="saas", network="saas_agent_default"):
    root = Path(data_root).resolve(strict=True)
    destination = Path(directory).absolute()
    if destination.exists() or destination.resolve().is_relative_to(root):
        raise ValueError("Use a new backup directory outside the original storage root")
    environment = Path(maintenance_env_file).resolve(strict=True)
    destination.mkdir(parents=True, mode=0o700)
    command = ["docker", "run", "--rm", "-i", "--network", network,
        "--env-file", str(environment), "-v", f"{root}:/data/files",
        "-v", f"{destination}:/backup", image, "python", "-u", "-c", HOLDER]
    with (destination / "maintenance.log").open("w", encoding="utf-8") as errors:
        holder = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=errors, text=True, encoding="utf-8")
        try:
            message = json.loads(holder.stdout.readline())
            if message != {"event": "locked", "database": database}:
                raise RuntimeError("Maintenance connection does not match the backup database")
            with (destination / "database.dump").open("xb") as dump:
                subprocess.run(["docker", "exec", postgres_container, "pg_dump", "-U", postgres_user,
                    "-d", database, "--format=custom", "--no-owner"], stdout=dump, check=True)
            holder.stdin.write("DUMP_COMPLETE\n")
            holder.stdin.flush()
            completed = json.loads(holder.stdout.readline())
            if completed.get("event") != "complete" or holder.wait(timeout=30) != 0:
                raise RuntimeError("Paired backup did not complete")
            return {"directory": str(destination), "files": completed["files"], "verified": True}
        finally:
            if holder.poll() is None:
                holder.stdin.close()
                try:
                    holder.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    holder.terminate()
                    holder.wait(timeout=10)


def restore(*, image, maintenance_env_file, data_root, directory, database,
            postgres_container, postgres_user="saas", network="saas_agent_default"):
    source = Path(directory).resolve(strict=True)
    root = Path(data_root).absolute()
    if root.resolve().is_relative_to(source) or source.is_relative_to(root.resolve()):
        raise ValueError("Restore storage and backup directory must be separate")
    root.mkdir(parents=True, exist_ok=True)
    environment = Path(maintenance_env_file).resolve(strict=True)
    command = ["docker", "run", "--rm", "-i", "--network", network,
        "--env-file", str(environment), "-v", f"{root}:/data/files",
        "-v", f"{source}:/backup:ro", image, "python", "-u", "-c", RESTORER]
    with (root / "restore.log").open("w", encoding="utf-8") as errors:
        holder = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=errors, text=True, encoding="utf-8")
        try:
            message = json.loads(holder.stdout.readline())
            if message != {"event": "restore_ready", "database": database}:
                raise RuntimeError("Restore target or backup verification failed")
            with (source / "database.dump").open("rb") as dump:
                subprocess.run(["docker", "exec", "-i", postgres_container, "pg_restore", "-U", postgres_user,
                    "-d", database, "--no-owner", "--no-acl", "--exit-on-error", "--single-transaction"], stdin=dump, check=True)
            holder.stdin.write("RESTORE_COMPLETE\n")
            holder.stdin.flush()
            completed = json.loads(holder.stdout.readline())
            if completed.get("event") != "complete" or holder.wait(timeout=30) != 0:
                raise RuntimeError("Restore verification did not complete")
            return {"restored_database": database, "files": completed["files"], "verified": True}
        finally:
            if holder.poll() is None:
                holder.stdin.close()
                try:
                    holder.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    holder.terminate()
                    holder.wait(timeout=10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("image", "maintenance-env-file", "data-root", "directory", "database", "postgres-container"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--postgres-user", default="saas")
    parser.add_argument("--network", default="saas_agent_default")
    parser.add_argument("--restore", action="store_true", help="Restore to an empty target database and storage")
    try:
        arguments = vars(parser.parse_args())
        operation = restore if arguments.pop("restore") else backup
        result = operation(**arguments)
    except (ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Backup failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()
