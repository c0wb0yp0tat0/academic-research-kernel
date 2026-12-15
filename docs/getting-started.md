# Quick Start, Environment Onboarding & Host Wiring (`v3.2.0`)

[Home (`README.md`)](../README.md) · [简体中文](getting-started.zh-CN.md) · [Interactive Portal (`index.html`)](index.html) · [Kernel Architecture](kernel-architecture.md) · [Empirical Case Studies](case-studies.md) · [Distribution & Release](distribution-release.md)

`academic-research-kernel` (`v3.2.0`) runs as a standalone command-line tool, a zero-argument `stdio MCP` server, a Python library, or a seven-skill agent bundle across Python `3.10` through `3.14` on Linux, macOS, and Windows.

---

## 1. What `v3.2.0` Simplifies for First-Time Users

Compared with `v3.1.0`, `v3.2.0` removes three practical onboarding friction points while keeping the underlying mathematical and schema guarantees intact:

| Area | `v3.1.0` Setup Requirement | `v3.2.0` Onboarding Experience |
| :--- | :--- | :--- |
| **Python runtime pinning in plugins** | `mcp.json` hardcoded `--python 3.12`, forcing hosts without Python `3.12` to fetch or configure an extra interpreter. | Hardcoded `3.12` pin removed. Any installed Python from `3.10` to `3.14` works out of the box. |
| **MCP server launch command** | Required passing a subcommand (`academic-research-kernel mcp`) and suffered from Windows text-mode `CR-CR-LF` pipe hazards on binary `Content-Length` frames. | Ships a dedicated zero-argument executable `academic-research-kernel-mcp` alongside legacy `mcp`, with binary-clean Windows pipes/Winsock and high-descriptor POSIX `poll()`. |
| **Top-level exports & cross-machine sharing** | Top-level `academic_research_kernel` exposed fewer convenience symbols; merging graph and decision records across machines required moving full SQLite files. | `PEP 562` lazy top-level exports expose `ResearchStateDB`, validators, and recomputation helpers without loading `scipy` or `statsmodels` on package import. CLI/MCP first-output latency also includes interpreter startup. The `ledger` actions `import-ceg` and `import-decisions` accept portable JSON; see preflight and transactional merge below. |

### Honest Dependency Breakdown (What Is Installed vs. Lazy-Loaded)

`uv tool install` automatically creates an isolated tool environment for `academic-research-kernel` and its dependencies. `pip install` uses the active or selected Python environment and does not create one. If you use `pip`, create and activate a virtual environment first.

Lazy loading speeds up startup without reducing the number of packages you download. The verifier does not require R, a LaTeX distribution, or a database server.

- **Core wheel dependencies** (installed automatically and loaded on demand; `doctor` loads `jsonschema`): `jsonschema>=4.23,<5`, `numpy>=1.26,<3`, `scipy>=1.11,<2`, and `statsmodels>=0.14,<0.16`.
- **Recommended `[research]` extra** (for untrusted PDF text, `/Info`, and `XMP` extraction inside isolated `python -I -c` worker subprocesses): `pypdf==7.0.0` and `fonttools==4.65.0`.
- **Optional environment variables** (none required for local CLI checks or `:memory:` MCP sessions):
  - `ARK_EXECUTION_KEY_HEX`: Set a 64-character hexadecimal HMAC key when issuing or verifying execution-bound receipts in a disk-backed SQLite database. Ordinary database operations do not by themselves require the key.
  - `UNPAYWALL_EMAIL` / `OPENALEX_API_KEY`: Optional polite-pool contact email or quota key for live bibliographic and Open Access lookups (`doctor` and offline checks never touch the network).

---

## 2. Two-Minute Installation & Three First Commands

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then install the package with PDF support in one command:

```bash
uv tool install "academic-research-kernel[research]==3.2.0"
academic-research-kernel doctor --json
```

Try these three offline commands without configuring an API key. Replace `./manuscript/main.tex` with your draft’s entry file:

```bash
# 1. Normalize a scholarly identifier offline
academic-research-kernel verify-work "10.1038/nature14539" --normalize-only

# 2. Check a multi-file LaTeX draft against ICLR submission rules and uncited bibliography entries
academic-research-kernel lint-submission ./manuscript/main.tex --venue iclr --phase submission --check-academic-style

# 3. Export the audit-paper skill and its JSON schemas to a local directory
academic-research-kernel research skill --output ./audit-paper-skill
```

---

## 3. Wiring Into AI Coding & Research Hosts

### Claude Code CLI

```bash
# Zero-install ephemeral launch via uvx
claude mcp add academic-research-kernel -- uvx --from "academic-research-kernel[research]==3.2.0" academic-research-kernel-mcp

# Or point directly to an already-installed binary
claude mcp add academic-research-kernel -- academic-research-kernel-mcp
```

### OpenAI Codex CLI

```bash
codex mcp add academic-research-kernel -- uvx --from "academic-research-kernel[research]==3.2.0" academic-research-kernel-mcp
```

### Cursor, desktop MCP clients, and Gemini CLI

Use the zero-argument server entry in your host’s configuration. Cursor accepts this in `mcp.json`; for Gemini CLI, use `settings.json`. The executable must already be on the host’s `PATH`:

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

### Hermes Agent (7-Skill Plugin + Bundled MCP)

```bash
hermes plugins install xngg1021/academic-research-kernel --no-enable
hermes plugins enable academic-skills
```

---

## 4. Choosing Between `:memory:` and Disk-Backed SQLite State

- **Stateless checks & ephemeral sessions**: Tools such as `academic_recompute_statistics`, `academic_table_forensics`, `academic_meta_analyze`, `academic_pre_submission_lint`, `academic_double_blind_sanitize`, and default in-memory `stdio MCP` calls require zero database files and zero environment variables.
- **Persistent project tracking**: Select a disk database with `--state-db ./project.sqlite3` in the `ledger` or watch CLI, or with `db_path` where the MCP tool accepts it. Use a separate HMAC key setting only for execution-bound receipts as described above.
- **Portable JSON exchange**: Use `ledger --action export-ceg` or `ledger --action export-decisions` with `--state-db` and `--output`. To merge a JSON export, use `ledger --action import-ceg` or `ledger --action import-decisions` with `--state-db` and `--payload-file`.
- **Preflight and transactional merge**: MCP `claim_evidence_validate` and `decision_ledger_validate` can check an existing database read-only. Opening a closed `WAL` database this way leaves the main `.sqlite3` file bytes unchanged, but SQLite may create a zero-byte `-wal` file and a `-shm` shared-memory index. `import-ceg` and `import-decisions` reject malformed structures and schema violations before `BEGIN`. A top-level import uses `BEGIN IMMEDIATE` to check semantic constraints and conflicts against a stable snapshot before writing. Preflight rejection leaves `sqlite3.Connection.total_changes` unchanged. A storage error triggers `ROLLBACK` at the top level; nested transactions use `SAVEPOINT` and `ROLLBACK TO SAVEPOINT`. Rollback restores the records, not the change counter.
