# Code Quality MCP

**Code Quality MCP** 是一个完全脱离 IDE、100% 本地离线运行的跨平台 **Python + Java** 代码质量检查与架构代码评审 MCP（Model Context Protocol）服务。

它通过纯异步 JSON-RPC 2.0 协议直接驱动官方 **SonarLint Core（SLOOP）** 独立分析引擎（默认随装 `sonar-python`、`sonar-java` 与 `sonar-text` 三插件，单 JVM 长驻复用），并内置 **Python 中文 Docstring 规范引擎（`D001~D007`）**、**Java 中文 Javadoc 规范引擎（`J001~J007`）** 与 **多语言架构代码评审确定性预检器**，为 **Antigravity**、**Codex**、**Claude Code** 和 **ZCode** 提供毫秒级热分析与统一技能工作流。

---

## 核心特性

- **完全离线与隐私安全**：零端口监听、禁用遥测与云端连接，所有静态分析在本地进程管道内完成，源码永不离开本机。
- **默认严格只读与用户侧信任边界**：面对陌生 Java 仓库绝不自动执行项目构建命令、`mvnw` 脚本或联网下载；零本机 JDK / Maven 环境亦可即开即用，用户主动执行 `code-quality-mcp trust add <项目根>` 授权后才开启离线 Maven 依赖导出以解锁完整语义分析。
- **零全局环境污染**：自动从 Maven Central 拉取并校验与当前硬件匹配的内置最小 JRE 21 + SLOOP 引擎及三插件，全部收拢于系统规范数据目录，无需预先安装 JDK 或任何 IDE，绝不在 `$HOME` 根目录生成隐藏点文件夹。
- **三套确定性静态分析引擎**：
  - **Sonar SLOOP 引擎**：统一承载官方 Python、Java（Spring Boot / Maven / Gradle 语义）与配置文件/脚本硬编码密钥检测（`secrets:*`），单 JVM 长驻复用，支持按模块隔离注入 `sonar.java.*` 属性。
  - **Python 中文 Docstring 引擎**：基于标准库 `ast` 与 `tokenize` 毫秒级检查 `docstring:D001~D007`。
  - **Java 中文 Javadoc 引擎**：基于 `tree-sitter-java` 毫秒级检查 `javadoc:J001~J007`（仅检查已编写的 Javadoc 与注释，支持泛型、变参、`record` 与紧凑构造器，允许带归属人的 `TODO(owner)`）。
- **多语言架构评审确定性预检**：自动识别 Python、Java 或混合仓库，采用迭代 Tarjan SCC 有界算法提取模块/包循环依赖，严格区分 Java 显式 `import` 与同包 AST 候选引用，收集 6 类 Spring/Java 风险线索，通过 `scopeCoverage` 显式汇报覆盖范围，杜绝静默截断。
- **三层语言能力契约**：清晰区分“工具认识的语言”“已安装插件语言”“实际生效语言”，老版本双插件升级过渡期或配置禁用语言时明确返回 `capability_missing` / `partial_success` 与修复提示，绝不静默返回 0 问题成功。
- **插件独立热升级与金丝雀回滚**：通过 `runtime update` 同步官方最新 `sonar-python`、`sonar-java` 与 `sonar-text` 插件；内置 Python + Java 双语真机冒烟门禁，验证通过才原子落盘，运行中的客户端会话免重启热加载。
- **四端一键集成与统一 Skill**：一条命令完成 **Antigravity / Codex / Claude Code / ZCode** 的 MCP 注册与双语 `code-quality` 统一技能部署（含 5 册 `references/` 规范与运维手册）。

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
    Server --> Orch["QualityOrchestrator<br/>(三层能力快照 / 归一化去重 / Top-N 摘要)"]
    Server --> Preflight["Multi-Language ArchReviewPreflight<br/>(Git 范围 + Python AST / tree-sitter-java + Tarjan SCC)"]

    Orch --> DocEngine["DocstringSpecBackend<br/>(ast + tokenize, D001~D007)"]
    Orch --> JdocEngine["JavadocSpecBackend<br/>(tree-sitter-java, J001~J007)"]
    Orch --> SloopMgr["SonarSloopBackend<br/>(Java 上下文锁外推导 + Scope LRU + 取消隔离)"]
    SloopMgr <-->|"LSP4J JSON-RPC 2.0"| JVM["SonarLintServerCli (SLOOP)<br/>sonar-python + sonar-java + sonar-text"]
