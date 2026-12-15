# academic-research-kernel `v3.2.0`

<!-- mcp-name: io.github.xngg1021/academic-research-kernel -->

[English](README.md) · [简体中文](README.zh-CN.md) · [交互式多分页总览](docs/index.html) · [快速入门](docs/getting-started.zh-CN.md) · [架构与 24 项工具](docs/kernel-architecture.zh-CN.md) · [实测案例与论文审计](docs/case-studies.zh-CN.md) · [分发与发布门禁](docs/distribution-release.zh-CN.md)

**离线优先的确定性论文统计核查、多文件 LaTeX 双盲投稿门禁与事务化 SQLite 证据状态内核，同时提供独立 `CLI`、零参数 `stdio MCP` 与 `7` 项工作流技能。**

大语言模型擅长顺畅概括论文大意，但在需要精确算术与外部事实核对的环节经常出错：阅读外部论文时容易顺着原文复述算错的 $p$ 值与失衡表格，或漏掉已撤稿文献与悬空引用；准备自有投稿时，单靠自然语言提示词也拦不住双盲 PDF 元数据里的作者实名残留、跨文件未定义标签与版面超页。

`academic-research-kernel` `3.2.0` 将自然语言阅读与确定性算子拆开，既可在终端直接运行，也可通过零参数入口 `academic-research-kernel-mcp` 或 `SKILL.md` 一行接入各类智能体客户端：

```bash
uv tool install "academic-research-kernel[research]==3.2.0"
academic-research-kernel verify-work "10.1038/nature14539" --normalize-only
# -> {"input": "10.1038/nature14539", "type": "doi", "value": "10.1038/nature14539", "canonical": "https://doi.org/10.1038/nature14539"}
```

![academic-research-kernel v3.2.0 黑白分层架构图](docs/assets/architecture.zh-CN.svg)

---

## 按专题点入深入学习

| 专题分页入口 | 页面收录的核心内容 |
| :--- | :--- |
| **[交互式多分页总览 `docs/index.html`](docs/index.html)** | 零外部依赖的黑白双语交互门户，内置 `5` 个分页标签与五大宿主一键复制配置，并提供浏览器端整数百分比相容性 `GRIM` 实时沙盒与 `24` 项工具检索器。 |
| **[快速入门与 `v3.2` 简化说明](docs/getting-started.zh-CN.md)** | 两分钟安装初体验与 `v3.2.0` 简化配置对照表，如实区分自动安装依赖与按需延迟加载范围，并附 Claude Code 与 Codex 的接入命令，以及 Cursor 与 Hermes 的配置。 |
| **[实测案例与基准深度报告](docs/case-studies.zh-CN.md)** | 完整呈现 **`openai/math` `721` 篇 AI 生成数学手稿规模化取证与形式化落差对照**、**四大顶会七份快照主口径内 `276,114` 条官方正分评审**，另对 **`NeurIPS 2026` 公共镜像的六个队列**单列统计，以及 **`30` 例离线真值回归集**与 **`60` 篇四臂对照负向消融**。 |
| **[内核架构与 24 项工具手册](docs/kernel-architecture.zh-CN.md)** | 黑白分层架构图展示 `41` 个模块与 `107` 条受检依赖边。手册还说明 `13` 张公开表与 `14` 张导入用 `STRICT` 侧表，并列出导入校验边界和 `24` 项 MCP 工具。 |
| **[分发打包与发布门禁](docs/distribution-release.zh-CN.md)** | 页面说明 `wheel` 与 `sdist` 打包范围，对比 `v3.1.0` 便携 JSON 迁移和 `2.x -> 3.0.0+` 接口兼容方式，并介绍单次读取归档字节的发布核验。 |

---

## 一、两分钟快速上手与 `v3.2.0` 环境简化说明

