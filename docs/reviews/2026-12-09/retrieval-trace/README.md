# Retrieval Trace 交付验证

功能与部署说明见 [检索轨迹文档](../../../retrieval-trace.md)。本目录记录本地验证材料，不代表生产环境灰度或真实模型质量验收。

| 范围 | 结果 |
| --- | --- |
| 扩展后端回归：检索策略、后处理、路由证据、结构上下文、来源生命周期、Chat、流式、引用重试、Qwen 协议 | 121 项通过 |
| 后续定向回归：Trace、策略、来源、路由 | 66 项通过 |
| 知识读取及 Chat/MCP 定向回归 | 41 项通过 |
| 最终 Trace 专项与枚举预算回归 | 25 项通过，见 `trace-tests.xml` |
| Ruff 全仓 | 通过 |
| Mypy 后端 | 197 个源文件通过 |
| 前端类型检查与生产构建 | 通过 |
| 浏览器固定响应验收 | 6 组检查通过，页面错误和控制台错误均为 0 |
| 30 次、120 候选合成基准 | P95 59.424 ms、约 385 KB、落盘失败率 0、全部选择结果一致 |

材料：

- [基准原始结果](benchmark.json)：包含预算门槛、Python/平台和适用边界。
- [浏览器验收结果](ui-report.json)：阶段、候选去向、定位、比较、导出、历史、重跑及响应式布局。
- [桌面截图](desktop.png)、[移动端截图](mobile.png)：生产前端构建，固定 API 响应。
- [冻结的 UI 示例导出](fixture-export.json)：演示字段和离线回放，不是企业真实数据。
- [最终专项 JUnit 报告](trace-tests.xml)。

复验：

```powershell
python -m pytest backend/tests/test_retrieval_trace.py backend/tests/test_retrieval_strategy.py::test_enumeration_repairs_only_target_list_and_rechecks_acl -q -W error::sqlalchemy.exc.SAWarning
python -m ruff check .
python -m mypy backend
npm --prefix frontend run typecheck
npm --prefix frontend run build
python -m scripts.verify_retrieval_trace_ui
python -m scripts.benchmark_retrieval_trace --samples 30 --candidates 120
python -m scripts.manage_retrieval_traces --replay docs/reviews/2026-12-09/retrieval-trace/fixture-export.json
```

两条既有策略测试原先仍要求最终证据携带候选诊断，并假设 1800 Token 能容纳 12 条枚举及新增 Span/引用开销；已用原始 HEAD 复测确认此前也失败。本次将诊断断言移到候选视图，并分别检查扫描完整性、上下文预算和授权撤销，保持原检查意图。

真实服务上线后仍需独立观测请求 P50/P95、共享存储延迟、体积、失败/不完整率及冻结业务题库质量。默认 Trace 开关、持久卷配置、Prometheus 指标、回退开关和过期清理命令已经提供；本地验证不修改运行环境或创建外部定时任务。
