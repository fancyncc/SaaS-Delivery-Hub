from uuid import uuid4

from backend.tests.test_api import project_body


def headers(key=None):
    return {"Idempotency-Key": key or str(uuid4())}


async def create(client, text=None):
    body = {**project_body(), "name": "客服项目规划", "departments": ["客服部"], "migration_scope": "无需迁移",
        "requirements_text": text or "为客服部门制定具体实施计划，任务状态为待办、进行中、审核中、完成，启用到期提醒，由项目人员实施并核对。",
        "acceptance_criteria": "状态顺序、提醒配置及使用说明一致，由项目人员核对实际成果。"}
    response = await client.post("/api/projects", headers=headers(), json=body)
    assert response.status_code == 200, response.text
    return response.json()["data"]