```

---

## Java 分析三档语义能力与零配置体验

无论本机是否安装 JDK / Maven，均可零配置直接审查 Java 仓库；报告中的 `javaContext` 会诚实披露实际生效的分析档位（`analysisMode`）与六项核验状态（`semanticVerification`）：

| 分析档位（`analysisMode`） | 典型场景 | 依赖前置条件 | 实际能力范围 |
| --- | --- | --- | --- |
| **`full_semantic`**（`verified`） | 已编译且已授权的 Maven 工程 | 已执行 `mvn test-compile`、已执行 `code-quality-mcp trust add <根>`、目标字节码新鲜、依赖完整、SLOOP 零未解析类型告警 | 全量 Java 语义与 Spring 框架规则（含 `java:S6809` 事务代理、`S2139`、`S2229` 等跨类跨框架推导） |
| **`partial_binaries_only`** | 未授权 Maven 导出、Gradle 轻量模式、部分模块编译、兄弟模块未 `install` 或个别字节码过时 | 存在有效 `.class` 目录，但六项核验未全满足 | 启用字节码级跨类分析，同时在 `javaContext.hint` 中明确指出缺失条件与修复命令 |
| **`degraded_syntax_and_jdk`** | **本机无 JDK / 无 Maven / 未编译仓库** | **零前提**（复用内置 JRE 21） | 语法/控制流/复杂度/安全/密钥检查 + `javadoc:J001~J007` + `tree-sitter-java` 架构预检全部开箱即用 |

> **安全边界说明**：目标仓库内的 `.code-quality.toml` 仅用于只读声明源码版本或额外路径提示，**绝不能**赋予自身执行 `mvn`/`mvnw` 或联网的权限；执行权限仅由用户通过 `code-quality-mcp trust add` 写入本机全局 `config.json` 授予，执行 `trust remove` 对长驻 MCP 会话下一条请求立即生效。

---

## 支持平台矩阵

| 操作系统 | CPU 架构 | 平台标识 | 默认 JVM 策略（三档内存自适应） |
| --- | --- | --- | --- |
| **macOS** | Apple Silicon (`arm64`，含 Rosetta 穿透识别) | `darwin-arm64` | $\ge 16\text{GB}$ `-Xmx1024m` / $4\text{–}16\text{GB}$ `-Xmx768m` / $\le 4\text{GB}$ `-Xmx384m -XX:+UseSerialGC` + `-Djava.awt.headless=true` |
| **macOS** | Intel (`x86_64`) | `darwin-x64` | 同上 |
| **Linux** | `x86_64` (`glibc`) / `aarch64` | `linux-x64` / `linux-arm64` | 同上 |
| **Windows** | `x86_64` / `ARM64` | `windows-x64` / `windows-arm64` | 同上 + `CREATE_NO_WINDOW` + Win32 Job Object 生命周期绑定 |

> 环境前置要求：Python `3.11+`、`uv`、`git`。无需预先安装 Java 或 Maven。

---

## 快速开始

支持直接从 GitHub 标签安装，或从 [GitHub Releases](https://github.com/yingsf/code-quality-mcp/releases) 下载 `.whl` 离线安装（也可在源码目录执行 `uv tool install --editable .`）。新用户首次安装与老用户升级步骤一致：

```bash
# 1. 安装或升级 CLI 工具（将 v0.2.1 替换为目标 Release 标签；也可替换为本地 ./code_quality_mcp-0.2.1-py3-none-any.whl）
uv tool install --force --reinstall git+https://github.com/yingsf/code-quality-mcp.git@v0.2.1

# 2. 自动下载并校验内置 JRE 21、SLOOP 引擎与三分析插件（Python/Java/Text；老用户从 v0.1.x 升级必跑）
code-quality-mcp runtime install

