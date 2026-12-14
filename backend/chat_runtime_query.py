"""Conservative live-field routing shared by chat and the read-only dispatcher."""
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class RuntimeQuery:
    fields: frozenset[str]
    direct: bool


def project_codes(text):
    return set(re.findall(r"(?<![a-z0-9_-])[a-z]+-\d+(?![a-z0-9_-])", text.casefold()))


def references_project(query, identifier, name):
    text = query.casefold()
    for value in (identifier, name, name.split("｜")[0].strip()):
        token = value.casefold()
        if not token:
            continue
        if re.fullmatch(r"[a-z0-9_-]+", token):
            if re.search(r"(?<![a-z0-9_-])" + re.escape(token) + r"(?![a-z0-9_-])", text):
                return True
        elif token in text:
            return True
    return False


def runtime_query(query: str) -> RuntimeQuery:
    text = query.casefold()
    fields = set()
    if re.search(r"进度|状态|卡在|卡住|进行到|完成了吗|配置好|待办", text):
        fields.add("status")
    if re.search(r"我是谁|我有|我能|我是什么|权限|我的角色", text):
        fields.add("identity")
    if re.search(r"谁负责|由谁|负责人|责任人|谁在负责", text):
        fields.add("owner")
    if re.search(r"上线.*(?:日期|时间|哪天|何时|什么时候)|(?:哪天|何时|什么时候).*上线|目标上线", text):
        fields.add("target_go_live_date")
    if re.search(r"任务|逾期|截止|到期", text):
        fields.add("tasks")
    if re.search(r"待审批|待确认|待审核|谁审批|审批人", text):
        fields.add("approvals")
    if re.search(r"多少.{0,2}项目|几个项目|项目数量|项目总数|项目列表|哪些项目|有哪些项目|项目有哪些", text):
        fields.add("project_count")
    for field, pattern in {
        "customer_contact": r"联系人",
        "contact_email": r"联系邮箱|联系邮件",
        "contact_phone": r"联系电话|联系手机",
        "consultant_name": r"实施顾问|顾问是谁",
        "employee_count": r"员工人数|员工数量|成员规模",
        "departments": r"涉及部门|哪些部门|部门列表",
        "industry": r"所属行业|什么行业",
    }.items():
        if re.search(pattern, text):
            fields.add(field)
    # A mixed question must still retrieve its documentary/historical evidence.
    documentary = re.search(
        r"为什么|原因|如何|怎么|怎么办|规范|文档|资料|历史|以前|过去|版本|旧版|(?<![a-z0-9])v\d+(?![a-z0-9])|\d{4}[-年/]\d{1,2}|方案|建议|规则|制度|应该|"
        r"步骤|流程|区别|支持|功能|接口|参数|api|总结|解释|验收标准|迁移范围|职责|分工|风险|要求|"
        r"约束|条款|内容|评估|对比|是否合理|合理吗|政策|介绍", text)
    context = re.search(r"项目|任务|上线|我|当前|现在|逾期|截止|到期|审批|确认|xl-|联系人|联系邮箱|联系电话|实施顾问|员工人数|涉及部门|所属行业", text)
    # Relative follow-ups still need reference resolution before choosing a route.
    unresolved = re.search(r"那个|这些|那些|它|他们|继续", text)
    task_field = "tasks" not in fields or re.search(
        r"谁|负责人|责任人|截止|到期|逾期|状态|进度|几项|几个|多少|数量|总数|哪些|列表|列出|"
        r"我的任务|我负责|分配给我|待办|待审|已完成|未开始|进行中", text)
    return RuntimeQuery(frozenset(fields), bool(fields and context and task_field and not documentary and not unresolved))


def task_filters(query):
    """Literal filters only; no generated SQL and no inferred task identifier."""
    text = query.casefold()
    status = next((value for pattern, value in (
        (r"待审核|待审批|待复核|待验收", "pending_review"),
        (r"退回|待修改", "changes_requested"),
        (r"未开始|未启动|待开始", "todo"),
        (r"进行中|正在进行", "in_progress"),
        (r"已完成|做完", "done"),
        (r"阻塞|卡住", "blocked"),
    ) if re.search(pattern, text)), None)
    title = re.search(r"[“\"「](.+?)[”\"」]", query)
    if not title:
        title = re.search(r"(?:^|[，。；\n])\s*(?:请问)?(.{1,80}?任务)(?:由谁|谁负责|的负责人|的截止|截止|什么时候|何时)", query)
    return {"status": status, "overdue": "逾期" in text,
        "mine": bool(re.search(r"我的(?:逾期|待办|待审核|已完成|未完成|进行中)?任务|我负责|分配给我", text)),
        "count_only": bool(re.search(r"多少|几项|几个|数量|总数", text)
            and not re.search(r"哪些|列出|明细|详情|负责人|截止日期", text)),
        "title": title[1].strip() if title and title[1].strip() not in {"这个任务", "项目任务", "任务"} else None}
