import uuid
from urllib.parse import parse_qs, urlparse

from httpx import ASGITransport, AsyncClient

from backend.main import app


def project_body():
    return {
        "name": "星河实施",
        "customer_name": "星河设计",
        "customer_contact": "林岚",
        "contact_email": "linlan@example.com",
        "employee_count": 80,
        "target_go_live_date": "2026-10-15",
        "departments": ["设计部", "市场部", "财务部"],
        "requirements_text": "成员部门角色权限，CSV导入，项目模板状态流程，上线前完成管理员和成员培训。",
        "migration_scope": "导入 80 名成员。",
        "acceptance_criteria": "成员导入完成且权限抽查通过。",
    }


async def project(client):
    response = await client.post(
        "/api/projects",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json=project_body(),
    )
    assert response.status_code == 200
    return response.json()["data"]


async def role_client(client, project_id: str, role: str, email: str) -> AsyncClient:
    tenant_id = (await client.get("/api/auth/me")).json()["data"]["tenant_id"]
    invited = await client.post(
        "/api/company/invitations",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={"email": email, "company_role": "tenant_member", "tenant_id": tenant_id},
    )
    token = parse_qs(urlparse(invited.json()["data"]["invitation_url"]).query)["token"][0]
    member = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    accepted = await member.post(
        f"/api/auth/invitations/{token}/accept",
        json={"display_name": role, "password": "RoleMember123"},
    )
    assert accepted.status_code == 200
    member.headers["X-CSRF-Token"] = member.cookies.get("saas_csrf")
    member_id = (await member.get("/api/auth/me")).json()["data"]["id"]
    assigned = await client.post(
        f"/api/projects/{project_id}/members",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={"user_id": member_id, "primary_role_code": role},
    )
    assert assigned.status_code == 200
    return member


async def test_project_idempotency(client):
    key = str(uuid.uuid4())
    body = project_body()
    first = await client.post("/api/projects", headers={"Idempotency-Key": key}, json=body)
    second = await client.post("/api/projects", headers={"Idempotency-Key": key}, json=body)
    assert first.json()["data"]["id"] == second.json()["data"]["id"]








async def test_write_requires_idempotency_key(client):
    response = await client.post("/api/projects", json=project_body())
    assert response.status_code == 400


async def test_csrf_failure_returns_json_403_instead_of_server_error(client):
    csrf_token = client.headers.pop("X-CSRF-Token")
    try:
        response = await client.post(
            "/api/projects",
            headers={"Idempotency-Key": str(uuid.uuid4())},
            json=project_body(),
        )
    finally:
        client.headers["X-CSRF-Token"] = csrf_token
    assert response.status_code == 403
    assert response.json() == {"detail": "CSRF 校验失败"}






async def test_requirements_cannot_be_only_whitespace(client):
    body = project_body()
    body["requirements_text"] = " " * 20
    response = await client.post(
        "/api/projects",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json=body,
    )
    assert response.status_code == 422
