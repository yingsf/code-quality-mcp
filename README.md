# Code Quality MCP

**Code Quality MCP** 是一个完全脱离 IDE、100% 本地离线运行的跨平台代码质量检查与 Python 架构审查 MCP（Model Context Protocol）服务。

它通过纯异步 JSON-RPC 2.0 协议直接驱动官方 **SonarLint Core（SLOOP）** 独立分析引擎（默认加载 `sonar-python` 与 `sonar-text` 双插件），并内置零外部依赖的 **Python 中文注释规范 AST 静态引擎** 与 **架构代码评审确定性预检器**，为 **Antigravity**、**Codex**、**Claude Code** 和 **ZCode** 提供毫秒级热分析与统一技能工作流。

---

## 核心特性

- **完全离线与隐私安全**：零端口监听、禁用遥测与云端连接，所有静态分析在本地进程管道内完成，源码永不离开本机。
- **零全局环境污染**：自动从 Maven Central 拉取并校验与当前硬件匹配的内置最小 JRE + SLOOP 引擎及分析插件，全部收拢于系统规范数据目录，无需全局安装 JDK 或任何 IDE，绝不在 `$HOME` 根目录生成隐藏点文件夹。
- **双确定性静态分析引擎**：
  - **Sonar SLOOP 引擎**：100% 覆盖官方 Python 语义分析、跨文件符号推导、认知复杂度（`python:S3776`）、`# NOSONAR` 抑制以及配置文件/脚本硬编码密钥检测（`secrets:*`）。
  - **Python 注释与 Docstring 引擎**：基于标准库 `ast` 与 `tokenize` 毫秒级检查 `docstring:D001~D007` 结构规范。
- **毫秒级全项目增量同步**：长驻会话懒启动（冷启动约 1.1s，热分析约 60ms），每次调用前基于 `(mtime_ns, size)` 快照与 `git ls-files` 自动同步跨文件修改及新建未跟踪模块，确保跨文件类型推导实时准确。
- **插件独立热升级与金丝雀回滚**：无需升级工具代码即可随时通过 `runtime update` 同步官方最新 `sonar-python` 与 `sonar-text` 插件；内置真机冒烟门禁，验证通过才原子替换，运行中的客户端会话自动免重启热加载。
- **四端一键集成与统一 Skill**：一条命令完成 **Antigravity / Codex / Claude Code / ZCode** 的 MCP 注册与 `code-quality` 统一技能部署，支持日常代码检查、注释规范检查、五模式只读架构审查及自然语言自我运维。

---

## 系统架构

```mermaid
flowchart LR
    subgraph Clients["AI Coding Agents"]
        AG["Antigravity"]
        CX["Codex"]
        CC["Claude Code"]
        ZC["ZCode"]
    end

    Clients <-->|"MCP over stdio"| Server["code-quality-mcp"]
    Server --> Orch["QualityOrchestrator<br/>(归一化 / 同源保护去重 / Top-N 摘要)"]
    Server --> Preflight["ArchReviewPreflight<br/>(Git 范围 + AST 调用图 + 风险线索)"]

    Orch --> DocEngine["DocstringSpecBackend<br/>(ast + tokenize, D001~D007)"]
    Orch --> SloopMgr["SonarSloopBackend<br/>(全项目增量快照 + Scope LRU)"]
    SloopMgr <-->|"LSP4J JSON-RPC 2.0"| JVM["SonarLintServerCli (SLOOP)<br/>sonar-python + sonar-text"]
```

---

## 支持平台矩阵

| 操作系统 | CPU 架构 | 平台标识 | 默认 JVM 策略 |
| --- | --- | --- | --- |
| **macOS** | Apple Silicon (`arm64`，含 Rosetta 穿透识别) | `darwin-arm64` | `-Xmx512m -Djava.awt.headless=true` |
| **macOS** | Intel (`x86_64`) | `darwin-x64` | `-Xmx512m -Djava.awt.headless=true` |
| **Linux** | `x86_64` (`glibc`) | `linux-x64` | `-Xmx512m`（$\le 4\text{GB}$ 内存自动切换 `-Xmx384m -XX:+UseSerialGC`） |
| **Linux** | `aarch64`（如 Raspberry Pi 4/5 64-bit） | `linux-arm64` | `-Xmx512m`（$\le 4\text{GB}$ 内存自动切换 `-Xmx384m -XX:+UseSerialGC`） |
| **Windows** | `x86_64` / `ARM64` | `windows-x64` / `windows-arm64` | `CREATE_NO_WINDOW` + Win32 Job Object 生命周期绑定 |

