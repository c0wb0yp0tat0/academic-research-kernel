# 内核架构、下三角模块拓扑与 24 项 MCP 工具手册 `v3.2.0`

[返回主页](../README.zh-CN.md) · [English](kernel-architecture.md) · [交互式总览首页](index.html) · [快速入门与宿主接入](getting-started.zh-CN.md) · [实测案例与基准验证](case-studies.zh-CN.md) · [分发打包与发布门禁](distribution-release.zh-CN.md)

## 架构概览

`academic-research-kernel` `v3.2.0` 用于核查学术论断和检查论文稿件，大部分核验可在本地离线完成。内核通过 Python 标准库访问 `SQLite`。业务表和导入侧表均为 `STRICT` 表，文件数据库使用 `WAL` 日志。数据库的标识为 `application_id = 0x41524B33`，版本为 `user_version = 4`。内核按需加载 `numpy` 与 `scipy`，部分统计分析还需要 `statsmodels`。内核在校验数据时按需加载 `jsonschema`。

`v3.2.0` 将核验逻辑集中在可安装包 `src/academic_research_kernel/` 内，对外提供 **`24` 项 `stdio MCP` 工具**和 **`26` 份规范 JSON Schema**。其中 `21` 份采用 Draft 2020-12，`5` 份采用 Draft-07，均绑定于 `KIND_SCHEMA_MAP`。内核提供 **`20` 组规范 CLI 命令**，另计 `mcp` 启动命令，不计旧版别名。独立控制台入口为 `academic-research-kernel` 与 `academic-research-kernel-mcp`，项目还配套 **`7` 项智能体工作流技能**：

![academic-research-kernel v3.2.0 黑白分层架构图](assets/architecture.zh-CN.svg)

---

## 核心架构分层与契约

### 一、严格下三角无环模块拓扑：`41` 个模块与 `107` 条受检有向边

`src/academic_research_kernel/` 含 `41` 个 Python 模块。回归测试 `test_package_dependency_matrix_is_strictly_lower_triangular` 检查由静态 AST 导入、直接调用 `_mod()` 和 `mcp_server._LAZY_ATTRS` 建立的图，验证其无环且可排成严格下三角矩阵。当前版本按该口径有 `107` 条去重后的包内有向边。计入 `__init__._LAZY_PUBLIC_EXPORTS` 顶层重导出和处理器调用 `srv._mod()` 的目标后，扩展图有 `121` 条去重后的有向边，同样无环。

| 子系统分层 | 核心模块与行数上限契约 | 工程职责说明 |
| :--- | :--- | :--- |
| **顶层导出与命令行入口** | `__init__.py` 和 `_version.py`；`cli.py` 与 `interop.py`；`release_gate.py` | 顶层包通过 `PEP 562` 按需导出符号，不提前加载 `scipy` 和 `statsmodels`。`cli.py` 分发命令，`interop.py` 转换旧版 JSON。`release_gate.py` 只需读取一次发行包即可完成验证。 |
| **模块化 `stdio MCP` 服务** | `mcp_server.py` 少于 `700` 行；另有 `_mcp_catalog.py`、`_mcp_handlers.py` 和 `_mcp_quant_handlers.py` | 服务支持 `Content-Length` 和 NDJSON 分帧，并按协议版本限制 JSON-RPC 批处理。POSIX 端用非阻塞 `poll()` 读取高编号描述符，Windows 端支持二进制管道和 Winsock。外层流清理在读取线程退出后执行。 |
| **模块化 SQLite 研究状态库** | `state_db.py` 少于 `1800` 行并含 `STRICT` 表定义；校验与导入由 `_state_validators.py` 和 `_state_portable_io.py` 分担，决策与执行认证由 `_state_ceg_decisions.py` 和 `_state_execution_auth.py` 分担 | 状态库管理 `13` 张公开业务表与 `14` 张无损导入侧表，均为 `STRICT`。状态库支持即时外键、`HMAC-SHA256` 执行溯源以及便携导入的写前冲突检查。 |
| **确定性核验与隔离 I/O 引擎** | `recompute.py` 与 `meta_core.py`；`verify_work.py` 与 `openreview_audit.py`；`pre_submission_linter.py` 与 `double_blind_sanitizer.py`；`watch.py` 与 `cross_review.py`；`compute_probe.py` 与 `receipt_to_latex_table.py`；另有 `venue_template_manager.py` 和 `research/*` | 引擎处理统计 $p$ 值舍入区间和表格分区加总，执行缩放逆方差荟萃分析与多文件 LaTeX 投稿检查，并提供隔离子进程 PDF 扫描与公网 DNS 锁定 HTTPS 核验。 |

