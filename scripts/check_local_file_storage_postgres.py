"""Check file RLS/FKs in a migrated disposable database; all probes roll back.

Set FILE_STORAGE_TEST_DATABASE_URL to an owner URL whose database name starts
with saas_local_files_. This script never accepts the live application database.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from backend.file_models import FileRecord, FileVersion
from backend.models import uid


def main():
    url = make_url(os.environ["FILE_STORAGE_TEST_DATABASE_URL"])
    if not url.database or not url.database.startswith("saas_local_files_"):
        raise RuntimeError("Only a disposable saas_local_files_* database is allowed")
    engine = create_engine(url.set(drivername="postgresql+psycopg"))
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            try:
                connection.execute(text("GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO saas_app"))
                tenant = connection.execute(select(FileRecord.tenant_id).limit(1)).scalar_one()
                expected = connection.execute(text("SELECT coalesce(sum(file_size),0) FROM file_versions WHERE tenant_id=:tenant"), {"tenant": tenant}).scalar_one()
                file_id, version_id = uid(), uid()
                connection.execute(FileRecord.__table__.insert().values(id=file_id, tenant_id=tenant,
                    scope_kind="conversation", conversation_id="private-probe", owner_id="owner-probe",
                    origin_id="probe-attachment", display_name="private probe"))
                connection.execute(FileVersion.__table__.insert().values(id=version_id, tenant_id=tenant,
                    file_id=file_id, version=1, original_name="private.txt", storage_id="probe",
                    storage_key=version_id, checksum="0" * 64, file_size=123, uploaded_by="owner-probe"))
                connection.execute(text("SET LOCAL ROLE saas_app"))
                for key, value in (("app.current_tenant_id", tenant), ("app.current_user_id", "other-user"),
                                   ("app.current_company_role", "company_admin")):
                    connection.execute(text("SELECT set_config(:key,:value,true)"), {"key": key, "value": value})
                assert connection.execute(select(FileRecord.id).where(FileRecord.id == file_id)).first() is None
                assert connection.execute(select(FileVersion.id).where(FileVersion.id == version_id)).first() is None
                assert connection.execute(text("SELECT public.file_storage_used_bytes(:tenant)"), {"tenant": tenant}).scalar_one() == expected + 123
                assert connection.execute(text("SELECT public.file_storage_used_bytes('other-tenant')")).scalar_one() == 0
                connection.execute(text("SELECT set_config('app.current_user_id','owner-probe',true)"))
                assert connection.execute(select(FileVersion.id).where(FileVersion.id == version_id)).scalar_one() == version_id
                connection.execute(text("SELECT set_config('app.current_user_id','',true)"))
                assert connection.execute(select(FileVersion.id).where(FileVersion.id == version_id)).scalar_one() == version_id
                connection.execute(text("SELECT set_config('app.current_tenant_id','other-tenant',true)"))
                assert not connection.execute(select(FileVersion.id)).first()
                connection.execute(text("RESET ROLE"))
                other_tenant = connection.execute(text("SELECT id FROM customer_tenants WHERE id<>:tenant LIMIT 1"), {"tenant": tenant}).scalar_one()
                # Cross-tenant compound references fail even for a database owner.
                try:
                    with connection.begin_nested():
                        connection.execute(FileVersion.__table__.insert().values(tenant_id=other_tenant,
                            file_id=file_id, version=2, original_name="invalid", storage_id="probe",
                            storage_key=uid(), checksum="0" * 64, file_size=1, uploaded_by="probe"))
                except IntegrityError:
                    pass
                else:
                    raise AssertionError("Cross-tenant file/version reference accepted")
                project = connection.execute(text("SELECT id,tenant_id FROM implementation_projects WHERE deleted_at IS NULL LIMIT 1")).one()
                partner_tenant = connection.execute(text("SELECT id FROM customer_tenants WHERE id<>:tenant LIMIT 1"), {"tenant": project.tenant_id}).scalar_one()
                shared_file, shared_version = uid(), uid()
                connection.execute(FileRecord.__table__.insert().values(id=shared_file, tenant_id=partner_tenant,
                    scope_kind="knowledge", project_id=project.id, origin_id="project-probe", display_name="shared"))
                connection.execute(FileVersion.__table__.insert().values(id=shared_version, tenant_id=partner_tenant,
                    file_id=shared_file, version=1, original_name="shared.txt", storage_id="probe",
                    storage_key=shared_version, checksum="0" * 64, file_size=1, uploaded_by="probe"))
                connection.execute(text("SET LOCAL ROLE saas_app"))
                connection.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {"tenant": project.tenant_id})
                connection.execute(text("SELECT set_config('app.current_user_id','project-owner-probe',true)"))
                assert connection.execute(select(FileVersion.id).where(FileVersion.id == shared_version)).scalar_one() == shared_version
                connection.execute(text("SELECT set_config('app.current_tenant_id','unrelated-tenant',true)"))
                assert not connection.execute(select(FileVersion.id).where(FileVersion.id == shared_version)).first()
                print("PASS: tenant/private RLS, worker access, project collaboration, quota, compound FK")
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
