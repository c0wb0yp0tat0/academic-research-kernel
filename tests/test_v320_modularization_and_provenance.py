"""Regression and architectural contract suite for academic-research-kernel v3.2.0."""
from __future__ import annotations

import ast
import importlib
from pathlib import Path
from typing import Any


REPO_ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = REPO_ROOT / "src" / "academic_research_kernel"


def test_state_db_decomposed_into_cohesive_submodules_preserving_public_identity() -> None:
    from academic_research_kernel import state_db, venue_template_manager

    expected_submodules = (
        "_state_execution_auth",
        "_state_validators",
        "_state_portable_io",
        "_state_ceg_decisions",
    )
    loaded = {
        sub: importlib.import_module(f"academic_research_kernel.{sub}")
        for sub in expected_submodules
    }
    assert len(loaded) == 4

    for mod_file in ("state_db.py", *(f"{s}.py" for s in expected_submodules)):
        lines = (PKG_DIR / mod_file).read_text(encoding="utf-8").splitlines()
        assert len(lines) < 1800, f"{mod_file} still exceeds 1800 lines ({len(lines)})"

    # Submodules must never import upward from state_db (acyclic dependency DAG)
    for sub in expected_submodules:
        tree = ast.parse((PKG_DIR / f"{sub}.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in ("state_db", "academic_research_kernel.state_db"):
                raise AssertionError(f"{sub}.py imports upward from state_db")

    required_reexports = (
        "ALLOWED_ARTIFACT_KINDS",
        "ALLOWED_LINEAGE_RELATIONS",
        "KIND_SCHEMA_MAP",
        "OMIT_PAYLOAD",
        "ResearchStateDB",
        "canonical_evidence_claim_digest",
        "canonical_literature_watch_key",
        "canonical_payload_from_execution",
        "compute_kernel_execution_id",
        "decode_content_payloads_map",
        "resolve_executed_artifact_payload",
        "validate_academic_evidence_payload",
        "validate_ceg_semantics",
        "validate_decision_ledger_semantics",
        "validate_lineage_receipt_semantics",
        "validate_receipt_ref_dict",
        "_get_kernel_exec_secret",
        "_compute_kernel_exec_hmac",
        "_compute_binding_hmac",
        "_verify_execution_row_dict",
    )
    for sym in required_reexports:
        assert hasattr(state_db, sym), f"Missing backward-compatible symbol state_db.{sym}"

    assert venue_template_manager.validate_ceg_semantics is state_db.validate_ceg_semantics
    assert state_db.validate_ceg_semantics is loaded["_state_validators"].validate_ceg_semantics


def test_mcp_server_decomposed_with_bounded_functions_and_monkeypatch_indirection(monkeypatch) -> None:
    import types
    from academic_research_kernel import mcp_server

    expected_submodules = (
        "_mcp_catalog",
        "_mcp_handlers",
        "_mcp_quant_handlers",
    )
    loaded = {
        sub: importlib.import_module(f"academic_research_kernel.{sub}")
        for sub in expected_submodules
    }
    assert len(loaded) == 3

    mcp_lines = (PKG_DIR / "mcp_server.py").read_text(encoding="utf-8").splitlines()
    assert len(mcp_lines) < 700, f"mcp_server.py still exceeds 700 lines ({len(mcp_lines)})"

    for mod_file in ("mcp_server.py", *(f"{s}.py" for s in expected_submodules)):
        src_text = (PKG_DIR / mod_file).read_text(encoding="utf-8")
        mod_line_count = len(src_text.splitlines())
        assert mod_line_count < 1300, f"{mod_file} exceeds 1300 lines ({mod_line_count})"
        tree = ast.parse(src_text)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                span = (node.end_lineno or node.lineno) - node.lineno + 1
                assert span < 420, f"{mod_file}:{node.name} exceeds 420 lines ({span})"

    # Verify monkeypatching lazy domain attributes on `mcp_server` intercepts split handlers
    sentinel = types.SimpleNamespace(
        resolve=lambda recs: [{"canonical_id": "work:patched-by-test", "count": len(recs)}]
    )
    monkeypatch.setattr(mcp_server, "identity", sentinel, raising=False)
    res = mcp_server.handle_tool_call("research_object_resolve", {"record": {"title": "Sentinel Paper"}})
    assert res["resolved"][0]["canonical_id"] == "work:patched-by-test"


def test_computation_artifact_rejects_vacuous_verified_true_while_preserving_unverified_compat() -> None:
    import pytest
    from academic_research_kernel.state_db import ResearchStateDB

    # Mirror contract: top-level schemas/ and package schemas/ must stay byte-identical
    top_schema = (REPO_ROOT / "schemas" / "computation-artifact.schema.json").read_bytes()
    pkg_schema = (PKG_DIR / "schemas" / "computation-artifact.schema.json").read_bytes()
    assert top_schema == pkg_schema

    with ResearchStateDB(":memory:") as db:
        # Ryan's exact #54572 vacuous artifact (`result: ""`, `verified: True`) must be rejected
        for vacuous_res in ("", "   \n\t ", None):
            with pytest.raises(ValueError, match="Schema validation failed|verified=True"):
                db.register_artifact(
                    "bad-comp-vacuous",
                    "computation_artifact",
                    {
                        "expression": "pytest test_fuzzy_guard.py",
                        "backend": "sha256sum",
                        "result": vacuous_res,
                        "verified": True,
                    },
                )

        # Contradictory `verified: True` paired with non-empty `verification_error` must also fail
        with pytest.raises(ValueError):
            db.register_artifact(
                "bad-comp-err",
                "computation_artifact",
                {"expression": "1+1", "result": 2, "verified": True, "verification_error": "timeout"},
            )

        # Backward compatibility: `verified: False`, `verified: None`, or omitted `verified` remain allowed even with empty result
        r_unver = db.register_artifact(
            "compat-unver-empty",
            "computation_artifact",
            {"expression": "pending_run()", "result": "", "verified": False},
        )
        assert r_unver["status"] == "accepted"

        r_null = db.register_artifact(
            "compat-null-ver",
            "computation_artifact",
            {"expression": "exploratory_expr", "verified": None},
        )
        assert r_null["status"] == "accepted"

        # Legitimate non-empty verified computation succeeds
        r_good = db.register_artifact(
            "good-comp",
            "computation_artifact",
            {"expression": "6 passed", "result": {"passed": 6, "failed": 0}, "verified": True},
        )
        assert r_good["status"] == "accepted"


def test_ceg_provenance_summary_and_strict_provenance_gate(tmp_path: Path) -> None:
    import json
    from academic_research_kernel import cli, mcp_server
    from academic_research_kernel.state_db import ResearchStateDB

    db_file = tmp_path / "ext_only.sqlite"
    ceg_json = tmp_path / "ext_only_ceg.json"

    with ResearchStateDB(db_file) as db:
        db.register_artifact("ext-art-1", "computed_evidence", {"metric": 0.99})
        db.add_claim("c-ext", "Caller-asserted claim without kernel execution", evidence=[("ext-art-1", "supports", "L1")])
        exported = dict(db.export_ceg_dict())
    ceg_json.write_text(json.dumps(exported, indent=2), encoding="utf-8")

    # Default validation stays 100% backward-compatible (`valid: True`), while surfacing explicit provenance counts
    res_lenient = mcp_server.handle_tool_call("claim_evidence_validate", {"ceg": exported})
    assert res_lenient["valid"] is True
    summary = res_lenient["provenance_summary"]
    assert summary["kernel_executed_support_edges"] == 0
    assert summary["external_unverified_support_edges"] == 1
    assert summary["unverified_support_claim_ids"] == ["c-ext"]

    # Opt-in `strict_provenance=True` rejects claims backed solely by caller-asserted external_unverified anchors
    res_strict = mcp_server.handle_tool_call(
        "claim_evidence_validate", {"ceg": exported, "strict_provenance": True}
    )
    assert res_strict["valid"] is False
    assert any("strict_provenance" in e for e in res_strict["errors"])

    # CLI `--strict-provenance` and offline `--payload-file` validation return non-zero on unverified support
    assert cli.main(["ledger", "--db", str(db_file), "--action", "validate-ceg"]) == 0
    assert cli.main(["ledger", "--db", str(db_file), "--action", "validate-ceg", "--strict-provenance"]) == 1
    assert cli.main(["ledger", "--action", "validate-ceg", "--payload-file", str(ceg_json), "--strict-provenance"]) == 1

    # Kernel-executed statistical recomputation bound into CEG passes `strict_provenance=True`!
    mcp_server.reset_session_db()
    exec_out = mcp_server.handle_tool_call(
        "academic_check_percentage", {"count": 18, "sample_size": 20, "percent": 90.0, "decimals": 1}
    )
    mcp_server.handle_tool_call(
        "research_artifact_ingest",
        {
            "artifact_id": "kern-quant-1",
            "kind": "quantitative_audit",
            "execution_id": exec_out["execution_id"],
            "require_kernel_execution": True,
        },
    )
    mcp_server.handle_tool_call(
        "claim_evidence_add",
        {
            "claim_id": "c-kern",
            "claim_text": "18 of 20 equals 90.0%",
            "evidence": [{"artifact_id": "kern-quant-1", "stance": "supports"}],
        },
    )
    kern_ceg = dict(mcp_server.get_session_db().export_ceg_dict())
    res_kern_strict = mcp_server.handle_tool_call(
        "claim_evidence_validate", {"ceg": kern_ceg, "strict_provenance": True}
    )
    assert res_kern_strict["valid"] is True
    assert res_kern_strict["provenance_summary"]["kernel_executed_support_edges"] == 1
    assert res_kern_strict["provenance_summary"]["unverified_support_claim_ids"] == []


def test_cross_version_historical_ceg_and_decision_import_roundtrip(tmp_path: Path) -> None:
    import json
    from academic_research_kernel import cli, interop
    from academic_research_kernel.state_db import ResearchStateDB

    # 1. Export a v3.1-shaped CEG & Decision Ledger from one DB and import into a fresh DB via CLI
    src_db = tmp_path / "v31_src.sqlite"
    ceg_file = tmp_path / "exported_ceg.json"
    dec_file = tmp_path / "exported_decisions.json"
    with ResearchStateDB(src_db) as db:
        db.register_artifact("ev-hist-1", "computed_evidence", {"score": 25, "max": 40})
        db.add_claim("c-root", "Reply scored 25/40 under strict check", evidence=[("ev-hist-1", "supports", "sec-1")])
        db.add_claim("c-child", "Downstream synthesis depends on reply score")
        db.add_claim_relation("c-child", "c-root", "depends_on")
        db.record_decision("d-1", "Initial threshold baseline", verdict="positive", artifact_id="ev-hist-1")
        db.record_decision(
            "d-2",
            "Abandoned regex-only scorer",
            entry_kind="negative_result",
            action="negative_result",
            verdict="negative",
            basis_decision_id="d-1",
            initial_state="pruned",
            metadata={"rationale": "Keyword mention inflated score to 40/40"},
        )
        ceg_file.write_text(json.dumps(dict(db.export_ceg_dict()), indent=2), encoding="utf-8")
        dec_file.write_text(json.dumps(dict(db.export_decision_ledger_dict()), indent=2), encoding="utf-8")

    dst_db = tmp_path / "v32_reloaded.sqlite"
    assert cli.main(["ledger", "--db", str(dst_db), "--action", "import-ceg", "--payload-file", str(ceg_file)]) == 0
    assert cli.main(["ledger", "--db", str(dst_db), "--action", "import-decisions", "--payload-file", str(dec_file)]) == 0
    assert cli.main(["ledger", "--db", str(dst_db), "--action", "validate-ceg"]) == 0
    assert cli.main(["ledger", "--db", str(dst_db), "--action", "validate-decisions"]) == 0

    # 2. Legacy v2.x academic evidence receipt normalizes cleanly into CEG format and imports without loss
    legacy_v2 = {
        "schema_version": "1.0",
        "query": "10.1038/nature14539",
        "claims": [
            {
                "claim": "Deep learning representation claim",
                "evidence_type": "metadata",
                "source": "openalex",
                "locator": "abstract",
                "support_status": "supported",
            }
        ],
    }
    norm_doc = interop.normalize_historical_export(legacy_v2)
    assert norm_doc["kind"] == "claim_evidence_graph"
    with ResearchStateDB(":memory:") as mem_db:
        imp_res = mem_db.import_ceg_dict(norm_doc["document"])
        assert imp_res["imported_claims"] == 1
        re_exported = dict(mem_db.export_ceg_dict())
        assert len(re_exported["claims"]) == 1


def test_cli_doctor_json_auto_detection_on_output_file(tmp_path: Path, capsys) -> None:
    import json
    from academic_research_kernel import cli

    out_json = tmp_path / "kernel-doctor.json"
    rc = cli.main(["doctor", "--output", str(out_json)])
    assert rc == 0
    parsed_file = json.loads(out_json.read_text(encoding="utf-8"))
    assert parsed_file["status"] == "ok"
    captured = capsys.readouterr().out
    assert json.loads(captured)["status"] == "ok"


def test_pep562_lazy_top_level_exports_zero_cold_scipy_overhead() -> None:
    import subprocess
    import sys
    import academic_research_kernel as ark

    import os
    probe = (
        "import sys, academic_research_kernel as ark; "
        "assert 'scipy' not in sys.modules and 'statsmodels' not in sys.modules; "
        "assert hasattr(ark, '__version__'); "
        "res = ark.p_from_t(2.0, 20); "
        "assert 0.05 < res['recomputed'] < 0.06"
    )
    env_sub = os.environ.copy()
    env_sub["PYTHONPATH"] = str(REPO_ROOT / "src")
    proc = subprocess.run([sys.executable, "-B", "-c", probe], env=env_sub, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr

    for sym in (
        "ResearchStateDB",
        "validate_ceg_semantics",
        "validate_decision_ledger_semantics",
        "validate_lineage_receipt_semantics",
        "validate_computation_artifact_semantics",
        "normalize_historical_export",
        "cohens_d",
        "p_from_t",
        "p_from_f",
        "p_from_chi2",
        "z_from_beta_se",
        "check_ci_consistency",
        "or_rr_from_2x2",
        "achieved_power_ttest",
        "check_p_match",
        "check_percentage",
    ):
        assert callable(getattr(ark, sym)), f"Top-level lazy export missing: ark.{sym}"


def test_mcp_json_harness_neutral_and_standalone_script_declared() -> None:
    import json
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover
        import tomli as tomllib  # type: ignore[import-not-found]

    pyproj = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    scripts = pyproj["project"]["scripts"]
    assert scripts.get("academic-research-kernel") == "academic_research_kernel.cli:main"
    assert scripts.get("academic-research-kernel-mcp") == "academic_research_kernel.mcp_server:main"

    mcp_cfg = json.loads((REPO_ROOT / "mcp.json").read_text(encoding="utf-8"))
    srv_cfg = mcp_cfg["mcpServers"]["academic-skills"]
    assert srv_cfg["type"] == "stdio"
    assert srv_cfg["command"] == "uv"
    assert "academic-research-kernel-mcp" in srv_cfg["args"]
    raw_mcp_text = (REPO_ROOT / "mcp.json").read_text(encoding="utf-8")
    assert "3.12" not in raw_mcp_text


def test_mcp_stdio_partial_frame_timeout_and_2025_03_26_batch_protocol() -> None:
    import io
    import json
    import time
    from academic_research_kernel import mcp_server

    class _StallingPartialHeaderStream(io.RawIOBase):
        def __init__(self) -> None:
            self._sent_prefix = False

        def readable(self) -> bool:
            return True

        def read(self, size: int = -1) -> bytes:
            if not self._sent_prefix:
                self._sent_prefix = True
                return b"Content-Length: 42"
            time.sleep(0.30)
            return b""

        def readline(self, size: int = -1) -> bytes:
            if not self._sent_prefix:
                self._sent_prefix = True
                time.sleep(0.30)
                return b"Content-Length: 42"
            time.sleep(0.30)
            return b""

    out_stall = io.BytesIO()
    t0 = time.monotonic()
    rc_stall = mcp_server.serve_stream(_StallingPartialHeaderStream(), out_stall, partial_frame_timeout_s=0.08)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.8
    assert rc_stall != 0 or b"-32700" in out_stall.getvalue()
    assert b"-32700" in out_stall.getvalue()

    # Multi-header LSP framing + `2025-03-26` JSON-RPC 2.0 batch execution
    def _lsp(obj) -> bytes:
        raw = json.dumps(obj).encode("utf-8")
        return (
            b"Content-Type: application/vscode-jsonrpc; charset=utf-8\r\n"
            + f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
            + raw
        )

    stream_202503 = (
        _lsp({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})
        + _lsp({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + _lsp([
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        ])
    )
    out_batch = io.BytesIO()
    assert mcp_server.serve_stream(io.BytesIO(stream_202503), out_batch) == 0
    raw_out = out_batch.getvalue().decode("utf-8")
    assert '"protocolVersion": "2025-03-26"' in raw_out
    assert '"id": 2' in raw_out and '"id": 3' in raw_out

    # Under `2025-06-18`, JSON-RPC batching must be rejected with -32600
    sess_0618 = mcp_server.MCPSessionState()
    mcp_server.process_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        session=sess_0618,
    )
    mcp_server.process_message({"jsonrpc": "2.0", "method": "notifications/initialized"}, session=sess_0618)
    rej = mcp_server.process_message([{"jsonrpc": "2.0", "id": 9, "method": "ping"}], session=sess_0618)
    assert isinstance(rej, dict) and rej["error"]["code"] == -32600


def test_release_gate_privacy_hygiene_blocks_concatenated_private_markers(tmp_path: Path) -> None:
    import pytest
    from academic_research_kernel import release_gate

    clean_rep = release_gate.verify_privacy_and_hygiene(REPO_ROOT)
    assert clean_rep["status"] == "ok"

    # Build a synthetic directory with runtime-split marker so no raw private token sits in this test source
    bad_dir = tmp_path / "dirty_pkg"
    bad_dir.mkdir()
    p1, p2 = "xngg", "1"
    (bad_dir / "leak.py").write_text(f'LOCAL_PATH = "C:/Users/" + "{p1}" + "{p2}/secret"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Privacy/hygiene violation"):
        release_gate.verify_privacy_and_hygiene(bad_dir)


def test_strict_provenance_rejects_spoofed_metadata_and_ordinary_receipts(tmp_path: Path, monkeypatch) -> None:
    import copy
    import json
    from academic_research_kernel import cli, mcp_server
    from academic_research_kernel.state_db import ResearchStateDB

    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    db_unauth = tmp_path / "unauth.sqlite"
    with ResearchStateDB(db_unauth) as db:
        db.register_artifact("ext-spoof", "computed_evidence", {"val": 42})
        db.add_claim("c-spoof", "Claim with forged inline metadata", evidence=[("ext-spoof", "supports", "")])
        spoofed = copy.deepcopy(dict(db.export_ceg_dict()))

    # Attacker edits exported JSON to claim `artifact_provenance_tier = "kernel_executed"` without HMAC DB proof
    spoofed["evidence_anchors"][0]["metadata"]["artifact_provenance_tier"] = "kernel_executed"
    spoofed["support_edges"][0]["metadata"]["artifact_provenance_tier"] = "kernel_executed"
    from academic_research_kernel._stdlib import canonical_json, sha256_hex

    body = {
        "protocol": "claim-evidence-graph-1.0",
        "claims": spoofed["claims"],
        "evidence_anchors": spoofed["evidence_anchors"],
        "support_edges": spoofed["support_edges"],
        "claim_relations": spoofed["claim_relations"],
        "uncertainties": spoofed["uncertainties"],
    }
    gd = sha256_hex(canonical_json(body))
    spoofed["graph_digest"] = gd
    spoofed["graph_id"] = f"ceg-{gd[:16]}"
    spoof_file = tmp_path / "spoofed_ceg.json"
    spoof_file.write_text(json.dumps(spoofed, indent=2), encoding="utf-8")

    # 1. Offline `--strict-provenance` WITHOUT `--db` must fail closed (inline metadata cannot self-authenticate)
    mcp_server.reset_session_db()
    res_no_db = mcp_server.handle_tool_call("claim_evidence_validate", {"ceg": spoofed, "strict_provenance": True})
    assert res_no_db["valid"] is False
    assert cli.main(["ledger", "--action", "validate-ceg", "--payload-file", str(spoof_file), "--strict-provenance"]) == 1

    # 2. Even WITH `db_path` pointing to `db_unauth` (where `ext-spoof` exists but lacks authenticated kernel execution HMAC), strict must fail!
    res_unauth_db = mcp_server.handle_tool_call(
        "claim_evidence_validate",
        {"db_path": str(db_unauth), "ceg": spoofed, "strict_provenance": True},
    )
    assert res_unauth_db["valid"] is False

    # 3. Genuine persistent DB with HMAC-authenticated kernel execution passes strict_provenance
    monkeypatch.setenv("ARK_EXECUTION_KEY_HEX", "ab" * 32)
    db_auth = tmp_path / "auth_exec.sqlite"
    exec_out = mcp_server.handle_tool_call(
        "academic_check_percentage",
        {"db_path": str(db_auth), "count": 9, "sample_size": 10, "percent": 90.0, "decimals": 1},
    )
    mcp_server.handle_tool_call(
        "research_artifact_ingest",
        {
            "db_path": str(db_auth),
            "artifact_id": "auth-art-1",
            "kind": "quantitative_audit",
            "execution_id": exec_out["execution_id"],
            "require_kernel_execution": True,
        },
    )
    mcp_server.handle_tool_call(
        "claim_evidence_add",
        {
            "db_path": str(db_auth),
            "claim_id": "c-auth",
            "claim_text": "9 of 10 is 90.0%",
            "evidence": [{"artifact_id": "auth-art-1", "stance": "supports"}],
        },
    )
    assert cli.main(["ledger", "--db", str(db_auth), "--action", "validate-ceg", "--strict-provenance"]) == 0


def test_mcp_python_m_entrypoint_shares_session_db_and_windows_lsp_crlf() -> None:
    import json
    import os
    import subprocess
    import sys

    def _lsp_with_traceparent(obj) -> bytes:
        raw = json.dumps(obj).encode("utf-8")
        return (
            b"traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01\r\n"
            + f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii")
            + raw
        )

    reqs = (
        _lsp_with_traceparent({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        + _lsp_with_traceparent({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + _lsp_with_traceparent({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "claim_evidence_add", "arguments": {"claim_id": "c-sub-1", "claim_text": "8 of 32 is 25.0%"}},
        })
        + _lsp_with_traceparent({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "academic_check_percentage", "arguments": {"count": 8, "sample_size": 32, "percent": 25.0}},
        })
    )
    env_sub = os.environ.copy()
    env_sub["PYTHONPATH"] = str(REPO_ROOT / "src")
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "academic_research_kernel.mcp_server"],
        input=reqs,
        env=env_sub,
        capture_output=True,
        timeout=20,
        check=True,
    )
    raw_out = proc.stdout
    # Windows stdout MUST NOT emit CR-CR-LF (`\r\r\n`) on LSP Content-Length frames!
    assert b"\r\r\n" not in raw_out
    assert raw_out.startswith(b"Content-Length: ")

    # Now test claim_evidence_add + bound research_artifact_ingest in a single `python -m` session!
    script_two_step = (
        "import io, json, subprocess, sys\n"
        "p = subprocess.Popen([sys.executable, '-B', '-m', 'academic_research_kernel.mcp_server'], stdin=subprocess.PIPE, stdout=subprocess.PIPE)\n"
        "def call(obj):\n"
        "    p.stdin.write((json.dumps(obj) + '\\n').encode('utf-8')); p.stdin.flush()\n"
        "    return json.loads(p.stdout.readline().decode('utf-8'))\n"
        "r1 = call({'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'claim_evidence_add','arguments':{'claim_id':'c-m1','claim_text':'Bound claim'}}})\n"
        "r2 = call({'jsonrpc':'2.0','id':2,'method':'tools/call','params':{'name':'academic_check_percentage','arguments':{'count':1,'sample_size':2,'percent':50.0}}})\n"
        "eid = json.loads(r2['result']['content'][0]['text'])['execution_id']\n"
        "r3 = call({'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'research_artifact_ingest','arguments':{'artifact_id':'a-m1','kind':'quantitative_audit','execution_id':eid,'bindings':{'claim_id':'c-m1'}}}})\n"
        "p.stdin.close(); p.wait(timeout=10)\n"
        "assert r3['result']['isError'] is False, r3\n"
    )
    p2 = subprocess.run([sys.executable, "-B", "-c", script_two_step], env=env_sub, capture_output=True, text=True, timeout=25)
    assert p2.returncode == 0, p2.stderr


def test_mcp_oversized_drain_timeout_terminates_stream_immediately() -> None:
    import io
    from academic_research_kernel import mcp_server

    class _OversizedDrainStallStream(io.RawIOBase):
        def __init__(self) -> None:
            self.calls = 0

        def readable(self) -> bool:
            return True

        def read(self, size: int = -1) -> bytes:
            if self.calls == 0:
                self.calls += 1
                return b"{"
            raise AssertionError("Stream must not be read again after drain stall timeout")

        def readline(self, size: int = -1) -> bytes:
            if self.calls == 1:
                self.calls += 1
                return b'"x":"' + (b"a" * mcp_server.MAX_MCP_FRAME_BYTES)
            import time
            time.sleep(0.25)
            return b""

    out_buf = io.BytesIO()
    rc = mcp_server.serve_stream(_OversizedDrainStallStream(), out_buf, partial_frame_timeout_s=0.06)
    assert rc == 1
    assert b"stall_timeout" in out_buf.getvalue()


def test_decision_and_ceg_import_edge_cases_fidelity_idempotency_and_collisions(tmp_path: Path) -> None:
    import copy
    import pytest
    from academic_research_kernel import interop
    from academic_research_kernel.state_db import ResearchStateDB

    # 1. Decision ledger: forward `superseded_by_id` (`d-a` superseded by later-sorted `d-z`) + verdict order + replay idempotency
    with ResearchStateDB(":memory:") as src_db:
        src_db.record_decision("d-a", "Earlier decision", verdict="inconclusive")
        src_db.record_decision("d-z", "Later replacement decision", verdict="positive")
        src_db.transition_decision("d-a", "pruned", "superseded", superseded_by_id="d-z", verdict_override="positive")
        src_db.correct_decision_outcome(
            "d-a",
            "negative",
            "Lifecycle transition (pruned:superseded) verdict override",
        )
        dl_export = dict(src_db.export_decision_ledger_dict())

    dst_dec_db = tmp_path / "dst_dec.sqlite"
    with ResearchStateDB(dst_dec_db) as db:
        imp1 = db.import_decision_ledger_dict(dl_export)
        assert imp1["imported_decisions"] == 2
        # Exact re-import must be idempotent!
        imp2 = db.import_decision_ledger_dict(dl_export)
        assert imp2["status"] == "imported"
        re_dl = dict(db.export_decision_ledger_dict())
        d_a_re = next(d for d in re_dl["decisions"] if d["id"] == "d-a")
        assert d_a_re["metadata"]["verdict"] == "negative"

        # Conflicting re-import with mutated title must fail
        tampered_dl = copy.deepcopy(dl_export)
        tampered_dl["decisions"][0]["title"] = "Tampered title without digest update"
        with pytest.raises(ValueError):
            db.import_decision_ledger_dict(tampered_dl)

    # 2. CEG import: digest tamper rejection, explicit `unresolved` status preservation, replay idempotency, and artifact collision guard
    with ResearchStateDB(":memory:") as ceg_src:
        ceg_src.register_artifact("ev-u-1", "computed_evidence", {"score": 12})
        ceg_src.add_claim("c-unres", "Explicitly unresolved claim", status="unresolved")
        ceg_src.attach_claim_evidence("c-unres", "ev-u-1", stance="qualifies", locator="p.3")
        ceg_export = dict(ceg_src.export_ceg_dict())

    bad_ceg = copy.deepcopy(ceg_export)
    bad_ceg["graph_digest"] = "0" * 64
    with ResearchStateDB(":memory:") as db_bad:
        with pytest.raises(ValueError, match="graph_digest|CEG validation failed"):
            db_bad.import_ceg_dict(bad_ceg)

    with ResearchStateDB(":memory:") as db_ok:
        db_ok.import_ceg_dict(ceg_export)
        # Re-importing the exact same CEG must succeed idempotently and preserve `unresolved`
        db_ok.import_ceg_dict(ceg_export)
        re_ceg = dict(db_ok.export_ceg_dict())
        assert re_ceg["claims"][0]["metadata"]["status"] == "unresolved"

    # Pre-existing unrelated destination artifact with the same ID must NOT be silently bound!
    with ResearchStateDB(":memory:") as db_col:
        db_col.register_artifact("ev-u-1", "computed_evidence", {"score": 0})
        with pytest.raises(ValueError, match="collision|already exists"):
            db_col.import_ceg_dict(ceg_export)

    # 3. Multiple distinct legacy v2.x receipts must get non-colliding IDs and retain legacy metadata
    leg1 = {
        "schema_version": "1.0",
        "query": "10.1000/alpha",
        "sources": [{"source": "openalex", "queried_at": "2026-01-01T00:00:00Z", "status": "ok"}],
        "claims": [{"claim": "Alpha finding", "evidence_type": "metadata", "source": "openalex", "support_status": "supported"}],
    }
    leg2 = {
        "schema_version": "1.0",
        "query": "10.1000/beta",
        "sources": [{"source": "crossref", "queried_at": "2026-01-01T00:00:00Z", "status": "ok"}],
        "claims": [{"claim": "Beta finding", "evidence_type": "metadata", "source": "crossref", "support_status": "supported"}],
    }
    with ResearchStateDB(":memory:") as db_leg:
        db_leg.import_ceg_dict(interop.normalize_historical_export(leg1)["document"])
        db_leg.import_ceg_dict(interop.normalize_historical_export(leg2)["document"])
        exp_both = dict(db_leg.export_ceg_dict())
        assert len(exp_both["claims"]) == 2


def test_computation_artifact_schema_and_validator_parity_on_verification_error() -> None:
    import pytest
    from academic_research_kernel._state_validators import validate_computation_artifact_semantics
    from academic_research_kernel._stdlib import validate_schema

    for bad_err in ("", "   ", "failed"):
        doc = {"expression": "1+1", "result": 2, "verified": True, "verification_error": bad_err}
        assert list(validate_schema(doc, "computation-artifact.schema.json"))
        assert validate_computation_artifact_semantics(doc)


def test_hygiene_scans_filenames_unknown_extensions_and_archives(tmp_path: Path) -> None:
    import zipfile
    import pytest
    from academic_research_kernel import release_gate

    p1, p2 = "xngg", "1"
    # 1. Unrecognized extension `.dat` must still be scanned
    d1 = tmp_path / "ext_case"
    d1.mkdir()
    (d1 / "payload.dat").write_text(f"path=/Users/{p1}{p2}/file\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Privacy/hygiene violation"):
        release_gate.verify_privacy_and_hygiene(d1)

    # 2. Filename itself carrying forbidden segment must be caught even if content is empty
    d2 = tmp_path / "name_case"
    d2.mkdir()
    (d2 / f"trace_{p1}{p2}.bin").write_bytes(b"clean")
    with pytest.raises(ValueError, match="Privacy/hygiene violation"):
        release_gate.verify_privacy_and_hygiene(d2)

    # 3. Wheel/archive privacy scan blocks tainted wheel member
    bad_whl = tmp_path / "tainted-0.0.1-py3-none-any.whl"
    with zipfile.ZipFile(bad_whl, "w") as zf:
        zf.writestr("pkg/note.custom", f"C:/Users/{p1}{p2}/x")
    with pytest.raises(ValueError, match="Privacy/hygiene violation"):
        release_gate.verify_archive_privacy_and_hygiene(bad_whl)


def test_slot2_sec1_and_sec2_strict_provenance_edge_binding_and_fail_closed(tmp_path: Path, monkeypatch) -> None:
    import json
    from academic_research_kernel import mcp_server
    from academic_research_kernel.state_db import ResearchStateDB, validate_ceg_semantics

    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("ARK_EXECUTION_KEY_HEX", "ab" * 32)
    db_file = tmp_path / "sec_bind.sqlite"
    exec_res = mcp_server.handle_tool_call(
        "academic_check_percentage",
        {"db_path": str(db_file), "count": 10, "percent": 25.0, "n": 40},
    )
    eid = exec_res["execution_id"]
    mcp_server.handle_tool_call(
        "research_artifact_ingest",
        {"db_path": str(db_file), "artifact_id": "a-real", "kind": "quantitative_audit", "execution_id": eid},
    )
    with ResearchStateDB(db_file) as db:
        db.register_artifact("a-unauth", "computed_evidence", {"score": 1})
        db.add_claim("c-spoof", "Claim citing unauthenticated anchor", evidence=[("a-unauth", "supports", "L1")])
        ceg = dict(db.export_ceg_dict())
        ver_binds = db.extract_verified_execution_bindings()
        auth_arts = db.extract_authoritative_artifacts()

    # SEC-1a: Spoofing edge metadata artifact_id to point at unrelated authenticated 'a-real' must NOT count
    spoof_edge = json.loads(json.dumps(ceg))
    spoof_edge["support_edges"][0]["metadata"]["artifact_id"] = "a-real"
    spoof_edge["support_edges"][0]["metadata"]["execution_id"] = eid
    res_spoof = validate_ceg_semantics(
        spoof_edge,
        authoritative_artifacts=auth_arts,
        strict_provenance=True,
        verified_execution_bindings=ver_binds,
    )
    assert res_spoof["provenance_summary"]["kernel_executed_support_edges"] == 0
    assert any("strict_provenance failed" in e for e in res_spoof["semantic_errors"])

    # SEC-1b: Missing execution_id OR mismatched content_sha256 on anchor referencing 'a-real' must each fail independently
    with ResearchStateDB(db_file) as db:
        db.add_claim("c-real", "Claim citing a-real", evidence=[("a-real", "supports", "L1")])
        ceg_real = json.loads(json.dumps(dict(db.export_ceg_dict())))

    no_eid_ceg = json.loads(json.dumps(ceg_real))
    for anc in no_eid_ceg["evidence_anchors"]:
        if anc.get("metadata", {}).get("artifact_id") == "a-real":
            anc["metadata"].pop("execution_id", None)
    for ed in no_eid_ceg["support_edges"]:
        if ed.get("claim_id") == "c-real":
            ed["metadata"].pop("execution_id", None)
    res_no_eid = validate_ceg_semantics(
        no_eid_ceg,
        authoritative_artifacts=auth_arts,
        strict_provenance=True,
        verified_execution_bindings=ver_binds,
    )
    assert res_no_eid["provenance_summary"]["kernel_executed_support_edges"] == 0
    assert "c-real" in res_no_eid["provenance_summary"]["unverified_support_claim_ids"]

    bad_sha_ceg = json.loads(json.dumps(ceg_real))
    for anc in bad_sha_ceg["evidence_anchors"]:
        if anc.get("metadata", {}).get("artifact_id") == "a-real":
            anc["content_sha256"] = "f" * 64
    res_bad_sha = validate_ceg_semantics(
        bad_sha_ceg,
        authoritative_artifacts=auth_arts,
        strict_provenance=True,
        verified_execution_bindings=ver_binds,
    )
    assert res_bad_sha["provenance_summary"]["kernel_executed_support_edges"] == 0
    assert "c-real" in res_bad_sha["provenance_summary"]["unverified_support_claim_ids"]

    # SEC-2: Fresh MCP session with no db_path and an unresolved claim must fail closed under strict_provenance=True
    old_sess = mcp_server._SESSION_DB
    mcp_server._SESSION_DB = None
    try:
        with ResearchStateDB(":memory:") as tmp_db:
            tmp_db.add_claim("c-unres", "Unresolved claim without DB backing")
            bare_ceg = dict(tmp_db.export_ceg_dict())
        mcp_res = mcp_server.handle_tool_call(
            "claim_evidence_validate",
            {"ceg": bare_ceg, "strict_provenance": True},
        )
        assert mcp_res["valid"] is False
        assert any("strict_provenance failed" in e for e in mcp_res["errors"])
    finally:
        if mcp_server._SESSION_DB is not None:
            mcp_server._SESSION_DB.close()
        mcp_server._SESSION_DB = old_sess


def test_slot2_sec3_and_sugg2_archive_dir_hygiene_redacted_errors_and_mcp_entrypoint_gate(tmp_path: Path) -> None:
    import io
    import tarfile
    import zipfile
    import pytest
    from academic_research_kernel import release_gate

    p1, p2 = "xn", "gg1"
    secret_tok = f"{p1}{p2}"

    # 1. Directory entry inside a wheel with private token must be caught AND error message must NOT leak secret_tok
    dir_whl = tmp_path / "dir_tainted-0.0.1-py3-none-any.whl"
    with zipfile.ZipFile(dir_whl, "w") as zf:
        zf.writestr(f"pkg/{secret_tok}_dir/", b"")
    with pytest.raises(ValueError, match="Privacy/hygiene violation") as exc_w:
        release_gate.verify_archive_privacy_and_hygiene(dir_whl)
    assert secret_tok not in str(exc_w.value)

    # 2. Directory / symlink entry inside a tar.gz with private token must be caught without leaking secret_tok
    dir_tgz = tmp_path / "dir_tainted-0.0.1.tar.gz"
    with tarfile.open(dir_tgz, "w:gz") as tf:
        ti = tarfile.TarInfo(name=f"pkg/{secret_tok}_subdir")
        ti.type = tarfile.DIRTYPE
        tf.addfile(ti)
    with pytest.raises(ValueError, match="Privacy/hygiene violation") as exc_t:
        release_gate.verify_archive_privacy_and_hygiene(dir_tgz)
    assert secret_tok not in str(exc_t.value)

    # 3. Workspace filename match also redacts the raw filename from the raised exception text
    ws = tmp_path / "ws_redact"
    ws.mkdir()
    (ws / f"note_{secret_tok}.dat").write_bytes(b"clean")
    with pytest.raises(ValueError, match="Privacy/hygiene violation") as exc_ws:
        release_gate.verify_privacy_and_hygiene(ws)
    assert secret_tok not in str(exc_ws.value)

    # 4. SUGG-2: Metadata-only wheel inspection (source_root=None) enforces exact academic-research-kernel-mcp target
    dist_info = "academic_research_kernel-3.2.0.dist-info/"
    bad_ep_files = {
        f"{dist_info}METADATA": (
            b"Metadata-Version: 2.3\nName: academic-research-kernel\nVersion: 3.2.0\n"
            b"License-Expression: LicenseRef-Source-Lineage-1.0\nRequires-Python: >=3.10\n"
        ),
        f"{dist_info}WHEEL": b"Wheel-Version: 1.0\nTag: py3-none-any\nRoot-Is-Purelib: true\n",
        f"{dist_info}entry_points.txt": (
            b"[console_scripts]\n"
            b"academic-research-kernel = academic_research_kernel.cli:main\n"
            b"academic-research-kernel-mcp = wrong.module:main\n"
        ),
        f"{dist_info}RECORD": b"",
    }
    with pytest.raises(ValueError, match="academic-research-kernel-mcp"):
        release_gate._verify_wheel_dist_info(bad_ep_files, dist_info, "3.2.0", source_root=None)


def test_slot2_logic1_to_4_ceg_multi_locator_missing_digest_and_decision_chronology_conflict() -> None:
    import pytest
    from academic_research_kernel.state_db import ResearchStateDB

    # LOGIC-1: Same artifact cited at two distinct locators exports and reimports cleanly with identical graph_digest
    with ResearchStateDB(":memory:") as src, ResearchStateDB(":memory:") as dst:
        src.register_artifact("sample", "computed_evidence", {"v": 1})
        src.add_claim("sample-claim", "Sample claim", evidence=[("sample", "supports", "L1"), ("sample", "supports", "L2")])
        ceg_doc = dict(src.export_ceg_dict())
        res = dst.import_ceg_dict(ceg_doc)
        assert res["status"] == "imported"
        assert res["imported_support_edges"] == 2
        reexported_ceg = dict(dst.export_ceg_dict())
        assert reexported_ceg["graph_digest"] == ceg_doc["graph_digest"]

        # Re-importing exact CEG is idempotent; mutating edge set for existing claim raises conflict
        assert dst.import_ceg_dict(ceg_doc)["imported_claims"] == 0
        src.add_claim("sample-claim", "Sample claim", evidence=[("sample", "supports", "L3")])
        changed_ceg = dict(src.export_ceg_dict())
        with pytest.raises(ValueError, match="collision"):
            dst.import_ceg_dict(changed_ceg)

        # LOGIC-2: Canonical v3 CEG omitting graph_digest or graph_id must fail schema validation on import
        broken_ceg = dict(ceg_doc)
        broken_ceg.pop("graph_digest", None)
        with pytest.raises(ValueError, match="Schema-invalid"):
            ResearchStateDB(":memory:").import_ceg_dict(broken_ceg)

    # LOGIC-3 & LOGIC-4: Decision Ledger correction chronology (explicit correction THEN transition verdict_override) + conflict detection
    with ResearchStateDB(":memory:") as src, ResearchStateDB(":memory:") as dst:
        src.record_decision("d", "Sample decision", metadata={"tag": "alpha"})
        initial_dl = dict(src.export_decision_ledger_dict())
        src.correct_decision_outcome("d", "negative", "An earlier correction")
        src.transition_decision("d", "pruned", "other", verdict_override="positive")
        later_dl = dict(src.export_decision_ledger_dict())

        dst.import_decision_ledger_dict(later_dl)
        reread_dl = dict(dst.export_decision_ledger_dict())
        assert [c["verdict"] for c in reread_dl["corrections"]] == ["negative", "positive"]
        assert reread_dl["decisions"][0]["metadata"]["verdict"] == "positive"
        assert reread_dl["decisions"][0]["metadata"]["tag"] == "alpha"
        assert [e["to_state"] for e in reread_dl["state_events"]] == ["active", "pruned"]

        with ResearchStateDB(":memory:") as dst2:
            dst2.import_decision_ledger_dict(initial_dl)
            assert dst2.import_decision_ledger_dict(initial_dl)["imported_decisions"] == 0
            with pytest.raises(ValueError, match="collision"):
                dst2.import_decision_ledger_dict(later_dl)


def test_slot2_logic5_and_6_real_pipe_timeout_clean_shutdown_and_numeric_hyphen_lsp_headers() -> None:
    import io
    import os
    import subprocess
    import sys
    from academic_research_kernel import mcp_server

    # LOGIC-6: Extension LSP headers beginning with digits or hyphens must be framed as LSP, while bare JSON scalars remain JSONL
    body = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    for leading in (b"traceparent", b"forwarded", b"name", b"1-test", b"-test"):
        in_frame = leading + b": yes\r\nContent-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body
        out = io.BytesIO()
        rc = mcp_server.serve_stream(io.BytesIO(in_frame), out)
        raw = out.getvalue()
        assert rc == 0, f"failed on header {leading!r}: {raw!r}"
        assert raw.startswith(b"Content-Length:"), f"unframed reply for {leading!r}: {raw!r}"
        assert b'"id": 1' in raw and b'"error"' not in raw

    for scalar_line in (b"123\n", b"-5\n", b"true\n"):
        out_s = io.BytesIO()
        mcp_server.serve_stream(io.BytesIO(scalar_line), out_s)
        assert b'"code": -32600' in out_s.getvalue()

    # LOGIC-5: Real OS pipe kept open across partial_frame_timeout_s must exit cleanly with status 1 (no _enter_buffered_busy crash)
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    pcode = (
        "import sys; from academic_research_kernel.mcp_server import serve_stream; "
        "sys.exit(serve_stream(sys.stdin, sys.stdout, partial_frame_timeout_s=0.08))"
    )
    with subprocess.Popen(
        [sys.executable, "-B", "-c", pcode],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    ) as proc:
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        proc.stdin.write(b"{")
        proc.stdin.flush()
        proc.wait(timeout=5)
        out_b = proc.stdout.read()
        err_b = proc.stderr.read()
        proc.stdin.close()
    assert proc.returncode == 1, f"expected exit 1, got {proc.returncode}, stderr={err_b!r}"
    assert b"stall_timeout" in out_b
    assert b"_enter_buffered_busy" not in err_b and b"Fatal Python error" not in err_b


def test_workspace_directory_and_symlink_hygiene_plus_archive_inspection_order(tmp_path: Path, monkeypatch) -> None:
    import hashlib
    import os
    import subprocess
    import tarfile
    import pytest
    from academic_research_kernel import release_gate

    tok = "privatemarker99"
    tok_hash = hashlib.sha256(tok.encode("utf-8")).hexdigest()
    monkeypatch.setattr(
        release_gate,
        "_FORBIDDEN_PRIVATE_SEGMENT_SHA256",
        frozenset(set(release_gate._FORBIDDEN_PRIVATE_SEGMENT_SHA256) | {tok_hash}),
    )

    # 1. Empty directory matching forbidden segment must fail (both plain workspace and git-initialized workspace)
    ws_plain = tmp_path / "ws_plain"
    (ws_plain / tok).mkdir(parents=True)
    with pytest.raises(ValueError, match="Privacy/hygiene violation") as exc_dir:
        release_gate.verify_privacy_and_hygiene(ws_plain)
    assert tok not in str(exc_dir.value)

    ws_git = tmp_path / "ws_git"
    ws_git.mkdir()
    subprocess.run(["git", "-C", str(ws_git), "init", "-q"], check=True)
    (ws_git / "clean.txt").write_text("ok\n", encoding="utf-8")
    (ws_git / tok).mkdir()
    with pytest.raises(ValueError, match="Privacy/hygiene violation") as exc_gdir:
        release_gate.verify_privacy_and_hygiene(ws_git)
    assert tok not in str(exc_gdir.value)

    # 2. Symlink target carrying forbidden segment (when OS permits symlink creation) must be caught without following external files
    ext_secret = tmp_path / f"outside_{tok}.txt"
    ext_secret.write_text("clean-body\n", encoding="utf-8")
    ws_link = tmp_path / "ws_link"
    ws_link.mkdir()
    link_path = ws_link / "harmless_alias.txt"
    symlink_supported = True
    try:
        os.symlink(str(ext_secret), str(link_path))
    except (OSError, NotImplementedError):
        symlink_supported = False
    if symlink_supported:
        with pytest.raises(ValueError, match="Privacy/hygiene violation") as exc_lnk:
            release_gate.verify_privacy_and_hygiene(ws_link)
        assert tok not in str(exc_lnk.value)

    # 3. inspect_artifact must run archive privacy/hygiene BEFORE structural errors that could echo raw member names
    bad_sdist = tmp_path / "academic_research_kernel-3.2.0.tar.gz"
    with tarfile.open(bad_sdist, "w:gz") as tf:
        ti = tarfile.TarInfo(name=f"unexpected_{tok}_top/file.txt")
        ti.size = 2
        import io
        tf.addfile(ti, io.BytesIO(b"hi"))
    with pytest.raises(ValueError, match="Privacy/hygiene violation") as exc_insp:
        release_gate.inspect_artifact(bad_sdist, "3.2.0", source_root=None)
    assert tok not in str(exc_insp.value)


def test_ceg_missing_protocol_rejection_self_reimport_and_legacy_anchor_metadata() -> None:
    import pytest
    from academic_research_kernel.state_db import ResearchStateDB

    with ResearchStateDB(":memory:") as src, ResearchStateDB(":memory:") as dst:
        src.register_artifact("table-1", "computed_evidence", {"figure": "sample", "n": 42})
        src.add_claim("c-main", "Primary empirical claim", evidence=[("table-1", "supports", "table 2")])
        exported = dict(src.export_ceg_dict())

        # 1. Self-reimport into the originating database holding the real artifact must succeed idempotently
        reimp = src.import_ceg_dict(exported)
        assert reimp["status"] == "imported"
        assert reimp["imported_claims"] == 0

        # 2. Missing required `protocol` field must fail schema validation instead of bypassing it
        missing_proto = dict(exported)
        missing_proto.pop("protocol", None)
        with pytest.raises(ValueError, match="Schema-invalid"):
            dst.import_ceg_dict(missing_proto)

    # 3. Legacy v2.x evidence receipt anchor provenance metadata (`legacy_source`, `legacy_evidence_type`) survives import + re-export
    legacy_doc = {
        "schema_version": "1.0",
        "query": "10.1000/test-doi",
        "claims": [
            {
                "claim": "Finding from bibliographic metadata",
                "source": "journalA",
                "evidence_type": "metadata",
                "support_status": "supported",
                "locator": "abstract",
            }
        ],
    }
    with ResearchStateDB(":memory:") as leg_db:
        leg_db.import_ceg_dict(legacy_doc)
        re_ceg = dict(leg_db.export_ceg_dict())
        anc_meta = re_ceg["evidence_anchors"][0]["metadata"]
        assert anc_meta.get("legacy_source") == "journalA"
        assert anc_meta.get("legacy_evidence_type") == "metadata"


def test_decision_ledger_manifest_roundtrip_and_cross_decision_chronology_conflict() -> None:
    import pytest
    from academic_research_kernel.state_db import ResearchStateDB

    # 1. Decision ledger referencing an artifact preserves `verification_manifest` and `ledger_digest` across empty-DB import + export
    with ResearchStateDB(":memory:") as src, ResearchStateDB(":memory:") as dst:
        src.register_artifact("table-art", "computed_evidence", {"figure": "sample"})
        src.record_decision("choice-1", "Sample choice", artifact_id="table-art")
        ledger = dict(src.export_decision_ledger_dict())
        dst.import_decision_ledger_dict(ledger)
        reexported = dict(dst.export_decision_ledger_dict())
        assert reexported["verification_manifest"] == ledger["verification_manifest"]
        assert reexported["ledger_digest"] == ledger["ledger_digest"]

    # 2. Reversed cross-decision global event chronology (`[a, b]` vs `[b, a]`) must raise a collision error
    with ResearchStateDB(":memory:") as src_ab, ResearchStateDB(":memory:") as dst_ba:
        src_ab.record_decision("a", "Choice a")
        src_ab.record_decision("b", "Choice b")
        dst_ba.record_decision("b", "Choice b")
        dst_ba.record_decision("a", "Choice a")
        ledger_ab = dict(src_ab.export_decision_ledger_dict())
        with pytest.raises(ValueError, match="collision|chronology"):
            dst_ba.import_decision_ledger_dict(ledger_ab)

    # 3. Reversed cross-decision correction chronology must also raise a collision error
    with ResearchStateDB(":memory:") as src_c, ResearchStateDB(":memory:") as dst_c:
        src_c.record_decision("a", "Choice a")
        src_c.record_decision("b", "Choice b")
        src_c.correct_decision_outcome("a", "positive", "First a")
        src_c.correct_decision_outcome("b", "negative", "Second b")

        dst_c.record_decision("a", "Choice a")
        dst_c.record_decision("b", "Choice b")
        dst_c.correct_decision_outcome("b", "negative", "Second b")
        dst_c.correct_decision_outcome("a", "positive", "First a")

        with pytest.raises(ValueError, match="collision|chronology"):
            dst_c.import_decision_ledger_dict(dict(src_c.export_decision_ledger_dict()))

    # 4. Partial overlap where an incoming new decision's event precedes an existing DB decision's event must also reject
    with ResearchStateDB(":memory:") as src_p, ResearchStateDB(":memory:") as dst_p:
        src_p.record_decision("new-first", "Recorded earlier in source")
        src_p.record_decision("existing-second", "Recorded later in source")
        dst_p.record_decision("existing-second", "Recorded later in source")
        with pytest.raises(ValueError, match="collision|precede|chronology"):
            dst_p.import_decision_ledger_dict(dict(src_p.export_decision_ledger_dict()))


def test_mcp_chunked_short_read_binary_stream_lsp_and_jsonl() -> None:
    import io
    from academic_research_kernel import mcp_server

    class _ThreeByteChunkedStream(io.RawIOBase):
        def __init__(self, payload: bytes) -> None:
            self._buf = payload
            self._pos = 0

        def readable(self) -> bool:
            return True

        def read(self, size: int = -1) -> bytes:
            if self._pos >= len(self._buf):
                return b""
            take = 3 if size < 0 else min(3, size)
            out = self._buf[self._pos : self._pos + take]
            self._pos += len(out)
            return out

        def readline(self, size: int = -1) -> bytes:
            if self._pos >= len(self._buf):
                return b""
            limit = len(self._buf) - self._pos if size < 0 else min(len(self._buf) - self._pos, size)
            take = min(3, limit)
            nl = self._buf.find(b"\n", self._pos, self._pos + take)
            if nl != -1:
                take = nl - self._pos + 1
            out = self._buf[self._pos : self._pos + take]
            self._pos += len(out)
            return out

    body = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
    lsp_wire = b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body
    out_lsp = io.BytesIO()
    assert mcp_server.serve_stream(_ThreeByteChunkedStream(lsp_wire), out_lsp) == 0
    assert b'"id": 1' in out_lsp.getvalue() and b"truncated" not in out_lsp.getvalue()

    jsonl_wire = body + b"\n"
    out_jl = io.BytesIO()
    assert mcp_server.serve_stream(_ThreeByteChunkedStream(jsonl_wire), out_jl) == 0
    assert b'"id": 1' in out_jl.getvalue() and b'"error"' not in out_jl.getvalue()


def test_tracked_file_inside_pruned_dir_and_archive_name_first_redaction(tmp_path: Path, monkeypatch) -> None:
    import hashlib
    import subprocess
    import zipfile
    import pytest
    from academic_research_kernel import release_gate

    tok = "trackedmarker88"
    tok_hash = hashlib.sha256(tok.encode("utf-8")).hexdigest()
    monkeypatch.setattr(
        release_gate,
        "_FORBIDDEN_PRIVATE_SEGMENT_SHA256",
        frozenset(set(release_gate._FORBIDDEN_PRIVATE_SEGMENT_SHA256) | {tok_hash}),
    )

    # SEC-3: Git-tracked file living inside a default-pruned directory (`build/`) must still be scanned
    ws_git = tmp_path / "ws_tracked_build"
    (ws_git / "build").mkdir(parents=True)
    subprocess.run(["git", "-C", str(ws_git), "init", "-q"], check=True)
    (ws_git / "clean.py").write_text("x = 1\n", encoding="utf-8")
    (ws_git / "build" / "release_input.txt").write_text(f"payload-{tok}\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(ws_git), "add", "-f", "clean.py", "build/release_input.txt"], check=True)
    with pytest.raises(ValueError, match="Privacy/hygiene violation") as exc_tr:
        release_gate.verify_privacy_and_hygiene(ws_git)
    assert tok not in str(exc_tr.value)

    # SEC-4a: Unsupported outer archive filename must be scanned/redacted without echoing raw name
    bad_outer = tmp_path / f"outer_{tok}.rar"
    bad_outer.write_bytes(b"not-an-archive")
    with pytest.raises(ValueError) as exc_out:
        release_gate.verify_archive_privacy_and_hygiene(bad_outer)
    assert tok not in str(exc_out.value)

    # SEC-4b: Corrupt CRC wheel must check member names BEFORE reading bytes, and corrupt member read errors must redact raw member path
    corrupt_whl = tmp_path / "academic_research_kernel-3.2.0-py3-none-any.whl"
    raw_member_name = "pkg/unlisted_raw_member_path.py"
    payload_bytes = b"ABCDEFGH1234567890_UNIQUE_BODY_BYTES"
    with zipfile.ZipFile(corrupt_whl, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(raw_member_name, payload_bytes)
    whl_bytes = bytearray(corrupt_whl.read_bytes())
    idx_body = whl_bytes.index(b"ABCDEFGH")
    whl_bytes[idx_body] ^= 0xFF  # Flip stored byte so stdlib CRC-32 fails during zf.read()
    corrupt_whl.write_bytes(bytes(whl_bytes))

    with pytest.raises(ValueError) as exc_crc:
        release_gate.verify_archive_privacy_and_hygiene(corrupt_whl)
    assert raw_member_name not in str(exc_crc.value)
    assert exc_crc.value.__cause__ is None and exc_crc.value.__context__ is None


def test_verified_empty_containers_decision_basis_cycles_and_legacy_source_validation() -> None:
    from copy import deepcopy
    import pytest
    from academic_research_kernel import mcp_server
    from academic_research_kernel._stdlib import canonical_json, sha256_hex, validate_schema
    from academic_research_kernel.state_db import (
        ResearchStateDB,
        validate_computation_artifact_semantics,
        validate_decision_ledger_semantics,
    )

    # LOGIC-6: verified=True rejects [] and {}, preserves 0, False, [0], {"k": 0}
    with ResearchStateDB(":memory:") as db_comp:
        for bad_res in ([], {}):
            bad_doc = {"verified": True, "expression": "sample", "result": bad_res}
            assert validate_schema(bad_doc, "computation-artifact.schema.json") != []
            assert validate_computation_artifact_semantics(bad_doc) != []
            with pytest.raises(ValueError):
                db_comp.register_artifact("bad-comp", "computation_artifact", bad_doc)
            with pytest.raises(ValueError):
                mcp_server.handle_tool_call(
                    "research_artifact_ingest",
                    {"artifact_id": "bad-mcp", "kind": "computation_artifact", "payload": bad_doc},
                )
        for idx, good_res in enumerate((0, False, [0], {"k": 0})):
            good_doc = {"verified": True, "expression": "sample", "result": good_res}
            assert list(validate_schema(good_doc, "computation-artifact.schema.json")) == []
            assert validate_computation_artifact_semantics(good_doc) == []
            db_comp.register_artifact(f"good-comp-{idx}", "computation_artifact", good_doc)

    # LOGIC-7: Cross-decision basis cycle caught by semantic validator before SQLite write
    with ResearchStateDB(":memory:") as src_cyc, ResearchStateDB(":memory:") as dst_cyc:
        src_cyc.record_decision("dec-a", "Start A")
        src_cyc.record_decision("dec-b", "Follow B", basis_decision_id="dec-a")
        cyc_doc = deepcopy(dict(src_cyc.export_decision_ledger_dict()))
        cyc_doc["bases"].append({"decision_id": "dec-a", "basis_kind": "decision", "basis_id": "dec-b"})
        cyc_doc["ledger_digest"] = sha256_hex(
            canonical_json({k: v for k, v in cyc_doc.items() if k not in ("ledger_digest", "ledger_id")})
        )
        cyc_doc["ledger_id"] = "dl-" + cyc_doc["ledger_digest"][:16]
        sem_errs = validate_decision_ledger_semantics(cyc_doc)
        assert any("cycle" in e.lower() for e in sem_errs)
        snap_before = dst_cyc.snapshot_digest()
        with pytest.raises(ValueError, match="cycle"):
            dst_cyc.import_decision_ledger_dict(cyc_doc)
        assert dst_cyc.snapshot_digest() == snap_before

    # LOGIC-5: Legacy v2.x receipts validate schema, row integrity, version, and inner claim_digest prior to conversion
    invalid_legacies = [
        {"schema_version": "1.0", "query": "q", "claims": [{"claim": "ok", "source": "s", "evidence_type": "metadata", "support_status": "supported"}, 17]},
        {"schema_version": "1.0", "query": "q", "claims": [None]},
        {"schema_version": "9.9", "query": "q", "claims": [{"claim": "ok", "source": "s", "evidence_type": "metadata", "support_status": "supported"}]},
        {"schema_version": "1.0", "query": "q", "claims": [{"claim": "Obs", "source": "s", "evidence_type": "metadata", "support_status": "supported", "claim_digest": "0" * 64}]},
    ]
    for bad_leg in invalid_legacies:
        with ResearchStateDB(":memory:") as db_leg:
            with pytest.raises(ValueError):
                db_leg.import_ceg_dict(bad_leg)


def test_mcp_direct_arg_validation_preinit_batch_duck_reader_and_strict_deadline(monkeypatch) -> None:
    import io
    import json
    import pytest
    from academic_research_kernel import mcp_server
    from academic_research_kernel.state_db import ResearchStateDB

    # SEC-6: Direct Python `handle_tool_call` must enforce tool inputSchema and reject unknown strictness flags
    with ResearchStateDB(":memory:") as db_e:
        empty_ceg = dict(db_e.export_ceg_dict())
    mcp_server.reset_session_db()
    with pytest.raises(ValueError, match="Invalid tool arguments|Additional properties|require_authenticated_provenance"):
        mcp_server.handle_tool_call(
            "claim_evidence_validate",
            {"ceg": empty_ceg, "require_authenticated_provenance": True},
        )

    # LOGIC-8: Pre-initialize JSON-RPC batch request must reject with -32600 Invalid Request
    out_batch = io.BytesIO()
    assert mcp_server.serve_stream(io.BytesIO(b'[{"jsonrpc":"2.0","id":1,"method":"ping"}]\n'), out_batch) == 0
    batch_resp = json.loads(out_batch.getvalue().decode("utf-8"))
    assert batch_resp["error"]["code"] == -32600

    # LOGIC-9: Plain duck-typed binary file-like reader (without io.IOBase inheritance) must use binary framing
    class _PlainDuckBinaryStream:
        def __init__(self, raw: bytes) -> None:
            self._impl = io.BytesIO(raw)

        def read(self, n: int = -1) -> bytes:
            return self._impl.read(2 if n < 0 else min(2, n))

        def readline(self, n: int = -1) -> bytes:
            return self._impl.readline(2 if n < 0 else min(2, n))

    ping_b = b'{"jsonrpc":"2.0","id":7,"method":"ping"}'
    duck_wire = f"Content-Length: {len(ping_b)}\r\n\r\n".encode("ascii") + ping_b
    out_duck = io.BytesIO()
    assert mcp_server.serve_stream(_PlainDuckBinaryStream(duck_wire), out_duck) == 0
    assert json.loads(out_duck.getvalue().decode("utf-8").split("\r\n\r\n", 1)[1])["id"] == 7

    # SEC-5: Multi-chunk short reads exceeding total frame deadline must fail with stall_timeout instead of granting fresh 1ms slices
    fake_now = [100.0]
    monkeypatch.setattr(mcp_server.time, "monotonic", lambda: fake_now[0])

    class _SlowClockShortStream:
        def __init__(self, raw: bytes) -> None:
            self._raw = raw
            self._pos = 0

        def read(self, n: int = -1) -> bytes:
            if self._pos == 0:
                self._pos = 1
                return self._raw[:1]
            fake_now[0] += 2.0  # Exceeds 1.0s total frame budget on each subsequent 2-byte chunk
            take = 2 if n < 0 else min(2, n)
            chunk = self._raw[self._pos : self._pos + take]
            self._pos += len(chunk)
            return chunk

        def readline(self, n: int = -1) -> bytes:
            return self.read(2 if n < 0 else min(2, n))

    frames = list(mcp_server._iter_bounded_stdio_frames(_SlowClockShortStream(duck_wire), partial_frame_timeout_s=1.0))
    assert frames == [(None, "stall_timeout", False)] or frames == [(None, "stall_timeout", True)]
    monkeypatch.undo()

    # SEC-5 worker hygiene: real OS pipe stall timeout leaves zero background reader threads alive even while writer end stays open
    import os
    import threading

    r_fd, w_fd = os.pipe()
    try:
        os.write(w_fd, b'{"jsonrpc":"2.0"')  # incomplete frame, writer remains open
        before_threads = {t.ident for t in threading.enumerate()}
        with os.fdopen(r_fd, "rb", closefd=False) as rf:
            out_frames = list(mcp_server._iter_bounded_stdio_frames(rf, partial_frame_timeout_s=0.08))
        after_threads = {t.ident for t in threading.enumerate() if t.is_alive()}
        assert out_frames == [(None, "stall_timeout", False)]
        assert after_threads - before_threads == set(), f"Leaked background reader threads: {after_threads - before_threads}"
    finally:
        for fd_c in (w_fd, r_fd):
            try:
                os.close(fd_c)
            except OSError:
                pass

    # SEC-5 cancellable deadline wrapper joins worker thread before returning on timeout
    release_ev = threading.Event()
    _, timed_out_flag = mcp_server._call_with_deadline(
        lambda: (release_ev.wait(5.0) and b"late") or b"",
        0.05,
        cancel_fn=release_ev.set,
    )
    assert timed_out_flag is True
    assert release_ev.is_set() is True


def test_lineage_dual_digests_placeholder_isolation_and_rich_ceg_ledger_roundtrip() -> None:
    from copy import deepcopy
    import json
    import pytest
    from academic_research_kernel._stdlib import canonical_json, sha256_hex, validate_schema
    from academic_research_kernel.state_db import (
        ResearchStateDB,
        canonical_evidence_claim_digest,
        validate_ceg_semantics,
        validate_decision_ledger_semantics,
    )

    # SEC-2 & SEC-1: Regular business artifacts with placeholder-shaped keys use real payload SHA-256, and reserved provenance keys cannot leak via metadata
    fake_ph_payload = {
        "imported_ceg_anchor": True,
        "content_sha256": "0" * 64,
        "imported_decision_artifact": "biz-art",
        "manifest_sha256": "1" * 64,
        "value": 42,
    }
    real_sha = sha256_hex(canonical_json(fake_ph_payload))
    with ResearchStateDB(":memory:") as db_sec:
        db_sec.register_artifact("biz-art", "computed_evidence", fake_ph_payload)
        db_sec.add_claim(
            "c-sec",
            "Business claim",
            evidence=[("biz-art", "supports", "sec1")],
            metadata={
                "execution_id": "forged-claim-exec",
                "bound_at_ingest": True,
                "_ark_anchor_profiles": {
                    "biz-art": {
                        "sec1": {
                            "extra_metadata": {
                                "execution_id": "forged-exec-id",
                                "bound_at_ingest": True,
                                "artifact_sha256": "f" * 64,
                                "harmless_tag": "kept",
                            }
                        }
                    }
                },
            },
        )
        raw_stored_cmeta = json.loads(
            str(db_sec._get_conn().execute("SELECT metadata_json FROM claims WHERE claim_id='c-sec'").fetchone()["metadata_json"])
        )
        assert "_ark_anchor_profiles" not in raw_stored_cmeta and "execution_id" not in raw_stored_cmeta
        db_sec.record_decision("d-sec", "Business decision", artifact_id="biz-art")
        g_sec = db_sec.export_ceg_dict()
        l_sec = db_sec.export_decision_ledger_dict()
        assert g_sec["evidence_anchors"][0]["content_sha256"] == real_sha
        assert l_sec["verification_manifest"]["biz-art"] == real_sha
        anc_m = g_sec["evidence_anchors"][0]["metadata"]
        assert "execution_id" not in anc_m and "bound_at_ingest" not in anc_m and "artifact_sha256" not in anc_m

    # LOGIC-1 & SUGG-1: Full matrix across all 4 artifact kinds (self-reimport + g, l, gl, lg orders + scope & provenance downgrade)
    body_lr = {
        "protocol": "lineage-receipt-1.0",
        "target_id": "measurement",
        "root_ancestors": ["measurement"],
        "entities": [{"id": "measurement", "type": "data_snapshot", "sha256": sha256_hex(b"known observation")}],
        "activities": [],
        "edges": [],
        "trace_steps": [],
    }
    ld = sha256_hex(canonical_json(body_lr))
    common_lr = {
        "lineage_digest": ld,
        "target_id": "measurement",
        "verification_status": "intact",
        "topology_status": "valid_dag",
        "content_verification": "fully_verified",
        "error_detail": "",
        "check_on_disk_hashes": True,
    }
    rd = sha256_hex(canonical_json(common_lr))
    lineage_doc = {
        **body_lr,
        "verification_status": "intact",
        "topology_status": "valid_dag",
        "content_verification": "fully_verified",
        "lineage_digest": ld,
        "receipt_digest": rd,
        "receipt_id": "rec-" + rd[:32],
        "timestamp": "2026-01-01T00:00:00Z",
    }
    ev_receipt_doc = json.loads((REPO_ROOT / "examples" / "evidence-receipt.example.json").read_text(encoding="utf-8"))
    quant_doc = {
        "statistic": "percentage",
        "reported": 87.5,
        "recomputed": 87.5,
        "consistent": True,
        "formula": "100*k/n",
        "library": "stdlib",
    }

    for kind, aid, payload, exp_scope in (
        ("computed_evidence", "cell-1", {"count": 7}, "external_assertion_unscoped"),
        ("lineage_receipt", lineage_doc["receipt_id"], lineage_doc, "external_assertion_unscoped"),
        ("evidence_receipt", "paper-ev", ev_receipt_doc, "bibliographic_or_evidence_receipt_unverified"),
        ("quantitative_audit", "results-quant-1", quant_doc, "statistical_numerical_consistency_unverified"),
    ):
        with ResearchStateDB(":memory:") as src:
            src.register_artifact(aid, kind, payload)
            src.add_claim("claim-1", "Observed measurement", evidence=[(aid, "supports", "p2")])
            src.record_decision("dec-1", "Keep result", artifact_id=aid)
            g_src = dict(src.export_ceg_dict())
            l_src = dict(src.export_decision_ledger_dict())

            # Self-reimport in originating DB must succeed for BOTH CEG and Decision Ledger
            assert src.import_ceg_dict(g_src)["status"] == "imported"
            assert src.import_decision_ledger_dict(l_src)["status"] == "imported"

            for order in ("g", "l", "gl", "lg"):
                with ResearchStateDB(":memory:") as dst:
                    for step in order:
                        if step == "g":
                            dst.import_ceg_dict(g_src)
                        else:
                            dst.import_decision_ledger_dict(l_src)
                    if "g" in order:
                        g_dst = dict(dst.export_ceg_dict())
                        assert g_dst["graph_digest"] == g_src["graph_digest"], f"{kind} ({order}) graph_digest drifted"
                        assert g_dst["evidence_anchors"][0]["metadata"]["verification_scope"] == exp_scope
                        assert g_dst["evidence_anchors"][0]["metadata"]["artifact_provenance_tier"] == "external_unverified"
                        v_non_strict = validate_ceg_semantics(
                            g_dst,
                            authoritative_artifacts=dst.extract_authoritative_artifacts(),
                        )
                        assert v_non_strict["semantic_errors"] == []
                        v_strict = validate_ceg_semantics(
                            g_dst,
                            authoritative_artifacts=dst.extract_authoritative_artifacts(),
                            verified_execution_bindings=dst.extract_verified_execution_bindings(),
                            strict_provenance=True,
                        )
                        assert v_strict["provenance_summary"]["kernel_executed_support_edges"] == 0
                        assert any("strict_provenance failed" in e for e in v_strict["semantic_errors"])
                    if "l" in order:
                        l_dst = dict(dst.export_decision_ledger_dict())
                        assert l_dst["verification_manifest"] == l_src["verification_manifest"]
                        assert l_dst["ledger_digest"] == l_src["ledger_digest"], f"{kind} ({order}) ledger_digest drifted"
                        assert dst.validate_decisions()["valid"] is True

    # Digestless CEG anchor cannot silently merge with a digest-pinned Decision Ledger (undetermined revision fails closed atomically),
    # whereas matching comparable digests merge and preserve manifest & ledger_digest
    with ResearchStateDB(":memory:") as s2, ResearchStateDB(":memory:") as t2, ResearchStateDB(":memory:") as t2_match:
        s2.register_artifact("cell-enrich", "computed_evidence", {"count": 9})
        s2.add_claim("c-e", "Sample row", evidence=[("cell-enrich", "supports", "row 1")])
        s2.record_decision("d-e", "Keep row", artifact_id="cell-enrich")
        g_with_sha = dict(s2.export_ceg_dict())
        g_no_sha = deepcopy(g_with_sha)
        l_with_sha = dict(s2.export_decision_ledger_dict())
        g_no_sha["evidence_anchors"][0].pop("content_sha256", None)
        g_no_sha["graph_digest"] = sha256_hex(
            canonical_json({k: g_no_sha[k] for k in ("protocol", "claims", "evidence_anchors", "support_edges", "claim_relations", "uncertainties")})
        )
        g_no_sha["graph_id"] = "ceg-" + g_no_sha["graph_digest"][:16]
        t2.import_ceg_dict(g_no_sha)
        snap_before_l = t2.snapshot_digest()
        with pytest.raises(ValueError, match="undetermined artifact revision"):
            t2.import_decision_ledger_dict(l_with_sha)
        assert t2.snapshot_digest() == snap_before_l

        t2_match.import_ceg_dict(g_with_sha)
        t2_match.import_decision_ledger_dict(l_with_sha)
        l_re = dict(t2_match.export_decision_ledger_dict())
        assert l_re["verification_manifest"] == l_with_sha["verification_manifest"]
        assert l_re["ledger_digest"] == l_with_sha["ledger_digest"]

    # LOGIC-3: Rich schema-valid CEG optional claim fields, dual receipt_ref, and edge annotations roundtrip losslessly
    with ResearchStateDB(":memory:") as s3, ResearchStateDB(":memory:") as t3:
        s3.register_artifact("er-sample", "evidence_receipt", ev_receipt_doc)
        s3.add_claim("c-rich", "Published finding", evidence=[("er-sample", "supports", "title")])
        rich_ceg = deepcopy(dict(s3.export_ceg_dict()))
        rich_ceg["claims"][0].update({"locator": "Appendix B", "target_work_id": "study-9", "entities": ["variable-x"]})
        rref = {
            "kind": "academic_evidence",
            "schema_version": "1.0",
            "claim_digest": canonical_evidence_claim_digest(ev_receipt_doc["claims"][0]),
            "payload_sha256": rich_ceg["evidence_anchors"][0]["content_sha256"],
            "locator": "title",
        }
        rich_ceg["evidence_anchors"][0].update({"anchor_type": "table_cell", "source_work_id": "study-9", "excerpt": "seven observations", "receipt_ref": dict(rref)})
        rich_ceg["support_edges"][0]["receipt_ref"] = dict(rref)
        rich_ceg["support_edges"][0]["metadata"]["annotation"] = "reviewed table"
        rich_ceg["graph_digest"] = sha256_hex(
            canonical_json({k: rich_ceg[k] for k in ("protocol", "claims", "evidence_anchors", "support_edges", "claim_relations", "uncertainties")})
        )
        rich_ceg["graph_id"] = "ceg-" + rich_ceg["graph_digest"][:16]
        assert list(validate_schema(rich_ceg, "claim-evidence-graph.schema.json")) == []
        assert validate_ceg_semantics(rich_ceg)["semantic_errors"] == []

        t3.import_ceg_dict(rich_ceg)
        t3.import_ceg_dict(rich_ceg)  # idempotent second import
        re_rich = dict(t3.export_ceg_dict())
        assert re_rich == rich_ceg

    # LOGIC-4: Decision Ledger forks and decision context_work_id / locator roundtrip losslessly
    with ResearchStateDB(":memory:") as s4, ResearchStateDB(":memory:") as t4:
        s4.record_decision("z-parent", "Start parent")
        s4.record_decision("a-child", "Follow-up child", basis_decision_id="z-parent")
        rich_dl = deepcopy(dict(s4.export_decision_ledger_dict()))
        rich_dl["forks"] = [{"decision_id": "z-parent", "alternative_id": "a-child", "relation": "considered", "metadata": {"note": "branch"}}]
        rich_dl["decisions"][0].update({"context_work_id": "work-3", "locator": "section 4"})
        rich_dl["ledger_digest"] = sha256_hex(
            canonical_json({k: v for k, v in rich_dl.items() if k not in ("ledger_digest", "ledger_id")})
        )
        rich_dl["ledger_id"] = "dl-" + rich_dl["ledger_digest"][:16]
        assert list(validate_schema(rich_dl, "decision-ledger-receipt.schema.json")) == []
        assert validate_decision_ledger_semantics(rich_dl) == []

        t4.import_decision_ledger_dict(rich_dl)
        t4.import_decision_ledger_dict(rich_dl)  # idempotent second import
        re_dl = dict(t4.export_decision_ledger_dict())
        assert re_dl == rich_dl


def _build_test_distributions(dist_dir: Path) -> None:
    import shutil
    import subprocess
    import sys
    from importlib.util import find_spec

    if find_spec("build") is not None:
        if find_spec("hatchling") is None:
            raise RuntimeError("Install hatchling from requirements-qa.txt to build test distributions")
        cmd = [sys.executable, "-m", "build", "--sdist", "--wheel", "--no-isolation",
               "--outdir", str(dist_dir), str(REPO_ROOT)]
    elif uv_bin := shutil.which("uv"):
        cmd = [uv_bin, "build", "--no-create-gitignore", "--directory", str(REPO_ROOT),
               "--out-dir", str(dist_dir)]
    else:
        raise RuntimeError("Install requirements-qa.txt or uv to build test distributions")
    subprocess.run(cmd, check=True)


def test_build_test_distributions_without_uv(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("shutil.which", lambda *args, **kwargs: None)
    monkeypatch.setenv("PATH", "")
    _build_test_distributions(tmp_path)
    assert len(list(tmp_path.glob("*.whl"))) == len(list(tmp_path.glob("*.tar.gz"))) == 1
    assert not (tmp_path / ".gitignore").exists()


def test_hygiene_git_index_fail_closed_single_pass_archive_and_stream_interrupt_lifecycle(tmp_path) -> None:
    import subprocess
    import threading
    import zipfile
    from unittest.mock import patch
    import pytest
    from academic_research_kernel import mcp_server, release_gate as rg

    # SEC-3: When `.git` exists and `git ls-files` fails (e.g. exit 128), verify_privacy_and_hygiene must fail closed with redacted error
    repo_dir = tmp_path / "git_idx_fail"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    (repo_dir / "build").mkdir()
    (repo_dir / "build" / "tracked_input.txt").write_text("harmless content\n", encoding="utf-8")
    (repo_dir / ".gitignore").write_text("/build/\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=repo_dir, check=True)
    subprocess.run(["git", "add", "-f", "build/tracked_input.txt"], cwd=repo_dir, check=True)

    real_run = subprocess.run

    def _failing_ls_files(*args, **kwargs):
        if args and "ls-files" in args[0]:
            return subprocess.CompletedProcess(args[0], 128, b"", b"fatal: index unavailable in git_idx_fail")
        return real_run(*args, **kwargs)

    with patch.object(rg.subprocess, "run", _failing_ls_files):
        with pytest.raises(ValueError) as exc_sec3:
            rg.verify_privacy_and_hygiene(repo_dir)
        assert "git_idx_fail" not in str(exc_sec3.value)
        assert exc_sec3.value.__cause__ is None and exc_sec3.value.__context__ is None

    # SEC-4: inspect_artifact must reuse scanned archive bytes (or redact all secondary decode errors) without leaking raw member names
    dist_tmp = tmp_path / "dist_sec4"
    dist_tmp.mkdir()
    _build_test_distributions(dist_tmp)
    whl_path = next(dist_tmp.glob("*.whl"))
    sdist_path = next(dist_tmp.glob("*.tar.gz"))

    orig_zread = zipfile.ZipFile.read
    z_counts: dict[str, int] = {}

    def _fail_on_second_zip_read(self, member, *a, **kw):
        nm = getattr(member, "filename", str(member))
        z_counts[nm] = z_counts.get(nm, 0) + 1
        if z_counts[nm] >= 2:
            raise zipfile.BadZipFile(f"corrupt second read on {nm}")
        return orig_zread(self, member, *a, **kw)

    with patch.object(zipfile.ZipFile, "read", _fail_on_second_zip_read):
        res_whl = rg.inspect_artifact(whl_path, "3.2.0", source_root=REPO_ROOT)
        assert res_whl["file_count"] >= 80
    assert max(z_counts.values()) == 1

    import tarfile

    orig_textract = tarfile.TarFile.extractfile
    t_counts: dict[str, int] = {}

    def _fail_on_second_tar_read(self, member, *a, **kw):
        nm = getattr(member, "name", str(member))
        t_counts[nm] = t_counts.get(nm, 0) + 1
        if t_counts[nm] >= 2:
            raise tarfile.ReadError(f"corrupt second read on {nm}")
        return orig_textract(self, member, *a, **kw)

    with patch.object(tarfile.TarFile, "extractfile", _fail_on_second_tar_read):
        res_sdist = rg.inspect_artifact(sdist_path, "3.2.0", source_root=REPO_ROOT)
        assert res_sdist["file_count"] >= 120
    assert max(t_counts.values()) == 1

    # SEC-5: Cancellable custom stream invokes stream cancel hook, distinguishes cancel request from actual thread exit, and poisons abandoned reader
    stop_ev = threading.Event()
    cleanup_done = threading.Event()
    workers: list[threading.Thread] = []

    class _CancellableStream:
        def __init__(self, slow_cleanup: bool) -> None:
            self.slow = slow_cleanup
            self.cancel_called = False

        def cancel(self) -> None:
            self.cancel_called = True
            stop_ev.set()

        def read(self, n: int = -1) -> bytes:
            workers.append(threading.current_thread())
            stop_ev.wait(1.0)
            if self.slow:
                cleanup_done.wait(1.0)
            return b""

    fast_stream = _CancellableStream(slow_cleanup=False)
    rdr_fast = mcp_server._RawDeadlineByteReader(fast_stream, raw_fd=None)
    _, to_fast = rdr_fast.read_exact(1, 0.03)
    assert to_fast is True and fast_stream.cancel_called is True
    assert rdr_fast.cancel_requested is True and rdr_fast.worker_still_alive is False

    stop_ev.clear()
    workers.clear()
    slow_stream = _CancellableStream(slow_cleanup=True)
    rdr_slow = mcp_server._RawDeadlineByteReader(slow_stream, raw_fd=None, cancel_join_timeout_s=0.02)
    _, to_slow = rdr_slow.read_exact(1, 0.02)
    assert to_slow is True and slow_stream.cancel_called is True
    assert rdr_slow.cancel_requested is True and rdr_slow.worker_still_alive is True
    # Subsequent read on poisoned reader with live worker must fail immediately without spawning a second reader thread
    _, to_again = rdr_slow.read_exact(1, 0.05)
    assert to_again is True and len(workers) == 1
    cleanup_done.set()
    assert rdr_slow.wait_worker_exit(1.0) is True
    assert rdr_slow.worker_still_alive is False


def test_trust_boundary_placeholder_scope_reserved_meta_and_sparse_lineage_domains(tmp_path, monkeypatch) -> None:
    import copy
    import json
    import pytest
    from academic_research_kernel import mcp_server

    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    from academic_research_kernel._stdlib import canonical_json, sha256_hex, thaw
    from academic_research_kernel.state_db import (
        ResearchStateDB,
        validate_ceg_semantics,
        validate_decision_ledger_semantics,
    )

    # Build a valid real lineage_receipt where outer payload_sha256 != inner receipt_digest
    ent_sha = sha256_hex(b"raw table bytes")
    lin_body = {
        "protocol": "lineage-receipt-1.0",
        "target_id": "ent-1",
        "root_ancestors": ["ent-1"],
        "entities": [{"id": "ent-1", "type": "data_snapshot", "sha256": ent_sha}],
        "activities": [],
        "edges": [],
        "trace_steps": [],
    }
    ld = sha256_hex(canonical_json(lin_body))
    common_lr = {
        "lineage_digest": ld,
        "target_id": "ent-1",
        "verification_status": "intact",
        "topology_status": "valid_dag",
        "content_verification": "fully_verified",
        "error_detail": "",
        "check_on_disk_hashes": True,
    }
    inner_rdig = sha256_hex(canonical_json(common_lr))
    rec_id = "rec-" + inner_rdig[:32]
    lin_payload = {
        **lin_body,
        "verification_status": "intact",
        "topology_status": "valid_dag",
        "content_verification": "fully_verified",
        "lineage_digest": ld,
        "receipt_digest": inner_rdig,
        "receipt_id": rec_id,
        "timestamp": "2026-01-01T00:00:00Z",
    }
    outer_psha = sha256_hex(canonical_json(lin_payload))
    assert outer_psha != inner_rdig

    src_db = ResearchStateDB(":memory:")
    src_db.register_artifact(rec_id, "lineage_receipt", lin_payload)
    src_db.add_claim(
        "c-dual",
        "Lineage dual digest claim",
        status="supported",
        evidence=[(rec_id, "supports", "Table 1")],
        metadata={
            "note": "keep",
            "execution_id": "exec-spoof",
            "artifact_provenance_tier": "kernel_executed",
            "_ark_internal_spoof": "drop",
        },
    )
    src_db.record_decision(
        "d-dual",
        "Adopt dual-domain lineage check",
        action="commit",
        verdict="positive",
        artifact_id=rec_id,
        metadata={
            "owner": "lab",
            "execution_id": "exec-spoof",
            "artifact_provenance_tier": "kernel_executed",
            "verification_scope": "payload_verified",
            "bound_at_ingest": True,
            "_ark_spoof": 1,
        },
    )
    full_ceg = thaw(src_db.export_ceg_dict())
    src_db.correct_decision_outcome("d-dual", "positive", "Confirmed via lineage receipt", artifact_id=rec_id)
    full_dl = thaw(src_db.export_decision_ledger_dict())

    # SEC-7: Validate exported ledger against an empty DB that only imported historical placeholders -> valid=True, scope MUST NOT be payload_verified
    imp_db_path = tmp_path / "placeholder_only.sqlite"
    with ResearchStateDB(imp_db_path) as imp_db:
        imp_db.import_decision_ledger_dict(full_dl)
    res_imp_val = mcp_server.handle_tool_call(
        "decision_ledger_validate", {"db_path": str(imp_db_path), "ledger": full_dl}
    )
    assert res_imp_val["valid"] is True and res_imp_val["errors"] == []
    assert res_imp_val["verification_scope"] == "structure_and_self_consistency_only"
    # Direct DB validation on placeholder-only DB must also report structure_and_self_consistency_only, whereas source DB with real payload reports payload_verified
    res_imp_db_val = mcp_server.handle_tool_call("decision_ledger_validate", {"db_path": str(imp_db_path)})
    assert res_imp_db_val["valid"] is True
    assert res_imp_db_val["verification_scope"] == "structure_and_self_consistency_only"

    real_db_path = tmp_path / "real_payload.sqlite"
    with ResearchStateDB(real_db_path) as rdb:
        rdb.register_artifact(rec_id, "lineage_receipt", lin_payload)
        rdb.record_decision("d-dual", "Adopt dual-domain lineage check", action="commit", verdict="positive", artifact_id=rec_id)
        rdb.correct_decision_outcome("d-dual", "positive", "Confirmed via lineage receipt", artifact_id=rec_id)
        real_dl = thaw(rdb.export_decision_ledger_dict())
    res_real_val = mcp_server.handle_tool_call(
        "decision_ledger_validate", {"db_path": str(real_db_path), "ledger": real_dl}
    )
    assert res_real_val["valid"] is True and res_real_val["verification_scope"] == "payload_verified"

    # LOGIC-1 (part A): Cross-import full CEG + full Ledger into empty DB, then validate against target DB authoritative_artifacts -> 0 errors!
    cross_both = ResearchStateDB(":memory:")
    cross_both.import_ceg_dict(full_ceg)
    cross_both.import_decision_ledger_dict(full_dl)
    auth_both = cross_both.extract_authoritative_artifacts()
    assert validate_decision_ledger_semantics(full_dl, authoritative_artifacts=auth_both) == []
    assert validate_ceg_semantics(full_ceg, authoritative_artifacts=auth_both)["semantic_errors"] == []
    assert cross_both.validate_decisions()["valid"] is True

    # LOGIC-1 (part B): Sparse historical CEG anchor carrying only outer content_sha256 (no lineage_receipt_digest / receipt_ref) cross-imported with Ledger in BOTH orders
    sparse_ceg = copy.deepcopy(full_ceg)
    sparse_ceg["evidence_anchors"][0]["anchor_type"] = "lineage_receipt"
    sparse_ceg["evidence_anchors"][0]["metadata"].pop("lineage_receipt_digest", None)
    sparse_ceg["evidence_anchors"][0].pop("receipt_ref", None)
    assert sparse_ceg["evidence_anchors"][0]["content_sha256"] == outer_psha
    sparse_body = {
        "protocol": "claim-evidence-graph-1.0",
        "claims": sparse_ceg["claims"],
        "evidence_anchors": sparse_ceg["evidence_anchors"],
        "support_edges": sparse_ceg["support_edges"],
        "claim_relations": sparse_ceg["claim_relations"],
        "uncertainties": sparse_ceg["uncertainties"],
    }
    sparse_ceg["graph_digest"] = sha256_hex(canonical_json(sparse_body))
    sparse_ceg["graph_id"] = "ceg-" + sparse_ceg["graph_digest"][:16]

    order1 = ResearchStateDB(":memory:")
    order1.import_ceg_dict(sparse_ceg)
    order1.import_decision_ledger_dict(full_dl)
    assert validate_decision_ledger_semantics(full_dl, authoritative_artifacts=order1.extract_authoritative_artifacts()) == []

    order2 = ResearchStateDB(":memory:")
    order2.import_decision_ledger_dict(full_dl)
    order2.import_ceg_dict(sparse_ceg)
    assert validate_decision_ledger_semantics(full_dl, authoritative_artifacts=order2.extract_authoritative_artifacts()) == []

    # Same-domain digest mismatch MUST still reject
    bad_dl = copy.deepcopy(full_dl)
    bad_sha = "f" * 64
    bad_dl["verification_manifest"][rec_id] = bad_sha
    bad_dl["corrections"][0]["receipt_ref"]["receipt_digest"] = bad_sha
    bad_dl["verification_digest"] = sha256_hex(canonical_json(bad_dl["verification_manifest"]))
    bad_body = {k: bad_dl[k] for k in ("protocol", "verification_digest", "verification_manifest", "decisions", "bases", "forks", "state_events", "corrections", "uncertainties")}
    bad_dl["ledger_digest"] = sha256_hex(canonical_json(bad_body))
    bad_dl["ledger_id"] = "dl-" + bad_dl["ledger_digest"][:16]
    with pytest.raises(ValueError, match="Artifact collision"):
        order1.import_decision_ledger_dict(bad_dl)

    # SEC-1: Reserved provenance keys and `_ark_*` keys must be stripped uniformly across native & imported claims, anchors, edges, and decisions
    spoof_ceg = copy.deepcopy(full_ceg)
    spoof_ceg["claims"][0]["metadata"].update({"execution_id": "fake-exec", "_ark_note": "drop"})
    spoof_ceg["evidence_anchors"][0]["metadata"].update({"execution_id": "fake-exec", "_ark_review_note": "drop", "custom_tag": "ok"})
    spoof_ceg["support_edges"][0]["metadata"].update({"execution_id": "fake-exec", "_ark_review_note": "drop", "edge_tag": "ok"})
    s_body = {k: spoof_ceg[k] for k in ("protocol", "claims", "evidence_anchors", "support_edges", "claim_relations", "uncertainties")}
    spoof_ceg["graph_digest"] = sha256_hex(canonical_json(s_body))
    spoof_ceg["graph_id"] = "ceg-" + spoof_ceg["graph_digest"][:16]

    sec1_db = ResearchStateDB(":memory:")
    sec1_db.import_ceg_dict(spoof_ceg)
    sec1_db.import_decision_ledger_dict(full_dl)
    with sec1_db._read_snapshot() as conn:
        raw_c_meta = json.loads(conn.execute("SELECT metadata_json FROM claims WHERE claim_id='c-dual'").fetchone()[0])
        raw_d_meta = json.loads(conn.execute("SELECT metadata_json FROM decisions WHERE decision_id='d-dual'").fetchone()[0])
        raw_anc_prof = json.loads(conn.execute("SELECT profile_json FROM _imported_ceg_anchor_meta").fetchone()[0])
        raw_edg_prof = json.loads(conn.execute("SELECT edge_extra_json FROM _imported_ceg_edge_meta").fetchone()[0])
    assert "execution_id" not in raw_c_meta and "_ark_note" not in raw_c_meta
    assert "execution_id" not in raw_d_meta and "_ark_spoof" not in raw_d_meta and raw_d_meta == {"owner": "lab"}
    assert "_ark_review_note" not in raw_anc_prof.get("extra_metadata", {})
    assert "_ark_review_note" not in raw_edg_prof.get("extra_metadata", {})


def test_full_schema_attribute_conservation_and_idempotent_collisions_ceg_and_ledger() -> None:
    import copy
    import json
    import pytest
    from academic_research_kernel._stdlib import canonical_json, sha256_hex, thaw, validate_schema
    from academic_research_kernel.state_db import (
        ResearchStateDB,
        canonical_evidence_claim_digest,
        validate_ceg_semantics,
        validate_decision_ledger_semantics,
    )

    def _seal_ceg(doc: dict) -> dict:
        d = copy.deepcopy(doc)
        body = {k: d[k] for k in ("protocol", "claims", "evidence_anchors", "support_edges", "claim_relations", "uncertainties")}
        d["graph_digest"] = sha256_hex(canonical_json(body))
        d["graph_id"] = "ceg-" + d["graph_digest"][:16]
        assert list(validate_schema(d, "claim-evidence-graph.schema.json")) == []
        assert validate_ceg_semantics(d)["semantic_errors"] == []
        return d

    def _seal_dl(doc: dict) -> dict:
        d = copy.deepcopy(doc)
        d["verification_digest"] = sha256_hex(canonical_json(d["verification_manifest"]))
        body = {
            k: d[k]
            for k in (
                "protocol", "verification_digest", "verification_manifest",
                "decisions", "bases", "forks", "state_events", "corrections", "uncertainties",
            )
        }
        d["ledger_digest"] = sha256_hex(canonical_json(body))
        d["ledger_id"] = "dl-" + d["ledger_digest"][:16]
        assert list(validate_schema(d, "decision-ledger-receipt.schema.json")) == []
        assert validate_decision_ledger_semantics(d) == []
        return d

    # 1. Build a rich valid CEG exercising EVERY schema attribute (custom anchor id, empty strings, unlinked anchor, out_of_scope, relation refs, curated uncertainty)
    seed_ceg_db = ResearchStateDB(":memory:")
    seed_ceg_db.register_artifact("art-1", "computed_evidence", {"v": 1})
    seed_ceg_db.register_artifact("art-2", "computed_evidence", {"v": 2})
    seed_ceg_db.add_claim("c1", "Primary empirical finding", evidence=[("art-1", "supports", "Table 1")])
    seed_ceg_db.add_claim("c2", "Out-of-scope boundary condition", status="unresolved", evidence=[("art-2", "qualifies", "")])
    seed_ceg_db.add_claim_relation("c2", "c1", "refines")
    ceg_in = thaw(seed_ceg_db.export_ceg_dict())

    # Customize claims (non-generic claim_type without polluting metadata, non-empty & empty-string target_work_id/locator, entities)
    ceg_in["claims"][0]["claim_type"] = "empirical_finding"
    ceg_in["claims"][0]["target_work_id"] = "doi:10.1000/full"
    ceg_in["claims"][0]["locator"] = "Section 4.1"
    ceg_in["claims"][0]["entities"] = ["dataset-alpha", "model-beta"]
    ceg_in["claims"][0]["metadata"]["curator"] = "alice"

    ceg_in["claims"][1]["claim_type"] = "methodological_assertion"
    ceg_in["claims"][1]["target_work_id"] = ""
    ceg_in["claims"][1]["locator"] = ""
    ceg_in["claims"][1]["entities"] = []

    # Custom human-readable anchor IDs + empty-string source_work_id/excerpt + unlinked pure observation anchor without metadata
    old_ev0 = ceg_in["evidence_anchors"][0]["id"]
    ceg_in["evidence_anchors"][0]["id"] = "table-1-observation"
    ceg_in["evidence_anchors"][0]["anchor_type"] = "table_cell"
    ceg_in["evidence_anchors"][0]["source_work_id"] = "doi:10.1000/full"
    ceg_in["evidence_anchors"][0]["excerpt"] = "p < 0.01 across 3 seeds"
    ceg_in["evidence_anchors"][1]["source_work_id"] = ""
    ceg_in["evidence_anchors"][1]["excerpt"] = ""
    for se in ceg_in["support_edges"]:
        if se["evidence_id"] == old_ev0:
            se["evidence_id"] = "table-1-observation"
            se["metadata"]["reviewer_note"] = "checked"
        else:
            se["support_status"] = "out_of_scope"
            se["metadata"]["boundary_note"] = "excluded cohort"

    ceg_in["evidence_anchors"].append({
        "id": "unlinked-appendix-obs",
        "anchor_type": "direct_observation",
        "locator": "Appendix C",
        "excerpt": "Supplementary observation retained without support edge",
    })
    ceg_in["claim_relations"][0]["evidence_refs"] = ["table-1-observation"]
    ceg_in["claim_relations"][0]["metadata"] = {"rationale": "scope refinement"}
    ceg_in["uncertainties"].append({
        "item_id": "unc-human-curated-1",
        "subject_id": "c1",
        "kind": "ambiguous_locator",
        "reason": "Table 1 footnote numbering differs between preprint and camera-ready",
        "needs_human": True,
        "metadata": {"ticket": "ARK-42"},
    })
    ceg_in = _seal_ceg(ceg_in)

    ceg_dst = ResearchStateDB(":memory:")
    ceg_dst.import_ceg_dict(ceg_in)
    ceg_dst.import_ceg_dict(ceg_in)  # idempotent replay
    ceg_out = thaw(ceg_dst.export_ceg_dict())
    assert ceg_out == ceg_in

    # Any mutation on new CEG attributes must reject atomically on re-import
    snap_ceg = ceg_dst.snapshot_digest()
    for mut_fn in (
        lambda d: d["support_edges"][1].__setitem__("support_status", "unverifiable"),
        lambda d: d["claim_relations"][0].__setitem__("metadata", {"rationale": "tampered"}),
        lambda d: d["evidence_anchors"][2].__setitem__("excerpt", "tampered excerpt"),
        lambda d: d["uncertainties"][-1].__setitem__("reason", "tampered reason"),
        lambda d: d["claims"][1].__setitem__("locator", "non-empty"),
    ):
        bad_ceg = copy.deepcopy(ceg_in)
        mut_fn(bad_ceg)
        bad_ceg = _seal_ceg(bad_ceg)
        with pytest.raises(ValueError):
            ceg_dst.import_ceg_dict(bad_ceg)
        assert ceg_dst.snapshot_digest() == snap_ceg

    # 2. Build a rich valid Decision Ledger exercising EVERY schema attribute:
    #    - multi-basis (>1 basis on same decision, including negative_result basis + receipt_ref locator + metadata)
    #    - empty-string context_work_id & locator on decisions
    #    - fork-only lineage receipt_ref AND fork-only academic_evidence receipt_ref preserving verification_manifest closure
    #    - state_events with caused_by, custom metadata, and event-only receipt_ref
    #    - corrections with locator, custom metadata, receipt_ref locator, and academic_evidence receipt_ref
    #    - curated uncertainties with metadata
    ev_doc = json.loads((REPO_ROOT / "examples" / "evidence-receipt.example.json").read_text(encoding="utf-8"))
    ae_psha = sha256_hex(canonical_json(ev_doc))
    ae_cdig = canonical_evidence_claim_digest(ev_doc["claims"][0])

    seed_dl_db = ResearchStateDB(":memory:")
    seed_dl_db.register_artifact("art-base", "computed_evidence", {"step": 1})
    seed_dl_db.register_artifact("art-fork", "computed_evidence", {"step": 2})
    seed_dl_db.register_artifact("art-evt", "computed_evidence", {"step": 3})
    seed_dl_db.record_decision("d-a", "Initial hypothesis", action="explore", verdict="positive", artifact_id="art-base")
    seed_dl_db.record_decision("d-neg", "Failed ablation", entry_kind="negative_result", verdict="negative", basis_decision_id="d-a", artifact_id="art-base")
    seed_dl_db.record_decision("d-b", "Revised architecture", action="commit", verdict="positive", basis_decision_id="d-a")
    seed_dl_db.record_decision("d-alt", "Deferred alternative", action="explore", verdict="inconclusive")
    seed_dl_db.transition_decision("d-a", "pruned", "superseded", superseded_by_id="d-b")
    seed_dl_db.correct_decision_outcome("d-b", "positive", "Validated on held-out split", artifact_id="art-base")
    dl_in = thaw(seed_dl_db.export_decision_ledger_dict())

    art_base_sha = sha256_hex(canonical_json({"step": 1}))
    art_fork_sha = sha256_hex(canonical_json({"step": 2}))
    art_evt_sha = sha256_hex(canonical_json({"step": 3}))

    dl_in["decisions"][0]["context_work_id"] = "work-alpha"
    dl_in["decisions"][0]["locator"] = "p.1"
    dl_in["decisions"][1]["context_work_id"] = "work-ledger-1"
    dl_in["decisions"][1]["locator"] = "Section 2"

    # Multi-basis on d-b: supported by BOTH d-a (decision) and d-neg (negative_result), with locator on receipt_ref & metadata
    dl_in["bases"] = [
        b for b in dl_in["bases"] if b["decision_id"] != "d-b"
    ] + [
        {
            "decision_id": "d-b",
            "basis_kind": "decision",
            "basis_id": "d-a",
            "receipt_ref": {
                "kind": "lineage",
                "schema_version": "lineage-receipt-1.0",
                "receipt_id": "art-base",
                "receipt_digest": art_base_sha,
                "locator": "Section 3.1",
            },
            "metadata": {"weight": "primary"},
        },
        {
            "decision_id": "d-b",
            "basis_kind": "negative_result",
            "basis_id": "d-neg",
            "metadata": {"lesson": "avoided collapse"},
        },
    ]

    # Fork-only lineage receipt ("art-fork") AND fork-only academic_evidence receipt
    dl_in["verification_manifest"]["art-fork"] = art_fork_sha
    dl_in["verification_manifest"]["art-evt"] = art_evt_sha
    dl_in["verification_manifest"][ae_cdig] = ae_psha
    dl_in["forks"] = [
        {
            "decision_id": "d-b",
            "alternative_id": "d-alt",
            "relation": "deferred",
            "receipt_ref": {
                "kind": "lineage",
                "schema_version": "lineage-receipt-1.0",
                "receipt_id": "art-fork",
                "receipt_digest": art_fork_sha,
                "locator": "Table S2",
            },
            "metadata": {"budget": "v3.3"},
        },
        {
            "decision_id": "d-a",
            "alternative_id": "d-alt",
            "relation": "considered",
            "receipt_ref": {
                "kind": "academic_evidence",
                "schema_version": "1.0",
                "claim_digest": ae_cdig,
                "payload_sha256": ae_psha,
                "locator": "p.4",
            },
        },
    ]

    # Enrich final state_event with caused_by, event-only lineage receipt_ref, and custom business metadata
    dl_in["state_events"][-1]["caused_by"] = "d-neg"
    dl_in["state_events"][-1]["receipt_ref"] = {
        "kind": "lineage",
        "schema_version": "lineage-receipt-1.0",
        "receipt_id": "art-evt",
        "receipt_digest": art_evt_sha,
        "locator": "Log #9",
    }
    dl_in["state_events"][-1]["metadata"] = {"reviewer": "bob", "ticket": "DL-9"}

    # Enrich correction with locator, receipt_ref locator, and custom business metadata
    dl_in["corrections"][0]["locator"] = "Appendix B"
    dl_in["corrections"][0]["receipt_ref"]["locator"] = "Row 4"
    dl_in["corrections"][0]["metadata"] = {"confirmed_by": "ci"}

    # Add curated ledger uncertainty
    dl_in["uncertainties"].append({
        "item_id": "unc-0123456789abcdef",
        "subject_id": "d-alt",
        "kind": "unevidenced_claim_basis",
        "reason": "Alternative hardware cost depends on batch size",
        "needs_human": True,
        "metadata": {"owner": "infra"},
    })
    dl_in = _seal_dl(dl_in)

    dl_dst = ResearchStateDB(":memory:")
    dl_dst.import_decision_ledger_dict(dl_in)
    dl_dst.import_decision_ledger_dict(dl_in)  # idempotent replay
    dl_out = thaw(dl_dst.export_decision_ledger_dict())
    assert validate_decision_ledger_semantics(dl_out) == []
    assert dl_out == dl_in
    assert dl_dst.validate_decisions()["valid"] is True
    assert dl_dst.validate_decisions()["verification_scope"] == "structure_and_self_consistency_only"

    # Mutating second basis, event metadata/caused_by, correction locator/metadata, or curated uncertainty must reject atomically
    snap_dl = dl_dst.snapshot_digest()
    for mut_dl_fn in (
        lambda d: d["bases"].pop(),
        lambda d: d["state_events"][-1].__setitem__("caused_by", "d-a"),
        lambda d: d["state_events"][-1]["metadata"].__setitem__("reviewer", "mallory"),
        lambda d: d["corrections"][0].__setitem__("locator", "Appendix Z"),
        lambda d: d["uncertainties"][-1].__setitem__("reason", "changed"),
    ):
        bad_dl = copy.deepcopy(dl_in)
        mut_dl_fn(bad_dl)
        bad_dl = _seal_dl(bad_dl)
        with pytest.raises(ValueError):
            dl_dst.import_decision_ledger_dict(bad_dl)
        assert dl_dst.snapshot_digest() == snap_dl

    # 3. Legacy v2.x normalization must equal first DB export verbatim (including legacy-ev-* anchor IDs)
    from academic_research_kernel.interop import normalize_historical_export

    norm_leg_ceg = normalize_historical_export(ev_doc)["document"]
    leg_db = ResearchStateDB(":memory:")
    leg_db.import_ceg_dict(ev_doc)
    first_leg_ceg = thaw(leg_db.export_ceg_dict())
    assert first_leg_ceg == norm_leg_ceg

    # 4. LOGIC-12: Ordinary CEG anchor content_sha256 must be checked against authoritative DB artifact payload digest
    db_v15 = ResearchStateDB(":memory:")
    db_v15.register_artifact("table", "computed_evidence", {"count": 15})
    db_v15.add_claim("c", "Number in the table", evidence=[("table", "supports", "p1")])
    g_v15 = thaw(db_v15.export_ceg_dict())

    db_v16 = ResearchStateDB(":memory:")
    db_v16.register_artifact("table", "computed_evidence", {"count": 16})
    db_v16.add_claim("c", "Number in the table", evidence=[("table", "supports", "p1")])
    sem_mismatch = validate_ceg_semantics(g_v15, authoritative_artifacts=db_v16.extract_authoritative_artifacts())
    assert len(sem_mismatch["semantic_errors"]) >= 1
    assert any("table" in e for e in sem_mismatch["semantic_errors"])


def test_release_gate_immutable_single_read_and_redacted_io_boundary(tmp_path) -> None:
    import hashlib
    from pathlib import Path
    import tarfile
    from unittest.mock import patch
    import zipfile
    import pytest
    from academic_research_kernel import release_gate as rg

    dist_tmp = tmp_path / "dist_sec8"
    dist_tmp.mkdir()
    _build_test_distributions(dist_tmp)
    whl_path = next(dist_tmp.glob("*.whl"))
    sdist_path = next(dist_tmp.glob("*.tar.gz"))

    for pkg_p in (whl_path, sdist_path):
        orig_bytes = pkg_p.read_bytes()
        orig_sha = hashlib.sha256(orig_bytes).hexdigest()
        real_scan = rg._read_and_scan_archive
        real_read_bytes = Path.read_bytes
        post_scan_reads: list[Path] = []
        scan_done = False

        def _mutating_after_scan(ap: Path):
            nonlocal scan_done
            ret = real_scan(ap)
            scan_done = True
            # Simulate concurrent replacement on disk right after scan completes (SEC-8)
            ap.write_bytes(orig_bytes + b"trailing-concurrent-mutation")
            return ret

        def _track_read_bytes(self: Path) -> bytes:
            if self == pkg_p and scan_done:
                post_scan_reads.append(self)
            return real_read_bytes(self)

        try:
            with (
                patch.object(rg, "_read_and_scan_archive", _mutating_after_scan),
                patch.object(Path, "read_bytes", _track_read_bytes),
            ):
                res = rg.inspect_artifact(pkg_p, "3.2.0", source_root=None)
            assert post_scan_reads == [], f"Post-scan path reread occurred for {pkg_p.name}"
            assert res["sha256"] == orig_sha
            assert res["size_bytes"] == len(orig_bytes)
        finally:
            pkg_p.write_bytes(orig_bytes)

        # Controlled I/O backend fault carrying member name must be scrubbed (SEC-4)
        marker = "academic_research_kernel/_version.py"
        codec_err = zipfile.BadZipFile if pkg_p.suffix == ".whl" else tarfile.ReadError
        for err_cls in (OSError, codec_err):
            def _fault_read_bytes(self: Path, _cls=err_cls) -> bytes:
                if self == pkg_p:
                    raise _cls("controlled backend fault on " + marker)
                return real_read_bytes(self)

            with patch.object(Path, "read_bytes", _fault_read_bytes):
                with pytest.raises(ValueError) as exc_info:
                    rg.inspect_artifact(pkg_p, "3.2.0", source_root=None)
                assert marker not in str(exc_info.value)
                assert exc_info.value.__cause__ is None
                assert exc_info.value.__context__ is None


def test_raw_deadline_reader_reaps_completed_workers_and_honors_cancel_join_budget() -> None:
    import io
    import json
    import threading
    import time
    from unittest.mock import patch
    from academic_research_kernel import mcp_server

    class _ShortFiniteStream:
        def __init__(self, payload: bytes, step: int = 1) -> None:
            self._bio = io.BytesIO(payload)
            self._step = step

        def read(self, k: int = -1) -> bytes:
            take = self._step if k < 0 else min(k, self._step)
            return self._bio.read(take)

        def readline(self, k: int = -1) -> bytes:
            take = self._step if k < 0 else min(k, self._step)
            return self._bio.readline(take)

    # 1. Completed workers must be immediately released rather than retained across successful reads
    rdr_ok = mcp_server._RawDeadlineByteReader(_ShortFiniteStream(b"X" * 48, 1), raw_fd=None)
    for _ in range(48):
        assert rdr_ok.read_exact(1, 0.25) == (b"X", False)
    assert len(rdr_ok._workers) == 0

    # 2. cancel_join_timeout_s configured on reader must bound timeout return latency and reap upon exit
    release_ev = threading.Event()
    spawned: list[threading.Thread] = []

    class _SlowCleanupStream:
        def cancel_read(self) -> None:
            pass

        def read(self, n: int = -1) -> bytes:
            spawned.append(threading.current_thread())
            release_ev.wait(1.5)
            return b""

    rdr_slow = mcp_server._RawDeadlineByteReader(_SlowCleanupStream(), raw_fd=None, cancel_join_timeout_s=0.015)
    t0 = time.monotonic()
    chunk, expired = rdr_slow.read_exact(1, 0.030)
    elapsed = time.monotonic() - t0
    try:
        assert (chunk, expired) == (b"", True)
        assert elapsed < 0.20, f"cancel_join_timeout_s was ignored (elapsed={elapsed:.3f}s)"
        assert rdr_slow.worker_still_alive is True
        assert rdr_slow.read_exact(1, 0.020) == (b"", True)
        assert len(spawned) == 1
    finally:
        release_ev.set()
    assert rdr_slow.wait_worker_exit(1.0) is True
    assert len(rdr_slow._workers) == 0

    # 3. Three-argument monkeypatch of mcp_server._call_with_deadline remains supported
    seen_timeouts: list[float | None] = []

    def _legacy_three_arg(fn, timeout_s, cancel_fn=None):
        seen_timeouts.append(timeout_s)
        return fn(), False

    body = json.dumps({"jsonrpc": "2.0", "id": "α", "method": "ping"}, ensure_ascii=False).encode("utf-8")
    wire = b"X-Trace: 1\r\nContent-Length: " + str(len(body)).encode("ascii") + b"\r\n\r\n" + body
    with patch.object(mcp_server, "_call_with_deadline", _legacy_three_arg):
        frames = list(mcp_server._iter_bounded_stdio_frames(_ShortFiniteStream(wire, 2), partial_frame_timeout_s=0.5))
    assert len(frames) == 1 and frames[0][1] is None and json.loads(frames[0][0])["id"] == "α"
    assert any(t is not None for t in seen_timeouts)


def test_cross_format_artifact_revisions_digest_shapes_and_native_self_import(tmp_path, monkeypatch) -> None:
    from copy import deepcopy
    import json
    import pytest
    from academic_research_kernel import mcp_server
    from academic_research_kernel._stdlib import canonical_json, sha256_hex
    from academic_research_kernel.state_db import ResearchStateDB, validate_ceg_semantics

    def _reseal_ceg(doc: dict) -> dict:
        body = {
            "protocol": "claim-evidence-graph-1.0",
            "claims": doc["claims"],
            "evidence_anchors": doc["evidence_anchors"],
            "support_edges": doc["support_edges"],
            "claim_relations": doc["claim_relations"],
            "uncertainties": doc["uncertainties"],
        }
        gd = sha256_hex(canonical_json(body))
        doc["graph_id"] = f"ceg-{gd[:16]}"
        doc["graph_digest"] = gd
        return doc

    # 1. SEC-1: Non-hex64 strings in anchor digest metadata must be rejected by both validator and importer
    with ResearchStateDB(":memory:") as seed_db:
        seed_db.register_artifact("tbl", "computed_evidence", {"n": 5})
        seed_db.add_claim("c1", "Five observations", evidence=[("tbl", "supports", "p.1")])
        base_ceg = seed_db.export_ceg_dict()

    for bad_field in ("lineage_receipt_digest", "artifact_sha256"):
        bad_doc = deepcopy(base_ceg)
        bad_doc["evidence_anchors"][0]["metadata"][bad_field] = "ordinary calibration note"
        _reseal_ceg(bad_doc)
        assert validate_ceg_semantics(bad_doc)["semantic_errors"], f"{bad_field} accepted non-hex64 text in validator"
        with ResearchStateDB(":memory:") as dst_bad:
            snap0 = dst_bad.snapshot_digest()
            with pytest.raises(ValueError):
                dst_bad.import_ceg_dict(bad_doc)
            assert dst_bad.snapshot_digest() == snap0

    # Null digest metadata remains strippable harmlessly
    null_doc = deepcopy(base_ceg)
    null_doc["evidence_anchors"][0]["metadata"]["lineage_receipt_digest"] = None
    null_doc["evidence_anchors"][0]["metadata"]["artifact_sha256"] = None
    _reseal_ceg(null_doc)
    assert validate_ceg_semantics(null_doc)["semantic_errors"] == []

    # 2. LOGIC-1: Ordinary artifacts across two revisions must preserve kind on same-revision and reject cross-revision (6/6)
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    e0 = json.loads((REPO_ROOT / "examples/evidence-receipt.example.json").read_text(encoding="utf-8"))
    e1 = deepcopy(e0)
    e1["query"] = e0["query"] + " (cohort B)"

    def _quant_payload(count_val: int) -> dict:
        mcp_server.reset_session_db()
        r = mcp_server.handle_tool_call(
            "academic_check_percentage",
            {"count": count_val, "sample_size": 10, "percent": float(10 * count_val), "decimals": 1},
        )
        mcp_server.handle_tool_call(
            "research_artifact_ingest",
            {
                "artifact_id": "results-q",
                "kind": "quantitative_audit",
                "execution_id": r["execution_id"],
                "require_kernel_execution": True,
            },
        )
        pay = mcp_server.get_session_db().extract_authoritative_artifacts()["results-q"][2]
        mcp_server.reset_session_db()
        return pay

    def _build_pair(kind: str, aid: str, payload: dict) -> tuple[dict, dict]:
        with ResearchStateDB(":memory:") as d:
            d.register_artifact(aid, kind, payload)
            d.add_claim("col", "Observed figure", evidence=[(aid, "supports", "t1")])
            d.record_decision("start", "Initial protocol")
            d.record_decision("keep", "Adopt artifact", artifact_id=aid, basis_decision_id="start")
            return d.export_ceg_dict(), d.export_decision_ledger_dict()

    cases = [
        ("computed_evidence", "meas", {"count": 17}, {"count": 18}),
        ("evidence_receipt", "ev-paper", e0, e1),
        ("quantitative_audit", "results-tbl", _quant_payload(3), _quant_payload(4)),
    ]
    for kind, aid, pay1, pay2 in cases:
        g1, l1 = _build_pair(kind, aid, pay1)
        _, l2 = _build_pair(kind, aid, pay2)
        for order in ("gl", "lg"):
            p_same = tmp_path / f"same_{kind}_{order}.sqlite"
            with ResearchStateDB(p_same) as db_s:
                if order == "gl":
                    db_s.import_ceg_dict(g1)
                    db_s.import_decision_ledger_dict(l1)
                else:
                    db_s.import_decision_ledger_dict(l1)
                    db_s.import_ceg_dict(g1)
                assert db_s.export_ceg_dict() == g1
                assert db_s.export_decision_ledger_dict() == l1
                row_k = db_s._get_conn().execute(
                    "SELECT original_kind FROM _imported_artifact_meta WHERE artifact_id = ?", (aid,)
                ).fetchone()
                assert row_k["original_kind"] == kind

            p_diff = tmp_path / f"diff_{kind}_{order}.sqlite"
            with ResearchStateDB(p_diff) as db_d:
                if order == "gl":
                    db_d.import_ceg_dict(g1)
                    snap_before = db_d.snapshot_digest()
                    with pytest.raises(ValueError):
                        db_d.import_decision_ledger_dict(l2)
                    assert db_d.snapshot_digest() == snap_before
                else:
                    db_d.import_decision_ledger_dict(l2)
                    snap_before = db_d.snapshot_digest()
                    with pytest.raises(ValueError):
                        db_d.import_ceg_dict(g1)
                    assert db_d.snapshot_digest() == snap_before

            vg = mcp_server.handle_tool_call("claim_evidence_validate", {"db_path": str(p_diff), "ceg": g1})
            vl = mcp_server.handle_tool_call("decision_ledger_validate", {"db_path": str(p_diff), "ledger": l2})
            if order == "gl":
                assert vg["valid"] is True and vl["valid"] is False
            else:
                assert vl["valid"] is True and vg["valid"] is False

    # 3. LOGIC-12: Implicit anchor->artifact reference (omitted metadata.artifact_id) must be validated identically
    p_impl = tmp_path / "implicit_target.sqlite"
    with ResearchStateDB(p_impl) as db_i:
        db_i.register_artifact("table", "computed_evidence", {"mean": 4})
    g_impl = deepcopy(base_ceg)
    g_impl["evidence_anchors"][0]["id"] = "table"
    g_impl["evidence_anchors"][0].pop("metadata", None)
    g_impl["support_edges"][0]["evidence_id"] = "table"
    _reseal_ceg(g_impl)
    v_impl = mcp_server.handle_tool_call("claim_evidence_validate", {"db_path": str(p_impl), "ceg": g_impl})
    assert v_impl["valid"] is False
    with ResearchStateDB(p_impl) as db_i2:
        assert validate_ceg_semantics(g_impl, authoritative_artifacts=db_i2.extract_authoritative_artifacts())["semantic_errors"]
        with pytest.raises(ValueError):
            db_i2.import_ceg_dict(g_impl)

    # 4. SUGG-1: Native DB self-importing its own exported ledger must not mutate _imported_ledger_manifest or snapshot_digest
    with ResearchStateDB(":memory:") as db_self:
        db_self.register_artifact("table", "computed_evidence", {"rows": 9})
        db_self.record_decision("d", "Document result", artifact_id="table")
        exported_l = db_self.export_decision_ledger_dict()
        snap_native = db_self.snapshot_digest()
        db_self.import_decision_ledger_dict(exported_l)
        assert db_self.snapshot_digest() == snap_native


def test_portable_lossless_roundtrip_multi_observation_optional_omissions_identities_and_order() -> None:
    from copy import deepcopy
    import pytest
    from academic_research_kernel._stdlib import canonical_json, sha256_hex
    from academic_research_kernel.state_db import (
        ResearchStateDB,
        validate_ceg_semantics,
        validate_decision_ledger_semantics,
    )

    def _seal_ceg(doc: dict) -> dict:
        body = {
            "protocol": "claim-evidence-graph-1.0",
            "claims": doc["claims"],
            "evidence_anchors": doc["evidence_anchors"],
            "support_edges": doc["support_edges"],
            "claim_relations": doc["claim_relations"],
            "uncertainties": doc["uncertainties"],
        }
        gd = sha256_hex(canonical_json(body))
        doc["graph_id"] = f"ceg-{gd[:16]}"
        doc["graph_digest"] = gd
        assert validate_ceg_semantics(doc)["semantic_errors"] == []
        return doc

    def _seal_dl(doc: dict) -> dict:
        vd = sha256_hex(canonical_json(doc["verification_manifest"]))
        doc["verification_digest"] = vd
        body = {
            "protocol": "decision-ledger-1.0",
            "verification_digest": vd,
            "verification_manifest": doc["verification_manifest"],
            "decisions": doc["decisions"],
            "bases": doc["bases"],
            "forks": doc["forks"],
            "state_events": doc["state_events"],
            "corrections": doc["corrections"],
            "uncertainties": doc["uncertainties"],
        }
        ld = sha256_hex(canonical_json(body))
        doc["ledger_id"] = f"dl-{ld[:16]}"
        doc["ledger_digest"] = ld
        assert validate_decision_ledger_semantics(doc) == []
        return doc

    with ResearchStateDB(":memory:") as seed_g:
        seed_g.register_artifact("table", "computed_evidence", {"mean": 3.25, "size": 17})
        seed_g.add_claim("alpha", "Two columns agree", evidence=[("table", "supports", "A"), ("table", "supports", "B")])
        seed_g.add_claim("omega", "Pending external source", status="unresolved")
        seed_g.add_claim_relation("omega", "alpha", "refines")
        seed_g.add_claim_relation("alpha", "omega", "cites")
        base_g = seed_g.export_ceg_dict()
    base_g["uncertainties"].append({
        "item_id": "unc-5555555555555555",
        "subject_id": "omega",
        "kind": "generic_uncertainty",
        "reason": "Calibration pending",
        "needs_human": True,
    })
    _seal_ceg(base_g)

    # 1. LOGIC-3: Two independent observations at the same (artifact_id, locator) + sparse first anchor + optional edge metadata
    g_two = deepcopy(base_g)
    anc_second = deepcopy(g_two["evidence_anchors"][0])
    anc_second["id"] = "reading-same-loc-2"
    anc_second["excerpt"] = "Second independent reading on page A"
    g_two["evidence_anchors"].append(anc_second)
    edge_second = deepcopy(g_two["support_edges"][0])
    edge_second["evidence_id"] = "reading-same-loc-2"
    g_two["support_edges"].append(edge_second)
    _seal_ceg(g_two)
    with ResearchStateDB(":memory:") as db_two:
        db_two.import_ceg_dict(g_two)
        assert db_two.export_ceg_dict() == g_two

    g_sparse0 = deepcopy(base_g)
    g_sparse0["evidence_anchors"][0].pop("content_sha256")
    _seal_ceg(g_sparse0)
    with ResearchStateDB(":memory:") as db_sp0:
        db_sp0.import_ceg_dict(g_sparse0)
        assert db_sp0.export_ceg_dict() == g_sparse0

    for edge_shape in ("absent", "empty"):
        g_em = deepcopy(base_g)
        if edge_shape == "absent":
            g_em["support_edges"][0].pop("metadata")
        else:
            g_em["support_edges"][0]["metadata"] = {}
        _seal_ceg(g_em)
        with ResearchStateDB(":memory:") as db_em:
            db_em.import_ceg_dict(g_em)
            assert db_em.export_ceg_dict() == g_em

    # 2. LOGIC-14: Claim omitting metadata or metadata.status with supported edge derives supported without extra uncertainty
    with ResearchStateDB(":memory:") as seed_cs:
        seed_cs.register_artifact("obs", "computed_evidence", {"count": 4})
        seed_cs.add_claim("n", "Report counts four samples", evidence=[("obs", "supports", "p.2")])
        g_cs_base = seed_cs.export_ceg_dict()
    for c_shape in ("absent", "empty", "business_only"):
        g_cs = deepcopy(g_cs_base)
        if c_shape == "absent":
            g_cs["claims"][0].pop("metadata")
        elif c_shape == "empty":
            g_cs["claims"][0]["metadata"] = {}
        else:
            g_cs["claims"][0]["metadata"] = {"curator": "reviewer"}
        _seal_ceg(g_cs)
        with ResearchStateDB(":memory:") as db_cs:
            db_cs.import_ceg_dict(g_cs)
            st_row = db_cs._get_conn().execute("SELECT status FROM claims WHERE claim_id = 'n'").fetchone()
            assert st_row["status"] == "supported"
            assert db_cs.export_ceg_dict() == g_cs

    # 3. LOGIC-4 & LOGIC-11: Decision optional omissions + non-1..N external event/correction sequences & IDs + ID collision
    with ResearchStateDB(":memory:") as seed_l:
        seed_l.register_artifact("quant", "computed_evidence", {"median": 7})
        seed_l.record_decision("alpha", "First analysis", action="explore", verdict="positive")
        seed_l.record_decision("replica", "Repeat measurement", action="commit", basis_decision_id="alpha")
        seed_l.transition_decision("alpha", "pruned", "superseded", superseded_by_id="replica")
        seed_l.correct_decision_outcome("replica", "positive", "Second reading confirms median", artifact_id="quant")
        base_l = seed_l.export_decision_ledger_dict()

    for omit_k in ("decision_type", "metadata"):
        l_opt = deepcopy(base_l)
        l_opt["decisions"][0].pop(omit_k)
        _seal_dl(l_opt)
        with ResearchStateDB(":memory:") as db_opt:
            db_opt.import_decision_ledger_dict(l_opt)
            assert db_opt.export_decision_ledger_dict() == l_opt

    l_ext = deepcopy(base_l)
    for idx_i, ev_row in enumerate(l_ext["state_events"], 1):
        ev_row["sequence"] = idx_i * 10
        ev_row["event_id"] = "evt-" + format(idx_i + 90, "032x")
    for idx_i, cr_row in enumerate(l_ext["corrections"], 1):
        cr_row["sequence"] = idx_i * 10
        cr_row["correction_id"] = "corr-" + format(idx_i + 90, "032x")
    _seal_dl(l_ext)
    with ResearchStateDB(":memory:") as db_ext:
        db_ext.import_decision_ledger_dict(l_ext)
        assert db_ext.export_decision_ledger_dict() == l_ext
        snap_ext = db_ext.snapshot_digest()

        l_bad_ev = deepcopy(l_ext)
        l_bad_ev["state_events"][-1]["event_id"] = "evt-" + ("e7" * 16)
        _seal_dl(l_bad_ev)
        with pytest.raises(ValueError):
            db_ext.import_decision_ledger_dict(l_bad_ev)
        assert db_ext.snapshot_digest() == snap_ext

        l_bad_cr = deepcopy(l_ext)
        l_bad_cr["corrections"][-1]["correction_id"] = "corr-" + ("e7" * 16)
        _seal_dl(l_bad_cr)
        with pytest.raises(ValueError):
            db_ext.import_decision_ledger_dict(l_bad_cr)
        assert db_ext.snapshot_digest() == snap_ext

    # 4. LOGIC-13: Input array ordering preserved across all top-level CEG and Decision Ledger arrays
    for g_bucket in ("claims", "evidence_anchors", "support_edges", "claim_relations", "uncertainties"):
        g_rev = deepcopy(base_g)
        g_rev[g_bucket].reverse()
        _seal_ceg(g_rev)
        with ResearchStateDB(":memory:") as db_gr:
            db_gr.import_ceg_dict(g_rev)
            assert db_gr.export_ceg_dict() == g_rev, f"CEG order changed for {g_bucket}"

    l_with_uncs = deepcopy(base_l)
    with ResearchStateDB(":memory:") as seed_lu:
        seed_lu.record_decision("open", "Unanchored commit", action="commit")
        seed_lu.record_decision("alpha", "First analysis", action="explore")
        l_with_uncs = seed_lu.export_decision_ledger_dict()
    l_with_uncs["uncertainties"].insert(0, {
        "item_id": "unc-1717171717171717",
        "subject_id": "open",
        "kind": "generic_uncertainty",
        "reason": "Follow up next review",
        "needs_human": True,
    })
    _seal_dl(l_with_uncs)
    for l_bucket in ("decisions", "uncertainties"):
        l_rev = deepcopy(l_with_uncs)
        if l_bucket == "decisions":
            l_rev["decisions"].reverse()
        _seal_dl(l_rev)
        with ResearchStateDB(":memory:") as db_lr:
            db_lr.import_decision_ledger_dict(l_rev)
            assert db_lr.export_decision_ledger_dict() == l_rev, f"Ledger order changed for {l_bucket}"


def _stdio_fidelity_requests(newline: bytes = b"") -> tuple[bytes, list[bytes]]:
    import json

    def ping(identifier: str) -> bytes:
        return json.dumps({"jsonrpc": "2.0", "method": "ping", "id": identifier}, ensure_ascii=False).encode()

    first, body, last = ping("观察-1") + b"\n", ping("€🙂-2"), ping("μ-3") + b"\n"
    body = body[:1] + newline + body[1:]
    return first + f"Content-Length: {len(body)}\r\n\r\n".encode() + body + last, [first, body, last]


def test_stdio_binary_pipe_retains_bytes_and_inheritability(monkeypatch) -> None:
    import io
    import os
    from contextlib import ExitStack
    from academic_research_kernel import mcp_server as m

    class Wrapper:
        def __init__(self, inner, attr):
            setattr(self, attr, inner)
            self.read = inner.read

    def reject_fd_replacement(*args, **kwargs):
        raise AssertionError("stdio must not replace the caller's fd")

    wire, frames = _stdio_fidelity_requests(b"\r\n")
    expected = [(payload.decode(), None, index == 1) for index, payload in enumerate(frames)]
    for inheritable in (False, True):
        for mode in ("direct", "raw-wrapper", "buffer-wrapper", "double-buffer", "partial-prefix"):
            rfd, wfd = os.pipe()
            with ExitStack() as stack:
                raw = stack.enter_context(os.fdopen(rfd, "rb", buffering=0))
                inner = stack.enter_context(io.BufferedReader(raw, buffer_size=73))
                br = stack.enter_context(io.BufferedReader(inner, buffer_size=47)) if mode == "double-buffer" else inner
                os.set_inheritable(rfd, inheritable)
                first = (b" " + wire) if mode == "partial-prefix" else wire
                try:
                    os.write(wfd, first[:89])
                    assert br.peek(1) == first[: 47 if mode == "double-buffer" else 73]
                    if mode == "partial-prefix":
                        assert br.read(1) == b" "
                    os.write(wfd, first[89:])
                finally:
                    os.close(wfd)
                obj = Wrapper(Wrapper(br, "raw"), "_stream") if mode == "raw-wrapper" else (
                    Wrapper(br, "buffer") if mode == "buffer-wrapper" else br
                )
                with monkeypatch.context() as mp:
                    mp.setattr(os, "dup2", reject_fd_replacement)
                    assert list(m._iter_bounded_stdio_frames(obj, partial_frame_timeout_s=0.5)) == expected, mode
                assert os.get_inheritable(rfd) is inheritable, mode
                assert "readinto" not in vars(raw), mode


def test_stdio_text_pipe_recovers_readahead_without_guessing_translated_lengths() -> None:
    import io
    import json
    import os
    from academic_research_kernel import mcp_server as m

    for newline in (None, ""):
        for prime in (False, True):
            for body_break in (b"", b"\n", b"\r\n"):
                wire, _ = _stdio_fidelity_requests(body_break)
                rfd, wfd = os.pipe()
                with os.fdopen(rfd, "r", encoding="utf-8", newline=newline) as stream:
                    try:
                        os.write(wfd, b"\n" + wire)
                        if prime:
                            assert stream.read(1) == "\n"
                    finally:
                        os.close(wfd)
                    out = io.BytesIO()
                    rc = m.serve_stream(stream, out, partial_frame_timeout_s=0.5)
                    assert not stream.closed and "read1" not in vars(stream.buffer)
                replies = [(json.loads(payload), is_lsp) for payload, error, is_lsp in
                           m._iter_bounded_stdio_frames(io.BytesIO(out.getvalue())) if not error]
                if prime and newline is None and body_break:
                    assert rc == 1
                    assert "unsupported newline-translated text stream" in replies[-1][0]["error"]["message"]
                    assert replies[0][0]["id"] == "观察-1"
                    assert len(replies) == 2 and replies[1][1] is True
                    assert replies[1][0]["error"]["code"] == -32700
                else:
                    assert rc == 0
                    assert [(reply["id"], framed) for reply, framed in replies] == [
                        ("观察-1", False), ("€🙂-2", True), ("μ-3", False),
                    ]


def test_socket_and_raw_pipe_adapter_keep_prebuffer_and_descriptor_flags() -> None:
    import io
    import os
    import socket
    from contextlib import ExitStack
    from academic_research_kernel import mcp_server as m

    class PipeAdapter(io.RawIOBase):
        def __init__(self, file):
            self.file = file

        def readable(self):
            return True

        def fileno(self):
            return self.file.fileno()

        def readinto(self, b):
            return self.file.readinto(b)

    wire, bodies = _stdio_fidelity_requests(b"\r\n")
    expected = [(b.decode(), None, i == 1) for i, b in enumerate(bodies)]
    for mode in ("socket", "pipe"):
        for primed in (False, True):
            with ExitStack() as stack:
                if mode == "socket":
                    a, b = socket.socketpair()
                    stack.enter_context(a)
                    stack.enter_context(b)
                    stream = stack.enter_context(a.makefile("rb", buffering=47))
                    b.sendall(wire)
                    b.shutdown(socket.SHUT_WR)
                    inheritable = a.get_inheritable
                else:
                    rfd, wfd = os.pipe()
                    file = stack.enter_context(os.fdopen(rfd, "rb", buffering=0))
                    stream = stack.enter_context(io.BufferedReader(PipeAdapter(file), buffer_size=47))
                    with os.fdopen(wfd, "wb") as writer:
                        writer.write(wire)
                    inheritable = lambda: os.get_inheritable(rfd)
                if primed:
                    assert stream.peek(1) == wire[:47]
                methods = vars(stream.raw).copy()
                assert not inheritable()
                assert list(m._iter_bounded_stdio_frames(stream, partial_frame_timeout_s=0.5)) == expected
                assert not inheritable() and vars(stream.raw) == methods


def test_text_memory_deadline_cancels_late_and_blocked_reads_and_forwards_join(monkeypatch) -> None:
    import io
    import threading
    import time
    from types import SimpleNamespace
    from academic_research_kernel import mcp_server as m

    joins = []
    def record(fn, timeout, **kwargs):
        joins.append(kwargs["cancel_join_timeout_s"])
        return fn(), False

    with monkeypatch.context() as mp:
        reader = m._RawDeadlineByteReader(io.BytesIO(), raw_fd=0, cancel_join_timeout_s=0.019)
        mp.setattr(m, "os", SimpleNamespace(name="nt", read=lambda fd, n: b"x"))
        mp.setattr(m, "_win_poll_pipe_fd", lambda *a: None)
        mp.setattr(m, "_call_with_deadline", record)
        assert reader._pull_fd(1, 0.04) == reader._pull_fd(1, None) == (b"x", False)
        assert joins == [0.019, 0.019]

    for virtual in (True, False):
        clock, release = [10.0], threading.Event()
        class Cooperative(io.BytesIO):
            reads = cancels = 0

            def read1(self, n=-1):
                self.reads += 1
                if virtual:
                    clock[0] += 0.16
                else:
                    assert release.wait(1.0)
                return super().read1(n)

            def cancel_read(self):
                self.cancels += 1
                release.set()

        buf = Cooperative(b"scheduled")
        with io.TextIOWrapper(buf, encoding="utf8", newline="") as text, monkeypatch.context() as mp:
            if virtual:
                mp.setattr(time, "monotonic", lambda: clock[0])
            reader = m._RawDeadlineByteReader(text, raw_fd=None, cancel_join_timeout_s=0.019)
            assert reader.read_exact(3, 0.04) == (b"", True)
            assert buf.reads == buf.cancels == 1 and not text.closed and reader.wait_worker_exit(0.5)


def test_stdio_text_pipe_decoder_tail_and_deadline_without_reader_leak() -> None:
    import io
    import os
    import threading
    from academic_research_kernel import mcp_server as m

    wire, frames = _stdio_fidelity_requests()
    expected = [(p.decode(), None, i == 1) for i, p in enumerate(frames)]
    for newline in (None, ""):
        # Leave a first UTF-8 byte or a CR in the decoder's incremental state.
        for split in (wire.index("€".encode()) + 1, wire.index(b"\r\n") + 1):
            rfd, wfd = os.pipe()
            with os.fdopen(rfd, "r", encoding="utf-8", newline=newline) as stream:
                try:
                    os.write(wfd, b"\n" + wire[:split])
                    assert stream.read(1) == "\n"
                    os.write(wfd, wire[split:])
                finally:
                    os.close(wfd)
                assert list(m._iter_bounded_stdio_frames(stream, partial_frame_timeout_s=0.5)) == expected

    cases = ((b"\r", False), (b"\r", True), (b"\xe2", True), (b"Content-Len", True),
             (b"Content-Length: 99\r\n\r\n\xe2", True))
    for prefix, prime in cases:
        rfd, wfd = os.pipe()
        expired = threading.Event()

        def unblock_on_regression():
            expired.set()
            os.close(wfd)

        timer = threading.Timer(1.5, unblock_on_regression)
        timer.start()
        try:
            with os.fdopen(rfd, "r", encoding="utf-8", newline=None) as stream:
                os.write(wfd, (b"\n" if prime else b"") + prefix)
                if prime:
                    assert stream.read(1) == "\n"
                before = set(threading.enumerate())
                out = io.BytesIO()
                assert m.serve_stream(stream, out, partial_frame_timeout_s=0.05) == 1
                assert b"stall_timeout" in out.getvalue() and b"-32700" in out.getvalue()
                assert not expired.is_set() and not stream.closed
                assert set(threading.enumerate()) - before == set()
        finally:
            timer.cancel()
            timer.join()
            if not expired.is_set():
                os.close(wfd)

    # A consumed separator alone is not a partial frame, even on a primed pipe.
    rfd, wfd = os.pipe()
    with os.fdopen(rfd, "r", encoding="utf-8", newline=None) as stream:
        os.write(wfd, b"\n")
        assert stream.read(1) == "\n"

        def write_after_idle():
            try:
                os.write(wfd, wire)
            finally:
                os.close(wfd)

        timer = threading.Timer(0.2, write_after_idle)
        timer.start()
        try:
            assert list(m._iter_bounded_stdio_frames(stream, partial_frame_timeout_s=0.05)) == expected
        finally:
            timer.join()


def test_archive_hygiene_sha256_prefix_uses_single_content_read(tmp_path: Path, monkeypatch) -> None:
    import hashlib
    import io
    import tarfile
    import zipfile
    from academic_research_kernel import release_gate as rg

    for suffix in (".zip", ".tar.gz"):
        path = tmp_path / f"sample{suffix}"
        prefixes = []
        for payload in (b"alpha", b"beta"):
            if suffix == ".zip":
                with zipfile.ZipFile(path, "w") as archive:
                    archive.writestr("pkg/readme.txt", payload)
            else:
                with tarfile.open(path, "w:gz") as archive:
                    member = tarfile.TarInfo("pkg/readme.txt")
                    member.size = len(payload)
                    archive.addfile(member, io.BytesIO(payload))
            data = path.read_bytes()
            reads = []
            read_bytes = Path.read_bytes

            def count_read(self):
                reads.append(self)
                return read_bytes(self)

            with monkeypatch.context() as mp:
                mp.setattr(Path, "read_bytes", count_read)
                report = rg.verify_archive_privacy_and_hygiene(path)
            assert reads == [path] and report["members_scanned"] == 1
            assert report["archive_sha256_prefix"] == hashlib.sha256(data).hexdigest()[:12]
            prefixes.append(report["archive_sha256_prefix"])
        assert len(set(prefixes)) == 2


def test_archive_absent_infolist_redaction_and_prebuffered_or_close_hook_streams(tmp_path: Path, monkeypatch: Any) -> None:
    import json, os, pytest, tarfile, threading, zipfile
    from academic_research_kernel import mcp_server as m, release_gate as rg

    # 1. SEC-4: Missing archive path and ZipFile.infolist faults must raise redacted ValueError without cause/context
    private_dir = tmp_path / "sensitive-folder-marker"
    private_dir.mkdir()
    missing_whl = private_dir / "academic_research_kernel-3.2.0-py3-none-any.whl"
    for fn in (
        lambda: rg.verify_archive_privacy_and_hygiene(missing_whl),
        lambda: rg.inspect_artifact(missing_whl, "3.2.0"),
    ):
        with pytest.raises(ValueError) as exc_info:
            fn()
        assert "sensitive-folder-marker" not in str(exc_info.value)
        assert str(missing_whl) not in str(exc_info.value)
        assert exc_info.value.__cause__ is None and exc_info.value.__context__ is None

    valid_whl = private_dir / "sample-ok.whl"
    with zipfile.ZipFile(valid_whl, "w") as zf:
        zf.writestr("pkg/__init__.py", "__version__ = '3.2.0'\n")
    for err_cls in (OSError, zipfile.BadZipFile, tarfile.ReadError):
        with monkeypatch.context() as mp:
            mp.setattr(zipfile.ZipFile, "infolist", lambda self, _e=err_cls: (_ for _ in ()).throw(_e("infolist-marker-token")))
            with pytest.raises(ValueError) as z_exc:
                rg.verify_archive_privacy_and_hygiene(valid_whl)
            assert "infolist-marker-token" not in str(z_exc.value)
            assert z_exc.value.__cause__ is None and z_exc.value.__context__ is None

    # 2. SEC-5: Wrapper chain exposing only cooperative close() receives cancellation when no fd/cancel hook exists
    class _WrapLayer:
        def __init__(self, inner: Any, attr_name: str) -> None:
            setattr(self, attr_name, inner)
            self._inner = inner

        def read(self, n: int = -1) -> bytes:
            return self._inner.read(n)

        def readline(self, n: int = -1) -> bytes:
            return self._inner.readline(n)

    stop_evt = threading.Event()
    close_calls: list[bool] = []

    class _CloseableCustomLeaf:
        def read(self, n: int = -1) -> bytes:
            stop_evt.wait(0.8)
            return b"z"

        def close(self) -> None:
            close_calls.append(True)
            stop_evt.set()

    rdr = m._RawDeadlineByteReader(
        _WrapLayer(_WrapLayer(_CloseableCustomLeaf(), "buffer"), "raw"),
        raw_fd=None,
        cancel_join_timeout_s=0.05,
    )
    _, timed_out = rdr.read_exact(1, 0.03)
    assert timed_out is True
    assert len(close_calls) == 1
    assert rdr.worker_still_alive is False

    # 3. LOGIC-15: BufferedReader with pre-buffered bytes (plus subsequent pipe writes) must not lose pre-buffered frames
    wire_1 = (json.dumps({"jsonrpc": "2.0", "id": 907, "method": "ping"}) + "\n").encode("utf-8")
    wire_2 = (json.dumps({"jsonrpc": "2.0", "id": 908, "method": "ping"}) + "\n").encode("utf-8")
    for mode in ("direct-prebuffered", "raw-wrapper-prebuffered", "buffer-wrapper-prebuffered", "prebuffered-plus-kernel-tail"):
        rfd, wfd = os.pipe()
        with os.fdopen(rfd, "rb", buffering=512) as br:
            os.write(wfd, wire_1)
            if mode != "prebuffered-plus-kernel-tail":
                os.close(wfd)
            staged = br.peek(1)
            assert len(staged) >= 1
            if mode == "prebuffered-plus-kernel-tail":
                os.write(wfd, wire_2)
                os.close(wfd)
            obj: Any = (
                _WrapLayer(br, "raw")
                if mode.startswith("raw-")
                else (_WrapLayer(br, "buffer") if mode.startswith("buffer-") else br)
            )
            frames = [json.loads(p)["id"] for p, err, _ in m._iter_bounded_stdio_frames(obj, partial_frame_timeout_s=0.15) if p and not err]
            expected_ids = [907, 908] if mode == "prebuffered-plus-kernel-tail" else [907]
            assert frames == expected_ids, (mode, frames)


def test_reserved_digest_shapes_unlinked_authority_sparse_lineage_and_artifact_kinds(tmp_path: Path, monkeypatch: Any) -> None:
    from copy import deepcopy
    import pytest
    from academic_research_kernel import mcp_server as m
    from academic_research_kernel._stdlib import canonical_json, sha256_hex, thaw
    from academic_research_kernel.state_db import (
        ResearchStateDB,
        validate_ceg_semantics,
        validate_decision_ledger_semantics,
    )

    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))

    def _seal_g(g_doc: dict[str, Any]) -> None:
        body = {k: g_doc[k] for k in ("protocol", "claims", "evidence_anchors", "support_edges", "claim_relations", "uncertainties")}
        g_doc["graph_digest"] = sha256_hex(canonical_json(body))
        g_doc["graph_id"] = "ceg-" + g_doc["graph_digest"][:16]

    def _seal_l(l_doc: dict[str, Any]) -> None:
        l_doc["verification_digest"] = sha256_hex(canonical_json(l_doc["verification_manifest"]))
        body = {k: l_doc[k] for k in ("protocol", "verification_digest", "verification_manifest", "decisions", "bases", "forks", "state_events", "corrections", "uncertainties")}
        l_doc["ledger_digest"] = sha256_hex(canonical_json(body))
        l_doc["ledger_id"] = "dl-" + l_doc["ledger_digest"][:16]

    def _make_lineage_doc(n_val: int) -> dict[str, Any]:
        ent_sha = sha256_hex(canonical_json({"measurements": n_val}))
        p: dict[str, Any] = {
            "protocol": "lineage-receipt-1.0",
            "target_id": "ent-1",
            "root_ancestors": ["ent-1"],
            "entities": [{"id": "ent-1", "type": "data_snapshot", "sha256": ent_sha}],
            "activities": [],
            "edges": [],
            "trace_steps": [],
            "verification_status": "intact",
            "topology_status": "valid_dag",
            "content_verification": "fully_verified",
            "timestamp": "2026-01-01T00:00:00Z",
        }
        backbone = {k: p[k] for k in ("protocol", "target_id", "root_ancestors", "entities", "activities", "edges", "trace_steps")}
        p["lineage_digest"] = sha256_hex(canonical_json(backbone))
        p["receipt_digest"] = sha256_hex(
            canonical_json({
                "verification_status": p["verification_status"],
                "topology_status": p["topology_status"],
                "content_verification": p["content_verification"],
                "lineage_digest": p["lineage_digest"],
                "target_id": p["target_id"],
                "error_detail": "",
                "check_on_disk_hashes": True,
            })
        )
        p["receipt_id"] = "rec-" + p["receipt_digest"][:32]
        return p

    payload_base = {"participants": 29, "visit": "baseline"}
    psha_base = sha256_hex(canonical_json(payload_base))
    with ResearchStateDB(":memory:") as seed:
        seed.register_artifact("study-table", "computed_evidence", payload_base)
        seed.add_claim("c1", "Baseline observation", evidence=[("study-table", "supports", "A")])
        seed.add_claim("c2", "Secondary observation", status="unresolved")
        seed.add_claim_relation("c2", "c1", "refines")
        g_base = thaw(seed.export_ceg_dict())
        seed.record_decision("d1", "First step", action="explore", verdict="positive", artifact_id="study-table")
        seed.record_decision("d2", "Second step", action="commit", verdict="positive", basis_decision_id="d1")
        seed.correct_decision_outcome("d1", "positive", "Confirmed")
        l_base = thaw(seed.export_decision_ledger_dict())
    l_base["forks"] = [{"decision_id": "d2", "alternative_id": "d1", "relation": "considered"}]
    l_base["uncertainties"] = [{"item_id": "unc-1212121212121212", "subject_id": "d2", "kind": "generic_uncertainty", "reason": "check", "needs_human": True}]
    _seal_l(l_base)

    # 1. SEC-1: Malformed & uppercase reserved digests rejected across all CEG and Decision Ledger metadata locations
    bad_vals = ["draft-v2", "b" * 63, "b" * 65, psha_base.upper(), 13, {"stage": "draft"}, psha_base + "\n"]
    for ceg_grp in ("claims", "evidence_anchors", "support_edges", "claim_relations", "uncertainties"):
        for dkey in ("artifact_sha256", "lineage_receipt_digest"):
            for bval in bad_vals:
                gd = deepcopy(g_base)
                gd[ceg_grp][0].setdefault("metadata", {})[dkey] = bval
                _seal_g(gd)
                assert validate_ceg_semantics(gd)["semantic_errors"], f"CEG {ceg_grp}.{dkey}={bval!r} should fail validation"
                with ResearchStateDB(":memory:") as db_chk:
                    with pytest.raises(ValueError):
                        db_chk.import_ceg_dict(gd)

    for dl_grp in ("decisions", "bases", "forks", "state_events", "corrections", "uncertainties"):
        for dkey in ("artifact_sha256", "lineage_receipt_digest"):
            for bval in bad_vals:
                ld = deepcopy(l_base)
                ld[dl_grp][0].setdefault("metadata", {})[dkey] = bval
                _seal_l(ld)
                assert validate_decision_ledger_semantics(ld), f"Ledger {dl_grp}.{dkey}={bval!r} should fail validation"
                with ResearchStateDB(":memory:") as db_chk:
                    with pytest.raises(ValueError):
                        db_chk.import_decision_ledger_dict(ld)

    # Self-conflicting anchor content_sha256 vs metadata.artifact_sha256 rejected even without authoritative DB
    g_self_conflict = deepcopy(g_base)
    g_self_conflict["evidence_anchors"][0]["metadata"]["artifact_sha256"] = sha256_hex(canonical_json({"participants": 99}))
    _seal_g(g_self_conflict)
    assert validate_ceg_semantics(g_self_conflict)["semantic_errors"]

    # 2. LOGIC-12: Unlinked anchor declaring metadata.artifact_sha256 must match authoritative/imported DB & roundtrip
    for is_phys in (True, False):
        db_p = tmp_path / f"unl_{is_phys}.sqlite"
        with ResearchStateDB(db_p) as db_u:
            if is_phys:
                db_u.register_artifact("study-table", "computed_evidence", payload_base)
            else:
                db_u.import_ceg_dict(g_base)
        with ResearchStateDB(":memory:") as g_gen:
            g_gen.add_claim("c_new", "Archived note")
            g_unl_bad = thaw(g_gen.export_ceg_dict())
        g_unl_bad["evidence_anchors"].append({
            "id": "study-table",
            "anchor_type": "direct_observation",
            "source_work_id": "paper-31",
            "metadata": {"artifact_sha256": sha256_hex(canonical_json({"participants": 99}))},
        })
        _seal_g(g_unl_bad)
        assert m.handle_tool_call("claim_evidence_validate", {"db_path": str(db_p), "ceg": g_unl_bad})["valid"] is False
        with ResearchStateDB(db_p) as db_u:
            snap_u = db_u.snapshot_digest()
            with pytest.raises(ValueError):
                db_u.import_ceg_dict(g_unl_bad)
            assert db_u.snapshot_digest() == snap_u

        g_unl_ok = deepcopy(g_unl_bad)
        g_unl_ok["evidence_anchors"][0]["metadata"] = {"artifact_sha256": psha_base}
        _seal_g(g_unl_ok)
        with ResearchStateDB(":memory:") as db_uok:
            db_uok.import_ceg_dict(g_unl_ok)
            assert db_uok.export_ceg_dict() == g_unl_ok

    # 3. LOGIC-1 & LOGIC-16: Real artifact kinds preserved, legacy untyped marked unknown, sparse lineage cross-revisions rejected
    def _build_pair(kind: str, n_val: int) -> tuple[dict[str, Any], dict[str, Any]]:
        if kind == "review_run_receipt":
            pay: dict[str, Any] = {
                "protocol": "review-run-receipt-1.0",
                "run_id": "review-546",
                "timestamp": "2026-10-17T12:00:00Z",
                "panel_id": "r",
                "participants": [{"id": "a", "executor": "local"}],
                "phases": {"merge": {"count": n_val}},
                "convergence": {"status": "CONVERGED", "unresolved_issues_count": 0},
            }
        elif kind == "lineage_receipt":
            pay = _make_lineage_doc(n_val)
        else:
            pay = {"count": n_val}
        with ResearchStateDB(":memory:") as d_src:
            d_src.register_artifact("series", kind, pay)
            d_src.add_claim("series-claim", "Study counts recorded", evidence=[("series", "supports", "plate 4")])
            d_src.record_decision("retain", "Retain the study count", artifact_id="series")
            return thaw(d_src.export_ceg_dict()), thaw(d_src.export_decision_ledger_dict())

    g_src_17, l_src_17 = _build_pair("source", 17)
    g_ce_17, l_ce_17 = _build_pair("computed_evidence", 17)
    assert g_src_17 != g_ce_17 and l_src_17 != l_ce_17

    for real_kind in ("computed_evidence", "source", "data_snapshot", "review_run_receipt"):
        ga, la = _build_pair(real_kind, 17)
        _, lb = _build_pair(real_kind, 18)
        for order in ("gl", "lg"):
            with ResearchStateDB(":memory:") as dst_ok:
                if order == "gl":
                    dst_ok.import_ceg_dict(ga)
                    dst_ok.import_decision_ledger_dict(la)
                else:
                    dst_ok.import_decision_ledger_dict(la)
                    dst_ok.import_ceg_dict(ga)
                row_k = dst_ok._get_conn().execute("SELECT original_kind FROM _imported_artifact_meta WHERE artifact_id='series'").fetchone()[0]
                assert row_k == real_kind, (real_kind, order, row_k)
                assert dst_ok.export_ceg_dict() == ga
                assert dst_ok.export_decision_ledger_dict() == la

            with ResearchStateDB(":memory:") as dst_bad:
                if order == "gl":
                    dst_bad.import_ceg_dict(ga)
                    s0 = dst_bad.snapshot_digest()
                    with pytest.raises(ValueError):
                        dst_bad.import_decision_ledger_dict(lb)
                    assert dst_bad.snapshot_digest() == s0
                else:
                    dst_bad.import_decision_ledger_dict(lb)
                    s0 = dst_bad.snapshot_digest()
                    with pytest.raises(ValueError):
                        dst_bad.import_ceg_dict(ga)
                    assert dst_bad.snapshot_digest() == s0

    # Legacy document without artifact_kind must record original_kind == 'unknown' and roundtrip without injecting artifact_kind
    g_legacy_untyped = deepcopy(g_ce_17)
    g_legacy_untyped["evidence_anchors"][0]["metadata"].pop("artifact_kind", None)
    _seal_g(g_legacy_untyped)
    with ResearchStateDB(":memory:") as db_unk:
        db_unk.import_ceg_dict(g_legacy_untyped)
        unk_k = db_unk._get_conn().execute("SELECT original_kind FROM _imported_artifact_meta WHERE artifact_id='series'").fetchone()[0]
        assert unk_k == "unknown"
        assert db_unk.export_ceg_dict() == g_legacy_untyped

    # Sparse lineage cross-revisions
    g_lin_a, l_lin_a = _build_pair("lineage_receipt", 17)
    _, l_lin_b = _build_pair("lineage_receipt", 18)
    for mode in ("both", "inner", "outer", "native-outer", "none", "native-none"):
        gm = deepcopy(g_lin_a)
        anc0 = gm["evidence_anchors"][0]
        if mode in ("both", "inner", "outer", "none"):
            anc0["anchor_type"] = "lineage_receipt"
        if mode in ("inner", "none", "native-none"):
            anc0.pop("content_sha256", None)
        if mode in ("outer", "none", "native-outer", "native-none"):
            anc0["metadata"].pop("lineage_receipt_digest", None)
        _seal_g(gm)

        for order in ("gl", "lg"):
            # Cross-revision (graph A + ledger B) MUST reject in ALL 6 modes (including outer & none!)
            with ResearchStateDB(":memory:") as dst_x:
                if order == "gl":
                    dst_x.import_ceg_dict(gm)
                    sx = dst_x.snapshot_digest()
                    with pytest.raises(ValueError):
                        dst_x.import_decision_ledger_dict(l_lin_b)
                    assert dst_x.snapshot_digest() == sx
                else:
                    dst_x.import_decision_ledger_dict(l_lin_b)
                    sx = dst_x.snapshot_digest()
                    with pytest.raises(ValueError):
                        dst_x.import_ceg_dict(gm)
                    assert dst_x.snapshot_digest() == sx

            # Same-revision (graph A + ledger A) succeeds for all modes carrying at least one comparable digest
            if mode in ("both", "inner", "outer", "native-outer"):
                with ResearchStateDB(":memory:") as dst_s:
                    if order == "gl":
                        dst_s.import_ceg_dict(gm)
                        dst_s.import_decision_ledger_dict(l_lin_a)
                    else:
                        dst_s.import_decision_ledger_dict(l_lin_a)
                        dst_s.import_ceg_dict(gm)
                    assert dst_s.export_ceg_dict() == gm
                    assert dst_s.export_decision_ledger_dict() == l_lin_a


def _seal_order_regression(doc: dict[str, Any], graph: bool) -> None:
    from academic_research_kernel._stdlib import canonical_json, sha256_hex

    if not graph:
        doc["verification_digest"] = sha256_hex(canonical_json(doc["verification_manifest"]))
    kind, prefix = ("graph", "ceg") if graph else ("ledger", "dl")
    id_key, digest_key = f"{kind}_id", f"{kind}_digest"
    body = {k: v for k, v in doc.items() if k not in (id_key, digest_key)}
    doc[digest_key] = sha256_hex(canonical_json(body))
    doc[id_key] = f"{prefix}-" + doc[digest_key][:16]


def test_incremental_child_arrays_preserve_order_over_native_and_portable_prefixes() -> None:
    from copy import deepcopy
    import pytest
    from academic_research_kernel.state_db import ResearchStateDB

    def seed(db: ResearchStateDB, ids: str, graph: bool) -> None:
        for ident in ids:
            if graph:
                db.register_artifact(ident, "source", {"result": ident})
                db.add_claim(ident, f"Study {ident}", evidence=[(ident, "supports", "table 1")])
                db.add_claim(f"unknown-{ident}", f"Unverified {ident}")
                if ident != "a":
                    db.add_claim_relation(ident, "a", "refines")
            else:
                kwargs = {"basis_decision_id": "a"} if ident != "a" else {}
                db.record_decision(ident, f"Study {ident}", **kwargs)
                db.record_decision(f"unknown-{ident}", f"Unverified {ident}", action="commit")
                db.correct_decision_outcome(ident, "positive", f"Retain {ident}")
                if ident != "a":
                    with db.transaction() as conn:
                        conn.execute(
                            "INSERT INTO _decision_forks (decision_id, alternative_id, relation) VALUES (?, ?, ?)",
                            (ident, "a", "considered"),
                        )

    def curate(doc: dict[str, Any], ids: str) -> None:
        for ident in ids:
            doc["uncertainties"].append({
                "item_id": f"unc-{ord(ident):016x}", "subject_id": f"unknown-{ident}",
                "kind": "generic_uncertainty", "reason": f"Follow-up on {ident}", "needs_human": True,
            })

    for graph in (True, False):
        if graph:
            export, load = ResearchStateDB.export_ceg_dict, ResearchStateDB.import_ceg_dict
            children = ("evidence_anchors", "support_edges", "claim_relations", "uncertainties")
        else:
            export, load = ResearchStateDB.export_decision_ledger_dict, ResearchStateDB.import_decision_ledger_dict
            children = ("bases", "forks", "uncertainties")
        with ResearchStateDB(":memory:") as source:
            seed(source, "ab", graph)
            prefix = export(source)
            seed(source, "c", graph)
            full = export(source)
            changes = source._get_conn().total_changes
            load(source, full)
            assert source._get_conn().total_changes == changes

        for portable in (False, True):
            for reverse in (False, True):
                with ResearchStateDB(":memory:") as target:
                    if portable:
                        portable_prefix = deepcopy(prefix)
                        curate(portable_prefix, "ab")
                        for key in children:
                            portable_prefix[key].reverse()
                        _seal_order_regression(portable_prefix, graph)
                        load(target, portable_prefix)
                    else:
                        seed(target, "ab", graph)
                        before = target._get_conn().total_changes
                        load(target, prefix)
                        assert target._get_conn().total_changes == before

                    merged = deepcopy(full)
                    if portable:
                        curate(merged, "abc")
                    if reverse:
                        for key in children:
                            merged[key].reverse()
                    _seal_order_regression(merged, graph)
                    load(target, merged, adopt_order=portable)
                    assert export(target) == merged, (graph, portable, reverse)

                    # Change only child order with all parent rows already present, then replay.
                    for key in children:
                        merged[key].reverse()
                    _seal_order_regression(merged, graph)
                    load(target, merged, adopt_order=True)
                    assert export(target) == merged
                    snapshot = target.snapshot_digest()
                    load(target, merged)
                    assert target.snapshot_digest() == snapshot

                    inconsistent = deepcopy(merged)
                    inconsistent["support_edges" if graph else "bases"][0]["metadata"] = {"note": "new history"}
                    _seal_order_regression(inconsistent, graph)
                    with pytest.raises(ValueError, match="collision"):
                        load(target, inconsistent)
                    assert target.snapshot_digest() == snapshot


def test_portable_child_order_with_shared_anchor_profiles_and_multiple_bases() -> None:
    from copy import deepcopy
    from academic_research_kernel.state_db import ResearchStateDB

    with ResearchStateDB(":memory:") as source:
        source.register_artifact("source", "source", {"result": 1})
        source.add_claim("claim", "One observation", evidence=[("source", "supports", "table 1")])
        graph = source.export_ceg_dict()
        source.record_decision("a", "Prior plan A")
        source.record_decision("b", "Prior plan B")
        source.record_decision("c", "Follow-up", basis_decision_id="a")
        ledger = source.export_decision_ledger_dict()

    original, = graph["evidence_anchors"]
    edge, = graph["support_edges"]
    graph["evidence_anchors"].extend([
        {**original, "id": "obs-secondary", "excerpt": "A second observation"},
        {"id": "obs-unlinked", "anchor_type": "direct_observation"},
    ])
    graph["support_edges"].append({**edge, "evidence_id": "obs-secondary", "support_status": "unverifiable"})
    graph["support_edges"].append({**edge, "metadata": {}})
    ledger["bases"].append({"decision_id": "c", "basis_kind": "decision", "basis_id": "b", "metadata": {"weight": 2}})

    for is_graph, doc, keys in (
        (True, graph, ("evidence_anchors", "support_edges")),
        (False, ledger, ("bases",)),
    ):
        _seal_order_regression(doc, is_graph)
        with ResearchStateDB(":memory:") as target:
            load = target.import_ceg_dict if is_graph else target.import_decision_ledger_dict
            export = target.export_ceg_dict if is_graph else target.export_decision_ledger_dict
            load(doc)
            assert export() == doc
            reordered = deepcopy(doc)
            for key in keys:
                reordered[key].reverse()
            _seal_order_regression(reordered, is_graph)
            load(reordered, adopt_order=True)
            assert export() == reordered
            before = target.snapshot_digest()
            load(reordered)
            assert target.snapshot_digest() == before


def _study_lineage(observation: bytes = b"pilot observation") -> dict:
    from academic_research_kernel._stdlib import canonical_json, sha256_hex

    lineage = {
        "protocol": "lineage-receipt-1.0", "target_id": "pilot", "root_ancestors": ["pilot"],
        "entities": [{"id": "pilot", "type": "data_snapshot", "sha256": sha256_hex(observation)}],
        "activities": [], "edges": [], "trace_steps": [],
    }
    verdict = {"verification_status": "intact", "topology_status": "valid_dag", "content_verification": "fully_verified"}
    lineage_digest = sha256_hex(canonical_json(lineage))
    digest_body = dict(verdict, lineage_digest=lineage_digest, target_id="pilot", error_detail="", check_on_disk_hashes=True)
    receipt_digest = sha256_hex(canonical_json(digest_body))
    return dict(lineage, **verdict, lineage_digest=lineage_digest, receipt_digest=receipt_digest,
                receipt_id="rec-" + receipt_digest[:32], timestamp="2026-01-01T00:00:00Z")


def test_native_self_import_does_not_materialize_anchor_or_basis_order() -> None:
    from academic_research_kernel.state_db import ResearchStateDB

    receipt = _study_lineage()
    with ResearchStateDB(":memory:") as db:
        db.record_decision("prior", "Pilot plan")
        for kind, payload in (("lineage_receipt", receipt), ("source", {"n": 17})):
            db.register_artifact(kind, kind, payload)
            db.add_claim(kind, f"Evidence from {kind}", evidence=[(kind, "supports", "table 1")])
            db.record_decision(kind, f"Review {kind}", artifact_id=kind, basis_decision_id="prior")
        changes, snapshot = db._get_conn().total_changes, db.snapshot_digest()
        graph, ledger = db.export_ceg_dict(), db.export_decision_ledger_dict()
        db.import_ceg_dict(graph)
        db.import_decision_ledger_dict(ledger)
        assert db._get_conn().total_changes == changes
        assert db.snapshot_digest() == snapshot
        assert db.export_ceg_dict() == graph
        assert db.export_decision_ledger_dict() == ledger


def _portable_state(db):
    # Include all side tables, not just the public document or its digest.
    return db.snapshot_digest(), tuple(db._get_conn().iterdump())


def test_artifact_declarations_on_all_portable_records_agree_with_authority_and_roundtrip() -> None:
    from copy import deepcopy
    import pytest
    from academic_research_kernel import mcp_server
    from academic_research_kernel._state_validators import assess_decision_ledger_verification
    from academic_research_kernel._stdlib import canonical_json, sha256_hex, validate_schema
    from academic_research_kernel.state_db import ResearchStateDB, validate_ceg_semantics

    receipt = _study_lineage()
    aid, inner, outer = "panel", receipt["receipt_digest"], sha256_hex(canonical_json(receipt))
    assert outer != inner
    with ResearchStateDB(":memory:") as origin:
        origin.register_artifact(aid, "lineage_receipt", receipt)
        origin.add_claim("finding", "Cohort result", evidence=[(aid, "supports", "A"), (aid, "supports", "B")])
        origin.add_claim("prior", "Prior observation")
        origin.add_claim_relation("finding", "prior", "cites")
        origin.record_decision("plan", "Plan")
        origin.record_decision("final", "Record cohort", artifact_id=aid, basis_decision_id="plan")
        origin.correct_decision_outcome("final", "positive", "Review complete", artifact_id=aid)
        graph, ledger = origin.export_ceg_dict(), origin.export_decision_ledger_dict()
    ref = ledger["bases"][0]["receipt_ref"]
    ledger["forks"] = [{"decision_id": "plan", "alternative_id": "final", "relation": "considered", "receipt_ref": ref}]
    ledger["state_events"][0]["receipt_ref"] = ref
    ledger["uncertainties"] = [{"item_id": "unc-0000000000000017", "subject_id": "final", "kind": "generic_uncertainty",
                                "reason": "Follow-up pending", "needs_human": True}]
    _seal_order_regression(ledger, False)

    for is_graph, base, groups in (
        (True, graph, ("claims", "evidence_anchors", "support_edges", "claim_relations", "uncertainties")),
        (False, ledger, ("decisions", "bases", "forks", "state_events", "corrections", "uncertainties")),
    ):
        api, arg = ("claim_evidence_validate", "ceg") if is_graph else ("decision_ledger_validate", "ledger")
        schema = "claim-evidence-graph.schema.json" if is_graph else "decision-ledger-receipt.schema.json"
        for group in groups:
            for field, value, other in (("artifact_sha256", outer, inner), ("lineage_receipt_digest", inner, outer),
                                        ("artifact_kind", "lineage_receipt", "source")):
                good = deepcopy(base)
                good[group][0].setdefault("metadata", {}).update({"artifact_id": aid, field: value})
                bad = deepcopy(good)
                bad[group][0]["metadata"][field] = other
                for doc, valid in ((bad, False), (good, True)):
                    _seal_order_regression(doc, is_graph)
                    assert not validate_schema(doc, schema)
                    assert mcp_server.handle_tool_call(api, {arg: doc})["valid"] is valid, (group, field)
                for physical in (True, False):
                    with ResearchStateDB(":memory:") as db:
                        if physical:
                            db.register_artifact(aid, "lineage_receipt", receipt)
                        elif is_graph:
                            db.import_decision_ledger_dict(ledger)
                        else:
                            db.import_ceg_dict(graph)
                        load = db.import_ceg_dict if is_graph else db.import_decision_ledger_dict
                        export = db.export_ceg_dict if is_graph else db.export_decision_ledger_dict
                        auth = db.extract_authoritative_artifacts()
                        for doc, valid in ((bad, False), (good, True)):
                            if is_graph:
                                errors = validate_ceg_semantics(doc, authoritative_artifacts=auth)["semantic_errors"]
                            else:
                                errors, scope = assess_decision_ledger_verification(doc, authoritative_artifacts=auth)
                                assert (scope == "payload_verified") is (valid and physical)
                            assert (not errors) is valid, (group, field, errors)
                        before = _portable_state(db)
                        with pytest.raises(ValueError, match="collision"):
                            load(bad)
                        assert _portable_state(db) == before
                        load(good)
                        assert export() == good, (group, field, physical)
                        before = _portable_state(db)
                        load(good)
                        assert _portable_state(db) == before and not db.extract_verified_execution_bindings()


def test_undigested_replay_does_not_admit_new_references_or_emit_placeholder_hashes(tmp_path, monkeypatch) -> None:
    import pytest
    from academic_research_kernel import mcp_server
    from academic_research_kernel._stdlib import freeze, thaw
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    from academic_research_kernel.state_db import ResearchStateDB

    def documents(kind, cohort):
        payload = _study_lineage(str(cohort).encode()) if kind == "lineage_receipt" else {"size": cohort}
        with ResearchStateDB(":memory:") as origin:
            origin.register_artifact("panel", kind, payload)
            origin.add_claim(f"c-{cohort}", "Follow-up", evidence=[("panel", "supports", "A")])
            origin.record_decision(f"d-{cohort}", "Enter observation", artifact_id="panel")
            g, l = origin.export_ceg_dict(), origin.export_decision_ledger_dict()
        anchor, = g["evidence_anchors"]
        del anchor["content_sha256"]
        anchor["metadata"].pop("lineage_receipt_digest", None)
        l["decisions"][0]["metadata"].pop("artifact_sha256", None)
        l["verification_manifest"] = {}
        _seal_order_regression(g, True)
        _seal_order_regression(l, False)
        return g, l

    for kind in ("source", "lineage_receipt"):
        first, other = documents(kind, 17), documents(kind, 18)
        for fmt in (0, 1):
            path = tmp_path / f"{kind}-{fmt}.db"
            calls = (("claim_evidence_validate", "ceg"), ("decision_ledger_validate", "ledger"))
            def preflight(i, doc):
                name, key = calls[i]
                return mcp_server.handle_tool_call(name, {"db_path": str(path), key: doc})
            with ResearchStateDB(path) as db:
                loads = db.import_ceg_dict, db.import_decision_ledger_dict
                exports = db.export_ceg_dict, db.export_decision_ledger_dict
                loads[fmt](first[fmt])
                before = _portable_state(db)
                auth = db.extract_authoritative_artifacts()
                assert thaw(freeze(auth))["panel"][2]["_replay_counts"] == auth["panel"][2]["_replay_counts"]
                assert preflight(fmt, first[fmt])["valid"]
                from academic_research_kernel._state_validators import assess_decision_ledger_verification
                from academic_research_kernel.state_db import validate_ceg_semantics
                if fmt == 0:
                    assert validate_ceg_semantics(first[0], authoritative_artifacts=auth)["semantic_errors"] == []
                else:
                    errs_self, sc_self = assess_decision_ledger_verification(first[1], authoritative_artifacts=auth)
                    assert errs_self == [] and sc_self == "structure_and_self_consistency_only"
                loads[fmt](first[fmt])
                assert exports[fmt]() == first[fmt] and _portable_state(db) == before
                for incoming in (fmt, 1 - fmt):
                    verdict = preflight(incoming, other[incoming])
                    assert not verdict["valid"] and any("undetermined artifact revision" in e for e in verdict["errors"])
                    if incoming == 0:
                        assert any(
                            "undetermined artifact revision" in e
                            for e in validate_ceg_semantics(other[0], authoritative_artifacts=auth)["semantic_errors"]
                        )
                    else:
                        errs_oth, sc_oth = assess_decision_ledger_verification(other[1], authoritative_artifacts=auth)
                        assert sc_oth == "validation_failed" and any("undetermined artifact revision" in e for e in errs_oth)
                    with pytest.raises(ValueError, match="undetermined artifact revision"):
                        loads[incoming](other[incoming])
                    assert db.export_decision_ledger_dict()["verification_manifest"] == {}
                    assert _portable_state(db) == before and not db.extract_verified_execution_bindings()


def test_sparse_physical_lineage_conserves_linked_and_unlinked_anchor_fields() -> None:
    from copy import deepcopy
    from academic_research_kernel.state_db import ResearchStateDB

    receipt = _study_lineage()
    with ResearchStateDB(":memory:") as origin:
        origin.register_artifact("panel", "lineage_receipt", receipt)
        origin.add_claim("prior", "Other observation")
        unlinked = origin.export_ceg_dict()
        origin.add_claim("follow", "Reading", evidence=[("panel", "supports", "A")])
        linked = origin.export_ceg_dict()
    unlinked["evidence_anchors"] = deepcopy(linked["evidence_anchors"])
    for base in (linked, unlinked):
        for only in ("content_sha256", "artifact_sha256", "lineage_receipt_digest"):
            graph = deepcopy(base)
            anchor, = graph["evidence_anchors"]
            outer = anchor["content_sha256"]
            anchor["metadata"] = {"artifact_id": "panel"}
            if only != "content_sha256":
                del anchor["content_sha256"]
                anchor["metadata"][only] = outer if only == "artifact_sha256" else receipt["receipt_digest"]
            _seal_order_regression(graph, True)
            with ResearchStateDB(":memory:") as db:
                db.register_artifact("panel", "lineage_receipt", receipt)
                db.import_ceg_dict(graph)
                assert db.export_ceg_dict() == graph
                before = _portable_state(db)
                db.import_ceg_dict(graph)
                assert _portable_state(db) == before


def test_untyped_manifest_requires_same_domain_or_physical_lineage_bridge() -> None:
    from copy import deepcopy
    import pytest
    from academic_research_kernel import mcp_server
    from academic_research_kernel.state_db import ResearchStateDB, validate_decision_ledger_semantics

    receipt = _study_lineage()
    with ResearchStateDB(":memory:") as origin:
        origin.register_artifact("panel", "lineage_receipt", receipt)
        origin.record_decision("use", "Use cohort", artifact_id="panel")
        ledger = origin.export_decision_ledger_dict()
    del ledger["decisions"][0]["metadata"]["artifact_kind"]
    _seal_order_regression(ledger, False)
    assert not mcp_server.handle_tool_call("decision_ledger_validate", {"ledger": ledger})["valid"]
    with ResearchStateDB(":memory:") as dest:
        before = _portable_state(dest)
        with pytest.raises(ValueError, match="conflicting"):
            dest.import_decision_ledger_dict(ledger)
        assert _portable_state(dest) == before
        dest.register_artifact("panel", "lineage_receipt", receipt)
        auth = dest.extract_authoritative_artifacts()
        assert not validate_decision_ledger_semantics(ledger, authoritative_artifacts=auth)
        dest.import_decision_ledger_dict(ledger)
        assert dest.export_decision_ledger_dict() == ledger
        changed = deepcopy(ledger)
        changed["decisions"][0]["metadata"]["artifact_sha256"] = receipt["receipt_digest"]
        _seal_order_regression(changed, False)
        assert validate_decision_ledger_semantics(changed, authoritative_artifacts=auth)
        before = _portable_state(dest)
        with pytest.raises(ValueError):
            dest.import_decision_ledger_dict(changed)
        assert _portable_state(dest) == before


def test_untyped_and_outer_only_lineage_preserve_domain_and_replay_after_enrichment() -> None:
    from copy import deepcopy
    import pytest
    from academic_research_kernel.state_db import ResearchStateDB

    receipt = _study_lineage()
    with ResearchStateDB(":memory:") as source:
        source.register_artifact("panel", "lineage_receipt", receipt)
        source.add_claim("c", "Observation", evidence=[("panel", "supports", "A")])
        source.record_decision("use", "Use cohort", artifact_id="panel")
        graph, ledger = source.export_ceg_dict(), source.export_decision_ledger_dict()
    outer = graph["evidence_anchors"][0]["content_sha256"]
    del ledger["decisions"][0]["metadata"]["artifact_kind"]
    for manifest_only in (False, True):
        sparse = deepcopy(ledger)
        if manifest_only:
            del sparse["decisions"][0]["metadata"]["artifact_sha256"]
        else:
            sparse["verification_manifest"] = {}
        _seal_order_regression(sparse, False)
        with ResearchStateDB(":memory:") as db:
            db.import_decision_ledger_dict(sparse)
            if manifest_only:
                unrelated = deepcopy(graph)
                # A digest matching only across domains is not a shared revision.
                del unrelated["evidence_anchors"][0]["metadata"]["lineage_receipt_digest"]
                unrelated["evidence_anchors"][0]["content_sha256"] = receipt["receipt_digest"]
                _seal_order_regression(unrelated, True)
                before = _portable_state(db)
                with pytest.raises(ValueError):
                    db.import_ceg_dict(unrelated)
                assert _portable_state(db) == before
            db.import_ceg_dict(graph)
            assert db.export_decision_ledger_dict() == sparse
            before = _portable_state(db)
            db.import_decision_ledger_dict(sparse)
            assert _portable_state(db) == before

    del graph["evidence_anchors"][0]["metadata"]["lineage_receipt_digest"]
    _seal_order_regression(graph, True)
    with ResearchStateDB(":memory:") as db:
        db.import_ceg_dict(graph)
        db.record_decision("use", "Use cohort", artifact_id="panel")
        native = db.export_decision_ledger_dict()
        assert native["verification_manifest"] == {}
        assert native["decisions"][0]["metadata"]["artifact_sha256"] == outer
        assert db.validate_decisions()["valid"]
        before = _portable_state(db)
        db.import_decision_ledger_dict(native)
        assert _portable_state(db) == before


def test_academic_reference_checks_local_outer_declaration_without_creating_claim_artifact() -> None:
    from copy import deepcopy
    import json
    import pytest
    from academic_research_kernel._state_validators import assess_decision_ledger_verification
    from academic_research_kernel._stdlib import canonical_json, sha256_hex
    from academic_research_kernel.state_db import ResearchStateDB, canonical_evidence_claim_digest

    receipt = json.loads((REPO_ROOT / "examples" / "evidence-receipt.example.json").read_text(encoding="utf-8"))
    claim = canonical_evidence_claim_digest(receipt["claims"][0])
    digest = sha256_hex(canonical_json(receipt))
    with ResearchStateDB(":memory:") as origin:
        origin.record_decision("use", "Cite observation")
        ledger = origin.export_decision_ledger_dict()
    row = ledger["state_events"][0]
    row["receipt_ref"] = {"kind": "academic_evidence", "schema_version": "1.0", "claim_digest": claim, "payload_sha256": digest}
    row["metadata"] = {"artifact_sha256": digest}
    ledger["verification_manifest"] = {claim: digest}
    _seal_order_regression(ledger, False)
    wrong = deepcopy(ledger)
    wrong["state_events"][0]["metadata"]["artifact_sha256"] = claim
    _seal_order_regression(wrong, False)
    for physical in (False, True):
        with ResearchStateDB(":memory:") as dest:
            if physical:
                dest.register_artifact("paper", "evidence_receipt", receipt)
            before = _portable_state(dest)
            assert assess_decision_ledger_verification(wrong)[0]
            with pytest.raises(ValueError, match="payload_sha256"):
                dest.import_decision_ledger_dict(wrong)
            assert _portable_state(dest) == before
            dest.import_decision_ledger_dict(ledger)
            assert dest.export_decision_ledger_dict() == ledger
            auth = dest.extract_authoritative_artifacts()
            assert claim not in auth and assess_decision_ledger_verification(wrong, authoritative_artifacts=auth)[0]
            errors, scope = assess_decision_ledger_verification(ledger, authoritative_artifacts=auth)
            assert not errors and (scope == "payload_verified") is physical


def test_native_display_spelling_can_be_filled_once_without_rewriting_claim_or_decision() -> None:
    from copy import deepcopy
    import pytest
    from academic_research_kernel.state_db import ResearchStateDB

    for graph in (True, False):
        with ResearchStateDB(":memory:") as db:
            (db.add_claim if graph else db.record_decision)("study", "Café 观测 α")
            load = db.import_ceg_dict if graph else db.import_decision_ledger_dict
            export = db.export_ceg_dict if graph else db.export_decision_ledger_dict
            group, field, column = ("claims", "text", "claim_text") if graph else ("decisions", "title", "title")
            incoming = export()
            incoming[group][0][field] = "\tCafe\u0301\u2002观测\tα\n "
            _seal_order_regression(incoming, graph)
            load(incoming)
            assert export() == incoming
            assert db._get_conn().execute(f"SELECT {column} FROM {group}").fetchone()[0] == "Café 观测 α"
            before = _portable_state(db)
            load(incoming)
            assert _portable_state(db) == before
            other = deepcopy(incoming)
            other[group][0][field] = "  Café  观测 α"  # Same normalization, conflicting explicit spelling.
            _seal_order_regression(other, graph)
            with pytest.raises(ValueError, match="collision"):
                load(other)
            assert _portable_state(db) == before


def test_existing_native_event_correction_accepts_receipt_only_but_portable_peers_are_immutable() -> None:
    from copy import deepcopy
    import json
    import pytest
    from academic_research_kernel._stdlib import canonical_json, sha256_hex
    from academic_research_kernel.state_db import ResearchStateDB, canonical_evidence_claim_digest

    def seed_native_event_history(db):
        for did in ("first", "second"):
            db.record_decision(did, "Follow-up")
            with db.transaction() as conn:
                conn.execute("INSERT INTO decision_events(decision_id,new_state,reason,verdict_override) "
                             "VALUES(?,'pruned','out_of_scope','negative')", (did,))
        db.record_decision("third", "Independent decision")
        db.correct_decision_outcome("third", "positive", "New observation")

    with ResearchStateDB(":memory:") as source:
        seed_native_event_history(source)
        base = source.export_decision_ledger_dict()
    lineage = _study_lineage()
    ae = json.loads((REPO_ROOT / "examples" / "evidence-receipt.example.json").read_text(encoding="utf-8"))
    claim = canonical_evidence_claim_digest(ae["claims"][0])
    payload_sha = sha256_hex(canonical_json(ae))
    for ref, key, digest in (
        ({"kind": "lineage", "schema_version": "lineage-receipt-1.0", "receipt_id": "study-source", "receipt_digest": lineage["receipt_digest"]}, "study-source", lineage["receipt_digest"]),
        ({"kind": "academic_evidence", "schema_version": "1.0", "claim_digest": claim, "payload_sha256": payload_sha}, claim, payload_sha),
    ):
        def link(index):
            doc = deepcopy(base)
            row = doc["corrections"][index]
            row["receipt_ref"] = ref
            doc["verification_manifest"][key] = digest
            if ref["kind"] == "lineage":
                row["outcome_digest"] = sha256_hex(canonical_json([row["decision_id"], row["verdict"], row["rationale"], key]))
            _seal_order_regression(doc, False)
            return doc

        for index in (0, 1):
            annotated = link(index)
            with ResearchStateDB(":memory:") as fresh:
                fresh.import_decision_ledger_dict(annotated)
                assert fresh.export_decision_ledger_dict() == annotated
                assert fresh.validate_decisions()["valid"]
                before = _portable_state(fresh)
                fresh.import_decision_ledger_dict(annotated)
                assert _portable_state(fresh) == before

        annotated = link(1)
        for first, second in ((base, annotated), (annotated, base)):
            with ResearchStateDB(":memory:") as db:
                db.import_decision_ledger_dict(first)
                before = _portable_state(db), db._get_conn().total_changes
                with pytest.raises(ValueError, match="collision"):
                    db.import_decision_ledger_dict(second)
                assert (_portable_state(db), db._get_conn().total_changes) == before
                assert db.export_decision_ledger_dict() == first

        with ResearchStateDB(":memory:") as db:
            seed_native_event_history(db)
            def history():
                return [list(db._get_conn().execute(f"SELECT * FROM {table} ORDER BY seq"))
                        for table in ("decision_events", "decision_corrections")]
            prior = history()
            db.import_decision_ledger_dict(annotated)
            assert history() == prior and db.export_decision_ledger_dict() == annotated
            assert not db.extract_verified_execution_bindings()
            before = _portable_state(db)
            db.import_decision_ledger_dict(annotated)
            assert _portable_state(db) == before
            replaced = deepcopy(annotated)
            replaced["corrections"][1]["receipt_ref"]["locator"] = "different citation"
            _seal_order_regression(replaced, False)
            for collision in (replaced, base):
                with pytest.raises(ValueError, match="collision"):
                    db.import_decision_ledger_dict(collision)
                assert _portable_state(db) == before


def test_curated_negative_result_uncertainty_preserves_structure_and_native_default() -> None:
    from copy import deepcopy
    import pytest
    from academic_research_kernel._stdlib import validate_schema
    from academic_research_kernel.state_db import ResearchStateDB, validate_decision_ledger_semantics

    with ResearchStateDB(":memory:") as source:
        source.record_decision("prior", "Pilot study")
        prefix = source.export_decision_ledger_dict()
        source.record_decision("follow", "Failed replication", entry_kind="negative_result", basis_decision_id="prior")
        native = source.export_decision_ledger_dict()
        assert [(u["kind"], u["subject_id"]) for u in native["uncertainties"]] == [("unsupported_negative_result", "follow")]
        changes = source._get_conn().total_changes
        source.import_decision_ledger_dict(native)
        assert source._get_conn().total_changes == changes
        assert source.export_decision_ledger_dict() == native

    for queue in ([], [{
        "item_id": "unc-6574839200000000", "subject_id": "follow", "kind": "generic_uncertainty",
        "reason": "Independent follow-up pending", "needs_human": True, "metadata": {"wave": 7},
    }]):
        curated = deepcopy(native)
        curated["uncertainties"] = queue
        _seal_order_regression(curated, False)
        assert list(validate_schema(curated, "decision-ledger-receipt.schema.json")) == []
        assert validate_decision_ledger_semantics(curated) == []
        for incremental in (False, True):
            with ResearchStateDB(":memory:") as target:
                if incremental:
                    target.import_decision_ledger_dict(prefix)
                target.import_decision_ledger_dict(curated)
                assert target.export_decision_ledger_dict() == curated
                snapshot = target.snapshot_digest()
                target.import_decision_ledger_dict(curated)
                assert target.snapshot_digest() == snapshot
                no_basis = deepcopy(curated)
                no_basis["bases"] = []
                _seal_order_regression(no_basis, False)
                assert any("has no valid basisEdge" in e for e in validate_decision_ledger_semantics(no_basis))
                with pytest.raises(ValueError, match="basisEdge"):
                    target.import_decision_ledger_dict(no_basis)
                assert target.snapshot_digest() == snapshot


def test_multi_stance_reconcile_incremental_order_curated_uncertainties_whitespace_and_historical_corrections() -> None:
    from copy import deepcopy
    import pytest
    from academic_research_kernel._stdlib import canonical_json, sha256_hex, thaw
    from academic_research_kernel.state_db import ResearchStateDB

    def _seal_g(g_doc: dict[str, Any]) -> None:
        body = {k: g_doc[k] for k in ("protocol", "claims", "evidence_anchors", "support_edges", "claim_relations", "uncertainties")}
        g_doc["graph_digest"] = sha256_hex(canonical_json(body))
        g_doc["graph_id"] = "ceg-" + g_doc["graph_digest"][:16]

    def _seal_l(l_doc: dict[str, Any]) -> None:
        l_doc["verification_digest"] = sha256_hex(canonical_json(l_doc["verification_manifest"]))
        body = {k: l_doc[k] for k in ("protocol", "verification_digest", "verification_manifest", "decisions", "bases", "forks", "state_events", "corrections", "uncertainties")}
        l_doc["ledger_digest"] = sha256_hex(canonical_json(body))
        l_doc["ledger_id"] = "dl-" + l_doc["ledger_digest"][:16]

    # 1. LOGIC-3: Opposing observations at the same location must yield identical claim status after native evidence append
    with ResearchStateDB(":memory:") as d0:
        d0.register_artifact("vitals", "computed_evidence", {"visit": 2, "n": 17})
        d0.add_claim("trial", "Result varies between observation methods", evidence=[("vitals", "supports", "page 4")])
        g_opp = thaw(d0.export_ceg_dict())
    g_opp["claims"][0].pop("metadata", None)
    a2 = deepcopy(g_opp["evidence_anchors"][0])
    a2.update(id="obs-second", excerpt="Second observer reading")
    g_opp["evidence_anchors"].append(a2)
    e2 = deepcopy(g_opp["support_edges"][0])
    e2.update(evidence_id="obs-second", support_status="contradicted")
    g_opp["support_edges"].append(e2)

    statuses_after: list[str] = []
    for rev in (False, True):
        g_ord = deepcopy(g_opp)
        if rev:
            g_ord["support_edges"].reverse()
        _seal_g(g_ord)
        with ResearchStateDB(":memory:") as db_o:
            db_o.import_ceg_dict(g_ord)
            assert db_o._get_conn().execute("SELECT status FROM claims WHERE claim_id='trial'").fetchone()[0] == "contested"
            db_o.register_artifact("neutral-tbl", "computed_evidence", {"readers": 2})
            db_o.attach_claim_evidence("trial", "neutral-tbl", "qualifies", "page 5")
            st_now = db_o._get_conn().execute("SELECT status FROM claims WHERE claim_id='trial'").fetchone()[0]
            statuses_after.append(st_now)
    assert statuses_after == ["contested", "contested"]

    # 2. LOGIC-13: Incremental import into DB with native prefix preserves full input decision order & digest
    def _fill_decs(db_t: ResearchStateDB, ids: list[str]) -> None:
        for ident in ids:
            db_t.record_decision(ident, f"Review {ident}")
        for ident in ids:
            db_t.correct_decision_outcome(ident, "positive", f"Retain {ident}")

    with ResearchStateDB(":memory:") as full_db:
        _fill_decs(full_db, ["alpha", "beta", "gamma"])
        merged_dl = thaw(full_db.export_decision_ledger_dict())

    with ResearchStateDB(":memory:") as nat_prefix_db:
        _fill_decs(nat_prefix_db, ["alpha", "beta"])
        nat_prefix_db.import_decision_ledger_dict(merged_dl)
        assert thaw(nat_prefix_db.export_decision_ledger_dict()) == merged_dl
        s_after_inc = nat_prefix_db.snapshot_digest()
        nat_prefix_db.import_decision_ledger_dict(merged_dl)
        assert nat_prefix_db.snapshot_digest() == s_after_inc

    # 3. LOGIC-17: Curated empty or custom-only uncertainties on unanchored commit must not re-synthesize auto items
    with ResearchStateDB(":memory:") as db_u0:
        db_u0.record_decision("proposal", "Adopt estimate", action="commit")
        dl_auto = thaw(db_u0.export_decision_ledger_dict())
    for custom_uncs in (
        [],
        [{"subject_id": "proposal", "item_id": "unc-1111222233334444", "kind": "generic_uncertainty", "reason": "Follow-up", "needs_human": True}],
    ):
        dl_cur = deepcopy(dl_auto)
        dl_cur["uncertainties"] = custom_uncs
        _seal_l(dl_cur)
        with ResearchStateDB(":memory:") as db_cur:
            db_cur.import_decision_ledger_dict(dl_cur)
            assert thaw(db_cur.export_decision_ledger_dict()) == dl_cur

    # 4. LOGIC-18: Raw display whitespace in claim text and decision title must survive roundtrip
    g_ws = deepcopy(g_opp)
    g_ws["support_edges"] = [g_ws["support_edges"][0]]
    g_ws["evidence_anchors"] = [g_ws["evidence_anchors"][0]]
    g_ws["uncertainties"] = []
    g_ws["claims"][0]["text"] = "  Result   varies  between   observation methods "
    _seal_g(g_ws)
    with ResearchStateDB(":memory:") as db_gws:
        db_gws.import_ceg_dict(g_ws)
        assert thaw(db_gws.export_ceg_dict()) == g_ws

    dl_ws = deepcopy(merged_dl)
    dl_ws["decisions"][0]["title"] = "  Review   alpha  "
    _seal_l(dl_ws)
    with ResearchStateDB(":memory:") as db_lws:
        db_lws.import_decision_ledger_dict(dl_ws)
        assert thaw(db_lws.export_decision_ledger_dict()) == dl_ws

    # 5. LOGIC-19: Historical event-derived corrections amended with locator or business metadata must roundtrip & collide
    with ResearchStateDB(":memory:") as db_hist:
        db_hist.record_decision("protocol", "Prior research path")
        with db_hist.transaction() as conn_h:
            conn_h.execute(
                "INSERT INTO decision_events(decision_id,new_state,reason,verdict_override) VALUES(?,?,?,?)",
                ("protocol", "pruned", "out_of_scope", "negative"),
            )
        dl_hist_native = thaw(db_hist.export_decision_ledger_dict())

    for extra_key, extra_val in (("locator", "supplement 8"), ("metadata", {"curator": "independent review"})):
        dl_amended = deepcopy(dl_hist_native)
        dl_amended["corrections"][0][extra_key] = extra_val
        _seal_l(dl_amended)
        with ResearchStateDB(":memory:") as db_am:
            db_am.import_decision_ledger_dict(dl_amended)
            assert thaw(db_am.export_decision_ledger_dict()) == dl_amended
            snap_am = db_am.snapshot_digest()
            db_am.import_decision_ledger_dict(dl_amended)
            assert db_am.snapshot_digest() == snap_am

        with ResearchStateDB(":memory:") as db_col:
            db_col.import_decision_ledger_dict(dl_hist_native)
            snap_col = db_col.snapshot_digest()
            with pytest.raises(ValueError):
                db_col.import_decision_ledger_dict(dl_amended)
            assert db_col.snapshot_digest() == snap_col


def test_external_declarations_check_each_supplied_payload_and_target(tmp_path, monkeypatch) -> None:
    import base64
    import json
    from academic_research_kernel import mcp_server
    from academic_research_kernel._stdlib import canonical_json
    from academic_research_kernel.state_db import ResearchStateDB

    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    evidence = json.loads((REPO_ROOT / "examples/evidence-receipt.example.json").read_bytes())
    for kind, payload, other in (("lineage_receipt", _study_lineage(), _study_lineage(b"other")),
                                 ("source", {"n": 17}, {"n": 19}),
                                 ("evidence_receipt", evidence, {**evidence, "query": "another study"})):
        path = tmp_path / (kind + ".db")
        with ResearchStateDB(path) as physical:
            physical.register_artifact("panel", kind, payload)
            physical.add_claim("result", "Panel result", evidence=[("panel", "supports", "Table A")])
            physical.record_decision("method", "Review panel", artifact_id="panel")
            graph, ledger = physical.export_ceg_dict(), physical.export_decision_ledger_dict()
        for name, args in (("claim_evidence_validate", {"ceg": graph}), ("decision_ledger_validate", {"ledger": ledger})):
            for db_args in ({}, {"db_path": str(path)}):
                for supplied, raw, valid in ((payload, payload, True), (other, None, False),
                                             (payload, other, False), (None, other, False)):
                    opts = dict(args, **db_args)
                    if supplied is not None:
                        opts["receipts"] = {"panel": supplied}
                    if raw is not None:
                        opts["content_payloads"] = {"panel": base64.b64encode(canonical_json(raw).encode()).decode()}
                    result = mcp_server.handle_tool_call(name, opts)
                    assert result["valid"] is valid, (kind, name, db_args, result)
                    if "ceg" in args:
                        assert result["provenance_summary"]["kernel_executed_support_edges"] == 0
            if "ledger" in args:
                missing = mcp_server.handle_tool_call(name, dict(args, db_path=str(path), receipts={}))
                assert not missing["valid"] and any("missing from supplied receipts" in e for e in missing["errors"])


def test_external_preflight_absence_is_unverified_but_persisted_references_are_required(tmp_path, monkeypatch) -> None:
    from academic_research_kernel import mcp_server
    from academic_research_kernel.state_db import ResearchStateDB

    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    with ResearchStateDB(":memory:") as origin:
        origin.register_artifact("series", "lineage_receipt", _study_lineage())
        origin.add_claim("finding", "Curve rose", evidence=[("series", "supports", "Table 1")])
        origin.record_decision("first", "Collect")
        origin.record_decision("review", "Keep series", artifact_id="series", basis_decision_id="first")
        graph, ledger = origin.export_ceg_dict(), origin.export_decision_ledger_dict()
    for partial in (False, True):
        path = tmp_path / f"target-{partial}.db"
        with ResearchStateDB(path) as target:
            if partial:
                target.register_artifact("other", "source", {"table": 3})
            before = _portable_state(target)
            opts = {"db_path": str(path)}
            assert mcp_server.handle_tool_call("claim_evidence_validate", dict(opts, ceg=graph))["valid"]
            assert not mcp_server.handle_tool_call("claim_evidence_validate", dict(opts, ceg=graph, strict_provenance=True))["valid"]
            result = mcp_server.handle_tool_call("decision_ledger_validate", dict(opts, ledger=ledger))
            assert result["valid"] and result["verification_scope"] == "structure_and_self_consistency_only"
            assert _portable_state(target) == before
            target.import_ceg_dict(graph)
            target.import_decision_ledger_dict(ledger)
            assert target.export_ceg_dict() == graph and target.export_decision_ledger_dict() == ledger
            assert target.validate_decisions()["valid"]
            # An admission placeholder is allowed, but a dangling persisted reference is not.
            conn = target._get_conn()
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("INSERT INTO _imported_ledger_manifest VALUES (?, ?, ?)", ("missing", "1" * 64, "missing"))
            assert not mcp_server.handle_tool_call("decision_ledger_validate", opts)["valid"]


def test_duplicate_portable_business_keys_reject_before_writes_except_support_observations() -> None:
    from copy import deepcopy
    import pytest
    from academic_research_kernel import mcp_server
    from academic_research_kernel.state_db import ResearchStateDB, validate_ceg_semantics

    with ResearchStateDB(":memory:") as db:
        db.register_artifact("obs", "source", {"n": 17})
        db.add_claim("a", "Pilot", evidence=[("obs", "supports", "p.1")])
        db.add_claim("b", "Follow-up")
        db.add_claim_relation("b", "a", "depends_on")
        db.record_decision("a", "Pilot", action="revise")
        db.record_decision("b", "Follow-up", basis_decision_id="a")
        db.correct_decision_outcome("b", "positive", "Follow-up completed")
        graph, ledger = db.export_ceg_dict(), db.export_decision_ledger_dict()
    ledger["forks"] = [{"decision_id": "a", "alternative_id": "b", "relation": "considered"}]
    for g, base, groups in ((True, graph, ("claims", "evidence_anchors", "claim_relations", "uncertainties")),
                            (False, ledger, ("decisions", "bases", "forks", "state_events", "corrections", "uncertainties"))):
        name, key = ("claim_evidence_validate", "ceg") if g else ("decision_ledger_validate", "ledger")
        for group in groups:
            for different in (False, True):
                doc = deepcopy(base)
                second = deepcopy(doc[group][0])
                if different:
                    second["metadata"] = {"review": "independent"}
                doc[group].append(second)
                _seal_order_regression(doc, g)
                verdict = mcp_server.handle_tool_call(name, {key: doc})
                assert not verdict["valid"] and any("duplicate" in e.lower() for e in verdict["errors"]), (group, verdict)
                with ResearchStateDB(":memory:") as target:
                    before, writes = _portable_state(target), target._get_conn().total_changes
                    with pytest.raises(ValueError, match="(?i)duplicate"):
                        (target.import_ceg_dict if g else target.import_decision_ledger_dict)(doc)
                    assert _portable_state(target) == before and target._get_conn().total_changes == writes
    for canonical, alias in (("corroborates", "supports"), ("contradicts", "refutes")):
        doc = deepcopy(graph)
        rel = doc["claim_relations"][0]
        rel["relation_type"] = canonical
        doc["claim_relations"].append({**rel, "relation_type": alias})
        assert any("Duplicate claim_relations" in err for err in validate_ceg_semantics(doc)["semantic_errors"])
    for group, identifier in (("state_events", "event_id"), ("corrections", "correction_id")):
        for field in (identifier, "sequence"):
            doc = deepcopy(ledger)
            row = dict(doc[group][-1])
            # Only one of the two independent uniqueness constraints collides.
            if field == identifier:
                row["sequence"] += 1
            else:
                row[identifier] = row[identifier][:-1] + ("a" if row[identifier][-1] != "a" else "b")
            doc[group].append(row)
            _seal_order_regression(doc, False)
            errs = mcp_server.handle_tool_call("decision_ledger_validate", {"ledger": doc})["errors"]
            assert any("duplicate" in e.lower() and group in e for e in errs), (field, errs)
    graph["support_edges"].append({**graph["support_edges"][0], "metadata": {"observer": "second"}})
    _seal_order_regression(graph, True)
    with ResearchStateDB(":memory:") as target:
        target.import_ceg_dict(graph)
        assert len(target.export_ceg_dict()["support_edges"]) == 2 and target.export_ceg_dict() == graph


def test_independent_ledger_timelines_preflight_and_replay(tmp_path, monkeypatch) -> None:
    import pytest
    from academic_research_kernel import mcp_server as m
    from academic_research_kernel.state_db import ResearchStateDB as DB

    def batch(name, events, corrections):
        with DB(":memory:") as db:
            db.record_decision(name, "First reading")
            db.record_decision(name + "-review", "Second reading", basis_decision_id=name)
            db.correct_decision_outcome(name + "-review", "positive", "Confirmed")
            doc = db.export_decision_ledger_dict()
        for group, step in (("state_events", events), ("corrections", corrections)):
            for row in doc[group]:
                row["sequence"] *= step
        _seal_order_regression(doc, False)
        assert m.handle_tool_call("decision_ledger_validate", {"ledger": doc})["valid"]
        return doc

    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    for first, events, corrections, valid in ((1, 1, 1, False), (1, 5, 5, True), (5, 1, 1, True),
            (5, 5, 5, False), (2, 11, 11, True), (11, 2, 2, True), (1, 5, 1, False), (1, 1, 5, False)):
        east, west = batch("east", first, first), batch("west", events, corrections)
        path = tmp_path / f"{first}-{events}-{corrections}.db"
        with DB(path) as db:
            db.import_decision_ledger_dict(east)
            before = _portable_state(db), db._get_conn().total_changes
            def preflight(doc):
                return m.handle_tool_call("decision_ledger_validate", {"ledger": doc, "db_path": str(path)})["valid"]
            assert preflight(west) is valid
            if valid:
                db.import_decision_ledger_dict(west)
                merged = db.export_decision_ledger_dict()
                for group in ("state_events", "corrections"):
                    expected_union = sorted(east[group] + west[group], key=lambda row: row["sequence"])
                    assert merged[group] == expected_union
                before = _portable_state(db), db._get_conn().total_changes
                assert preflight(west)
                db.import_decision_ledger_dict(west)
                # Same IDs, different exported sequence: this is not a replay.
                west["corrections"][0]["sequence"] += 1
                _seal_order_regression(west, False)
                assert not preflight(west)
            with pytest.raises(ValueError, match="collision"):
                db.import_decision_ledger_dict(west)
            assert (_portable_state(db), db._get_conn().total_changes) == before
            assert db.validate_decisions()["valid"]
            assert m.handle_tool_call("decision_ledger_validate", {"ledger": db.export_decision_ledger_dict()})["valid"]


def test_academic_revision_preflight_matches_import_before_first_write(tmp_path, monkeypatch) -> None:
    import json
    import pytest
    from academic_research_kernel import mcp_server as m
    from academic_research_kernel._stdlib import canonical_json, sha256_hex
    from academic_research_kernel.state_db import ResearchStateDB as DB, canonical_evidence_claim_digest

    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    older = json.loads((REPO_ROOT / "examples/evidence-receipt.example.json").read_bytes())
    newer = {**older, "generated_at": "2026-10-04T09:00:00Z"}
    claim, sha = canonical_evidence_claim_digest(older["claims"][0]), sha256_hex(canonical_json(newer))
    ref = {"kind": "academic_evidence", "schema_version": "1.0", "claim_digest": claim, "payload_sha256": sha}
    with DB(":memory:") as origin:
        origin.register_artifact("edition-2", "evidence_receipt", newer)
        origin.add_claim("title", "Check title", evidence=[("edition-2", "supports", "title")])
        origin.record_decision("use", "Use study")
        graph, ledger = origin.export_ceg_dict(), origin.export_decision_ledger_dict()
    graph["evidence_anchors"][0]["receipt_ref"] = ref
    ledger["state_events"][0]["receipt_ref"] = ref
    ledger["verification_manifest"] = {claim: sha}
    for key, tool, doc in (("ceg", "claim_evidence_validate", graph), ("ledger", "decision_ledger_validate", ledger)):
        _seal_order_regression(doc, key == "ceg")
        for name, editions in (("empty", ()), ("older", (older,)), ("matching", (newer,)), ("both", (older, newer))):
            path = tmp_path / f"{key}-{name}.db"
            with DB(path) as target:
                load = target.import_ceg_dict if key == "ceg" else target.import_decision_ledger_dict
                export = target.export_ceg_dict if key == "ceg" else target.export_decision_ledger_dict
                for i, edition in enumerate(editions):
                    target.register_artifact(f"catalog-{i}", "evidence_receipt", edition)
                def valid(d):
                    return m.handle_tool_call(tool, {key: d, "db_path": str(path)})["valid"]
                assert valid(doc) is (name != "older")
                if name == "older":
                    before = _portable_state(target), target._get_conn().total_changes
                    with pytest.raises(ValueError, match="academic_evidence|verification_manifest"):
                        load(doc)
                    assert (_portable_state(target), target._get_conn().total_changes) == before
                else:
                    load(doc)
                    assert export() == doc
                assert valid(export()) and target.validate_decisions()["valid"]


def test_inline_json_uses_registered_and_declared_kind_before_receipt_shape(tmp_path, monkeypatch) -> None:
    import base64
    import json
    from academic_research_kernel import mcp_server as m
    from academic_research_kernel._stdlib import canonical_json
    from academic_research_kernel.state_db import ResearchStateDB as DB

    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    paper = json.loads((REPO_ROOT / "examples/evidence-receipt.example.json").read_bytes())
    for index, payload in enumerate((paper, _study_lineage(), {"schema_version": "1.0", "claims": ["Reviewed"]})):
        for kind in ("source", "data_snapshot"):
            path = tmp_path / f"native-{kind}-{index}.db"
            with DB(path) as db:
                db.register_artifact("catalog", kind, payload)
                db.add_claim("study", "Use catalog", evidence=[("catalog", "supports", "table")])
                db.record_decision("plan", "Set method")
                db.record_decision("use", "Select catalog", artifact_id="catalog", basis_decision_id="plan")
                graph, ledger = db.export_ceg_dict(), db.export_decision_ledger_dict()
            for key, api, doc in (("ceg", "claim_evidence_validate", graph), ("ledger", "decision_ledger_validate", ledger)):
                portable = tmp_path / f"portable-{kind}-{index}-{key}.db"
                with DB(portable) as db:
                    (db.import_ceg_dict if key == "ceg" else db.import_decision_ledger_dict)(doc)
                for target in ({}, {"db_path": str(path)}, {"db_path": str(portable)}):
                    for inline in ({}, {"receipts": {"catalog": payload}}, {"content_payloads": {
                            "catalog": base64.b64encode(canonical_json(payload).encode()).decode()}}):
                        result = m.handle_tool_call(api, {key: doc, **target, **inline})
                        assert result["valid"], result["errors"]
                assert not m.handle_tool_call(api, {key: doc, "receipts": {"catalog": {"other": 1}}})["valid"]


def test_buffered_timeout_closes_raw_then_joins_before_outer_cleanup() -> None:
    import io
    import threading
    import time
    from academic_research_kernel import mcp_server as m

    release = threading.Event()
    events, workers = [], []
    class Raw(io.RawIOBase):
        def readable(self): return True
        def readinto(self, buf):
            if not events:
                events.append("prefix")
                buf[0] = ord("{")
                return 1
            workers.append(threading.current_thread())
            events.append("waiting")
            assert release.wait(2), "raw.close did not release the buffered reader"
            events.append("read finished")
            return 0
        def close(self):
            events.append("raw close")
            release.set()
            super().close()
    class Text(io.TextIOWrapper):
        def close(self):
            events.append(("text close", workers[0].is_alive()))
            super().close()
    raw = Raw()
    buffer = io.BufferedReader(raw)
    text = Text(buffer, encoding="utf8", newline="")
    out = io.BytesIO()
    start = time.monotonic()
    assert m.serve_stream(text, out, partial_frame_timeout_s=0.08) == 1
    assert events == ["prefix", "waiting", "raw close", "read finished", ("text close", False)]
    assert time.monotonic() - start < 1.5 and text.closed and buffer.closed and raw.closed
    assert b"-32700" in out.getvalue() and b"stall_timeout" in out.getvalue()


def test_socket_waits_for_first_frame_without_changing_socket_mode() -> None:
    import io
    import json
    import socket
    import threading
    from academic_research_kernel import mcp_server as m

    for timeout in (None, 0.75):
        for delayed in (False, True):
            rx, tx = socket.socketpair()
            with rx, tx, rx.makefile("rb") as stream:
                rx.settimeout(timeout)
                def deliver():
                    tx.sendall(b'{"jsonrpc":"2.0","id":"arrived","method":"ping"}\n')
                    tx.shutdown(socket.SHUT_WR)
                timer = threading.Timer(0.035, deliver)
                if delayed:
                    timer.start()
                else:
                    deliver()
                try:
                    out = io.BytesIO()
                    assert m.serve_stream(stream, out, partial_frame_timeout_s=0.4) == 0
                    assert json.loads(out.getvalue())["id"] == "arrived"
                    assert not rx.get_inheritable() and rx.gettimeout() == timeout
                finally:
                    if delayed:
                        timer.join()


def test_lossless_text_newlines_keep_lf_framing_after_crlf_read_ahead() -> None:
    import io
    import json
    from academic_research_kernel import mcp_server as m

    body = b'{\n"jsonrpc":"2.0", "id":"queued", "method":"ping"\n}'
    wire = b"previous\r\nContent-Length: " + str(len(body)).encode() + b"\n\n" + body
    for newline in ("", None):
        with io.TextIOWrapper(io.BytesIO(wire), encoding="utf8", newline=newline) as text:
            assert text.readline() == ("previous\n" if newline is None else "previous\r\n")
            seen = text.newlines
            out = io.BytesIO()
            rc = m.serve_stream(text, out)
            assert text.newlines == seen
            reply = json.loads(out.getvalue().split(b"\r\n\r\n", 1)[1])
            if newline is None:
                assert rc == 1 and reply["error"]["code"] == -32700
            else:
                assert rc == 0 and reply["id"] == "queued"


def test_normalize_legacy_negative_basis_preserves_source_and_both_digests() -> None:
    from copy import deepcopy
    import pytest
    from academic_research_kernel.interop import normalize_historical_export
    from academic_research_kernel.state_db import ResearchStateDB as DB

    with DB(":memory:") as db:
        db.record_decision("method", "Set method")
        db.record_decision("null", "No change", entry_kind="negative_result", basis_decision_id="method")
        db.record_decision("follow", "Review", basis_decision_id="null")
        modern = db.export_decision_ledger_dict()
    old = deepcopy(modern)
    next(b for b in old["bases"] if b["basis_id"] == "null")["basis_kind"] = "decision"
    _seal_order_regression(old, False)
    original = deepcopy(old)
    with DB(":memory:") as dest:
        before = _portable_state(dest), dest._get_conn().total_changes
        with pytest.raises(ValueError, match="basis_kind"):
            dest.import_decision_ledger_dict(old)
        assert (_portable_state(dest), dest._get_conn().total_changes) == before
        result = normalize_historical_export(old)
        assert old == original and result["document"] == modern
        assert result["source_ledger_digest"] == result["previous_digest"] == old["ledger_digest"]
        assert result["ledger_digest"] == result["normalized_digest"] == modern["ledger_digest"] != old["ledger_digest"]
        assert normalize_historical_export(result["document"])["document"] == modern
        dest.import_decision_ledger_dict(result["document"])
        assert dest.export_decision_ledger_dict() == modern
        with pytest.raises(ValueError, match="digest"):
            normalize_historical_export({**old, "ledger_digest": "0" * 64})


def test_negative_basis_uses_genesis_not_display_order_and_checks_target_kind(tmp_path, monkeypatch) -> None:
    from copy import deepcopy
    import pytest
    from academic_research_kernel import mcp_server
    from academic_research_kernel.state_db import ResearchStateDB

    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "basis.db"
    with ResearchStateDB(path) as db:
        db.record_decision("method", "Set method")
        db.record_decision("null", "No change", entry_kind="negative_result", basis_decision_id="method")
        db.record_decision("after", "Stop", basis_decision_id="null")
        native = db.export_decision_ledger_dict()
        assert db.validate_decisions()["valid"]
        changes = db._get_conn().total_changes
        db.import_decision_ledger_dict(native)
        assert db._get_conn().total_changes == changes
    indep_path = tmp_path / "indep.db"
    with ResearchStateDB(indep_path) as indep_db:
        indep_db.record_decision("method", "Set method")
        indep_db.record_decision("null", "No change", entry_kind="negative_result", basis_decision_id="method")
        indep_db.record_decision("after", "Stop")
    native["decisions"].reverse()
    _seal_order_regression(native, False)
    assert mcp_server.handle_tool_call("decision_ledger_validate", {"ledger": native, "db_path": str(path)})["valid"] is True
    for field, value, valid in (("basis_id", "method", True), ("basis_id", "after", False), ("basis_kind", "negative_result", False)):
        doc = deepcopy(native)
        # Leave 'after' independent so that the future-basis case is not rejected merely as a cycle.
        doc["bases"] = [e for e in doc["bases"] if e["decision_id"] == "null"]
        doc["bases"][0][field] = value
        _seal_order_regression(doc, False)
        for opts in ({}, {"db_path": str(indep_path)}):
            result = mcp_server.handle_tool_call("decision_ledger_validate", {"ledger": doc, **opts})
            assert result["valid"] is valid, result
        if valid:
            mismatch = mcp_server.handle_tool_call("decision_ledger_validate", {"ledger": doc, "db_path": str(path)})
            assert mismatch["valid"] is False and "Decision collision on import for 'after'" in "; ".join(mismatch["errors"])
        with ResearchStateDB(":memory:") as dest:
            if valid:
                dest.import_decision_ledger_dict(doc)
                assert dest.export_decision_ledger_dict() == doc
            else:
                before = _portable_state(dest)
                with pytest.raises(ValueError, match="later basis|basis_kind"):
                    dest.import_decision_ledger_dict(doc)
                assert _portable_state(dest) == before


# --- Post-1524b92c closure regressions (slice1_stdio) ---
"""Regressions for high POSIX descriptors and deferred stdio cleanup."""

import contextlib
import io
import json
import os
import socket
import threading
import time

import pytest

from academic_research_kernel import mcp_server
from academic_research_kernel._mcp_catalog import _cancel_stream_chain


@pytest.mark.parametrize("nested,primed", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("inheritable", [False, True])
@pytest.mark.parametrize("socket_timeout", [0.0, 0.75, 25 * 86400.0])
def test_stdio_high_fd_timed_socket_keeps_mode(monkeypatch, nested, primed, inheritable, socket_timeout):
    if os.name != "posix":
        import select as _sel
        from academic_research_kernel import _mcp_catalog as _cat

        polled = []

        class _FakePoller:
            def register(self, fd, mask):
                polled.append(("register", fd, mask))

            def poll(self, timeout_ms):
                polled.append(("poll", timeout_ms))
                return [(1300, 1)]

        monkeypatch.setattr(os, "name", "posix", raising=False)
        monkeypatch.setattr(_sel, "poll", _FakePoller, raising=False)
        monkeypatch.setattr(_sel, "POLLIN", 1, raising=False)
        monkeypatch.setattr(_sel, "POLLPRI", 2, raising=False)
        monkeypatch.setattr(_sel, "select", lambda *a, **k: (_ for _ in ()).throw(ValueError("fd >= 1024")), raising=False)

        class _FakeSock:
            def gettimeout(self):
                return socket_timeout

        data, timed_out = _cat._posix_ready_read(_FakeSock(), 1300, 64, None, lambda fd, n: b"pong")
        assert (data, timed_out) == (b"pong", False)
        assert polled[0][0] == "register" and polled[0][1] == 1300
        return

    import fcntl
    import resource

    soft_limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    assert soft_limit == resource.RLIM_INFINITY or soft_limit > 1300

    packet = b'{"jsonrpc":"2.0","id":"reading","method":"ping"}\n'
    with contextlib.ExitStack() as stack:
        low, tx = socket.socketpair()
        stack.enter_context(low)
        stack.enter_context(tx)
        fd = fcntl.fcntl(low.fileno(), fcntl.F_DUPFD, 1300)
        rx = stack.enter_context(socket.socket(fileno=fd))
        os.set_inheritable(fd, inheritable)
        rx.settimeout(socket_timeout)
        stream = stack.enter_context(rx.makefile("rb", buffering=17))
        if nested:
            stream = stack.enter_context(io.BufferedReader(stream, buffer_size=9))
        if primed:
            tx.sendall(b" " + packet)
            assert stream.peek(1) and stream.read(1) == b" "

        def deliver():
            if not primed:
                tx.sendall(packet)
            tx.shutdown(socket.SHUT_WR)

        def mode():
            return os.get_inheritable(fd), rx.gettimeout(), os.get_blocking(fd)

        out = io.BytesIO()
        before = mode()
        sender = threading.Timer(0.035, deliver)
        sender.start()
        try:
            assert mcp_server.serve_stream(stream, out, partial_frame_timeout_s=0.55) == 0
            assert [json.loads(line)["id"] for line in out.getvalue().splitlines()] == ["reading"]
            assert mode() == before == (inheritable, socket_timeout, False)
        finally:
            sender.join(1)
        assert not sender.is_alive()


@pytest.mark.parametrize("ack_within_join", [True, False])
def test_stdio_outer_close_runs_once_after_worker_exit(ack_within_join):
    close_notice, ack = threading.Event(), threading.Event()
    events, workers = [], []

    class Raw(io.RawIOBase):
        def readable(self):
            return True

        def readinto(self, destination):
            workers.append(threading.current_thread())
            events.append("read-enter")
            assert close_notice.wait(2) and ack.wait(2)
            events.append("read-exit")
            return 0

        def close(self):
            if not self.closed:
                events.append("raw-close")
                super().close()
                close_notice.set()
                if ack_within_join:
                    ack.set()

    class Wrapper(io.TextIOWrapper):
        def close(self):
            events.append(f"outer-close-worker-alive={workers[0].is_alive()}")
            super().close()

    outer = Wrapper(io.BufferedReader(Raw()), encoding="utf-8", newline="")
    reader = mcp_server._RawDeadlineByteReader(outer, raw_fd=None, cancel_join_timeout_s=0.04)
    expected = ["read-enter", "raw-close", "read-exit", "outer-close-worker-alive=False"]
    try:
        start = time.perf_counter()
        assert reader.read_exact(1, 0.08) == (b"", True)
        assert time.perf_counter() - start < 0.5
        if not ack_within_join:
            assert reader.worker_still_alive and not reader.wait_worker_exit(0)
            assert events == expected[:2]
            ack.set()
        else:
            assert events == expected
        assert reader.wait_worker_exit(1)
        assert not workers[0].is_alive() and not reader._workers
        assert reader.wait_worker_exit(0)
        assert events == expected
    finally:
        ack.set()
        for worker in workers:
            worker.join(1)


def test_stdio_standalone_deadline_closes_after_late_worker_exit():
    release, finished = threading.Event(), threading.Event()
    workers, alive_at_close = [], []

    def read():
        workers.append(threading.current_thread())
        assert release.wait(2)
        return b""

    def finish():
        alive_at_close.append(workers[0].is_alive())
        finished.set()

    try:
        assert mcp_server._call_with_deadline(
            read, 0.06, cancel_fn=lambda: finish, cancel_join_timeout_s=0.03,
        ) == (None, True)
        assert workers[0].is_alive() and not finished.is_set()
        release.set()
        assert finished.wait(1)
        assert alive_at_close == [False]
    finally:
        release.set()
        for worker in workers:
            worker.join(1)


def test_stdio_idle_close_delegates_from_the_outer_wrapper():
    events = []

    class Raw(io.RawIOBase):
        def readable(self):
            return True

        def close(self):
            events.append("raw")
            super().close()

    class Buffer(io.BufferedReader):
        def close(self):
            events.append("buffer")
            super().close()

    class Text(io.TextIOWrapper):
        def close(self):
            events.append("text")
            super().close()

    outer = Text(Buffer(Raw()), encoding="utf-8", newline="")
    assert _cancel_stream_chain(outer) is None
    assert outer.closed and events == ["text", "buffer", "raw"]


# --- Post-1524b92c closure regressions (slice2_academic) ---
"""Academic ReceiptRefs use typed physical editions, not unrelated claim quotes."""

import pytest

from academic_research_kernel import mcp_server
from academic_research_kernel._stdlib import canonical_json, sha256_hex
from academic_research_kernel.state_db import ResearchStateDB, canonical_evidence_claim_digest


@pytest.fixture
def slice2_receipt_editions():
    claim = {
        "claim": "The catalogue lists the study title.",
        "evidence_type": "metadata",
        "source": "Catalogue",
        "locator": "title",
        "support_status": "supported",
    }
    return tuple(
        {
            "schema_version": "1.0",
            "query": "Check the study title.",
            "identifiers": {},
            "sources": [{"source": "Catalogue", "queried_at": "2026-09-16T12:00:00Z", "status": "ok"}],
            "claims": [claim],
            "generated_at": generated_at,
        }
        for generated_at in ("2026-09-16T12:00:15Z", "2026-09-17T12:00:15Z")
    )


def _slice2_bytes(doc):
    return canonical_json(doc).encode("utf-8")


def _slice2_doc(format_key, receipt, edition, *, sequence=1):
    artifact_id = f"catalogue-{edition}"
    claim = canonical_evidence_claim_digest(receipt["claims"][0])
    sha = sha256_hex(_slice2_bytes(receipt))
    ref = {"kind": "academic_evidence", "schema_version": "1.0", "claim_digest": claim, "payload_sha256": sha}
    with ResearchStateDB(":memory:") as origin:
        if format_key == "ceg":
            origin.register_artifact(artifact_id, "evidence_receipt", receipt)
            origin.add_claim("title", "Check the study title", evidence=[(artifact_id, "supports", "title")])
            doc = origin.export_ceg_dict()
            doc["evidence_anchors"][0]["receipt_ref"] = ref
            id_key, digest_key, prefix = "graph_id", "graph_digest", "ceg"
        else:
            origin.record_decision(f"retain-{edition}", "Retain the study")
            doc = origin.export_decision_ledger_dict()
            doc["state_events"][0].update(receipt_ref=ref, sequence=sequence)
            doc["verification_manifest"] = {claim: sha}
            doc["verification_digest"] = sha256_hex(_slice2_bytes(doc["verification_manifest"]))
            id_key, digest_key, prefix = "ledger_id", "ledger_digest", "dl"
    body = {key: value for key, value in doc.items() if key not in (id_key, digest_key)}
    doc[digest_key] = sha256_hex(_slice2_bytes(body))
    doc[id_key] = f"{prefix}-{doc[digest_key][:16]}"
    return doc


def _slice2_validate(key, db_path, doc=None):
    args = {key: doc} if doc is not None else {}
    if db_path is not None:
        args["db_path"] = str(db_path)
    tool = "claim_evidence_validate" if key == "ceg" else "decision_ledger_validate"
    return mcp_server.handle_tool_call(tool, args)


def _slice2_import(db, key, doc):
    load = db.import_ceg_dict if key == "ceg" else db.import_decision_ledger_dict
    load(doc)


def _slice2_check_round_trip(db, db_path, docs, order):
    for key in order:
        preflight = _slice2_validate(key, db_path, docs[key])
        assert preflight["valid"], preflight["errors"]
        _slice2_import(db, key, docs[key])


def _slice2_recheck(db_path, docs):
    with ResearchStateDB(db_path, readonly=True) as reopened:
        exports = {"ceg": reopened.export_ceg_dict(), "ledger": reopened.export_decision_ledger_dict()}
    for key, doc in exports.items():
        assert _slice2_bytes(doc) == _slice2_bytes(docs[key])
        for supplied in (None, doc):
            verdict = _slice2_validate(key, db_path, supplied)
            assert verdict["valid"], verdict["errors"]


@pytest.mark.parametrize("order", [("ceg", "ledger"), ("ledger", "ceg")])
@pytest.mark.parametrize("ceg_edition,ledger_edition", [(0, 0), (1, 1), (0, 1), (1, 0)])
def test_v320_slice2_two_physical_editions_round_trip(
    tmp_path, monkeypatch, slice2_receipt_editions, order, ceg_edition, ledger_edition
):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "both.sqlite"
    docs = {
        "ceg": _slice2_doc("ceg", slice2_receipt_editions[ceg_edition], ceg_edition),
        "ledger": _slice2_doc("ledger", slice2_receipt_editions[ledger_edition], ledger_edition),
    }
    with ResearchStateDB(path) as db:
        for edition, receipt in enumerate(slice2_receipt_editions):
            db.register_artifact(f"catalogue-{edition}", "evidence_receipt", receipt)
        _slice2_check_round_trip(db, path, docs, order)
    _slice2_recheck(path, docs)


@pytest.mark.parametrize("order", [("ceg", "ledger"), ("ledger", "ceg")])
@pytest.mark.parametrize("kind", ["source", "data_snapshot"])
def test_v320_slice2_ordinary_claim_quote_does_not_create_conflict(
    tmp_path, monkeypatch, slice2_receipt_editions, order, kind
):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "quotation.sqlite"
    receipt = slice2_receipt_editions[0]
    docs = {key: _slice2_doc(key, receipt, 0) for key in ("ceg", "ledger")}
    with ResearchStateDB(path) as db:
        db.register_artifact("reading-list", kind, {"catalogue": "reading list", "claims": receipt["claims"]})
        _slice2_check_round_trip(db, path, docs, order)
    _slice2_recheck(path, docs)


def _slice2_assert_atomic_rejection(db, path, key, doc):
    assert _slice2_validate(key, None, doc)["valid"]
    before = db.snapshot_digest(), db._get_conn().total_changes
    verdict = _slice2_validate(key, path, doc)
    assert not verdict["valid"] and any("academic_evidence" in error for error in verdict["errors"]), verdict
    with pytest.raises(ValueError, match="academic_evidence|verification_manifest"):
        _slice2_import(db, key, doc)
    assert (db.snapshot_digest(), db._get_conn().total_changes) == before


@pytest.mark.parametrize("kind", ["source", "data_snapshot"])
@pytest.mark.parametrize("key", ["ceg", "ledger"])
def test_v320_slice2_explicit_academic_ref_rejects_wrong_registered_kind(
    tmp_path, monkeypatch, slice2_receipt_editions, key, kind
):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "wrong-kind.sqlite"
    receipt = slice2_receipt_editions[0]
    doc = _slice2_doc(key, receipt, 0)
    with ResearchStateDB(path) as db:
        # The bytes match the ReceiptRef; only the registered kind is wrong.
        db.register_artifact("reading-list", kind, receipt)
        _slice2_assert_atomic_rejection(db, path, key, doc)


@pytest.mark.parametrize("physical", [False, True])
def test_v320_slice2_ledger_manifest_conflict_still_rejects_other_ledger(
    tmp_path, monkeypatch, slice2_receipt_editions, physical
):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "manifest.sqlite"
    first, second = slice2_receipt_editions
    baseline = _slice2_doc("ledger", first, 0)
    # Independent decision and sequence: only the academic manifest conflicts.
    other = _slice2_doc("ledger", second, 1, sequence=2)
    with ResearchStateDB(path) as db:
        if physical:
            db.register_artifact("catalogue-0", "evidence_receipt", first)
            db.register_artifact("catalogue-1", "evidence_receipt", second)
        db.import_decision_ledger_dict(baseline)
        _slice2_assert_atomic_rejection(db, path, "ledger", other)
        if not physical:
            _slice2_assert_atomic_rejection(db, path, "ceg", _slice2_doc("ceg", second, 1))
        assert _slice2_bytes(db.export_decision_ledger_dict()) == _slice2_bytes(baseline)
    assert _slice2_validate("ledger", path)["valid"]


# --- Post-1524b92c closure regressions (slice3_timeline) ---
"""Shared decision-history checks agree before any ledger rows are written."""
import json
from copy import deepcopy

import pytest

from academic_research_kernel._state_validators import assess_decision_ledger_verification
from academic_research_kernel._stdlib import canonical_json, sha256_hex
from academic_research_kernel.mcp_server import handle_tool_call
from academic_research_kernel.state_db import ResearchStateDB


_HISTORY_COLLISION = "Decision collision on import for 'panel': differs from existing DB history"


def _seal(doc):
    doc["verification_digest"] = sha256_hex(canonical_json(doc["verification_manifest"]))
    digest = sha256_hex(canonical_json({k: v for k, v in doc.items() if k not in ("ledger_id", "ledger_digest")}))
    doc["ledger_digest"] = digest
    doc["ledger_id"] = f"dl-{digest[:16]}"
    return doc


def _batch(decision, rationale, *, appendix=False):
    with ResearchStateDB(":memory:") as db:
        db.record_decision(decision, "Field review")
        db.correct_decision_outcome(decision, "positive", rationale)
        if appendix:
            db.record_decision("appendix", "Add an appendix to the survey")
        return db.export_decision_ledger_dict()


def _sequences(doc, event, correction):
    doc = deepcopy(doc)
    doc["state_events"][0]["sequence"] = event
    doc["corrections"][0]["sequence"] = correction
    return _seal(doc)


def _cases():
    left = _sequences(_batch("panel", "Verified against field notes"), 3, 4)
    right = _batch("archive", "Checked against the catalogue")
    other = _sequences(_batch("panel", "Confirmed by a second observer"), 3, 4)
    chronology = {
        group: f"Decision collision: merging {group} would produce non-monotonic or duplicate sequences"
        for group in ("state_events", "corrections")
    }
    for name, event, correction, groups in (
        ("duplicate sequences", 3, 4, ("state_events", "corrections")),
        ("disjoint earlier sequences merge chronologically", 1, 1, ()),
        ("only event overlaps", 3, 7, ("state_events",)),
        ("only correction overlaps", 6, 4, ("corrections",)),
        ("ascending", 6, 7, ()),
    ):
        yield pytest.param(left, _sequences(right, event, correction), [chronology[g] for g in groups], id=name)
    yield pytest.param(left, left, [], id="equal replay")
    yield pytest.param(left, other, [_HISTORY_COLLISION], id="native rationales forward")
    yield pytest.param(other, left, [_HISTORY_COLLISION], id="native rationales reverse")
    for group, key, prefix in (("state_events", "event_id", "evt-"), ("corrections", "correction_id", "corr-")):
        foreign = _sequences(right, 6, 7)
        foreign[group][0][key] = left[group][0][key]
        error = f"Decision collision: merging {group} would duplicate a stored {key}"
        yield pytest.param(left, _seal(foreign), [error], id=f"same {key} on new decision")
        revised = deepcopy(left)
        revised[group][0][key] = prefix + sha256_hex(canonical_json({"catalogue": group}))[:32]
        _seal(revised)
        yield pytest.param(left, revised, [_HISTORY_COLLISION], id=f"revised {key} forward")
        yield pytest.param(revised, left, [_HISTORY_COLLISION], id=f"revised {key} reverse")
    yield pytest.param(_batch("panel", "Field team checked"), _batch("panel", "Archive team checked"),
                       [_HISTORY_COLLISION], id="two unedited native documents")
    original = _batch("panel", "Original survey team")
    mixed = _batch("panel", "Revised survey team", appendix=True)
    for order in (("appendix", "panel"), ("panel", "appendix")):
        incoming = deepcopy(mixed)
        incoming["decisions"].sort(key=lambda d: order.index(d["id"]))
        yield pytest.param(original, _seal(incoming), [_HISTORY_COLLISION], id=f"shared correction; {order[0]} displayed first")


def _state(db):
    return db.snapshot_digest(), tuple(db._get_conn().iterdump())


@pytest.mark.parametrize("existing,incoming,expected_errors", list(_cases()))
def test_v320_timeline_merge_preflight_parity(tmp_path, monkeypatch, existing, incoming, expected_errors):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    with ResearchStateDB(":memory:") as fresh:
        fresh.import_decision_ledger_dict(incoming)
        assert fresh.export_decision_ledger_dict() == incoming
        assert fresh.validate_decisions()["valid"]

    path = str(tmp_path / "ledger.sqlite")
    with ResearchStateDB(path) as db:
        db.import_decision_ledger_dict(existing)
        before = _state(db)
        authority = json.loads(json.dumps(db.extract_authoritative_artifacts()))
        errors, _ = assess_decision_ledger_verification(incoming, authoritative_artifacts=authority)
        mcp = handle_tool_call("decision_ledger_validate", {"ledger": incoming, "db_path": path})
        conn = db._get_conn()
        changes = conn.total_changes
        if expected_errors:
            with pytest.raises(ValueError) as rejected:
                db.import_decision_ledger_dict(incoming)
            assert (conn.total_changes - changes, _state(db)) == (0, before)
            assert db.export_decision_ledger_dict() == existing
            assert str(rejected.value) == "; ".join(errors)
        else:
            db.import_decision_ledger_dict(incoming)
            before_replay = _state(db)
            db.import_decision_ledger_dict(incoming)
            assert _state(db) == before_replay
        assert errors == mcp["errors"] == expected_errors
        assert mcp["valid"] is (not expected_errors)
        assert db.validate_decisions()["valid"]


@pytest.mark.parametrize("group,field,value,expected", [
    ("decisions", "locator", "Index B", _HISTORY_COLLISION),
    ("decisions", "metadata", {"initial_verdict": "inconclusive", "verdict": "inconclusive", "reviewer": "B"}, _HISTORY_COLLISION),
    ("bases", "metadata", {"reviewer": "B"}, _HISTORY_COLLISION),
    ("state_events", "metadata", {"reviewer": "B"}, _HISTORY_COLLISION),
    ("forks", "metadata", {"reviewer": "B"}, "Decision fork collision on import: differs from existing DB history"),
    ("uncertainties", "reason", "A different note", "Decision Ledger uncertainty collision on import: differs from existing DB history"),
    ("uncertainties", "subject_id", "appendix", "Decision Ledger uncertainty collision on import: differs from existing DB history"),
])
def test_v320_timeline_profile_collisions_precede_artifact_writes(tmp_path, monkeypatch, group, field, value, expected):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    with ResearchStateDB(":memory:") as source:
        source.record_decision("parent", "Prior decision")
        source.record_decision("panel", "Field review", basis_decision_id="parent")
        existing = source.export_decision_ledger_dict()
        source.register_artifact("independent", "source", {"observed": True})
        source.record_decision("appendix", "Separate review", artifact_id="independent")
        incoming = source.export_decision_ledger_dict()
    for doc in (existing, incoming):
        doc["forks"] = [{"decision_id": "panel", "alternative_id": "parent", "relation": "deferred"}]
        doc["uncertainties"] = [{"item_id": "unc-1234567890abcdef", "subject_id": "panel",
                                 "kind": "generic_uncertainty", "reason": "Review later", "needs_human": True}]
        _seal(doc)
    row = next(d for d in incoming[group] if d.get("id", d.get("decision_id", "panel")) == "panel")
    row[field] = value
    _seal(incoming)
    assert not assess_decision_ledger_verification(incoming)[0]

    path = str(tmp_path / "ledger.sqlite")
    with ResearchStateDB(path) as db:
        db.import_decision_ledger_dict(existing)
        conn = db._get_conn()
        before, changes = _state(db), conn.total_changes
        with pytest.raises(ValueError) as rejected:
            db.import_decision_ledger_dict(incoming)
        assert (conn.total_changes - changes, _state(db)) == (0, before)
        errors, _ = assess_decision_ledger_verification(incoming, authoritative_artifacts=db.extract_authoritative_artifacts())
        mcp = handle_tool_call("decision_ledger_validate", {"ledger": incoming, "db_path": path})
        assert errors == mcp["errors"] and errors[0] == expected
        assert str(rejected.value) == "; ".join(errors)
        assert db.validate_decisions()["valid"]


def test_v320_timeline_basis_removal_is_not_a_display_reorder(tmp_path, monkeypatch):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = str(tmp_path / "ledger.sqlite")
    with ResearchStateDB(path) as db:
        db.record_decision("method", "Set method")
        db.record_decision("null", "No change", entry_kind="negative_result", basis_decision_id="method")
        db.record_decision("after", "Stop", basis_decision_id="null")
        reorder = db.export_decision_ledger_dict()
        reorder["decisions"].reverse()
        _seal(reorder)
        assert handle_tool_call("decision_ledger_validate", {"ledger": reorder, "db_path": path})["valid"]
        db.import_decision_ledger_dict(reorder)
        assert db.export_decision_ledger_dict() == reorder

        changed = deepcopy(reorder)
        changed["bases"] = [edge for edge in changed["bases"] if edge["decision_id"] != "after"]
        _seal(changed)
        assert not assess_decision_ledger_verification(changed)[0]
        result = handle_tool_call("decision_ledger_validate", {"ledger": changed, "db_path": path})
        error = "Decision collision on import for 'after': differs from existing DB history"
        assert result["errors"] == [error]
        before, changes = _state(db), db._get_conn().total_changes
        with pytest.raises(ValueError) as rejected:
            db.import_decision_ledger_dict(changed)
        assert str(rejected.value) == error
        assert (db._get_conn().total_changes - changes, _state(db)) == (0, before)


def test_v320_timeline_uncertainty_id_collision_with_no_shared_decisions(tmp_path, monkeypatch):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    existing = _batch("panel", "Prior notes")
    incoming = _sequences(_batch("archive", "Independent notes"), 3, 4)
    uid = "unc-1234567890abcdef"
    for doc, subject in ((existing, "panel"), (incoming, "archive")):
        doc["uncertainties"] = [{"item_id": uid, "subject_id": subject, "kind": "generic_uncertainty",
                                 "reason": "Review later", "needs_human": True}]
        _seal(doc)

    path = str(tmp_path / "ledger.sqlite")
    with ResearchStateDB(path) as db:
        db.import_decision_ledger_dict(existing)
        expected = f"Decision Ledger uncertainty collision on import for {uid!r}"
        assert assess_decision_ledger_verification(incoming, authoritative_artifacts=db.extract_authoritative_artifacts())[0] == [expected]
        assert handle_tool_call("decision_ledger_validate", {"ledger": incoming, "db_path": path})["errors"] == [expected]
        before, changes = _state(db), db._get_conn().total_changes
        with pytest.raises(ValueError) as rejected:
            db.import_decision_ledger_dict(incoming)
        assert str(rejected.value) == expected
        assert (db._get_conn().total_changes - changes, _state(db)) == (0, before)


@pytest.mark.parametrize("placement", ["linked_anchor", "orphan_anchor", "support_edge"])
def test_ledger_pin_preserves_persisted_graph_receipt(tmp_path, monkeypatch, slice2_receipt_editions, placement):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    first, second = slice2_receipt_editions
    graph = _slice2_doc("ceg", first, 0)
    anchor = graph["evidence_anchors"][0]
    if placement == "support_edge":
        graph["support_edges"][0]["receipt_ref"] = anchor.pop("receipt_ref")
    if placement == "orphan_anchor":
        graph["evidence_anchors"].append({
            "id": "orphan-reading", "anchor_type": "direct_observation", "receipt_ref": anchor.pop("receipt_ref"),
        })
    _seal_order_regression(graph, True)
    ledger = _slice2_doc("ledger", second, 1)
    path = tmp_path / "graph.sqlite"
    with ResearchStateDB(path) as db:
        db.import_ceg_dict(graph)
    with ResearchStateDB(path) as db:
        _slice2_assert_atomic_rejection(db, path, "ledger", ledger)
    with ResearchStateDB(path, readonly=True) as db:
        assert db.export_ceg_dict() == graph
        assert _slice2_validate("ceg", path)["valid"]


@pytest.mark.parametrize("default_first", [True, False])
def test_effective_uncertainty_id_collision_is_atomic(tmp_path, monkeypatch, default_first):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    with ResearchStateDB(":memory:") as db:
        db.record_decision("north", "Retain northern readings", action="commit")
        north = db.export_decision_ledger_dict()
    with ResearchStateDB(":memory:") as db:
        db.record_decision("south", "Review southern readings")
        south = db.export_decision_ledger_dict()
    other = {**north["uncertainties"][0], "subject_id": "south", "reason": "Check southern sample"}
    south["uncertainties"] = [other]
    first, second = (north, south) if default_first else (south, north)
    for sequence, ledger in enumerate((first, second), 1):
        ledger["state_events"][0]["sequence"] = sequence
        _seal(ledger)
    path = tmp_path / "uncertainties.sqlite"
    with ResearchStateDB(path) as db:
        db.import_decision_ledger_dict(first)
        before = _portable_state(db), db._get_conn().total_changes
        result = _slice2_validate("ledger", path, second)
        assert not result["valid"]
        with pytest.raises(ValueError, match="uncertainty collision") as error:
            db.import_decision_ledger_dict(second)
        assert str(error.value) == "; ".join(result["errors"])
        assert (_portable_state(db), db._get_conn().total_changes) == before
    with ResearchStateDB(path, readonly=True) as db:
        assert db.export_decision_ledger_dict() == first


@pytest.mark.parametrize("rationale", ["two  spaces", "line one\nline two", "cafe\u0301", "  keep margins  ", "\t\n"])
@pytest.mark.parametrize("metadata", [{}, {"verdict_override": None}, {"site": "B", "verdict_override": None}])
def test_authored_correction_and_event_replay(tmp_path, monkeypatch, rationale, metadata):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    ledger = _batch("sample", "Original observation")
    correction = ledger["corrections"][0]
    correction["rationale"] = rationale
    correction["outcome_digest"] = sha256_hex(canonical_json(["sample", correction["verdict"], rationale, None]))
    ledger["state_events"][0]["metadata"] = metadata
    _seal(ledger)
    path = tmp_path / "authored.sqlite"
    with ResearchStateDB(path) as db:
        db.import_decision_ledger_dict(ledger)
    with ResearchStateDB(path) as db:
        assert _slice2_validate("ledger", path)["valid"]
        assert db.export_decision_ledger_dict() == ledger
        before = _portable_state(db), db._get_conn().total_changes
        db.import_decision_ledger_dict(ledger)
        assert (_portable_state(db), db._get_conn().total_changes) == before


def test_v3_ledger_id_matches_the_digest_before_import(tmp_path, monkeypatch):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "identity.sqlite"
    ledger = _batch("sample", "Observation")
    ledger["ledger_id"] = "dl-0000000000000000"
    assert ledger["ledger_id"] != "dl-" + ledger["ledger_digest"][:16]
    errors, _ = assess_decision_ledger_verification(ledger)
    assert any("ledger_id mismatch" in e for e in errors)
    with ResearchStateDB(path) as db:
        assert _slice2_validate("ledger", path, ledger)["errors"] == errors
        before = _portable_state(db), db._get_conn().total_changes
        with pytest.raises(ValueError, match="ledger_id mismatch"):
            db.import_decision_ledger_dict(ledger)
        assert (_portable_state(db), db._get_conn().total_changes) == before


def test_long_poll_recomputes_the_remaining_frame_budget(monkeypatch):
    import select
    from academic_research_kernel._mcp_catalog import _read_when_ready

    clock = [0.0]
    waits = []
    max_ms = (1 << 31) - 1

    class Poller:
        def register(self, fd, mask):
            assert fd == 23

        def poll(self, ms):
            waits.append(ms)
            if len(waits) == 1:
                clock[0] += ms / 1000
                return []
            return [(23, 1)]

    with monkeypatch.context() as patch:
        patch.setattr(os, "name", "posix")
        patch.setattr(select, "poll", Poller, raising=False)
        patch.setattr(select, "POLLIN", 1, raising=False)
        patch.setattr(select, "POLLPRI", 2, raising=False)
        patch.setattr(time, "monotonic", lambda: clock[0])
        assert _read_when_ready(23, 1, max_ms / 1000 + 3, lambda fd, size: b"x") == (b"x", False)
    assert waits == [max_ms, 3000]


def test_socket_select_path_distinguishes_would_block_and_eof(monkeypatch):
    from academic_research_kernel._mcp_catalog import _windows_socket_reader

    rx, tx = socket.socketpair()
    with rx, tx, rx.makefile("rb", buffering=0) as stream, monkeypatch.context() as patch:
        rx.setblocking(False)
        patch.setattr(os, "name", "nt")
        pull = _windows_socket_reader(stream)
        # Simulate readiness followed by a normal short-lived would-block on a socket.
        actual_read = stream.read
        reads = []

        def read(size):
            reads.append(size)
            return None if len(reads) == 1 else actual_read(size)

        patch.setattr(stream, "read", read)
        tx.sendall(b"x")
        assert pull(1, None) == (b"x", False)
        assert pull(1, 0.01) == (b"", True)
        tx.shutdown(socket.SHUT_WR)
        assert pull(1, None) == (b"", False)
        assert rx.gettimeout() == 0.0 and len(reads) == 3


def test_deferred_close_leaves_the_callers_wait_budget_intact():
    finish_started, release_finish, finished = threading.Event(), threading.Event(), threading.Event()
    release_read = threading.Event()
    workers, observations = [], []
    caller = threading.current_thread()

    class Raw(io.RawIOBase):
        def readable(self):
            return True

        def readinto(self, dest):
            workers.append(threading.current_thread())
            release_read.wait(2)
            return 0

        def close(self):
            release_read.set()
            super().close()

    class Outer(io.TextIOWrapper):
        def close(self):
            observations.append((workers[0].is_alive(), caller is threading.current_thread(),
                                 reader.worker_still_alive, reader.wait_worker_exit(0.1)))
            finish_started.set()
            release_finish.wait(1)
            super().close()
            finished.set()

    stream = Outer(io.BufferedReader(Raw()), encoding="utf-8")
    reader = mcp_server._RawDeadlineByteReader(stream, raw_fd=None, cancel_join_timeout_s=0.04)
    try:
        start = time.perf_counter()
        assert reader.read_exact(1, 0.05) == (b"", True)
        assert time.perf_counter() - start < 0.65
        assert finish_started.wait(1) and not finished.is_set()
        assert reader.read_exact(1, 0.05) == (b"", True) and len(workers) == 1
        assert observations == [(False, False, False, True)]
    finally:
        release_read.set()
        release_finish.set()
    assert finished.wait(1) and reader.wait_worker_exit(1)
    assert not reader._workers and len(observations) == 1


@pytest.mark.parametrize("register_prior", [True, False])
def test_all_previously_cited_editions_need_physical_backing(tmp_path, monkeypatch, slice2_receipt_editions, register_prior):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    first, second = slice2_receipt_editions
    graph = _slice2_doc("ceg", first, 0)
    ledger = _slice2_doc("ledger", second, 1)
    path = tmp_path / "editions.sqlite"
    with ResearchStateDB(path) as db:
        db.import_ceg_dict(graph)
        # The placeholder and the physical catalog entries may have different IDs.
        db.register_artifact("physical-incoming", "evidence_receipt", second)
        if register_prior:
            db.register_artifact("physical-prior", "evidence_receipt", first)
            db.import_decision_ledger_dict(ledger)
        else:
            _slice2_assert_atomic_rejection(db, path, "ledger", ledger)
    if register_prior:
        _slice2_recheck(path, {"ceg": graph, "ledger": ledger})


@pytest.mark.parametrize("rationale", ["   ", "\x00text"])
def test_unstorable_correction_is_rejected_before_writes(rationale):
    ledger = _batch("sample", "Observation")
    correction = ledger["corrections"][0]
    correction["rationale"] = rationale
    correction["outcome_digest"] = sha256_hex(canonical_json(["sample", correction["verdict"], rationale, None]))
    _seal(ledger)
    with ResearchStateDB(":memory:") as db:
        errors, _ = assess_decision_ledger_verification(ledger)
        assert any("rationale" in error for error in errors)
        before = _portable_state(db), db._get_conn().total_changes
        with pytest.raises(ValueError, match="rationale"):
            db.import_decision_ledger_dict(ledger)
        assert (_portable_state(db), db._get_conn().total_changes) == before


def test_ceg_cross_graph_anchor_claim_spelling_and_uncertainty_preflight_parity(tmp_path, monkeypatch):
    """Symmetric, zero-write preflight and import parity across anchor, claim, spelling, and review-item collisions."""
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))

    def _seal_ceg(doc):
        body = {k: v for k, v in doc.items() if k not in ("graph_id", "graph_digest")}
        digest = sha256_hex(canonical_json(body))
        doc["graph_digest"] = digest
        doc["graph_id"] = f"ceg-{digest[:16]}"
        return doc

    def _make_ceg(tag, *, claim_id=None, text=None, anchor_id=None, unresolved=False):
        with ResearchStateDB(":memory:") as mem:
            if unresolved:
                mem.add_claim(claim_id or tag, text or f"Check {tag} observation", status="unresolved")
            else:
                mem.register_artifact(f"source-{tag}", "source", {"section": tag})
                mem.add_claim(
                    claim_id or tag,
                    text or f"Description of {tag}",
                    evidence=[(f"source-{tag}", "supports", "Table 1")],
                )
            out = mem.export_ceg_dict()
        if anchor_id is not None:
            old_id = out["evidence_anchors"][0]["id"]
            out["evidence_anchors"][0]["id"] = anchor_id
            for edge in out["support_edges"]:
                if edge["evidence_id"] == old_id:
                    edge["evidence_id"] = anchor_id
            _seal_ceg(out)
        return out

    # 1. Distinct sources reusing the same custom anchor_id must fail pre-write in both orders
    g_north_plate = _make_ceg("north", anchor_id="plate-a")
    g_south_plate = _make_ceg("south", anchor_id="plate-a")
    for idx, (first, second) in enumerate(((g_north_plate, g_south_plate), (g_south_plate, g_north_plate))):
        p = tmp_path / f"anchor-col-{idx}.sqlite3"
        with ResearchStateDB(p) as db:
            db.import_ceg_dict(first)
            before = _state(db)
            changes = db._get_conn().total_changes
            pre = handle_tool_call("claim_evidence_validate", {"ceg": second, "db_path": str(p)})
            assert not pre["valid"] and any("Anchor collision" in e for e in pre["errors"])
            with pytest.raises(ValueError, match="Anchor collision"):
                db.import_ceg_dict(second)
            assert (db._get_conn().total_changes - changes, _state(db)) == (0, before)

    # 2. Auto-generated vs curated CEG review item sharing item_id must fail pre-write in both orders
    g_left_u = _make_ceg("left", unresolved=True)
    g_right_u = _make_ceg("right", unresolved=True)
    g_right_u["uncertainties"][0] = {
        **g_right_u["uncertainties"][0],
        "item_id": g_left_u["uncertainties"][0]["item_id"],
        "reason": "Curated review note for right",
    }
    _seal_ceg(g_right_u)
    for idx, (first, second) in enumerate(((g_left_u, g_right_u), (g_right_u, g_left_u))):
        p = tmp_path / f"unc-col-{idx}.sqlite3"
        with ResearchStateDB(p) as db:
            db.import_ceg_dict(first)
            before = _state(db)
            changes = db._get_conn().total_changes
            pre = handle_tool_call("claim_evidence_validate", {"ceg": second, "db_path": str(p)})
            assert not pre["valid"] and any("CEG uncertainty collision" in e for e in pre["errors"])
            with pytest.raises(ValueError, match="CEG uncertainty collision"):
                db.import_ceg_dict(second)
            assert (db._get_conn().total_changes - changes, _state(db)) == (0, before)

    # 3. Conflicting claim statement/source and single-vs-double-space imported spellings fail pre-write in both orders
    g_c1 = _make_ceg("north", claim_id="sample", text="North reading")
    g_c2 = _make_ceg("south", claim_id="sample", text="South reading")
    g_sp1 = _make_ceg("north")
    g_sp2 = deepcopy(g_sp1)
    g_sp2["claims"][0]["text"] = "Description  of north"
    _seal_ceg(g_sp2)
    for tag_name, left_g, right_g in (("claim-src", g_c1, g_c2), ("claim-space", g_sp1, g_sp2)):
        for idx, (first, second) in enumerate(((left_g, right_g), (right_g, left_g))):
            p = tmp_path / f"{tag_name}-{idx}.sqlite3"
            with ResearchStateDB(p) as db:
                db.import_ceg_dict(first)
                before = _state(db)
                changes = db._get_conn().total_changes
                pre = handle_tool_call("claim_evidence_validate", {"ceg": second, "db_path": str(p)})
                assert not pre["valid"] and any("Claim collision" in e for e in pre["errors"])
                with pytest.raises(ValueError, match="Claim collision"):
                    db.import_ceg_dict(second)
                assert (db._get_conn().total_changes - changes, _state(db)) == (0, before)

    # 4. Imported Decision Ledger single-vs-double-space title collision is order-independent,
    #    and disjoint fixed event sequences merge symmetrically into chronological order
    with ResearchStateDB(":memory:") as d1:
        d1.record_decision("revision", "Retain section")
        dl1 = d1.export_decision_ledger_dict()
    dl2 = deepcopy(dl1)
    dl2["decisions"][0]["title"] = "Retain  section"
    _seal(dl2)
    for idx, (first, second) in enumerate(((dl1, dl2), (dl2, dl1))):
        p = tmp_path / f"dl-space-{idx}.sqlite3"
        with ResearchStateDB(p) as db:
            db.import_decision_ledger_dict(first)
            before = _state(db)
            changes = db._get_conn().total_changes
            pre = handle_tool_call("decision_ledger_validate", {"ledger": second, "db_path": str(p)})
            assert not pre["valid"] and any("Decision collision" in e for e in pre["errors"])
            with pytest.raises(ValueError, match="Decision collision"):
                db.import_decision_ledger_dict(second)
            assert (db._get_conn().total_changes - changes, _state(db)) == (0, before)

    with ResearchStateDB(":memory:") as d_sec:
        d_sec.record_decision("second", "Second review")
        dl_sec = d_sec.export_decision_ledger_dict()
    dl_sec["state_events"][0]["sequence"] = 2
    _seal(dl_sec)
    merged_events_by_order = []
    for idx, (first, second) in enumerate(((dl1, dl_sec), (dl_sec, dl1))):
        p = tmp_path / f"dl-chrono-{idx}.sqlite3"
        with ResearchStateDB(p) as db:
            db.import_decision_ledger_dict(first)
            pre = handle_tool_call("decision_ledger_validate", {"ledger": second, "db_path": str(p)})
            assert pre["valid"], pre["errors"]
            db.import_decision_ledger_dict(second)
            assert db.validate_decisions()["valid"]
            exported = db.export_decision_ledger_dict()
            merged_events_by_order.append(exported["state_events"])
    assert [e["sequence"] for e in merged_events_by_order[0]] == [1, 2]
    assert merged_events_by_order[0] == merged_events_by_order[1]


def test_stdio_truncated_lsp_returns_exit_code_1_and_nonblocking_pipe_polls_cleanly():
    """Truncated LSP header/body exits 1 after -32700, and idle nonblocking pipes never raise BlockingIOError."""
    for cut in (b"Content-Length: 68", b"Content-Length: 68\r\n", b"Content-Length: 68\r\n\r\n{"):
        sink = io.BytesIO()
        rc = mcp_server.serve_stream(io.BytesIO(cut), sink)
        assert rc == 1
        _, _, body = sink.getvalue().partition(b"\r\n\r\n")
        assert json.loads(body)["error"]["code"] == -32700

    def _set_pipe_nonblocking(fd: int) -> None:
        if hasattr(os, "set_blocking"):
            os.set_blocking(fd, False)
            return
        if os.name == "nt":
            import ctypes
            import msvcrt

            h = msvcrt.get_osfhandle(fd)
            mode = ctypes.c_uint32(0x00000001)  # PIPE_NOWAIT
            ok = ctypes.WinDLL("kernel32", use_last_error=True).SetNamedPipeHandleState(
                ctypes.c_void_p(h), ctypes.byref(mode), None, None
            )
            assert ok

    payload = b'{"jsonrpc":"2.0","id":99,"method":"ping"}'
    frame = b"Content-Length: " + str(len(payload)).encode("ascii") + b"\r\n\r\n" + payload
    for kind in ("raw", "buffered", "text"):
        r_fd, w_fd = os.pipe()
        _set_pipe_nonblocking(r_fd)
        raw = os.fdopen(r_fd, "rb", buffering=0)
        stream = (
            raw
            if kind == "raw"
            else io.BufferedReader(raw)
            if kind == "buffered"
            else io.TextIOWrapper(io.BufferedReader(raw), encoding="utf-8", newline="")
        )
        out = io.BytesIO()
        ret, errs = [], []

        def _worker():
            try:
                ret.append(mcp_server.serve_stream(stream, out, partial_frame_timeout_s=25 * 86400))
            except Exception as exc:  # pragma: no cover
                errs.append(exc)

        th = threading.Thread(target=_worker, daemon=True)
        th.start()
        try:
            time.sleep(0.08)
            assert th.is_alive() and out.getvalue() == b""
            os.write(w_fd, frame[:5])
            time.sleep(0.01)
            os.write(w_fd, frame[5:])
            os.close(w_fd)
            w_fd = -1
            th.join(3.0)
            assert not errs and ret == [0]
            if hasattr(os, "get_blocking"):
                assert os.get_blocking(r_fd) is False
            _, _, resp_b = out.getvalue().partition(b"\r\n\r\n")
            assert json.loads(resp_b) == {"jsonrpc": "2.0", "id": 99, "result": {}}
        finally:
            if w_fd >= 0:
                os.close(w_fd)
            if not th.is_alive():
                stream.close()


def test_openreview_position_agreement_scale_and_v2_seven_venue_receipt_integrity():
    """Position-track agreement ratings parse without cross-scale contamination and v2 7-venue receipt verifies offline."""
    from academic_research_kernel import openreview_audit as ora

    pos_rec = {
        "id": "pos123",
        "title": "Position: Deterministic Verification",
        "track": "Position",
        "status": "Poster",
        "rating": "",
        "agreement": "4;4;4",
        "confidence": "4;3;4",
        "wc_review": "480;510;455",
    }
    main_rec = {
        "id": "main456",
        "title": "Main Track Empirical Study",
        "track": "main",
        "status": "Oral",
        "rating": "5;6;5",
        "confidence": "4;4;4",
        "wc_review": "520;490;505",
    }
    parsed_pos = ora.parse_mirror_record(pos_rec)
    assert parsed_pos["score_field"] == "agreement" and parsed_pos["ratings"] == [4.0, 4.0, 4.0]

    pos_only_summary = ora.summarize_venue_mirror([pos_rec])
    assert pos_only_summary["observed_score_fields"] == ["agreement"]
    assert pos_only_summary["scored_submissions"] == 1
    assert pos_only_summary["overall_mean_rating"] == 4.0

    mixed_summary = ora.summarize_venue_mirror([main_rec, pos_rec])
    assert mixed_summary["observed_score_fields"] == ["rating"]
    assert mixed_summary["scored_submissions"] == 1
    assert mixed_summary["auxiliary_agreement_cohort"]["scored_submissions"] == 1
    assert mixed_summary["auxiliary_agreement_cohort"]["overall_mean_agreement"] == 4.0

    v2_path = REPO_ROOT / "docs" / "benchmarks" / "peer-review-forensics-2025-2027-v2.json"
    bm_runner = REPO_ROOT / "tools" / "benchmarks" / "run_peer_review_and_incidence_benchmarks.py"
    if v2_path.is_file() and bm_runner.is_file():
        spec_bm = importlib.util.spec_from_file_location("ark_peer_bm_v2", bm_runner)
        assert spec_bm is not None and spec_bm.loader is not None
        bm_mod = importlib.util.module_from_spec(spec_bm)
        spec_bm.loader.exec_module(bm_mod)
        verified = bm_mod.verify_receipts_offline()
        assert verified["peer_totals"]["venue_count"] == 5
        assert verified["peer_v2_totals"]["venue_count"] == 7
        assert verified["peer_v2_totals"]["total_positive_reviews"] == 276114


def test_docs_module_inventory_and_portal_grim_mcp_parity():
    """Docs reference only real package modules/lint codes and portal GRIM matches kernel half-open rounding & MCP schema."""
    import re
    import shutil
    import subprocess
    from academic_research_kernel import mcp_server
    from academic_research_kernel.recompute import check_percentage

    pkg_dir = REPO_ROOT / "src" / "academic_research_kernel"
    real_py_names = {p.name for p in pkg_dir.rglob("*.py")}
    stale_modules = {"_state_schema.py", "retraction_watch.py", "cross_review_core.py", "table_renderer.py"}
    stale_lint_codes = {"UNANCHORED_STRONG_CLAIM_CANDIDATE", "UNDEFINED_LATEX_LABEL_REF", "UNRESOLVED_TEX_INCLUDE"}
    forbidden_tokens = {
        "__init__._LAZY_ATTRS",
        "PYTHONSTARTUP",
        "--refresh-v2",
        "50246193d689598d2d739f401829cf09f6215c29",
        "df0e4f2ffd8c47a733552d5c4e244723c84eb4c0",
    }

    for rel_doc in (
        "README.md",
        "README.zh-CN.md",
        "CHANGELOG.md",
        "docs/index.html",
        "docs/kernel-architecture.md",
        "docs/kernel-architecture.zh-CN.md",
        "docs/case-studies.md",
        "docs/case-studies.zh-CN.md",
        "docs/getting-started.md",
        "docs/getting-started.zh-CN.md",
        "docs/distribution-release.md",
        "docs/distribution-release.zh-CN.md",
    ):
        doc_p = REPO_ROOT / rel_doc
        if not doc_p.is_file():
            continue
        txt = doc_p.read_text(encoding="utf-8")
        check_mod_txt = txt.split("\n## 3.1.0", 1)[0] if rel_doc == "CHANGELOG.md" else txt
        for bad_mod in stale_modules:
            assert bad_mod not in check_mod_txt, f"{rel_doc} still mentions nonexistent module {bad_mod}"
        for bad_code in stale_lint_codes:
            assert bad_code not in check_mod_txt, f"{rel_doc} still mentions nonexistent lint code {bad_code}"
        for bad_tok in forbidden_tokens:
            assert bad_tok not in check_mod_txt, f"{rel_doc} still contains stale token {bad_tok}"
        if "kernel-architecture" in rel_doc:
            for mod_ref in re.findall(r"`([A-Za-z0-9_]+\.py)`", txt):
                assert mod_ref in real_py_names, f"{rel_doc} references unknown module {mod_ref}"
        if "case-studies" in rel_doc:
            assert "50246193d6c542a110ea0e681d51fc5823277f7c" in txt
            assert "df0e4f2ffd81a8c4df478628ddbf9af2152c8d26" in txt
            assert "57.33%" in txt and "57.36%" not in txt

    portal_p = REPO_ROOT / "docs" / "index.html"
    if portal_p.is_file() and shutil.which("node"):
        html = portal_p.read_text(encoding="utf-8")
        scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
        assert len(scripts) == 1
        js_driver = (
            "const vm=require('node:vm');let elements={};"
            "const el=s=>elements[s]??={innerHTML:'',textContent:'',options:[]};"
            "const ctx={window:{addEventListener:()=>{}},document:{getElementById:el}};"
            "vm.runInNewContext(require('node:fs').readFileSync(0,'utf8'),ctx,{timeout:2000});"
            "const go=(n,p,d)=>{el('grim-n').innerHTML='';el('grim-verdict').innerHTML='';el('grim-verdict').textContent='';"
            "el('grim-cmd').textContent='';el('grim-n').value=n;el('grim-pct').value=p;el('grim-dec').value=d;"
            "vm.runInNewContext('currentLang=\"en\";runGrim()',ctx,{timeout:500});"
            "const raw=el('grim-cmd').textContent;"
            "return [el('grim-verdict').innerHTML.includes('<strong>CONSISTENT</strong>'),"
            "raw?JSON.parse(raw.split('\\n')[1]):null,el('grim-verdict').textContent]};"
            "console.log(JSON.stringify({tie:go('8','12','0'),ctrl:go('8','13','0'),dec1:go('28','51.2','1'),"
            "conflict:go('100','12.49','0'),tools:vm.runInNewContext('TOOLS.map(x=>x[1])',ctx)}));"
        )
        proc = subprocess.run(["node", "-e", js_driver], input=scripts[0].encode("utf-8"), capture_output=True, check=True)
        out = json.loads(proc.stdout.decode("utf-8"))
        assert set(out["tools"]) == {t["name"] for t in mcp_server.TOOLS} and len(out["tools"]) == 24
        assert out["conflict"][1] is None and "INVALID INPUT" in out["conflict"][2]
        for key, (n_i, p_s, d_i) in (("tie", (8, "12", 0)), ("ctrl", (8, "13", 0)), ("dec1", (28, "51.2", 1))):
            web_ok, snippet, _ = out[key]
            assert snippet is not None
            expected_ok = any(check_percentage(k, p_s, denominator=n_i, decimals=d_i)["consistent"] for k in range(n_i + 1))
            assert web_ok is expected_ok
            mcp_res = mcp_server.handle_tool_call(snippet["tool"], snippet["arguments"])
            assert mcp_res["consistent"] is expected_ok


def test_openreview_discarded_duplicate_scale_isolation_and_note_id_dedup() -> None:
    """Skipped duplicate rows must not flip primary score scale, and duplicate API note IDs must be counted once."""
    from academic_research_kernel import openreview_audit as ora

    pos = {"id": "pos1", "track": "Position", "status": "Poster", "title": "P", "agreement": "1;5", "confidence": "2;4"}
    dup_rating = {"id": "pos1", "track": "main", "status": "Oral", "title": "Dup", "rating": "6;6"}
    s_one = ora.summarize_venue_mirror([pos])
    s_dup = ora.summarize_venue_mirror([pos, dup_rating])
    assert s_one["scored_submissions"] == s_dup["scored_submissions"] == 1
    assert s_one["total_reviews"] == s_dup["total_reviews"] == 2
    assert s_one["overall_mean_rating"] == s_dup["overall_mean_rating"] == 3.0
    assert s_dup["duplicate_records_skipped"] == 1

    notes = [
        {"id": "f1", "forum": "f1", "content": {"title": {"value": "T"}}},
        {"id": "rev1", "forum": "f1", "invitations": ["ICLR.cc/2026/Conference/Submission1/-/Official_Review"], "content": {"rating": {"value": "8"}}},
        {"id": "rev1", "forum": "f1", "invitations": ["ICLR.cc/2026/Conference/Submission1/-/Official_Review"], "content": {"rating": {"value": "8"}}},
    ]
    parsed_notes = ora.parse_openreview_notes({"notes": notes}, forum_id="f1")
    assert parsed_notes["review_count"] == 1 and parsed_notes["ratings"] == [8.0]


def test_l1_to_l7_omitted_reopen_reason_control_ids_cli_atomicity_and_note_dedup(tmp_path: Path, monkeypatch) -> None:
    """Cover omitted reopened reason conservation, control-char IDs, interior NUL text, native locator/decision_id rules, CLI transaction atomicity, and note completeness dedup."""
    import pytest
    from academic_research_kernel import cli, openreview_audit as ora
    from academic_research_kernel._stdlib import canonical_json, sha256_hex
    from academic_research_kernel.state_db import ResearchStateDB

    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))

    # L1: omitted reason on reopened state event survives import/export byte-identically
    with ResearchStateDB(":memory:") as d0:
        d0.record_decision("audit", "Trial", initial_state="pruned")
        d0.transition_decision("audit", "reopened", "new_evidence")
        doc = dict(d0.export_decision_ledger_dict())
    ev_last = dict(doc["state_events"][-1])
    del ev_last["reason"]
    doc["state_events"] = [*doc["state_events"][:-1], ev_last]
    doc["verification_digest"] = sha256_hex(canonical_json(doc["verification_manifest"]))
    body_no_id = {k: v for k, v in doc.items() if k not in ("ledger_digest", "ledger_id")}
    doc["ledger_digest"] = sha256_hex(canonical_json(body_no_id))
    doc["ledger_id"] = "dl-" + doc["ledger_digest"][:16]

    db_l1 = tmp_path / "l1.sqlite3"
    with ResearchStateDB(db_l1) as d1:
        d1.import_decision_ledger_dict(doc)
    with ResearchStateDB(db_l1, readonly=True) as d1r:
        assert d1r.export_decision_ledger_dict() == doc and d1r.validate_decisions()["valid"]

    # L2, L3, L4, L5: native decision_id regex, control chars in IDs, interior NUL text, and blank/NUL locators
    with ResearchStateDB(":memory:") as d2:
        d2.register_artifact("src1", "source", {"title": "S"})
        with pytest.raises(ValueError):
            d2.record_decision("Trial-A", "Uppercase forbidden by ledger schema")
        for bad_id in ("a\tb", "a\x1bb", "a\x7fb"):
            with pytest.raises(ValueError):
                d2.add_claim(bad_id, "Observation")
        with pytest.raises(ValueError):
            d2.add_claim("c_nul", "Alpha\0Beta")
        with pytest.raises(ValueError):
            d2.record_decision("d_nul", "Alpha\0Beta")
        for bad_loc in ("   ", "p\0v"):
            with pytest.raises(ValueError):
                d2.add_claim("c_loc", "Obs", evidence=[("src1", "supports", bad_loc)])

    # L6: CLI add-claim / record-decision rolls back inline artifact registration on invalid primary ID
    for act_name, id_flag in (("add-claim", "--claim-id"), ("record-decision", "--decision-id")):
        db_cli = tmp_path / f"cli_{act_name}.sqlite3"
        text_flag = "--text" if act_name == "add-claim" else "--title"
        rc = cli.main([
            "ledger", "--db", str(db_cli), "--action", act_name,
            "--artifact-id", "new-art", "--artifact-kind", "source", "--payload-json", '{"n":1}',
            id_flag, " bad", text_flag, "Observation",
        ])
        assert rc != 0
        with ResearchStateDB(db_cli) as d_chk:
            rows = d_chk._get_conn().execute("SELECT artifact_id FROM artifacts").fetchall()
            assert rows == []

    # L7: duplicate notes do not inflate completeness or break lone-root fallback
    root_n = {"id": "solo", "content": {"title": {"value": "one"}}}
    assert ora.parse_openreview_notes({"notes": [root_n]}) == ora.parse_openreview_notes({"notes": [root_n, root_n]})
    f_n = {"id": "p1", "forum": "p1", "content": {"title": {"value": "T"}}}
    r1 = {"id": "n1", "forum": "p1", "invitations": ["ICLR.cc/2026/Conference/Submission1/-/Official_Review"], "content": {"rating": {"value": "4"}}}
    r2 = {"id": "n1", "forum": "p1", "invitations": ["ICLR.cc/2026/Conference/Submission1/-/Official_Review"], "content": {"rating": {"value": "10"}}}
    assert ora.parse_openreview_notes({"notes": [f_n, r1, r2], "count": 3})["completeness"] == "incomplete"


def _peer_snapshot(kind, ids, *, children=False):
    graph = kind == "ceg"
    with ResearchStateDB(":memory:") as db:
        for ident in sorted(ids):
            if graph:
                artifact = f"art-{ident}"
                db.register_artifact(artifact, "source", {"n": 1})
                db.add_claim(ident, ident, evidence=[(artifact, "supports", "p")])
            else:
                db.record_decision(ident, ident, action="commit" if children else "explore")
        doc = db.export_ceg_dict() if graph else db.export_decision_ledger_dict()
    if not graph:
        for event in doc["state_events"]:
            event.update(sequence=ord(event["decision_id"]), event_id="evt-" + sha256_hex(event["decision_id"])[:32])
    doc["claims" if graph else "decisions"].sort(key=lambda r: ids.index(r["id"]))
    if children:
        for ident in ids:
            doc["uncertainties"].append({
                "item_id": f"unc-{ord(ident):016x}", "subject_id": ident,
                "kind": "generic_uncertainty", "reason": f"Check {ident}", "needs_human": True,
            })
        for group in (("support_edges", "evidence_anchors") if graph else ("uncertainties",)):
            doc[group].reverse()
    _seal_order_regression(doc, graph)
    return doc


def _assert_portable_replay(path, kind, expected, *peers):
    with ResearchStateDB(path, readonly=True) as db:
        actual = db.export_ceg_dict() if kind == "ceg" else db.export_decision_ledger_dict()
        verdict = db.validate_ceg() if kind == "ceg" else db.validate_decisions()
        assert verdict["valid"], verdict
        assert canonical_json(actual) == canonical_json(expected)
    with ResearchStateDB(path) as db:
        before = _state(db), db._get_conn().total_changes
        for doc in (*peers, expected):
            check = _slice2_validate(kind, path, doc)
            assert check["valid"], check
            _slice2_import(db, kind, doc)
            assert (_state(db), db._get_conn().total_changes) == before


@pytest.mark.parametrize("kind", ["ceg", "ledger"])
@pytest.mark.parametrize("left,right", [("cb", "ba"), ("cba", "bac"), ("bca", "cb"), ("abc", "cb"), ("dc", "ba")])
def test_peer_snapshot_order_and_zero_write_replay(tmp_path, monkeypatch, kind, left, right):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    peers = [_peer_snapshot(kind, ids, children=True) for ids in (left, right)]
    results = []
    for i, (first, second) in enumerate((peers, peers[::-1])):
        path = tmp_path / f"peer-{i}.sqlite3"
        with ResearchStateDB(path) as db:
            _slice2_import(db, kind, first)
        _assert_portable_replay(path, kind, first)
        with ResearchStateDB(path) as db:
            assert _slice2_validate(kind, path, second)["valid"]
            _slice2_import(db, kind, second)
            merged = db.export_ceg_dict() if kind == "ceg" else db.export_decision_ledger_dict()
        rows = merged["claims" if kind == "ceg" else "decisions"]
        assert [r["id"] for r in rows] == sorted(set(left + right))
        _assert_portable_replay(path, kind, merged, first, second)
        results.append(merged)
    assert results[0] == results[1]
    copy_path = tmp_path / "recipient.sqlite3"
    with ResearchStateDB(copy_path) as db:
        _slice2_import(db, kind, results[0])
    _assert_portable_replay(copy_path, kind, results[0])


@pytest.mark.parametrize("nested", [["test"], {"type": "test"}, "benchmark_result", None, 42])
@pytest.mark.parametrize("top", [None, "generic_claim", "theoretical_claim"])
def test_sealed_claim_fields_are_independent(tmp_path, monkeypatch, nested, top):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "claims.sqlite3"
    doc = _peer_snapshot("ceg", "c")
    claim = doc["claims"][0]
    claim["metadata"].update(claim_type=nested, status="withdrawn")
    if top is None:
        del claim["claim_type"]
    else:
        claim["claim_type"] = top
    _seal_order_regression(doc, True)
    with ResearchStateDB(path) as db:
        assert _slice2_validate("ceg", path, doc)["valid"]
        db.import_ceg_dict(doc)
        conflict = deepcopy(doc)
        conflict["claims"][0]["metadata"]["status"] = "another status"
        _seal_order_regression(conflict, True)
        changes = db._get_conn().total_changes
        assert not _slice2_validate("ceg", path, conflict)["valid"]
        with pytest.raises(ValueError, match="collision"):
            db.import_ceg_dict(conflict)
        assert db._get_conn().total_changes == changes
    _assert_portable_replay(path, "ceg", doc)
    with ResearchStateDB(":memory:") as db:
        db.add_claim("c", "Native claim", metadata={"claim_type": nested})
        assert db.validate_ceg()["valid"]
        native = db.export_ceg_dict()
        assert native["claims"][0]["claim_type"] == (nested if nested == "benchmark_result" else "generic_claim")
        changes = db._get_conn().total_changes
        db.import_ceg_dict(native)
        assert db._get_conn().total_changes == changes


def _pruning_ledger():
    with ResearchStateDB(":memory:") as db:
        db.record_decision("d", "Trial", initial_state="pruned")
        db.transition_decision("d", "reopened", "new_evidence", verdict_override="positive")
        db.record_decision("e", "Alternative")
        db.correct_decision_outcome("e", "negative", "why")
        doc = db.export_decision_ledger_dict()
    del doc["state_events"][1]["reason"]
    doc["decisions"][0]["decision_type"] = "commit"
    assert doc["decisions"][0]["decision_action"] == "explore"
    return _seal(doc)


@pytest.mark.parametrize("reason,alternative", [("duplicate", False), ("duplicate", True), ("other", True), ("superseded", True)])
def test_pruned_genesis_alternatives_and_explicit_decision_type(tmp_path, monkeypatch, reason, alternative):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "pruned.sqlite3"
    doc = _pruning_ledger()
    event = doc["state_events"][0]
    event["reason"] = reason
    if alternative:
        event["alternative_ref"] = "e"
    doc["state_events"].append({
        "decision_id": "d", "event_id": "evt-" + "a" * 32, "sequence": 4, "from_state": "reopened",
        "to_state": "pruned", "reason": "other", "alternative_ref": "e",
    })
    _seal(doc)
    with ResearchStateDB(path) as db:
        assert _slice2_validate("ledger", path, doc)["valid"]
        db.import_decision_ledger_dict(doc)
    _assert_portable_replay(path, "ledger", doc)


@pytest.mark.parametrize("index,alt", [(1, "e"), (2, "d"), (0, "d"), (0, "missing")])
def test_invalid_portable_alternatives_never_write(tmp_path, monkeypatch, index, alt):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "alternative.sqlite3"
    doc = _pruning_ledger()
    doc["state_events"][index]["alternative_ref"] = alt
    _seal(doc)
    with ResearchStateDB(path) as db:
        before = _state(db), db._get_conn().total_changes
        assert not _slice2_validate("ledger", path, doc)["valid"]
        with pytest.raises(ValueError):
            db.import_decision_ledger_dict(doc)
        assert (_state(db), db._get_conn().total_changes) == before


@pytest.mark.parametrize("basis", ["x", "missing"])
def test_invalid_native_basis_all_entry_points(tmp_path, monkeypatch, basis):
    from academic_research_kernel import cli

    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "basis.sqlite3"
    with ResearchStateDB(path) as db:
        before = _state(db), db._get_conn().total_changes
        for kind in ("decision", "negative_result"):
            with pytest.raises(ValueError, match="basis"):
                db.record_decision("x", "Self", entry_kind=kind, basis_decision_id=basis)
        assert (_state(db), db._get_conn().total_changes) == before
    with pytest.raises(ValueError, match="basis"):
        handle_tool_call("decision_record", dict(db_path=str(path), decision_id="x", title="Self", basis_decision_id=basis))
    assert cli.main(["ledger", "--action", "record-decision", "--state-db", str(path), "--decision-id", "x",
                     "--title", "Self", "--basis-decision-id", basis]) == 1
    with ResearchStateDB(path, readonly=True) as db:
        assert _state(db) == before[0] and db.validate_decisions()["valid"]


@pytest.mark.parametrize("initial,target,reason", [("pruned", "reopened", "new_evidence"), ("active", "pruned", "other")])
def test_native_supersession_requires_exact_transition(tmp_path, monkeypatch, initial, target, reason):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "transition.sqlite3"
    with ResearchStateDB(path) as db:
        db.record_decision("x", "One", initial_state=initial)
        db.record_decision("y", "Two")
        before = _state(db), db._get_conn().total_changes
        with pytest.raises(ValueError, match="superseded_by_id"):
            db.transition_decision("x", target, reason, superseded_by_id="y", verdict_override="positive")
        assert (_state(db), db._get_conn().total_changes) == before
    with pytest.raises(ValueError, match="superseded_by_id"):
        handle_tool_call("decision_transition", dict(db_path=str(path), decision_id="x", new_state=target,
                                                     reason=reason, superseded_by_id="y"))
    with ResearchStateDB(path, readonly=True) as db:
        assert _state(db) == before[0] and db.validate_decisions()["valid"]


def test_correction_cli_inline_artifact_is_atomic(tmp_path, monkeypatch):
    from academic_research_kernel import cli

    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "corrections.sqlite3"
    with ResearchStateDB(path) as db:
        db.record_decision("original", "Original")
        before = _state(db)
    command = ["ledger", "--action", "correct-decision", "--state-db", str(path), "--artifact-id", "fresh",
               "--artifact-kind", "source", "--payload-json", '{"n":1}', "--verdict", "negative",
               "--rationale", "Rechecked", "--decision-id"]
    assert cli.main([*command, "missing"]) == 1
    with ResearchStateDB(path, readonly=True) as db:
        assert _state(db) == before
    assert cli.main([*command, "original"]) == 0
    with ResearchStateDB(path, readonly=True) as db:
        row = db._get_conn().execute("SELECT decision_id, artifact_id FROM decision_corrections").fetchone()
        assert tuple(row) == ("original", "fresh")
        assert db.validate_decisions()["valid"]


@pytest.mark.parametrize("kind,group,field", [
    ("ledger", "corrections", "rationale"), ("ledger", "uncertainties", "reason"),
    ("ledger", "state_events", "reason"), ("ledger", "decisions", "title"),
    ("ceg", "claims", "text"), ("ceg", "uncertainties", "reason"),
    ("ceg", "evidence_anchors", "excerpt"), ("ceg", "evidence_anchors", "locator"),
])
def test_portable_nul_is_rejected_before_dml(tmp_path, monkeypatch, kind, group, field):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "nul.sqlite3"
    if group == "corrections":
        doc = _batch("x", "Initial rationale")
        doc[group][0]["outcome_digest"] = sha256_hex(canonical_json(["x", "positive", "Alpha\0Beta", None]))
    else:
        doc = _peer_snapshot(kind, "x", children=True)
    doc[group][0][field] = "Alpha\0Beta"
    _seal_order_regression(doc, kind == "ceg")
    with ResearchStateDB(path) as db:
        before = _state(db), db._get_conn().total_changes
        verdict = _slice2_validate(kind, path, doc)
        assert not verdict["valid"], verdict
        if group == "corrections":
            from academic_research_kernel.state_db import validate_decision_ledger_semantics
            assert any("NUL" in e for e in validate_decision_ledger_semantics(doc))
        with pytest.raises(ValueError):
            _slice2_import(db, kind, doc)
        assert (_state(db), db._get_conn().total_changes) == before


def test_native_rationale_dump_is_lossless_and_rejects_nul(tmp_path):
    import sqlite3

    rationale = "  Alpha\nBeta  "
    with ResearchStateDB(":memory:") as db:
        db.record_decision("x", "One")
        before = _state(db), db._get_conn().total_changes
        with pytest.raises(ValueError, match="NUL"):
            db.correct_decision_outcome("x", "negative", "Alpha\0Beta")
        assert (_state(db), db._get_conn().total_changes) == before
        db.correct_decision_outcome("x", "negative", rationale)
        original = db.export_decision_ledger_dict()
        assert original["corrections"][0]["rationale"] == rationale
        dump = "\n".join(db._get_conn().iterdump())
    path = tmp_path / "restored.sqlite3"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(dump)
        conn.execute("PRAGMA application_id=0x41524B33")
        conn.execute("PRAGMA user_version=4")
    finally:
        conn.close()
    with ResearchStateDB(path, readonly=True) as db:
        assert db.validate_decisions()["valid"] and db.export_decision_ledger_dict() == original


def test_portable_import_transaction_contract():
    import sqlite3

    doc = _batch("sample", "Recheck")
    with ResearchStateDB(":memory:") as db:
        conn = db._get_conn()
        conn.execute("CREATE TEMP TRIGGER stop BEFORE INSERT ON decision_events BEGIN SELECT raise(abort, 'stop'); END")
        before, changes = _state(db), conn.total_changes
        trace = []
        conn.set_trace_callback(trace.append)
        with pytest.raises(ValueError):
            db.import_decision_ledger_dict({**doc, "decisions": None})
        assert not any(s.startswith("BEGIN") for s in trace)
        assert conn.total_changes == changes
        trace.clear()
        with pytest.raises(sqlite3.IntegrityError, match="stop"):
            db.import_decision_ledger_dict(doc)
        assert [s for s in trace if s.startswith(("BEGIN", "SAVEPOINT", "ROLLBACK"))] == ["BEGIN IMMEDIATE", "ROLLBACK"]
        assert _state(db) == before
        with db.transaction():
            trace.clear()
            with pytest.raises(sqlite3.IntegrityError, match="stop"):
                db.import_decision_ledger_dict(doc)
            assert any(s.startswith("SAVEPOINT ") for s in trace)
            assert any(s.startswith("ROLLBACK TO SAVEPOINT ") for s in trace)
            assert conn.in_transaction
        assert _state(db) == before


def test_portable_documentation_and_mirror_contract():
    from academic_research_kernel.openreview_audit import parse_mirror_record, summarize_venue_mirror

    release = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8").split("\n## 3.1.0")[0]
    assert "Overlapping peers" in release and "total_changes" in release
    assert "full JSON Schema attribute and array-order conservation" not in release
    for name in ("getting-started.md", "getting-started.zh-CN.md", "index.html"):
        guide = (REPO_ROOT / "docs" / name).read_text(encoding="utf-8")
        assert all(word in guide for word in ("BEGIN IMMEDIATE", "SAVEPOINT", "ROLLBACK", "total_changes"))
        if name.endswith(".md"):
            assert all(word in guide for word in ("-wal", "-shm", ".sqlite3"))
            assert ("shared-memory index" if name == "getting-started.md" else "共享内存索引") in guide
    bundles = [REPO_ROOT / "skills", REPO_ROOT / "src/academic_research_kernel/portable_skills"]
    source, packaged = [{f.parent.name: f.read_bytes() for f in root.glob("*/SKILL.md")} for root in bundles]
    assert source == packaged and len(source) == 7
    guide = source["audit-peer-review"].decode("utf-8")
    assert "`excitement`" not in guide and "Only the venue summary uses `replies_avg`" in guide
    scores = ("soundness", "presentation", "contribution", "informativeness", "clarity", "quality", "significance", "originality")
    record = {"id": "paper", "rating": "3;5", "replies_avg": [2], **dict.fromkeys(scores, "2;3")}
    parsed, summary = parse_mirror_record(record), summarize_venue_mirror([record])
    for key in scores:
        assert f"`{key}`" in guide and parsed[key] == [2, 3] and summary["subscore_means"][key] == 2.5
    assert summary["review_forensics"]["discussion_tracked_submissions"] == 1
    assert summarize_venue_mirror([{**record, "replies_avg": 2}])["review_forensics"]["discussion_tracked_submissions"] == 0


def test_three_way_portable_joins_converge():
    from itertools import permutations

    for kind in ("ceg", "ledger"):
        for groups in (("cb", "ba", "dc"), ("cb", "ba", "abc"), ("ab", "cd", "bc")):
            documents = [_peer_snapshot(kind, ids, children=True) for ids in groups]
            outputs = set()
            for order in permutations(documents):
                with ResearchStateDB(":memory:") as db:
                    for doc in order:
                        _slice2_import(db, kind, doc)
                    merged = db.export_ceg_dict() if kind == "ceg" else db.export_decision_ledger_dict()
                    outputs.add(canonical_json(merged))
                    changes = db._get_conn().total_changes
                    for doc in (*order, merged):
                        _slice2_import(db, kind, doc)
                    assert db._get_conn().total_changes == changes
            assert len(outputs) == 1


@pytest.mark.parametrize("kind,group", [("ceg", "evidence_anchors"), ("ceg", "uncertainties"), ("ledger", "uncertainties")])
def test_parentless_peer_order(kind, group):
    for inputs in (("cb", "ba"), ("cb", "bc")):
        outputs = set()
        for ids in (inputs, inputs[::-1]):
            peers = []
            with ResearchStateDB(":memory:") as db:
                for key in ids:
                    doc = _peer_snapshot(kind, "")
                    if group == "evidence_anchors":
                        doc[group] = [{"id": i, "anchor_type": "direct_observation"} for i in key]
                    else:
                        doc[group] = [{"item_id": f"unc-{ord(i):016x}", "subject_id": i, "kind": "generic_uncertainty",
                                       "reason": "Review needed", "needs_human": True} for i in key]
                    _seal_order_regression(doc, kind == "ceg")
                    _slice2_import(db, kind, doc)
                    peers.append(doc)
                    if len(peers) == 1:
                        first = db.export_ceg_dict() if kind == "ceg" else db.export_decision_ledger_dict()
                        assert first == doc
                merged = db.export_ceg_dict() if kind == "ceg" else db.export_decision_ledger_dict()
                outputs.add(canonical_json(merged))
                changes = db._get_conn().total_changes
                for peer in (*peers, merged):
                    _slice2_import(db, kind, peer)
                assert db._get_conn().total_changes == changes
        assert len(outputs) == 1
