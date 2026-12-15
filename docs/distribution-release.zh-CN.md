# 分发打包、便携 JSON 迁移与四道发布门禁 `v3.2.0`

[返回主页](../README.zh-CN.md) · [English](distribution-release.md) · [交互式总览首页](index.html) · [快速入门与宿主接入](getting-started.zh-CN.md) · [内核架构与 24 项工具](kernel-architecture.zh-CN.md) · [实测案例与基准验证](case-studies.zh-CN.md)

## 安装包与扩展依赖结构

`academic-research-kernel` `3.2.0` 以单一纯 Python wheel 包与可复现源码发行包 `sdist` 分发，支持 Python `3.10` 至 `3.14`：

```bash
# 核心 CLI、零参数 stdio MCP 服务以及统计与荟萃分析引擎
uv tool install "academic-research-kernel==3.2.0"

# 推荐安装：附带受控子进程数字 PDF 解析能力 pypdf==7.0.0 与 fonttools==4.65.0
uv tool install "academic-research-kernel[research]==3.2.0"
academic-research-kernel doctor
```

| 依赖分组 | 包含组件与工程用途 |
| --- | --- |
| 基础安装 | `jsonschema>=4.23,<5` 与 `numpy>=1.26,<3`，以及 `scipy>=1.11,<2` 与 `statsmodels>=0.14,<0.16`。统计计算与 Schema 校验按需加载依赖；SQLite 核心操作、命令行分发与 MCP 握手使用 Python 标准库。 |
| `[research]` | `pypdf==7.0.0` 与 `fonttools==4.65.0`，供隔离子进程提取 PDF 页面正文、`/Info` 元数据字典及 `XMP` 数据流。 |
| `[qa]` | `pytest>=8,<10` 与 `build>=1.2,<2`，以及 `twine>=6,<7` 与 `pyyaml>=6,<7`。Python `3.10` 另需 `tomli>=2,<3`。这组依赖用于运行测试、检查发行包元数据和技能文件头部。 |

> **运行时 wheel 与源码发行包的区别**：wheel 包含 `academic_research_kernel/` 和发行元数据，包内有 26 份 JSON Schema 和 7 项便携技能。`sdist` 收录 `src/academic_research_kernel/` 及顶层的 `schemas/` 与 `skills/` 镜像，也包含 `examples/` 与 `tests/`。它还收录双语 README、`docs/` 下的双语专题页与架构图 `docs/assets/architecture*.svg`，以及许可和谱系文件。`tools/benchmarks/` 的基准运行脚本与 `docs/benchmarks/` 的基准回执随 `sdist` 分发，不进入运行时 wheel。
>
> `sdist` 解包后可以运行包内测试，也可以核对 Schema 镜像、README 链接与图像，以及归档内含有输入的基准。`--package-acceptance` 会分别安装原始 wheel 与从 `sdist` 重建的 wheel 并运行验收。`sdist` 不包含 `.github/workflows/`，依赖工作流文件的断言不会在解包目录中执行。

---

## 确定性构建与四道发布门禁

以下命令从发布版本的 Git 检出目录运行，与 `.github/workflows/qa.yml` 中 `distribution-build` 作业一致。发布门禁实现在 `src/academic_research_kernel/release_gate.py`。门禁在 Python `3.11` 及以上使用 `tomllib` 读取打包配置，在 Python `3.10` 使用 `tomli`。

```bash
# 1. 核对锁文件并构建 sdist 与 wheel
uv lock --check
export SOURCE_DATE_EPOCH="$(git show -s --format=%ct HEAD)"
uv build --no-create-gitignore

# 2. 在冻结的 QA 环境内严格检查包元数据与长描述渲染
uv run --frozen --extra qa --no-editable python -m twine check --strict dist/*

# 3. 仓外隔离虚拟环境安装、doctor 自检、技能导出与双入口 stdio MCP 真实 JSON-RPC 往返验收
PYTHONPATH=src python -m academic_research_kernel.release_gate --package-acceptance --dist dist
```

发布者须在 `main` 上手动触发 `.github/workflows/publish-pypi.yml`，并填写确切的 `version` 与附注 `tag`。工作流按以下顺序核验：
1. **`--validate-target` 标签校验**：门禁确认 `vX.Y.Z` 为附注 Git 标签，指向 `origin/main` 可达的提交，并核对该提交的 `src/academic_research_kernel/_version.py` 是否与请求版本一致。
2. **发布清单与 PyPI 上传计划**：门禁先根据 `SLL-APPLICATION.json` 核对许可证与保留文件的哈希，再检查 `release-manifest.json`、`SHA256SUMS` 与 `server.json` 以及两种发行包。`sdist` 的必需文件包括 `uv.lock`、`requirements-qa.txt` 和 `CHANGELOG.md`。每次检查归档时，门禁对同一次读取的字节执行隐私扫描与哈希计算，隐私检查报错时会隐去敏感细节。工作流查询 PyPI JSON 接口，只安排上传缺失的文件；同名且哈希与大小相符的文件会跳过，存在冲突则中止。
3. **`twine check --strict` 与 `--package-acceptance` 安装验收**：Twine 检查元数据与长描述；发布门禁根据 `pyproject.toml` 的收录清单及源码核对 `sdist` 的文件集合与字节，并检查 `skills/` 镜像。它也将两份 wheel 与包源码比较，核对 `RECORD` 的覆盖范围、`SHA-256` 哈希和文件大小，以及 `entry_points.txt` 的两个控制台入口。门禁分别在仓外的 `isolated-venv-wheel` 与 `isolated-venv-sdist` 环境中安装 wheel，运行 `doctor` 并导出技能。`academic-research-kernel mcp` 与 `academic-research-kernel-mcp` 两个入口都须通过 `stdio` JSON-RPC 检查：`tools/list` 返回 24 项工具，且 `tools/call` 的调用结果符合预期。验收通过后，工作流才经由 `OIDC` 受信任发布通道上传缺失文件。
4. **`--distribution-smoke` 线上版本冒烟检查**：工作流确认 PyPI 上的两份制品与发布包一致后，通过 `uvx --no-cache` 运行固定版本的冒烟检查。门禁在临时目录中启动子进程，并从子进程环境中移除 `PYTHONPATH` 与 `PYTHONHOME`，同时移除 `VIRTUAL_ENV`。

