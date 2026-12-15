# 快速入门、极简环境配置与跨宿主接入指南 `v3.2.0`

[返回主页][home] · [English][en] · [交互式总览首页][portal] · [内核架构与 24 项工具][architecture] · [实测案例与基准验证][cases] · [分发打包与发布门禁][release]

`academic-research-kernel` `v3.2.0` 支持在 Linux、macOS 及 Windows 系统上配合 Python `3.10` 至 `3.14` 运行，既可作为独立命令行工具使用，也可作为零参数 `stdio MCP` 服务、Python 库或七项工作流技能包接入智能体客户端。

---

## 一、`v3.2.0` 为初次使用者简化了哪些配置环节

在不削弱数值复算与数据库校验约束的前提下，`v3.2.0` 相比 `v3.1.0` 消除了三处常见的入门配置阻碍：

| 配置环节 | `v3.1.0` 原有要求 | `v3.2.0` 简化后的体验 |
| :--- | :--- | :--- |
| **插件运行时 Python 版本限制** | `mcp.json` 硬编码了 `--python 3.12`，本机未装 `3.12` 的环境需额外安装或指定对应版本解释器。 | 移除硬编码版本限制，本机已有的 Python `3.10` 至 `3.14` 任一版本均可直接启动。 |
| **MCP 服务端启动与跨平台管道** | 需传入子命令参数 `academic-research-kernel mcp`，且 Windows 文本流在二进制 `Content-Length` 分帧下易受换行转换干扰。 | 新增零参数独立入口 `academic-research-kernel-mcp` 并保留旧写法，同时补齐 Windows 二进制分帧与原生管道及 Winsock 轮询，支持高描述符 POSIX `poll()`。 |
| **顶层延迟导出与跨设备记录合并** | 顶层包未直接重导出状态库与统计快捷符号；跨设备合并研究记录需整体拷贝 SQLite 数据库文件。 | 顶层包通过 `PEP 562` 按需导出 `ResearchStateDB` 与核心核验函数，不提前加载 `scipy` 与 `statsmodels`。`ledger` 新增 `import-ceg` 与 `import-decisions` 两项操作，支持导入便携 JSON，预检与事务合并说明见下文。 |

### 依赖构成的如实说明：按需延迟加载不等于删减科学计算包

`uv tool install` 会自动创建隔离的工具环境，在其中安装 `academic-research-kernel` 及其依赖。`pip install` 使用当前激活的 Python 环境或您指定的环境，不会自动创建虚拟环境。如果您使用 `pip`，请先创建并激活虚拟环境。

内核通过 `PEP 562` 按需加载科学计算模块，安装时仍需下载相同的依赖包。命令行工具或 MCP 服务的首次响应时间仍包括 Python 解释器的启动时间。您无需另装 R 或 LaTeX，也无需配置独立的数据库服务。

- **基础自动安装依赖**：包含 `jsonschema>=4.23,<5` 与 `numpy>=1.26,<3`，以及 `scipy>=1.11,<2` 与 `statsmodels>=0.14,<0.16`；基础命令行参数解析、SQLite 状态读写与 MCP 协议握手仅使用 Python 标准库，`doctor` 自检与工件校验按需加载 `jsonschema`，数值计算路径再按需加载科学计算库。
- **推荐安装的 `[research]` 扩展**：包含 `pypdf==7.0.0` 与 `fonttools==4.65.0`，供受控隔离子进程 `python -I -c` 解析本地 PDF 正文、`/Info` 元数据字典与 `XMP` 数据流。
- **按需选配的环境变量**：日常离线核查与纯内存 `:memory:` 会话均无需配置任何环境变量。
  - `ARK_EXECUTION_KEY_HEX`：若要在磁盘 SQLite 库中签发或核验绑定内核执行的收据，须设置 64 个十六进制字符作为 HMAC 密钥。日常数据库操作无需设置密钥。
  - `UNPAYWALL_EMAIL` 与 `OPENALEX_API_KEY`：仅在联网查询开放获取全文或提高检索配额时选配，`doctor` 与离线核查全程不发起任何网络请求。

---

## 二、两分钟安装与三条离线命令

