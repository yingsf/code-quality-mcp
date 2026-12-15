# code-quality-mcp 生命周期运维手册

当用户通过自然语言要求查看状态、运行体检、升级规则插件、升级工具本体、回滚版本、清理缓存或卸载本服务时，按以下标准流程执行。

## 1. 查看状态与全链路体检

- **快速状态查询**（轻量不启动 JVM）：调用 MCP 工具 `code_quality_status`。
- **深度端到端体检**（验证 JRE、SLOOP、双插件、客户端注册及真机冒烟分析）：在终端运行：
  ```bash
  code-quality-mcp doctor
  ```

## 2. 独立升级 Sonar 分析插件（最常用，无需升级 MCP 代码）

当用户说“帮我检查更新”或“把代码检查规则/插件升级到最新”时：

1. 先只读检查官方 Maven Central 是否有新版本：
   ```bash
   code-quality-mcp runtime check-updates
   ```
2. 执行安全热升级（内置金丝雀冒烟门禁：验证通过才原子落盘，失败自动丢弃保持现网完好）：
   ```bash
   code-quality-mcp runtime update
   ```
   - 如需连同 SLOOP 引擎一并检查更新，追加 `--include-sloop`。
   - 升级成功后**无需重启客户端窗口**，下一次调用 MCP 分析工具时会自动平滑热加载新插件。
3. **版本回滚**：若希望退回上一版插件，运行：
   ```bash
   code-quality-mcp runtime rollback
   ```

## 3. 升级 code-quality-mcp 工具本体

仅在明确授权的范围内升级。先运行 `code-quality-mcp mcp status`，记录客户端的服务路径和安装来源。备份所选客户端的配置及技能，核对同名文件的本地编辑。

- 单端试用时，从 GitHub Release 取指定版本的 wheel，安装到独立虚拟环境。用该环境的可执行文件执行 `mcp install --client <客户端>`，保留其他客户端共用的环境。
- 允许整体升级时，按原安装来源更新程序。只在明确覆盖全部客户端时使用 `--client all`。运行时已可用时无需重装插件。
- 技能目录含本机独有文件、链接或特殊文件时，先报告冲突并保留现场。受管的同名文件会被替换。切换失败时核查配置与旧目录，必要时恢复备份。

重新连接服务，分别核对目标程序的 `--version`、`mcp status` 和新会话中的 `code_quality_status`。

## 4. 清理缓存与释放磁盘空间

- **仅刷新内存项目索引或重载配置**：调用 MCP 工具 `code_quality_clear_cache(restart_engine=True)`。
- **清理磁盘临时缓存与历史插件备份包（`.backup`）**：在终端执行：
  ```bash
  code-quality-mcp runtime clean
  ```

## 5. 安全无痕卸载（破坏性操作，必须先二次确认）

当用户要求“卸载 code-quality-mcp”时，**严禁未经询问直接加 `--purge` 删除数据**：

1. **先向用户确认卸载级别**：
   - **级别 A（仅从指定客户端解绑，保留运行时）**：`code-quality-mcp mcp uninstall --client <antigravity|codex|claude|zcode|all>`
   - **级别 B（整机彻底无痕清盘卸载）**：摘除全部四端 MCP 与 Skill 配置，清空运行时、配置与缓存目录，并卸载 CLI。
2. 用户明确确认执行**级别 B（彻底无痕卸载）**后，严格按以下顺序在终端执行（确保先释放 JVM 进程锁再删目录）：
   ```bash
   code-quality-mcp uninstall --purge --yes
   uv tool uninstall code-quality-mcp
   ```
3. 完成后告知用户刷新或重启当前智能体客户端以清空会话中的工具缓存。