# 3. 注册 MCP 并部署/刷新统一 Skill（按需将 all 替换为 antigravity、codex、claude 或 zcode）
code-quality-mcp mcp install --client all

# 4. 全链路体检（含 Python + Java 双语 SLOOP 与 Docstring/Javadoc 冒烟探针，看到 PASS 即就绪）
code-quality-mcp doctor
```

> **交给智能体一键安装或升级**：直接向你的智能体发送：
> *「请阅读 `https://github.com/yingsf/code-quality-mcp` 的 README，帮我在本机安装（或升级到最新 Release `v0.2.1`）`code-quality-mcp`，依次完成 `runtime install`、`mcp install` 与 `doctor` 验证。」*
> 安装或升级完成后，**重启一次智能体客户端**（或重载 MCP）即可生效。

如果需要在本地已编译的 Maven 项目上启用完整语义分析（`full_semantic`）：

```bash
code-quality-mcp trust add /path/to/your-maven-project
```

### 在 `AGENTS.md` 中配置写后自动门禁

将以下规则片段粘贴到目标项目的 `AGENTS.md`（或全局规则）中，即可让智能体每次写完或修改代码后自动调用 `code-quality-mcp` 执行检查：

```markdown
## 代码质量与架构门禁（强制）
- 每次完成 Python / Java 代码编写或修改后、汇报完成前，**必须**自动调用 `code-quality` MCP 的 `code_quality_analyze_git_changes`（或 `code_quality_analyze_files`）执行 Sonar 静态质量 + 中文 Docstring/Javadoc 规范检查，优先修复检出问题直至归零。
- 涉及模块拆分、接口变更或跨层改动时，提交前调用 `code_quality_prepare_arch_review` 做架构预检与规范复审。
- 严禁通过无授权的 `# NOSONAR` / `@SuppressWarnings` 掩盖真实缺陷。
```

---

## 升级与回退

- **常规原地升级**：依次执行上文 `uv tool install --force --reinstall ...`、`code-quality-mcp runtime install`、`code-quality-mcp mcp install --client all` 与 `code-quality-mcp doctor`，随后重启客户端。
- **隔离试用与回退**：升级前可执行 `code-quality-mcp mcp status` 记录各客户端的服务路径，并备份需要更新的客户端配置及技能目录。多个客户端可能共用同一可执行文件，原地升级会影响它们。要单独试用，可用 `uv venv` 创建独立环境，用 `uv pip install --python <环境中的 Python> <wheel 路径>` 安装，再用该环境中的 `code-quality-mcp` 执行 `mcp install --client codex`。试用结束时可恢复原配置及技能，重新连接 MCP。

> **从 v0.1.x 升级到 v0.2.x**：由于 v0.2.0 起默认新增 `sonar-java-plugin`，升级程序后请务必执行一次 `code-quality-mcp runtime install` 补装 Java 插件（原有 Python/Text 插件保留复用）。若未补装即扫描 `.java` 文件，服务会如实返回 `capability_missing` 并提示补装命令。

安装或卸载前会检查所选客户端的技能目录。存在本机独有文件、符号链接或特殊文件时，先核对冲突并移出要保留的内容。**与内置文件同名的普通文件仍可能被替换或删除**，请先备份个人编辑。仅注册服务可在安装时加 `--no-skill`。

---

## 客户端集成详情

`code-quality-mcp mcp install` 会自动写入可执行文件的绝对路径（避免桌面 GUI 应用缺失终端 `PATH`），并在各客户端部署统一的 `code-quality` 技能包（含 `SKILL.md` 及 5 册 `references/`：Python/Java 架构规范、Python/Java 注释规范与运维手册）：

| 客户端 | MCP 配置文件路径 | 注册键路径 | 统一 Skill 路径 |
| --- | --- | --- | --- |
| **Antigravity** | `~/.gemini/config/mcp_config.json` | `mcpServers["code-quality"]` | `~/.gemini/config/skills/code-quality/` |
| **Codex** | `~/.codex/config.toml` | `[mcp_servers.code-quality]` | `~/.codex/skills/code-quality/` |
| **Claude Code** | `~/.claude.json` | `mcpServers["code-quality"]` | `~/.claude/skills/code-quality/` |
| **ZCode** | `~/.zcode/cli/config.json` | `mcp.servers["code-quality"]` | `~/.zcode/skills/code-quality/` |

部署统一 Skill 后，在任意客户端输入 **`/code-quality help`**（Codex 输入 **`$code-quality help`** 或直接发送 **`code-quality help`**）即可唤出交互式功能菜单，也支持自然语言触发：

- **日常质量扫描**：*“检查一下当前 Git 改动的代码质量”*、*“扫描整个 Java 仓库的高优问题”*、*“解释并修复这个 java:S6809 / python:S3776 告警”*
- **中文注释规范**：*“检查这几个 Python 文件的中文 Docstring”*、*“检查当前改动 Java 文件的中文 Javadoc 是否合规”*
- **架构代码评审**：*“按 gate 门禁模式审查当前 Spring Boot 分支”*、*“已修复问题，请执行 rereview 复审”*、*“执行严格双审”*
- **运维与授权**：*“帮我把 Sonar 插件升级到最新”*、*“把当前 Maven 项目加入信任列表以启用完整语义分析”*、*“清理 code-quality 缓存”*

---

## MCP 工具参考

服务通过 `stdio` 暴露以下 7 个工具：

| 工具名称 | 说明 | 主要参数 |
| --- | --- | --- |
| `code_quality_status` | 查询平台架构、三层语言能力（`installedLanguages` / `effectiveEnabledLanguages` / `disabledInstalledLanguages`）、`javaTrust` 状态、SLOOP 状态与四册内置规范摘要（不启动 JVM） | 无 |
| `code_quality_analyze_files` | 并行运行 Sonar（Python/Java/Secrets）、Docstring 与 Javadoc 引擎分析指定文件（1~200 个） | `file_paths`, `project_root?`, `backend_mode` (`auto`/`sonar`/`docstring`/`javadoc`), `min_severity?`, `errors_only`, `max_findings`, `include_raw` |
| `code_quality_analyze_git_changes` | 自动采集暂存、未暂存、新建未跟踪或相对基准引用的变更文件并分析（`gitChanges` 显式汇报 `truncated`） | `project_root`, `base_ref?`, `include_untracked`, `backend_mode`, `min_severity?`, `max_findings` |
| `code_quality_analyze_project` | 按批全量扫描整个项目受支持文件，返回高优 Top-N 明细与不截断全仓 `summary` | `project_root`, `extensions?`, `backend_mode`, `min_severity?`, `errors_only`, `max_findings` |
| `code_quality_explain_rule` | 离线查询 Sonar（`python:*` / `java:*` / `secrets:*`）或注释规范（`docstring:D00x` / `javadoc:J00x`）规则原理与正反示例 | `rule_key` |
| `code_quality_prepare_arch_review` | 生成 Python / Java 多语言架构评审确定性预检包：Git 范围、`scopeCoverage`、AST/tree-sitter 依赖图、Tarjan SCC 环路、语言专属风险线索及架构级 Sonar 问题 | `project_root`, `mode` (`review`/`gate`/`scout`/`rereview`/`audit`), `language` (`auto`/`python`/`java`/`all`), `file_paths?`, `base_ref?`, `include_spec` |
| `code_quality_clear_cache` | 清除单个项目的文件快照与 Java classpath 磁盘正/负缓存，或平滑重启底层 SLOOP 引擎重新加载配置与插件 | `project_root?`, `restart_engine` |

---

## 内置中文注释与文档规范静态规则

### 1. Python 中文 Docstring 规则（`DocstringSpecBackend`）

| 规则编号 | 默认级别 | 检查内容 |
| --- | --- | --- |
| `docstring:D001` | `MINOR` | 模块、类、函数 Docstring 第一行摘要末尾禁止出现句末或分隔标点（`。！？；：.!?;:`） |
| `docstring:D002` | `MINOR` | 单行 Docstring 必须同行闭合 `"""摘要"""`；多行 Docstring 第一行摘要后必须空一行 |
| `docstring:D003` | `MAJOR` | 禁止使用 Sphinx 风格标记（`:param:`、`:return:`、`:rtype:`、`:raises:`），统一使用 Google 风格 |
| `docstring:D004` | `MAJOR` | `Args:` 分段严禁列出 `self`/`cls`，且声明的参数名必须与函数真实 AST 签名完全一致 |
| `docstring:D005` | `MINOR` | 含 `yield` 的生成器必须使用 `Yields:` 分段，普通函数或协程不得误用 `Yields:` |
| `docstring:D006` | `MINOR` | 代码注释与 Docstring 中禁止遗留未加反引号包裹的临时待办标记 |
| `docstring:D007` | `MAJOR` | 禁止无具体规则码的宽泛裸抑制（裸 `# noqa`、裸 `# type: ignore`、裸 `# noinspection`）；兼容 `# NOSONAR` |