服务只在会话协商选定 MCP `2025-03-26` 且已收到 `notifications/initialized` 后，才接受含 `1` 至 `64` 项的 JSON-RPC 数组。数组为空或超长时，服务返回 `-32600`。若会话尚未完成初始化或选用其他协议版本，服务也会以相同的错误码拒绝批处理。批次中不允许调用 `initialize`，通知不产生响应项。

### 二、事务型 SQLite 状态库与便携 JSON 无损合并

`ResearchStateDB` 以 `13` 张公开业务表和 `14` 张无损导入侧表管理科研记录，所有表均为 `STRICT`。状态库使用即时外键与规范 JSON 的 `SHA-256` 摘要，写入由事务保护，嵌套写事务使用 `SAVEPOINT`：

- **数据库身份与版本检查**：状态库以可写模式接管空白且未初始化的 SQLite 文件，但拒绝打开其他数据库。状态库在即时事务中将旧版 ARK 数据库迁移到 `user_version = 4`，并拒绝打开更高版本的数据库。
- **便携导入写前预检**：`import_ceg_dict` 与 `import_decision_ledger_dict` 在写入导入记录前完成 Schema 和语义校验，并在同一事务快照中核对证据版本与清单归属，同时检查决策时间线和待核实事项。若预检因冲突拒绝导入，`sqlite3.Connection.total_changes` 与调用前相同；事后回滚本身不能证明没有发生写入。
  - *证据版本*：状态库按 `claim_digest` 和 `payload_sha256` 配对论断证据图与决策台账中的 `evidence_receipt` 锚点。即使库中尚未登记对应的工件，预检也能识别版本冲突。普通文献 `source` 和数据快照 `data_snapshot` 不按证据收据处理。
  - *更正理由与显式空值*：原生接口 `correct_decision_outcome` 和便携导入都按原文保存更正理由，并用原文计算摘要。连续空格、换行符和 Unicode 组合形式均保留。重新打开数据库后，`outcome_digest` 不变，显式的 `metadata.verdict_override = null` 和 `dl-<ledger_digest[:16]>` 绑定也会保留。
  - *首次导入*：将一份快照导入空库时，内核保留每个数组的原始顺序。再次导入同一份快照时，SQLite 不写入任何记录。
  - *多份快照合并*：两种导入方法都默认使用 `adopt_order=False`。合并内容相容的不同快照时，状态库按各列表的稳定键排序。即使图中没有论断，未关联的锚点也按 `id` 排列，指向外部对象的待核实事项按 `item_id` 排列。事件和更正记录保留原序号。导入顺序不影响导出内容和摘要。无论在原库还是在接收了合并结果的新库中，再次导入任一来源快照或合并结果，`total_changes` 的值和 `iterdump()` 的输出都不变。
  - *本地显示顺序*：Python 调用方可向任一导入方法传入 `adopt_order=True`，让状态库保存指定的显示顺序。重复同一调整不会再次写入。状态库仍会检查内容冲突，显示顺序也不影响证据能否支持论断。通过原生接口补充证据后，状态库会移除自动生成的事项中已经失效的部分，保留人工填写的事项。缺少证据时，事项类型为 `unverifiable_claim`；证据有冲突时，CEG 使用 `unresolved_contradiction`，而非 `contested_claim`。
  - *独立的待核实事项*：如果没有任何快照包含 `subject_id` 所指的论断或决策，状态库就按 `item_id` 合并这些指向外部对象的事项。无论事项由系统生成还是由人工填写，同一标识对应不同内容时，预检都会拒绝合并。若另一份快照包含对应的论断或决策，却未列出该事项，不论先导入哪一份，预检都会以历史记录冲突为由拒绝第二份，SQLite 不写入任何记录。若该快照也列出了相同的事项，两种导入顺序的结果一致，重复导入不会写入记录。
  - *论断状态*：通过 Python 或 MCP 新建论断时，调用方可用 `status` 指定状态。若同时提供 `metadata.status`，该值须与最终状态一致。便携导入会保留快照单独记载的元数据。
