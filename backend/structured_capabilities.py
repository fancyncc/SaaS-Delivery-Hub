"""Static, semantically scoped read capabilities. No dynamic imports or generated SQL."""
import re
from types import MappingProxyType

from backend.retrieval_contracts import Contract, TaskTime


class StructuredCapability(Contract):
    capability_id: str
    entity_type: str
    attribute: str
    semantic_definition: str
    reader_id: str = "authorized_runtime"
    runtime_fields: tuple[str, ...]
    operations: tuple[str, ...] = ("read", "list")
    temporal_modes: tuple[str, ...] = ("current",)
    null_policy: str = "report_unrecorded"
    fallback_policy: str = "no_fact_substitution"

    def supports(self, operation: str, temporal: TaskTime) -> bool:
        return operation in self.operations and temporal.mode in self.temporal_modes


def _cap(entity, attribute, meaning, fields=None, operations=("read", "list")):
    return StructuredCapability(capability_id=f"{entity}.{attribute}", entity_type=entity,
        attribute=attribute, semantic_definition=meaning, runtime_fields=fields or (attribute,), operations=operations)


_caps = [
    _cap("project", "status", "项目当前登记的生命周期状态；不代表计划已实际实施"),
    _cap("project", "owner", "项目当前登记的负责人"),
    _cap("project", "project_count", "完整授权范围内匹配的项目数", operations=("count", "list")),
    _cap("project", "approvals", "当前授权计划编制运行的审批事项"),
    _cap("platform", "identity", "当前账号身份和授权信息"),
    _cap("task", "tasks", "完整授权范围内匹配的任务统计及有界详情", operations=("read", "count", "list")),
    _cap("task", "blocking_reason", "任务当前明确登记的阻塞原因", fields=("tasks", "blocking_reason"), operations=("read", "explain")),
    _cap("task", "status", "任务当前登记的状态", fields=("tasks",)),
    _cap("task", "owner", "任务当前登记的负责人，未分配时为空", fields=("tasks",)),
    _cap("task", "deadline", "任务当前登记的截止日期", fields=("tasks",)),
]
for _field, _meaning in {
    "target_go_live_date": "项目资料登记的目标上线日期，不是实际上线日期",
    "customer_contact": "项目资料登记的客户联系人",
    "contact_email": "项目资料登记的联系邮箱",
    "contact_phone": "项目资料登记的联系电话",
    "consultant_name": "项目资料登记的实施顾问",
    "employee_count": "项目资料登记的员工人数，不是已导入成员数",
    "departments": "项目资料登记的涉及部门",
    "industry": "项目资料登记的所属行业",
}.items():
    _caps.append(_cap("project", _field, _meaning))

REGISTRY = MappingProxyType({c.capability_id: c for c in _caps})


def get_capability(identifier):
    return REGISTRY.get(identifier)


def match_capability(entity_type, attribute, operation, temporal):
    cap = REGISTRY.get(f"{entity_type}.{attribute}")
    return cap if cap and cap.supports(operation, temporal) else None


def capability_operation(task, cap):
    if cap.attribute in {"tasks", "project_count"}:
        return task.operation
    return "explain" if cap.attribute == "blocking_reason" else "read"


def field_is_value_query(query, field):
    """Field mentions in definitions/rules do not request the stored field value."""
    if re.search(r"定义|含义|意思|职责|分工|规则|规范|制度|政策|要求|应该|如何|怎么|\b(?:definition|meaning)\b", query, re.I):
        return False
    if re.search(r"为什么|为何|原因|\bwhy\b", query, re.I):
        return field == "blocking_reason"
    return True