### 2. Java 中文 Javadoc 规则（`JavadocSpecBackend`）

仅检查已编写的 Javadoc、行/块注释与抑制注解，不强迫每个私有方法都补写 Javadoc：

| 规则编号 | 默认级别 | 类别 | 检查内容 |
| --- | --- | --- | --- |
| `javadoc:J001` | `MINOR` | `documentation` | 首句摘要非空且以 `。` 或 `.` 结尾；显式豁免 `{@inheritDoc}`；兼容单行 `/** 摘要。 @author xxx */` |
| `javadoc:J002` | `MINOR` | `documentation` | 多行 Javadoc 正文与行首块标签间须有空 `*` 行；核心标签遵循 `@param` → `@return` → `@throws`/`@exception` |
| `javadoc:J003` | `MAJOR` | `documentation` | 禁止纯空白 `/** */`、空壳块标签（无说明的 `@param`/`@return`/`@throws`/`@author`）与未替换 `${USER}`/`${DATE}`/`${YEAR}` |
| `javadoc:J004` | `MAJOR` | `documentation` | `@param` 参数名（含泛型 `<T>` 与 `record` 紧凑构造器继承组件）须与真实签名一致且无重复 |
| `javadoc:J005` | `MINOR` | `documentation` | `void` 方法、构造器及紧凑构造器禁止声明 `@return` 标签 |
| `javadoc:J006` | `MINOR` | `documentation` | 允许带归属人的 `TODO(owner)`，禁止裸 `TODO`、空 `TODO()` 与任何 `FIXME`/`HACK`（忽略反引号与 `{@code ...}`） |
| `javadoc:J007` | `MAJOR` | `configuration` | 禁止 `@SuppressWarnings("all")`、同行及前一行无说明注释的 `@SuppressWarnings(...)` 与无尾部原因的裸 `// NOSONAR` |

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