- **执行溯源与 HMAC 密钥**：创建或验证持久化执行收据与工件绑定时，状态库要求环境变量 `ARK_EXECUTION_KEY_HEX` 提供 `64` 个十六进制字符。未设置该变量时，内存数据库可使用进程临时密钥。

### 三、受控公网请求与隔离子进程 I/O

- **禁用环境代理的公网 DNS 锁定请求 `controlled_urlopen`**：强制关闭环境代理 `ProxyHandler({})`，在建立套接字前解析并锁定公网 IP 以阻断 DNS 重绑定攻击，逐跳复验重定向目标并严格限制响应字节上限。
- **隔离子进程 PDF 解析 `controlled_read_pdf_pages`**：统一在 `python -I -c` 独立受控子进程内调用 `pypdf==7.0.0` 与 `fonttools==4.65.0` 提取不可信 PDF 的页面正文、`/Info` 元数据字典及原始 `XMP` 数据流，配备硬超时与输出字节上限保护主进程。

### 四、统计复算及荟萃分析与 LaTeX 投稿门禁

- **单篇论文统计与表格核验 `recompute.py`**：内核在 IEEE-754 无溢出数值域内用 `Decimal` 舍入区间复算 $t$ 与 $F$ 检验的 $p$ 值，也支持 $\chi^2$ 与 Wald $z$ 检验。内核还核对置信区间对称性与 `2x2` 比值比和风险比，复算 `Cohen's d` 与 `Hedges' g`，并检查报告百分比与整数分子分母的相容性及有界量表的标准差上界。CLI 的 `table-forensics` 和 MCP 的 `academic_table_forensics` 核对分区加总与消融表常数偏移，并按给定的带宽上限检查物理存储量和全量扫描耗时下界。`verify_work.py` 比对文献标题时，词项 Jaccard 不低于 `0.85` 但标题并非精确匹配时返回 `"uncheckable"`，即 `None`；低于 `0.85` 时返回 `"mismatch"`，即 `False`。
- **荟萃分析 `meta_core.py`**：内核支持固定效应模型和 DerSimonian–Laird 随机效应模型。内核用 $Q$、$I^2$ 和 $\tau^2$ 描述异质性，并计算亚组间的 $Q_{\text{between}}$。分析方法包括加权最小二乘元回归与留一法敏感性分析，也包括 Egger 回归与剪补法。为避免对 `1e-320` 这样的小方差直接取倒数而导致溢出，内核用 `min(v_i) / v_i` 缩放逆方差权重。
- **公开审稿数据的离线统计 `openreview_audit.py`**：内核可以离线读取 ICLR 和 COLM 的评分，也能分析 ICML 的推荐分与 NeurIPS 的审稿数据。`NeurIPS 2026` 主轨和 `Evaluations & Datasets` 轨采用 `1–6` 分的 `rating` 量表，`Position` 轨采用 `1–5` 分的 `agreement` 量表。
  - `summarize_venue_mirror` 给出评分直方图，并按评审自报的信心等级统计评语词数的中位数。内核还会选出至少有两项正分的论文，计算其中所有正分都相同的论文占比。比较前，内核将分数舍入到小数点后四位。基准测试脚本另行计算论文均分的分位数，并按实际评分分布计算各位评审独立打分时的同分率基线。
  - 只有会议汇总会读取 `replies_avg[0]`。一条记录要计入讨论统计，必须有原始评分，且 `replies_avg` 列表的首项必须是有限的非负 JSON 数值。超出浮点数范围的正整数也计入统计，布尔值不计入。
- **LaTeX 投稿前规范与论断绑定门禁 `pre_submission_linter.py`**：按行号精确屏蔽注释与原样代码环境并递归展开 `\input` 多文件树，按 `crossref` / `xdata` 传递闭包检测未引用悬空书目，严格区分会议模板 `[final]` / `[preprint]` 实名泄露选项与 `microtype[final]` 等排版宏包选项，并校验正文 `% ark:claim=<ID>` 论断锚点与数值一致性。

---

## 全部 24 项 `stdio MCP` 工具速查表

