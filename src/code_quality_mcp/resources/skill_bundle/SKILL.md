---
name: code-quality
description: 用于 Python 代码质量与密钥扫描、中文注释与 Docstring 检查撰写（D001-D007）、五模式架构评审（review/gate/scout/rereview/audit）、功能菜单（help）及插件热升级、回滚、清理与卸载。
---

# Code Quality MCP 统一技能工作流

本技能连接本地离线的 `code-quality` MCP 服务（双静态引擎：官方 Sonar SLOOP `sonar-python` + `sonar-text` 与内置《Python 注释与 Docstring 规范》AST 引擎 `D001~D007`）。

## 1. 意图路由表（按需读取分册，避免无关上下文消耗）

| 任务场景 | 应执行动作 | 是否读取分册 |
| --- | --- | --- |
| 用户仅唤起本技能、输入 `help` / `菜单` / `怎么用`，或意图不明确 | 直接按下方「第 2 节：`help` 交互式功能菜单」执行 | 否 |
| 日常代码质量扫描、排查修复规则告警、Python 改码后收尾自检 | 直接按下方「第 3 节：日常扫描与根因修复规程」执行 | 否 |
| 检查注释合规性、编写或重构 Python 中文注释与 Docstring | 先阅读 [python-docstring-spec.md](./references/python-docstring-spec.md)，再运行静态校验 | 是 |
| 执行 Python 架构代码评审（`review` / `gate` / `scout` / `rereview` / `audit`） | 先调 `code_quality_prepare_arch_review`，再阅读 [python-arch-review.md](./references/python-arch-review.md) | 是 |
| 提交/合并前综合严格复审（用户要求“用 `code-quality` 严格复审/过门禁”） | **双审必做**：同时阅读并执行 [python-arch-review.md](./references/python-arch-review.md) 架构审查与 [python-docstring-spec.md](./references/python-docstring-spec.md) 注释稳定语义审查 | 是（两册均读） |
| 查看状态、体检、升级插件/本体、回滚、清理缓存、卸载服务 | 阅读 [ops-lifecycle.md](./references/ops-lifecycle.md) 并按安全步骤执行 CLI | 是 |

## 2. `help` 交互式功能菜单（零记忆点菜模式）

当用户输入 `/code-quality`、`/code-quality help`、`$code-quality help`、`code-quality help` 或询问本技能用法时，**不要直接运行耗时扫描**：先调用一次轻量 `code_quality_status` 获取当前版本信息，然后按以下格式清晰展示菜单并等待用户回复编号（支持组合指令，如 `先 6 再 2`）：

### Code Quality 当前状态与功能菜单
- **运行状态**：`v<version>` | `sonar-python <ver>` | `sonar-text <ver>` | `docstring D001~D007`

可直接回复**编号**（支持组合，例如回复 `先 6 再 2`）或补充具体文件路径：

1. **检查当前 Git 改动**：扫描未提交改动与新建文件的 Sonar + 中文注释规范问题
2. **全仓代码质量扫描**：分批扫描整个项目，汇总高严重度问题与高频规则
3. **中文注释专项检查**：对照《Python 注释与 Docstring 规范》检查或补写注释
4. **常规/门禁架构审查**：默认 `review`，也可回复 `4 gate`（合并门禁）或 `4 scout`（改前探路）
5. **复审与完整性验收**：回复 `5 rereview`（修复后闭环复审）或 `5 audit`（完整性验收矩阵）
6. **升级 Sonar 插件**：检查 Maven Central 官方最新插件并安全热升级（免重启客户端）
7. **全链路体检 / 清理缓存**：回复 `7 doctor`（真机冒烟体检）或 `7 clean`（清理缓存与旧备份）
8. **回滚或安全卸载**：回退上一版插件，或经二次确认后从本机无痕卸载

## 3. 日常扫描与根因修复规程

1. **精准选择扫描入口**：
   - 检查当前未提交改动或分支增量：优先调用 `code_quality_analyze_git_changes(project_root=...)`。
   - 检查指定文件（1~200 个）：调用 `code_quality_analyze_files(file_paths=[...], project_root=...)`。
   - 摸底整个仓库质量：调用 `code_quality_analyze_project(project_root=...)`，优先处理 `summary` 中高严重度与高频规则。
2. **从源头修复问题（严禁掩盖）**：
   - 遇到不熟悉的 `python:Sxxxx`、`secrets:Sxxxx` 或 `docstring:D00x` 规则时，先调用 `code_quality_explain_rule(rule_key=...)` 查看离线原理与正反示例。
   - 处理认知复杂度（`python:S3776`）或多路径问题时，直接利用返回项中的 `flows` 定位高嵌套行进行函数拆解与提前返回重构。
   - 未经用户明确许可，**严禁通过随意添加 `# NOSONAR` 或 `# noqa` 掩盖真实代码缺陷**。
3. **Python 编码交付门禁**：
   - 完成非琐碎的 Python 代码修改准备向用户交付前，主动调用一次 `code_quality_analyze_git_changes` 自检，确认本次改动未引入 Bug、硬编码密钥或 `D001~D007` 注释违规。

## 4. 注释规范检查与架构审查要点

- **中文注释与 Docstring 闭环（严禁以 `auto` 模式 `docstring=0` 代替语义审查）**：`D001~D007` 仅校验 AST 硬格式；凡涉及严格复审或注释核查，必须阅读 [python-docstring-spec.md](./references/python-docstring-spec.md)，运行 `backend_mode="docstring"` 并逐文件人工核查：清零设计稿阶段/档位代号与开发动作词、删除装饰性分隔墙、为必要静态抑制补齐客观原因注释，并补全有状态类并发/事务契约及 Web/CLI/MCP 对外入口参数与异常边界。
- **架构评审只读铁律**：调用 `code_quality_prepare_arch_review(project_root=..., mode=...)` 获取确定性 Git 范围、AST 上游消费者图谱、风险位点与 Sonar 架构问题后，严格遵循 [python-arch-review.md](./references/python-arch-review.md) 保持**只读审查**（除非用户明确要求“修复并复审”）。