# Java 项目信任授权管理（立即对长驻 MCP 会话生效）
code-quality-mcp trust list
code-quality-mcp trust add /path/to/maven-project [--allow-wrapper] [--allow-online]
code-quality-mcp trust remove /path/to/maven-project

# 客户端注册管理（支持 all | antigravity | codex | claude | zcode）
code-quality-mcp mcp status
code-quality-mcp mcp install --client all
code-quality-mcp mcp uninstall --client all

# 全链路诊断、规则详情与终端直接分析
code-quality-mcp doctor [--file PATH] [--json]
code-quality-mcp rules show java:S6809
code-quality-mcp rules show javadoc:J001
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

可在配置目录下创建可选的 `config.json` 自定义 JVM 参数、启用语言、Java 信任授权、工作区白名单或规则开关：

```json
{
  "runtime": {
    "dir": null,
    "javaBin": null,
    "jvmOpts": [],
    "enabledLanguages": null
  },
  "java": {
    "trustedProjects": [],
    "trustedProjectRules": {},
    "allowWrapper": false,
    "allowOnlineClasspathExport": false,
    "classpathTimeoutSec": 45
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
      "paramValueByKey": { "threshold": "15" }
    },
    "javadoc:J006": {
      "isActive": true
    }
  }
}
```

### 3. 项目级只读配置（`pyproject.toml` / `.code-quality.toml`）

