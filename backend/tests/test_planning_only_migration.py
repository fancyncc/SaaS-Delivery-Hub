import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import MetaData, Table, create_engine, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.main import app
from backend.models import (
    AgentRun,
    Approval,
    Project,
    ProjectArtifact,
    Tenant,
    User,
    WorkflowOutbox,
)
from backend.permissions import GRANTABLE_CAPABILITIES, PERMISSION_META

ROOT = Path(__file__).resolve().parents[2]


def migrate(path, revision, action="upgrade"):
    result = subprocess.run([sys.executable, "-m", "alembic", action, revision], cwd=ROOT,
        env={**os.environ, "SAAS_ENV_FILE": str(ROOT / "backend/resources/config/rag.mock.env.example"),
             "DATABASE_URL": f"sqlite+aiosqlite:///{path.as_posix()}", "MIGRATION_DATABASE_URL": ""},
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-4000:]


def test_only_planning_endpoints_modules_and_capabilities_remain():
    paths = app.openapi()["paths"]
    assert "/api/projects/{project_id}/planning-runs" in paths
    assert not any(path.startswith(("/api/simple-runs", "/api/imports")) for path in paths)
    for path in ("/api/projects/{project_id}/runs", "/api/projects/{project_id}/simple-runs",
        "/api/runs/{run_id}/configuration", "/api/runs/{run_id}/resume", "/api/runs/{run_id}/actions",
        "/api/projects/{project_id}/delivery", "/api/projects/{project_id}/go-live-report", "/api/approvals/{approval_id}/decision"):
        assert path not in paths
    for filename in ("agent_loop.py", "workflow.py", "workflow_definition.py", "delivery.py", "delivery_routes.py", "imports.py", "memory.py", "agent_lessons.py"):
        assert not (ROOT / "backend" / filename).exists()
    assert not list((ROOT / "backend/simple_implementation").glob("*.py"))
    assert not any(code.startswith(("import.", "acceptance.")) for code in PERMISSION_META)
    assert not any(code.startswith(("import.", "acceptance.")) for code in GRANTABLE_CAPABILITIES)


def test_upgrade_archives_old_work_without_deleting_data_or_reactivating_it(tmp_path):
    path = tmp_path / "planning-upgrade.db"
    migrate(path, "0035_simple_implementation")
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    with engine.begin() as connection:
        # Emulate an installation predating the planning-only insert guard.
        connection.exec_driver_sql("DROP TRIGGER IF EXISTS agent_run_planning_only")
    with Session(engine) as session:
        tenant = session.scalar(select(Tenant).limit(1))
        user = User(email="migration@example.com", display_name="迁移验证", password_hash="not-a-login-hash")
        session.add(user)
        session.flush()
        project = Project(tenant_id=tenant.id, name="旧项目存档", customer_name="测试客户", requirements_text="历史需求", created_by=user.id)
        current_project = Project(tenant_id=tenant.id, name="当前规划项目", customer_name="测试客户", requirements_text="当前需求", created_by=user.id)
        session.add_all([project, current_project])
        session.flush()
        old = AgentRun(tenant_id=tenant.id, project_id=project.id, run_number=1, workflow_kind="standard",
            started_by=user.id, trace_id="old", status="waiting_approval", state={"historical": True})
        current = AgentRun(tenant_id=tenant.id, project_id=current_project.id, run_number=1,
            started_by=user.id, trace_id="current", status="running", state={"planning": {"phase": "analyze"}})
        session.add_all([old, current])
        session.flush()
        approval = Approval(tenant_id=tenant.id, run_id=old.id, kind="configuration", requested_by=user.id)
        event = WorkflowOutbox(tenant_id=tenant.id, run_id=old.id, run_version=1, actor_id=user.id)
        artifact = ProjectArtifact(tenant_id=tenant.id, project_id=project.id, run_id=old.id, kind="archive",
            title="原始交付物", version=1, checksum="historical-checksum", content="原始历史内容")
        session.add_all([approval, event, artifact])
        session.flush()
        archive = Table("import_jobs", MetaData(), autoload_with=engine, resolve_fks=False)
        session.execute(archive.insert().values(id=str(uuid4()), tenant_id=tenant.id, project_id=project.id,
            run_id=old.id, status="done", source_hash="historical", csv_text="historical input", validation={}, result={}, created_at=datetime.now(UTC)))
        session.commit()
        identifiers = old.id, current.id, approval.id, event.id, artifact.id
    migrate(path, "0045_qwen3_vectors")
    with Session(engine) as session:
        old, current, approval, event, artifact = [session.get(model, identifier) for model, identifier in zip(
            (AgentRun, AgentRun, Approval, WorkflowOutbox, ProjectArtifact), identifiers, strict=True)]
        assert old.status == "cancelled" and old.workflow_kind == "standard" and old.state == {"historical": True}
        # 0038 stops pre-guard planning executions whose usage is unknown.
        assert current.status == "blocked"
        assert current.state == {"planning": {"phase": "analyze"}}
        assert approval.status == "cancelled" and event.processed
        assert artifact.content == "原始历史内容"
        assert session.scalar(text("SELECT count(*) FROM import_jobs")) == 1
        with pytest.raises(IntegrityError):
            session.add(AgentRun(tenant_id=old.tenant_id, project_id=old.project_id, run_number=2,
                workflow_kind="standard", trace_id="forbidden"))
            session.flush()
        session.rollback()
    migrate(path, "0035_simple_implementation", "downgrade")
    with Session(engine) as session:
        assert session.get(AgentRun, identifiers[0]).status == "cancelled"
    migrate(path, "0045_qwen3_vectors")
    assert "agent_runs" in inspect(engine).get_table_names()
    engine.dispose()
