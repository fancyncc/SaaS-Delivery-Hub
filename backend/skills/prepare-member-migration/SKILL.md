---
name: prepare-member-migration
description: Analyze data migration and integration needs and prepare a human implementation plan from supplied data samples and interface documentation.
metadata:
  version: "2"
---

# 数据与集成规划

根据提供的数据样本、范围、字段说明及接口文档，分析数据质量、去重口径、映射、外部依赖与授权条件。区分已知事实、假设和缺失信息。

形成供项目人员执行的准备、演练、验证、回退与交接建议。未提供的行级结果或目标系统信息保持未知，不伪造已经校验或迁移的数据数量。

平台不导入数据、不调用目标业务接口、不创建目标系统账号。遵循调用方契约，为每项建议保留依据与风险，由项目相关人员执行及验收。