1. `research_state_ingest` — 批量写入研究工件和谱系边至 `SQLite STRICT` 状态库。默认原子写入，可关闭 `atomic`。
2. `research_artifact_ingest` — 写入单件研究工件或 `v2.4` 信封，返回入库回执与状态摘要，也支持试运行。
3. `research_artifact_validate` — 按规范 JSON Schema 和工件类型约束校验工件或 `v2.4` 信封，不修改状态。
4. `research_receipt_verify` — 核验负载规范 JSON 的 `SHA-256`，或按 `ReceiptRef` 核对学术证据与谱系收据。
5. `research_object_resolve` — 用确定性规则消歧学术对象，判定为 `EXACT`、`STRONG_MATCH` 或其余三态 `CANDIDATE`／`CONFLICT`／`UNRESOLVED`。
6. `research_lineage_trace` — 在 SQLite 状态库或内联图中追溯传递祖先。内联追溯标为 `unchecked`，SQLite 路径核查已存哈希。
7. `claim_evidence_add` — 在事务保护下新增学术论断与证据锚点绑定。
8. `claim_evidence_validate` — 按 Schema 与 `validate_ceg_semantics` 规则核验 `ceg` 或 `graph`，也可从 `db_path` 读取图。`strict_provenance` 可要求支撑证据具有经过认证的执行来源。
9. `claim_evidence_trace` — 工具可从 SQLite 或内联图导出完整的论断证据图。指定论断后，两种方式都返回论断及其证据边。内联图查询还返回锚点和证据支持状态。
10. `decision_record` — 以只追加方式记录研究决策或负结果。
11. `decision_transition` — 为既有决策追加剪枝或重开事件。决策状态只有 `active`、`pruned` 和 `reopened`，初始状态为 `active` 或 `pruned`。`active` 和 `reopened` 可转为 `pruned`，`pruned` 可转为 `reopened`。替换旧决策时，`new_state` 为 `pruned`，`reason` 为 `superseded`，`superseded_by_id` 指向替代决策。
12. `decision_ledger_validate` — 校验内联或库内决策台账的 Schema 与语义，并说明是否验证了工件负载，还是仅核对结构与内部一致性。
13. `decision_trace` — 读取指定决策及按顺序排列的事件。内联台账路径还返回更正记录、决策依据和待核实事项。
14. `academic_recompute_statistics` — 复算 $t$ 与 $F$ 检验的 $p$ 值，并支持 $\chi^2$ 和 Wald $z$ 检验。工具还核对效应量与比值、置信区间与标准差上界，以及自由度与样本量的关系，并计算检验功效或所需样本量。
15. `academic_check_percentage` — 核验报告百分比与整数样本量分子分母的相容性。
16. `academic_table_forensics` — 核验表格分区加总和消融表常数偏移。`storage_bandwidth` 输入按给定的带宽上限检查物理存储量与未压缩全量扫描耗时的下界。
17. `academic_meta_analyze` — 执行固定效应与 DL 随机效应合并，并提供异质性与亚组检验。工具也支持元回归和留一法，以及发表偏倚检验。
18. `academic_verify_source` — 规范化文献标识符，并比对 Crossref 与 OpenAlex 的 DOI 记录。工具可用传入记录离线比对，联网检索须启用 `live`。
19. `academic_openreview_audit` — 审计传入的 OpenReview 论坛记录或会议评分分布。只传 `forum_id` 时，工具会查询论坛记录。
20. `academic_double_blind_sanitize` — 扫描稿件文件或目录中的双盲身份泄露风险，覆盖 TeX 与 BibTeX 以及 PDF 的 `/Info` 和 `XMP` 元数据。公开输出将命中文本替换为 `matched="[REDACTED]"`。
21. `academic_pre_submission_lint` — 工具核对 TeX 引入文件与文献引用，检查书目和会议版式，并排查双盲审稿中的身份泄露风险。工具还可按配置检查页数限制，核对论断绑定与学术体例。
22. `academic_retraction_watch` — 以 SQLite 保存监测状态，按比较并交换的顺序控制检查 DOI 的撤稿与更正增量。
23. `academic_scfabric_hardware_probe` — 别名 `academic_compute_probe`，容错探测本机 CPU、GPU 与科学计算库环境并生成可选基准核验记录。
24. `academic_cross_review` — 别名为 `cross_review_deliberate`。工具对多个模型的评审意见进行稀疏聚类，安排匿名交叉质询，并在汇总意见时保留少数意见及其依据。