---

## 从 `v3.1.0` 向 `v3.2.0` 迁移便携 JSON 文件

单份合法的 `v3.1.0` 学术论断与证据关联 `CEG` 或研究决策与失败记录 JSON 文档可直接导入空白 `v3.2.0` 数据库并保持原摘要不变。仅有一处旧版导出兼容项需要显式转换：当某条决策引用一条阴性结果 `negative_result` 作为依据时，`v3.1.0` 曾误将 `basis_kind` 写为 `"decision"`，而 `v3.2.0` 的严格导入校验会拒绝这一类型错配。

若原始 `v3.1.0` SQLite 数据库文件仍在，直接使用 `v3.2.0` 以只读模式打开并重新导出即可；若仅保留了旧版 JSON 文件，请保留原件并调用 `academic_research_kernel.interop.normalize_historical_export(original)`。该函数会返回一份修正了 `basis_kind` 并重新计算 `ledger_digest` 与 `ledger_id` 的独立 `document` 副本，同时在外层信封中保留标识原件的 `source_ledger_digest` 与标识修正副本的新 `ledger_digest`。

若一份未携带载荷摘要的 `v3.1.0` 图谱与另一份研究决策记录引用了同名 `artifact_id`，`v3.2.0` 导入器不会仅凭名称假定二者指向同一版本载荷，而会以 `undetermined artifact revision` 安全拒收第二份文档。此时只需用 `v3.2.0` 只读打开原库 `ResearchStateDB(path, readonly=True)`，调用 `export_ceg_dict()` 与 `export_decision_ledger_dict()` 重新导出一对带完整摘要的 JSON 文件，即可以任意先后顺序无损并入目标数据库。

---

## 旧版 `2.x -> 3.x` 兼容适配对照表

| 模块范围 | 旧版 `2.x` 接口形态 | `3.x` 现行行为与兼容适配约定 |
| --- | --- | --- |
| 包结构与 MCP 入口 | `python scripts/mcp_server.py` 共 `18` 项工具 | `academic-research-kernel mcp` 共 `24` 项工具，完整保留原有 `18` 项工具名并新增 `6` 项。`v3.2.0` 另提供独立入口 `academic-research-kernel-mcp`。 |
| 统计重算与表格核验 | `target_power` 与 `sample_ratio`、`p_value_decimals` 与 `required-sample-size`，外加混在统计工具内的表格扁平字段 | `academic_recompute_statistics` 完整保留上述统计功效参数并同时输出 `required_sample_size` 与旧别名 `required_n`；表格分区、消融表与物理带宽参数独立至 `academic_table_forensics`。 |
| 学术三线表生成 | `receipt-to-latex` JSON 封装输出 | `receipt-to-latex` 默认输出兼容 JSON，`generate-table` 默认输出原生 `booktabs` LaTeX 代码。两条命令均支持 `--format {auto,json,tex}`。 |
| 投稿前规范检查 | 返回字典中的 `hits` 列表 | 同时返回规范字段 `findings` 与兼容别名 `hits`。 |
| 状态持久化与旧版信封 | 多文件 JSON 快照与内联 `graph` 或 `ledger` 追溯 | `--state-db` 指定采用 `STRICT` 与 `WAL` 的 SQLite 状态库。内核把库的 `user_version` 从 `3` 自动迁移到 `4`，校验、入库和追溯工具仍支持旧信封。旧版撤稿监控 JSON 可通过 `--import-legacy-json` 一次性导入。 |
| 多模型交叉审议内联回复 | 未绑定哈希的纯字符串 `challenge_replies` | `academic_cross_review` 要求传入绑定 `bundle_sha256` 的两步核验信封与逐行锚定裁决文本，任何未绑定纯字符串或混杂非裁决行的输入均按失败关闭处理。 |
| 硬件算力探测与后端准入 | 多脚本 `scripts/scfabric/*` | 收敛为 `compute-probe --receipt [--measure-candidates]` 与 `academic_scfabric_hardware_probe`，未实测外部候选统一标记为 `REFERENCE` / `unverified_external_candidate`。 |