先安装 [uv](https://docs.astral.sh/uv/getting-started/installation/)，随后在 Python `3.10` 至 `3.14` 任一环境下直接调用；顶层包通过 `PEP 562` 按需导出，不在包导入时提前加载 `scipy` 与 `statsmodels`：

```bash
# 方式一：独立命令行工具，面向科研人员与持续集成脚本，日常离线核查无需配置任何密钥
uv tool install "academic-research-kernel[research]==3.2.0"
academic-research-kernel doctor
academic-research-kernel lint-submission ./manuscript/main.tex --venue iclr --phase submission --check-academic-style

# 方式二：零参数 stdio MCP 服务，提供 24 项确定性工具，支持 2024-11-05 至 2026-07-28 协议协商
claude mcp add academic-research-kernel -- uvx --from "academic-research-kernel[research]==3.2.0" academic-research-kernel-mcp
codex mcp add academic-research-kernel -- uvx --from "academic-research-kernel[research]==3.2.0" academic-research-kernel-mcp

# 方式三：智能体技能包，可安装 Hermes 七技能插件或导出独立便携技能目录
hermes plugins install xngg1021/academic-research-kernel --no-enable && hermes plugins enable academic-skills
academic-research-kernel research skill --output ./audit-paper
```

**`v3.2.0` 相比 `v3.1.0` 简化了哪些入门环节**，完整对比表见 [`docs/getting-started.zh-CN.md`](docs/getting-started.zh-CN.md)：
- **解除插件 Python `3.12` 硬编码限制**：`mcp.json` 不再强制要求 `--python 3.12`，本机已安装的 Python `3.10` 至 `3.14` 均可开箱运行。
- **新增零参数独立入口与跨平台无损管道**：直接指定 `academic-research-kernel-mcp` 即可启动服务，原生修复 Windows 二进制管道与 Winsock 超长等待分段，并支持大于 `1024` 描述符的 POSIX `poll()`。
- **免手配外部软件且日常零环境变量**：`uv` 或 `pip` 在隔离环境中自动装齐 `jsonschema` 与 `numpy` 以及 `scipy` 与 `statsmodels`，附加 `[research]` 时一并装好 `pypdf==7.0.0` 与 `fonttools==4.65.0`，全程无需手装 R 语言或 LaTeX 发行版。`doctor` 会加载 `jsonschema`。若要在磁盘 SQLite 库中签发或核验绑定内核执行的收据，须将 `ARK_EXECUTION_KEY_HEX` 设为 64 个十六进制字符。

---

## 二、四组实测证据与可复核收据速览

下表每项实测数字均绑定可重跑脚本或 `SHA-256` 收据，完整样本分母、复现命令与适用范围详见 [`docs/case-studies.zh-CN.md`](docs/case-studies.zh-CN.md)：

| 实测专题与样本基数 | 核心检出结果与量化观察 | 适用范围与原始收据 |
| :--- | :--- | :--- |
| **`openai/math` AI 数学手稿审计**：`721` 篇 `.tex` 手稿、`373` 个结果族与约 `277` 万行源码 | 随包 `lint-submission` 与 `research prepare` 在 `86.1 s` 内直接检出 **`141` 篇占 `19.6%` 含 `645` 条未引用悬空书目** `UNCITED_BIBLIOGRAPHY_ENTRY` 与 **`9` 篇含 `342` 处未解标签引用** `UNRESOLVED_REFERENCE`；配套语料研究脚本另统计出 **`448` 篇占 `62.1%` 摘要强结论缺定理 `\ref` 锚点**与 **`387` 篇占 `53.7%` 构成的 `593` 条伴随预印本互引边**，其中单篇命题 `3.1` 符号错误沿该链导致 `2` 篇 K3 Hodge 手稿一同撤回，`lean/formalization.yaml` 主结论独立手稿覆盖 `175/721` 占 `24.3%` 且 **`46/245`** 份说明标注核心条款 `not included` | 对 `microtype[final]` 保持零误报；`UNCITED_BIBLIOGRAPHY_ENTRY` 测度文末列目未被正文引用而非伪造外部 DOI，外部批跑脚本与第三方手稿语料不随安装包分发，详见[案例一全文](docs/case-studies.zh-CN.md) |
| **四大 AI 顶会七份公开审稿快照 `2025–2027`**：主口径包括 `83,364` 篇去重投稿与 `276,114` 条官方正分评审；全镜像去重后为 `88,727` 篇 | **`NeurIPS 2026`** 全镜像六个队列的 `9,390` 篇投稿共 `29,480` 条评审。主轨录用队列有 `7,897` 篇有分稿，每篇有分稿平均收到 `3.13` 条评审。主轨评审词数中位数为 **`494` 词**，`2025` 年为 `389` 词。主轨全员同分率为 **`22.43%`**，比独立抽样基线 **`17.30%`** 高 `5.13` 个百分点，与 `2025` 年的 `5.04` 个百分点接近。立场论文轨按 `1–5` 分 `agreement` 量表单独统计。**`ICLR 2027`** 反驳后快照覆盖 `40,777` 篇有分稿，全员同分率为 **`25.92%`** 对基线 **`13.84%`**；独立的 `ICLR 2026` 主题词收据中，口头报告组的提及率为 **`48.2%`**，桌拒组为 **`63.6%`** | 离线描述性分群基线；全员同分率与主题词提及率不得直接换算为机器代审比例或论文硬伤率，见[v2 收据 JSON](https://github.com/xngg1021/academic-research-kernel/blob/main/docs/benchmarks/peer-review-forensics-2025-2027-v2.json) |
| **`30` 例真实撤稿与统计误差回归集**：`16` 例冻结引文撤稿加 `14` 例统计与门禁 | 书目与撤稿轨 **`TP=10, TN=6, FP=0, FN=0`**；统计与门禁轨 **`TP=8, TN=5, FP=1, FN=0`**；合计 **`TP=18, TN=11, FP=1, FN=0`** | 公开披露 `S14` 即 `t(15)=2.3, p=.033` 在一位小数粗舍入点值复算下的唯一已知假阳性，`--offline` 对照 `v3.0.0` 冻结收据逐行校验实质结果，见[收据 JSON](https://github.com/xngg1021/academic-research-kernel/blob/main/docs/benchmarks/real-world-audit-benchmark-v1.json) |
| **`60` 篇外部论文 `120` 条论断四臂消融**：配套外部评测包，由 `gpt-6.2-sol` 执行与 `gpt-6.2-astra` 复核 | 无状态工具组 `Arm-C` 在 `S1` 野生统计层实现零漏放即 **`29/30`**，而旧版硬门禁 `Arm-D` 得 `111/120` 且 `58/60` 完赛，对比自由问答 `116/120` 暴露了 `0.60` 标题词袋阈值碰撞 | 直接推动 `v3.1.0+` 对词项 Jaccard 不低于 `0.85` 的非逐字一致标题返回三值 `"uncheckable"`，硬门禁严格限定于精确数学与哈希不变量，见[案例四全文](docs/case-studies.zh-CN.md) |

---

## 三、七大工作流技能与任务分流表

自 `3.0.0` 起将旧版按脚本拆分的十四项目录统一收拢为七项面向具体科研任务的技能：

| 技能目录 | 具体任务与能力范围 | 常用子命令与 MCP 工具 |
| :--- | :--- | :--- |
| [`skills/audit-paper`](skills/audit-paper/SKILL.md) | 核查外部论文的统计结果与复现清单。表格取证还检查分区守恒与存储带宽下界。 | `research` 与 `repro-checklist`；`ledger`；`table-forensics`；`academic_recompute_statistics` 与 `academic_table_forensics` |
| [`skills/verify-citations`](skills/verify-citations/SKILL.md) | 双源核对 DOI 与元数据，基于 SQLite 监控撤稿与新文献并定位合法开放获取全文 | `verify-work` 与 `retraction-watch`、`collect-corpus` 与 `locate-oa` |
| [`skills/audit-peer-review`](skills/audit-peer-review/SKILL.md) | 离线统计 OpenReview 公开评审分数、篇幅和同分基线并盘点配套代码仓 | `openreview-audit` 与 `repo-forensics`、`academic_openreview_audit` |
| [`skills/meta-analysis`](skills/meta-analysis/SKILL.md) | 合并多项研究固定与随机效应量，执行亚组检验、加权最小二乘元回归与发表偏倚诊断 | `meta-analyze` 与 `bibliography`、`academic_meta_analyze` |
| [`skills/check-submission`](skills/check-submission/SKILL.md) | 投稿前检查**自有待投稿稿件**：核对多文件 LaTeX 页数规范与双盲匿名残留，校验论断锚点并渲染三线表 | `lint-submission` 与 `sanitize-submission`、`generate-table` 与 `check-venue` |
| [`skills/cross-review`](skills/cross-review/SKILL.md) | 组织多模型独立盲审、错位匿名质询与绑定哈希的保留少数派证据复核 | `cross-review` 与 `academic_cross_review` |
| [`skills/compute-math`](skills/compute-math/SKILL.md) | 容错探测处理器与已装科学计算库环境，生成实测基准记录并路由数理计算任务 | `compute-probe` 与 `academic_scfabric_hardware_probe` |

---

## 四、常用端到端工作流与本地验收门禁

示例中的输入路径指向您自己的文件。`sanitize-submission` 只报告身份残留，不会改写投稿文件。`retraction-watch --live` 会发起网络请求。

```bash
# 工作流一：核查外部论文表格守恒，并在事务型 SQLite STRICT + WAL 状态库中追踪撤稿
academic-research-kernel research prepare ./paper.pdf --project ./paper-state
academic-research-kernel table-forensics --input ./table-spec.json
academic-research-kernel retraction-watch --dois "10.1038/nature14539" --state-db ./watch.sqlite3 --live

# 工作流二：扫描自有投稿的身份残留，再检查多文件 LaTeX 与已编译 PDF
academic-research-kernel sanitize-submission ./submission-dir --forbidden-token "Author Name"
academic-research-kernel lint-submission ./submission-dir/main.tex \
  --venue iclr --phase submission --pdf ./submission-dir/main.pdf \
  --ceg ./ceg.json --require-ceg-binding --check-academic-style
```

这些命令须在开发检出目录运行。装包验收分别在两个隔离虚拟环境中检查直接构建的 wheel 与从源码包重建的 wheel：

```bash
uv lock --check
uv run --frozen --extra qa --extra research pytest -q tests
uv build --no-create-gitignore
uv run --frozen --extra qa --no-editable python -m twine check --strict dist/*
uv run --frozen --extra qa --extra research python -m academic_research_kernel.release_gate --package-acceptance --dist dist
```

---

## 五、作者与许可证

作者为 Junfu Shi，笔名 SJF，GitHub 账号 `xngg1021`。本仓库受保护的项目材料在 [LICENSE-APPLICATION.md](LICENSE-APPLICATION.md) 规定范围内适用 **Source Lineage License 1.0**，标识符为 `LicenseRef-Source-Lineage-1.0`；来源谱系与保留上游 MIT 文件的 SHA-256 清单见 [SLL-APPLICATION.json](SLL-APPLICATION.json) 与 [SOURCE-LINEAGE.md](SOURCE-LINEAGE.md)，以及 [LICENSE-HISTORY.md](LICENSE-HISTORY.md) 与 [REPOSITORY-IDENTITY.md](REPOSITORY-IDENTITY.md)。SLL 1.0 允许学术与商业自由使用及修改，同时允许重分发与闭源扩展，前提是保留规定的许可与来源声明；单纯通过 `pip` 或 `uv` 安装并在本地运行或提供网络服务且不对外分发受保护副本时，调用方自有仓库无需开源也无需附加服务署名；若对外分发未修改或修改后的受保护材料，须按 [LICENSE](LICENSE) 第 `3.2` 条与第 `4` 至第 `6` 条表明 SLL 1.0 继续适用于相关上游权利，随附未修改的 [LICENSE](LICENSE) 全文，保留所附相关的版权许可声明与免责声明及来源谱系信息，见 [LICENSE-APPLICATION.md](LICENSE-APPLICATION.md) 与 [SOURCE-LINEAGE.md](SOURCE-LINEAGE.md)，并在分发修改材料时标明已作修改且保留既有的在先修改说明；较大作品的附加条款不得限制或覆盖本许可证就受保护材料授予的权利，分发亦不得歪曲来源谱系或暗示原作者背书与官方地位。本段仅为非规范性导读，[tests/upstream/LICENSE](tests/upstream/LICENSE) 等第三方测试文件继续适用各自原有许可证。