- Python 项目可在 `pyproject.toml` 的 `[tool.code-quality-mcp]` 中配置 `python_version`、`file_exclusions`、`test_patterns`。
- Java（Maven / Gradle）项目默认零配置自动发现，亦可在项目根目录按需放置只读 `.code-quality.toml`（仅声明静态元数据，无法授予子进程执行权；Maven 工程中的补充依赖绝不自行将未知依赖提升为完整语义 `verified`）：

```toml
[java]
source_version = "17"
maven_settings = "~/.m2/settings.xml"
binaries = []
test_binaries = []
extra_libraries = []
extra_test_libraries = []
libraries = []
test_libraries = []
```

  - `binaries` / `test_binaries`：补充或显式声明的主/测试 `.class` 输出目录（Maven、Gradle 与纯 Java 均生效）。
  - `extra_libraries` / `extra_test_libraries`：补充依赖 JAR/目录提示，参与全量存在性校验，但永不将 `unknown` 依赖状态提升为 `resolved_non_empty`。
  - `libraries` / `test_libraries`：仅用于非 Maven（Gradle / 纯 Java）项目的完整手工 classpath 声明（全部路径有效时生效；在 Maven 工程中视同补充依赖，不替代真实 Maven 依赖导出）。

### 4. 环境变量

| 变量名 | 说明 |
| --- | --- |
| `CODE_QUALITY_RUNTIME_DIR` | 覆盖默认运行时资产目录路径 |
| `CODE_QUALITY_JAVA_BIN` | 显式指定 `java` / `java.exe` 可执行文件绝对路径 |
| `CODE_QUALITY_JVM_OPTS` | 覆盖 JVM 启动参数（如 `"-Xmx1024m"`） |
| `CODE_QUALITY_MAVEN_SETTINGS` | 显式指定受信任 Maven 项目导出 classpath 时使用的 `settings.xml` 路径 |
| `CODE_QUALITY_WORKSPACE_ROOTS` | 显式限制允许访问的工作区根目录列表（使用系统路径分隔符 `:` 或 `;`） |
| `CODE_QUALITY_SLOOP_TIMEOUT_MS` | 单批次 SLOOP RPC 超时毫秒数（默认 `60000`） |
| `CODE_QUALITY_MCP_LOG_LEVEL` | `stderr` 日志输出级别（`DEBUG` / `INFO` / `WARNING` / `ERROR`，默认 `INFO`） |

---

## 故障排查

- **调用工具返回 `RUNTIME_SLOOP_NOT_FOUND` 或 `capability_missing`（`plugin_not_installed`）**
  首次安装 CLI 或从 v0.1.x 升级到 v0.2.0 后，执行一次 `code-quality-mcp runtime install` 即可自动安装/补齐内置运行时与 Python/Java/Text 三插件；隔离内网可使用 `--from-archive <PATH>` 离线导入。
- **Java 扫描返回 `degraded_syntax_and_jdk` 或 `partial_binaries_only`**
  检查 `backends[].metadata.javaContext.hint`：未编译项目先执行 `mvn test-compile`；已编译但未授权的 Maven 项目执行 `code-quality-mcp trust add <项目根>`；多模块项目若兄弟模块尚未安装到本地仓库（`mvn install`），系统会自动注入兄弟模块字节码并诚实降级为 `partial_binaries_only`。
- **桌面客户端（Antigravity / ZCode）未显示 `code-quality` 工具**
  运行 `code-quality-mcp mcp install --client all` 自动写入可执行文件绝对路径，然后重启或刷新客户端 MCP 连接。
- **行内写了 `# noqa: S3776` 但 Sonar 仍然告警**
  `# noqa` 仅作用于 Ruff / Flake8；确需在单行抑制 Sonar 规则时，请使用 `# NOSONAR`（Java 使用 `// NOSONAR 原因说明`）并附上客观原因。
- **升级插件后希望回退至上一稳定版本**
  `runtime update` 会在金丝雀冒烟验证通过后自动保留最近一份快照，执行 `code-quality-mcp runtime rollback` 即可原子回滚。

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
