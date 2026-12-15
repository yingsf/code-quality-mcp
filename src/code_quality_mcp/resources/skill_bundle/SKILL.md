---
name: code-quality
description: 检查 Python 代码质量、密钥和中文注释，执行架构审查、严格复审或管理本地 code-quality 服务。纯文档润色不触发。
---

# Python 质量检查与评审

## 帮助和操作选择

仅输入技能名、询问用法或请求帮助时，只调用一次 `code_quality_status`，展示服务、Sonar Python、Sonar Text 版本和 Docstring D001–D007 状态。无法取得的结果标为未验证。展示以下编号菜单，支持组合选择，不开始扫描或操作服务。

1. 检查当前 Git 改动与新文件。
2. 全仓质量扫描。
3. 检查或撰写中文注释与 Docstring。
4. 架构审查，可选 review、gate、scout。
5. 修复复审或完整性验收，可选 rereview、audit。
6. 检查和升级 Sonar 插件。
7. 全链路体检或清理缓存。
8. 回滚插件或安全卸载。

明确请求状态、体检、升级、清理、回滚或卸载时查 [运维分册](references/ops-lifecycle.md) 的对应章节。仅检查时不执行变更。

## 日常扫描和修复

- 当前改动或分支增量使用 `code_quality_analyze_git_changes`。指定 1–200 个文件使用 `code_quality_analyze_files`。全仓使用 `code_quality_analyze_project`，优先看高严重度和高频问题。
- 遇到陌生规则先用 `code_quality_explain_rule` 核对原理和示例。分析复杂度或多路径问题时结合 `flows` 定位根因。未获明确许可不得添加抑制注释。
- 非琐碎 Python 改动交付前先运行一次增量检查，核对实际返回的 Sonar 和 Docstring 两项后端。仅补查缺失或失败的后端，修复后复查受影响范围。报告未运行项，不能把单项零告警当作全部通过。

## 架构与注释

架构评审先调用 `code_quality_prepare_arch_review` 锁定范围，再读 [架构分册](references/python-arch-review.md)。按用户指定模式执行。常规审查用 review，改前探路用 scout，合并门禁用 gate，有前次问题清单的修复复审用 rereview，完整性验收用 audit。只读评审不改文件。明确要求修复并复审时按授权范围修复后再复核。

**严格复审必须双审。** 若未指定模式且没有前次问题清单，按 gate 执行。完成架构审查和下述注释检查，逐项记录证据，静态扫描不能代替语义复核。

检查或撰写注释先读 [注释分册](references/python-docstring-spec.md)。注释专项和严格复审单独运行 `backend_mode="docstring"`，并逐文件核对注释与实际行为，检查设计阶段代号、开发历史、装饰分隔、抑制原因、有状态类的并发与事务约束，以及 Web、CLI、MCP 入口的参数和异常边界。