先安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)，随后一条命令装好带 PDF 解析能力的完整工具并运行离线健康自检：

```bash
uv tool install "academic-research-kernel[research]==3.2.0"
academic-research-kernel doctor --json
```

安装完成后，以下三条离线命令均不要求配置密钥。示例中的 `./manuscript/main.tex` 指向您自己的草稿入口文件：

```bash
# 1. 离线规范化学术文献标识符
academic-research-kernel verify-work "10.1038/nature14539" --normalize-only

# 2. 按 ICLR 投稿规范扫描多文件 LaTeX 草稿，并检查正文未引用的悬空书目
academic-research-kernel lint-submission ./manuscript/main.tex --venue iclr --phase submission --check-academic-style

# 3. 将单篇论文核查技能与配套 JSON Schema 导出到本地任意目录
academic-research-kernel research skill --output ./audit-paper-skill
```

---

## 三、主流智能体客户端一行接入配置

### Claude Code CLI

```bash
# 通过 uvx 免预装隔离拉起
claude mcp add academic-research-kernel -- uvx --from "academic-research-kernel[research]==3.2.0" academic-research-kernel-mcp

# 若已通过 uv tool install 全局安装，也可直接注册二进制入口
claude mcp add academic-research-kernel -- academic-research-kernel-mcp
```

### OpenAI Codex CLI

```bash
codex mcp add academic-research-kernel -- uvx --from "academic-research-kernel[research]==3.2.0" academic-research-kernel-mcp
```

### Cursor 与桌面 MCP 客户端，以及 Gemini CLI

Cursor 使用 `mcp.json`，Gemini CLI 使用 `settings.json`。宿主的 `PATH` 须能找到已安装的可执行文件：

```json
{
  "mcpServers": {
    "academic-research-kernel": {
      "command": "academic-research-kernel-mcp",
      "args": []
    }
  }
}
```

### Hermes Agent 七技能插件与内置 MCP

```bash
hermes plugins install xngg1021/academic-research-kernel --no-enable
hermes plugins enable academic-skills
```

---

## 四、纯内存会话与磁盘 SQLite 状态库的使用选择

- **单次核查与纯内存会话**：调用统计重算与表格分区核验、运行荟萃分析与 LaTeX 投稿门禁，或者执行双盲实名扫描与默认纯内存 `stdio MCP` 服务时，无需创建任何数据库文件，也无需配置任何环境变量。
- **跨周期项目持久追踪**：`ledger` 与监控命令可通过 `--state-db ./project.sqlite3` 选用磁盘数据库。支持磁盘库的 MCP 工具使用 `db_path`。只有绑定内核执行的收据才需要另外配置上述 HMAC 密钥。
- **便携 JSON 交换**：`ledger --action export-ceg` 与 `ledger --action export-decisions` 使用 `--state-db` 指定数据库，用 `--output` 保存 JSON。`ledger --action import-ceg` 与 `ledger --action import-decisions` 使用 `--state-db` 指定目标库，用 `--payload-file` 指定待合并文件。
- **写前预检与事务合并**：MCP 工具 `claim_evidence_validate` 与 `decision_ledger_validate` 可以只读方式核验现有数据库。SQLite 以这种方式打开已经关闭的 `WAL` 数据库时，主文件 `.sqlite3` 的字节保持不变，但 SQLite 可能创建一个零字节的 `-wal` 文件和一个 `-shm` 共享内存索引文件。`import-ceg` 与 `import-decisions` 在 `BEGIN` 之前拒绝结构错误或不符合 Schema 的文档。顶层导入用 `BEGIN IMMEDIATE` 开启事务，在写入前依据同一份快照核验语义并检查冲突。预检拒绝时，`sqlite3.Connection.total_changes` 保持不变。存储出错时，顶层事务用 `ROLLBACK` 回滚，嵌套事务用 `SAVEPOINT` 设置保存点并用 `ROLLBACK TO SAVEPOINT` 回滚。回滚会恢复记录，但不会重置变更计数。

[home]: ../README.zh-CN.md
[en]: getting-started.md
[portal]: index.html
[architecture]: kernel-architecture.zh-CN.md
[cases]: case-studies.zh-CN.md
[release]: distribution-release.zh-CN.md