> 环境前置要求：Python `3.11+`、`uv`、`git`。无需预先安装 Java。

---

## 快速开始

从 [GitHub Releases](https://github.com/yingsf/code-quality-mcp/releases) 下载所需版本的 wheel。以下示例在下载目录中运行，适用于 macOS、Linux 和 Windows PowerShell。首次安装先选择一个客户端。

```bash
# 1. 安装 CLI 工具（开发机可使用 uv tool install --editable .）
uv tool install ./code_quality_mcp-0.1.3-py3-none-any.whl

# 2. 自动下载并校验当前硬件对应的内置 JRE、SLOOP 引擎与双分析插件
code-quality-mcp runtime install

# 3. 仅注册 Codex，按需替换为 antigravity、claude、zcode 或 all
code-quality-mcp mcp install --client codex
```

安装完成后运行全链路体检验证端到端状态：

```bash
code-quality-mcp doctor
```

---

## 升级与回退

升级前执行 `code-quality-mcp mcp status`，记录各客户端的服务路径，并备份需要更新的客户端配置及技能目录。多个客户端可能共用同一可执行文件，原地升级会影响它们。要单独试用，可用 `uv venv` 创建独立环境，用 `uv pip install --python <环境中的 Python> <wheel 路径>` 安装，再用该环境中的 `code-quality-mcp` 执行 `mcp install --client codex`。试用结束时可恢复原配置及技能，重新连接 MCP。

安装或卸载前会检查所选客户端的技能目录。存在本机独有文件、符号链接或特殊文件时，先核对冲突并移出要保留的内容。**与内置文件同名的普通文件仍可能被替换或删除**，请先备份个人编辑。仅注册服务可在安装时加 `--no-skill`。目录切换失败时安装器尝试恢复原技能，无法自动恢复时保留旧目录。运行中出现 I/O 错误时需逐端核对配置和技能状态。

## 客户端集成详情

`code-quality-mcp mcp install` 会自动写入可执行文件的绝对路径（避免桌面 GUI 应用缺失终端 `PATH`），并在各客户端部署唯一的 `code-quality` 技能包：

| 客户端 | MCP 配置文件路径 | 注册键路径 | 统一 Skill 路径 |
| --- | --- | --- | --- |
| **Antigravity** | `~/.gemini/config/mcp_config.json` | `mcpServers["code-quality"]` | `~/.gemini/config/skills/code-quality/` |
| **Codex** | `~/.codex/config.toml` | `[mcp_servers.code-quality]` | `~/.codex/skills/code-quality/` |
| **Claude Code** | `~/.claude.json` | `mcpServers["code-quality"]` | `~/.claude/skills/code-quality/` |
| **ZCode** | `~/.zcode/cli/config.json` | `mcp.servers["code-quality"]` | `~/.zcode/skills/code-quality/` |

部署统一 Skill 后，无需背诵具体话术——在任意客户端输入 **`/code-quality help`**（Codex 输入 **`$code-quality help`** 或直接发送 **`code-quality help`**）即可唤出带编号的交互式功能菜单（如直接回复 `先 6 再 2` 完成插件升级与全仓扫描），也支持自然语言触发：
- **日常质量扫描**：*“检查一下当前 Git 改动的代码质量”*、*“扫描整个仓库的高优问题”*、*“解释并修复这个 S3776 告警”*
- **注释规范把关**：*“检查这几个文件的中文 Docstring 是否合规并补全注释”*
- **架构代码评审**：*“按 gate 门禁模式审查当前分支”*、*“已修复问题，请执行 rereview 复审”*、*“执行 audit 完整性验收”*
- **生命周期运维**：*“帮我把 Sonar 检查插件升级到最新”*、*“清理 code-quality 缓存”*、*“从本机彻底卸载 code-quality”*

---

## MCP 工具参考

服务通过 `stdio` 暴露以下 7 个工具：

| 工具名称 | 说明 | 主要参数 |
| --- | --- | --- |
| `code_quality_status` | 查询平台架构、运行时及插件版本、SLOOP 状态与内置规范摘要（不触发 JVM 启动） | 无 |
| `code_quality_analyze_files` | 并行运行 Sonar 与 Docstring 引擎分析指定文件（1~200 个） | `file_paths`, `project_root?`, `backend_mode`, `min_severity?`, `errors_only`, `max_findings`, `include_raw` |
| `code_quality_analyze_git_changes` | 自动采集暂存、未暂存、新建未跟踪或相对基准引用的变更文件并分析 | `project_root`, `base_ref?`, `include_untracked`, `backend_mode`, `min_severity?`, `max_findings` |
| `code_quality_analyze_project` | 按批全量扫描整个项目受支持文件，返回高优 Top-N 明细与不截断全仓 `summary` | `project_root`, `extensions?`, `backend_mode`, `min_severity?`, `errors_only`, `max_findings` |
| `code_quality_explain_rule` | 离线查询 Sonar（`python:*` / `secrets:*`）或注释规范（`docstring:D00x`）规则原理与正反示例 | `rule_key` |
| `code_quality_prepare_arch_review` | 生成架构评审确定性预检包：Git 范围、AST 公开符号与上游消费者图谱、循环依赖、风险位点及架构级 Sonar 问题 | `project_root`, `mode` (`review`/`gate`/`scout`/`rereview`/`audit`), `file_paths?`, `base_ref?`, `include_spec` |
| `code_quality_clear_cache` | 清除单个项目的文件快照缓存，或平滑重启底层 SLOOP 引擎重新加载配置与插件 | `project_root?`, `restart_engine` |

---

## 内置注释与 Docstring 静态规则（`DocstringSpecBackend`）

除官方 Sonar Python 与 Secrets 规则集外，内置 `docstring` 后端提供以下零误报结构检查：

| 规则编号 | 默认级别 | 检查内容 |
| --- | --- | --- |
| `docstring:D001` | `MINOR` | 模块、类、函数 Docstring 第一行摘要末尾禁止出现句末或分隔标点（`。！？；：.!?;:`） |
| `docstring:D002` | `MINOR` | 单行 Docstring 必须同行闭合 `"""摘要"""`；多行 Docstring 第一行摘要后必须空一行 |
| `docstring:D003` | `MAJOR` | 禁止使用 Sphinx 风格标记（`:param:`、`:return:`、`:rtype:`、`:raises:`），统一使用 Google 风格 |
| `docstring:D004` | `MAJOR` | `Args:` 分段严禁列出 `self`/`cls`，且声明的参数名必须与函数真实 AST 签名完全一致 |
| `docstring:D005` | `MINOR` | 含 `yield` 的生成器必须使用 `Yields:` 分段，普通函数或协程不得误用 `Yields:` |
| `docstring:D006` | `MINOR` | 代码注释与 Docstring 中禁止遗留未加反引号包裹的临时待办标记 |
| `docstring:D007` | `MAJOR` | 禁止无具体规则码的宽泛裸抑制（裸 `# noqa`、未带 `[code]` 的裸 `# type: ignore`、裸 `# noinspection`）；兼容 `# NOSONAR` |

---

## CLI 命令参考

```bash
# 启动 stdio MCP 服务（默认行为）
code-quality-mcp serve

# 运行时安装、独立热升级、回滚与缓存清理
code-quality-mcp runtime status
code-quality-mcp runtime install [--force] [--from-archive PATH | --from-dir PATH]
code-quality-mcp runtime check-updates [--include-sloop]
code-quality-mcp runtime update [--include-sloop]
code-quality-mcp runtime rollback
code-quality-mcp runtime clean
code-quality-mcp runtime check

# 客户端注册管理（支持 all | antigravity | codex | claude | zcode）
code-quality-mcp mcp status
code-quality-mcp mcp install --client all
code-quality-mcp mcp uninstall --client all

# 全链路诊断、规则详情与终端直接分析
code-quality-mcp doctor [--file PATH] [--json]
code-quality-mcp rules show python:S3776
code-quality-mcp analyze src/ --backend auto --format text
code-quality-mcp analyze --git-changes --project-root .

# 彻底无痕卸载（终止关联 JVM -> 摘除四端配置与 Skill -> 清空全部标准目录）
code-quality-mcp uninstall --purge --yes
uv tool uninstall code-quality-mcp
```

---

## 配置说明

### 1. 标准存储目录

所有持久化数据与缓存严格遵循操作系统目录规范：

| 平台 | 配置目录 | 运行时资产目录 | 缓存目录 |
| --- | --- | --- | --- |
| **macOS** | `~/Library/Application Support/code-quality-mcp/` | `~/Library/Application Support/code-quality-mcp/runtime/` | `~/Library/Caches/code-quality-mcp/` |
| **Linux** | `~/.config/code-quality-mcp/` | `~/.local/share/code-quality-mcp/runtime/` | `~/.cache/code-quality-mcp/` |
| **Windows** | `%LOCALAPPDATA%\code-quality-mcp\` | `%LOCALAPPDATA%\code-quality-mcp\Data\runtime\` | `%LOCALAPPDATA%\code-quality-mcp\Cache\` |

### 2. 全局配置文件（`config.json`）

可在配置目录下创建可选的 `config.json` 自定义 JVM 参数、工作区白名单或规则开关与阈值：

```json
{
  "runtime": {
    "dir": null,
    "javaBin": null,
    "jvmOpts": ["-Xmx512m"]
  },
  "analysis": {
    "batchSize": 50,
    "rpcTimeoutMs": 60000,
    "maxFileSizeBytes": 1048576,
    "maxScopes": 8,
    "fileExclusions": ["**/generated/**"]
  },
  "workspaceRoots": [],
  "rules": {
    "python:S3776": {
      "isActive": true,
      "paramValueByKey": {
        "threshold": "15"
      }
    },
    "docstring:D006": {
      "isActive": true
    }
  }
}
```

### 3. 项目级覆盖（`pyproject.toml`）

支持在目标仓库的 `pyproject.toml` 中声明只读项目级属性（未声明 `python_version` 时自动从 `project.requires-python` 推断）：

```toml
[tool.code-quality-mcp]
python_version = "3.12"
file_exclusions = ["migrations/**", "vendor/**"]
test_patterns = ["tests/**", "**/test_*.py"]
```

### 4. 环境变量

| 变量名 | 说明 |
| --- | --- |
| `CODE_QUALITY_RUNTIME_DIR` | 覆盖默认运行时资产目录路径 |
| `CODE_QUALITY_JAVA_BIN` | 显式指定 `java` / `java.exe` 可执行文件绝对路径 |
| `CODE_QUALITY_JVM_OPTS` | 覆盖 JVM 启动参数（如 `"-Xmx768m"`） |
| `CODE_QUALITY_WORKSPACE_ROOTS` | 显式限制允许访问的工作区根目录列表（使用系统路径分隔符 `:` 或 `;`） |
| `CODE_QUALITY_SLOOP_TIMEOUT_MS` | 单批次 SLOOP RPC 超时毫秒数（默认 `60000`） |
| `CODE_QUALITY_MCP_LOG_LEVEL` | `stderr` 日志输出级别（`DEBUG` / `INFO` / `WARNING` / `ERROR`，默认 `INFO`） |

---

## 故障排查

- **调用工具返回 `RUNTIME_SLOOP_NOT_FOUND` 或 `RUNTIME_PLUGIN_NOT_FOUND`**
  首次安装 CLI 后需执行一次 `code-quality-mcp runtime install` 下载当前架构对应的内置运行时资产；若处于隔离内网，可在联网机器打包后使用 `code-quality-mcp runtime install --from-archive <PATH>` 离线导入。
- **桌面客户端（Antigravity / ZCode）未显示 `code-quality` 工具**
  运行 `code-quality-mcp mcp install --client all` 自动写入可执行文件绝对路径，然后重启或刷新客户端 MCP 连接。切勿手写依赖终端 `$PATH` 的相对命令名。
- **行内写了 `# noqa: S3776` 但 Sonar 仍然告警**
  `# noqa` 仅作用于 Ruff / Flake8；确需在单行抑制 Sonar 规则时，请使用 `# NOSONAR` 并附上简要原因说明（`code-quality-mcp doctor` 会自动扫描提示此类混淆写法）。
- **升级插件后希望回退至上一稳定版本**
  `runtime update` 会在金丝雀冒烟验证通过后自动保留最近一份快照，执行 `code-quality-mcp runtime rollback` 即可毫秒级原子回滚。

---

## 本地开发与测试

```bash
# 安装开发依赖
uv sync --dev

# 代码风格、格式与严格静态类型检查
uv run ruff check .
uv run ruff format --check .
uv run mypy --strict src

# 运行零外部依赖的单元测试套件
uv run pytest tests/unit

# 安装本地运行时后运行真机端到端集成测试
uv run code-quality-mcp runtime install
uv run pytest tests/integration
```

---

## 许可证

本项目源码采用 MIT 许可证。运行时按需下载的 SonarLint 组件与语言分析插件遵循 SonarSource 官方对应许可协议，仅存放于本机应用数据目录，不随源码仓库打包分发。
