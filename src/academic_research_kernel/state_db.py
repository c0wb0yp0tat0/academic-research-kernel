"""Unified SQLite-backed research state kernel (Occam edition, hardened).

Delegates relational, foreign-key, append-only, savepoint, and recursive-DAG
invariants to CPython's built-in C ``sqlite3`` engine (with ``PRAGMA
recursive_triggers = ON``, ``STRICT`` tables, cycle triggers, and monotonic CAS
watcher state), paired with strict semantic/schema admission at the API boundary.
"""
from __future__ import annotations

import collections.abc
from contextlib import contextmanager
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
from typing import Any, Iterable, Iterator, Mapping, Optional

from ._stdlib import (
    ARK_SQLITE_APP_ID,
    ARK_SQLITE_USER_VERSION,
    DOI_RE,
    _SQLITE_INIT_LOCK,
    canonical_json,
    configure_sqlite_connection,
    freeze,
    nfc_compact,
    normalize_doi,
    normalize_identifier,
    prepare_atomic_artifact_batch,
    run_with_sqlite_retry,
    safe_path,
    sha256_hex,
    thaw,
    validate_schema,
    verify_or_claim_sqlite_identity,
)

ALLOWED_ARTIFACT_KINDS: frozenset[str] = frozenset({
    "data_snapshot",
    "source",
    "computed_evidence",
    "table_cell",
    "statistic_artifact",
    "research_object",
    "research_documents",
    "lineage_receipt",
    "paper_extraction",
    "paper_comparison",
    "reproduction_receipt",
    "literature_delta",
    "retraction_delta",
    "systematic_review",
    "evidence_receipt",
    "compute_receipt",
    "computation_artifact",
    "quantitative_audit",
    "opaque_manuscript",
    "literature_analysis",
    "claim_evidence_graph",
    "decision_ledger",
    "cross_review_artifact",
    "review_run_receipt",
    "review_panel_spec",
    "review_finding",
    "review_result",
    "artifact_ingestion_receipt",
    "research_artifact_envelope",
    "ingestion_kernel_state",
    "legacy_academic_evidence",
})

KIND_SCHEMA_MAP: Mapping[str, str] = {
    "research_object": "research-object.schema.json",
    "research_documents": "research-documents.schema.json",
    "paper_extraction": "paper-extraction.schema.json",
    "paper_comparison": "paper-comparison.schema.json",
    "lineage_receipt": "lineage-receipt.schema.json",
    "reproduction_receipt": "reproduction-receipt.schema.json",
    "literature_delta": "literature-delta.schema.json",
    "retraction_delta": "retraction-delta.schema.json",
    "systematic_review": "systematic-review-artifact.schema.json",
    "evidence_receipt": "evidence-receipt.schema.json",
    "compute_receipt": "compute-receipt.schema.json",
    "computation_artifact": "computation-artifact.schema.json",
    "quantitative_audit": "quantitative-audit.schema.json",
    "opaque_manuscript": "opaque-manuscript.schema.json",
    "literature_analysis": "literature-analysis-artifact.schema.json",
    "claim_evidence_graph": "claim-evidence-graph.schema.json",
    "decision_ledger": "decision-ledger-receipt.schema.json",
    "cross_review_artifact": "cross-review-artifact.schema.json",
    "review_run_receipt": "review-run-receipt.schema.json",
    "review_panel_spec": "review-panel-spec.schema.json",
    "review_finding": "review-finding.schema.json",
    "review_result": "review-result.schema.json",
    "artifact_ingestion_receipt": "artifact-ingestion-receipt.schema.json",
    "research_artifact_envelope": "research-artifact-envelope.schema.json",
    "ingestion_kernel_state": "ingestion-kernel-state.schema.json",
    "legacy_academic_evidence": "legacy-academic-evidence.schema.json",
}

ALLOWED_LINEAGE_RELATIONS: frozenset[str] = frozenset({
    "derived_from",
    "extracted_from",
    "recomputed_from",
    "verified_by",
})


from ._state_ceg_decisions import _StateCegDecisionMixin
from ._state_execution_auth import (
    ALLOWED_CLAIM_RELATIONS,
    ALLOWED_CLAIM_STATUSES,
    ALLOWED_DECISION_VERDICTS,
    ALLOWED_EVIDENCE_STANCES,
    OMIT_PAYLOAD,
    PRUNE_REASONS,
    REOPEN_REASONS,
    _BIB_EXECUTION_TOOLS,
    _CEG_ALLOWED_CLAIM_TYPES as ALLOWED_CLAIM_TYPES,
    _PROCESS_EXEC_SECRET,
    _QUANT_EXECUTION_TOOLS,
    _VALID_TRANSITIONS,
    _compute_binding_hmac,
    _compute_kernel_exec_hmac,
    _get_kernel_exec_secret,
    _require_mapping,
    _require_str_id,
    _require_trimmed_text,
    _verify_execution_row_dict,
    add_decision_authority,
    build_portable_replay_counts,
    canonical_literature_watch_key,
    canonical_payload_from_execution,
    compute_kernel_execution_id,
    resolve_executed_artifact_payload,
)
from ._state_validators import (
    _HEX64_LOWER_RE,
    _LegacyWatchSpec,
    _legacy_retraction_spec,
    assess_decision_ledger_verification,
    canonical_evidence_claim_digest,
    decode_content_payloads_map,
    validate_academic_evidence_payload,
    validate_ceg_semantics,
    validate_computation_artifact_semantics,
    validate_decision_ledger_semantics,
    validate_lineage_receipt_semantics,
    validate_receipt_ref_dict,
)


_SCHEMA_DDL = f"""
CREATE TABLE IF NOT EXISTS works (
    work_id TEXT PRIMARY KEY CHECK (length(trim(work_id)) > 0),
    doi TEXT,
    arxiv_id TEXT,
    title TEXT NOT NULL CHECK (length(trim(title)) > 0),
    year INTEGER,
    metadata_json TEXT NOT NULL DEFAULT '{{}}'
) STRICT;

CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY CHECK (length(trim(artifact_id)) > 0),
    kind TEXT NOT NULL CHECK (length(trim(kind)) > 0),
    payload_json TEXT NOT NULL CHECK (length(payload_json) >= 2),
    payload_sha256 TEXT NOT NULL CHECK (length(payload_sha256) = 64 AND payload_sha256 NOT GLOB '*[^0-9a-f]*')
) STRICT;

CREATE TRIGGER IF NOT EXISTS trg_artifacts_immutable_upd
BEFORE UPDATE ON artifacts
BEGIN
    SELECT RAISE(ABORT, 'artifacts table is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_artifacts_immutable_del
BEFORE DELETE ON artifacts
BEGIN
    SELECT RAISE(ABORT, 'artifacts table is append-only');
END;

CREATE TABLE IF NOT EXISTS lineage_edges (
    child_id TEXT NOT NULL,
    parent_id TEXT NOT NULL,
    relation TEXT NOT NULL CHECK (relation IN ('derived_from', 'extracted_from', 'recomputed_from', 'verified_by')),
    CHECK (child_id != parent_id),
    PRIMARY KEY (child_id, parent_id, relation),
    FOREIGN KEY (child_id) REFERENCES artifacts(artifact_id),
    FOREIGN KEY (parent_id) REFERENCES artifacts(artifact_id)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_lineage_child ON lineage_edges(child_id);
CREATE INDEX IF NOT EXISTS idx_lineage_parent ON lineage_edges(parent_id);

CREATE TRIGGER IF NOT EXISTS trg_lineage_no_cycle
BEFORE INSERT ON lineage_edges
BEGIN
    SELECT CASE WHEN EXISTS (
        WITH RECURSIVE reach(node) AS (
            SELECT NEW.parent_id
            UNION
            SELECT e.parent_id FROM lineage_edges e JOIN reach r ON e.child_id = r.node
        )
        SELECT 1 FROM reach WHERE node = NEW.child_id
    ) THEN RAISE(ABORT, 'Cycle detected in lineage_edges') END;
END;

CREATE TRIGGER IF NOT EXISTS trg_lineage_immutable_upd
BEFORE UPDATE ON lineage_edges
BEGIN
    SELECT RAISE(ABORT, 'lineage_edges table is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_lineage_immutable_del
BEFORE DELETE ON lineage_edges
BEGIN
    SELECT RAISE(ABORT, 'lineage_edges table is append-only');
END;

CREATE TABLE IF NOT EXISTS claims (
    claim_id TEXT PRIMARY KEY CHECK (length(trim(claim_id)) > 0),
    claim_text TEXT NOT NULL CHECK (length(trim(claim_text)) > 0),
    claim_digest TEXT NOT NULL CHECK (length(claim_digest) = 64 AND claim_digest NOT GLOB '*[^0-9a-f]*'),
    status TEXT NOT NULL DEFAULT 'unresolved' CHECK (status IN ('supported', 'contested', 'unresolved', 'refuted')),
    metadata_json TEXT NOT NULL DEFAULT '{{}}'
) STRICT;

CREATE TRIGGER IF NOT EXISTS trg_claims_text_immutable_upd
BEFORE UPDATE ON claims
WHEN OLD.claim_id != NEW.claim_id OR OLD.claim_text != NEW.claim_text OR OLD.claim_digest != NEW.claim_digest
BEGIN
    SELECT RAISE(ABORT, 'claim identity, text, and digest are immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_claims_immutable_del
BEFORE DELETE ON claims
BEGIN
    SELECT RAISE(ABORT, 'claims table is append-only');
END;

CREATE TABLE IF NOT EXISTS claim_evidence (
    claim_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    stance TEXT NOT NULL DEFAULT 'supports' CHECK (stance IN ('supports', 'contradicts', 'qualifies')),
    locator TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (claim_id, artifact_id, locator),
    FOREIGN KEY (claim_id) REFERENCES claims(claim_id),
    FOREIGN KEY (artifact_id) REFERENCES artifacts(artifact_id)
) STRICT;

CREATE TRIGGER IF NOT EXISTS trg_claim_evidence_immutable_upd
BEFORE UPDATE ON claim_evidence
BEGIN
    SELECT RAISE(ABORT, 'claim_evidence table is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_claim_evidence_immutable_del
BEFORE DELETE ON claim_evidence
BEGIN
    SELECT RAISE(ABORT, 'claim_evidence table is append-only');
END;

CREATE TABLE IF NOT EXISTS claim_edges (
    src_claim_id TEXT NOT NULL,
    dst_claim_id TEXT NOT NULL,
    relation TEXT NOT NULL CHECK (relation IN ('depends_on', 'refines', 'contradicts', 'corroborates', 'cites')),
    CHECK (src_claim_id != dst_claim_id),
    PRIMARY KEY (src_claim_id, dst_claim_id, relation),
    FOREIGN KEY (src_claim_id) REFERENCES claims(claim_id),
    FOREIGN KEY (dst_claim_id) REFERENCES claims(claim_id)
) STRICT;

CREATE TRIGGER IF NOT EXISTS trg_claim_edges_no_cycle
BEFORE INSERT ON claim_edges
WHEN NEW.relation IN ('depends_on', 'refines')
BEGIN
    SELECT CASE WHEN EXISTS (
        WITH RECURSIVE reach(node) AS (
            SELECT NEW.dst_claim_id
            UNION
            SELECT e.dst_claim_id FROM claim_edges e
            JOIN reach r ON e.src_claim_id = r.node
            WHERE e.relation IN ('depends_on', 'refines')
        )
        SELECT 1 FROM reach WHERE node = NEW.src_claim_id
    ) THEN RAISE(ABORT, 'Cycle detected in claim_edges') END;
END;

CREATE TRIGGER IF NOT EXISTS trg_claim_edges_immutable_upd
BEFORE UPDATE ON claim_edges
BEGIN
    SELECT RAISE(ABORT, 'claim_edges table is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_claim_edges_immutable_del
BEFORE DELETE ON claim_edges
BEGIN
    SELECT RAISE(ABORT, 'claim_edges table is append-only');
END;

CREATE TABLE IF NOT EXISTS decisions (
    decision_id TEXT PRIMARY KEY CHECK (length(trim(decision_id)) > 0),
    entry_kind TEXT NOT NULL CHECK (entry_kind IN ('decision', 'negative_result')),
    action TEXT NOT NULL CHECK (action IN ('explore', 'commit', 'abandon', 'revise', 'negative_result')),
    title TEXT NOT NULL CHECK (length(trim(title)) > 0 AND length(title) <= 512),
    verdict TEXT NOT NULL DEFAULT 'inconclusive' CHECK (verdict IN ('positive', 'negative', 'inconclusive', 'unverifiable')),
    basis_decision_id TEXT,
    artifact_id TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{{}}',
    CHECK (
        (entry_kind = 'negative_result' AND action = 'negative_result' AND basis_decision_id IS NOT NULL AND basis_decision_id != decision_id)
        OR (entry_kind = 'decision' AND action != 'negative_result')
    ),
    FOREIGN KEY (basis_decision_id) REFERENCES decisions(decision_id),
    FOREIGN KEY (artifact_id) REFERENCES artifacts(artifact_id)
) STRICT;

CREATE TRIGGER IF NOT EXISTS trg_decisions_basis_check
BEFORE INSERT ON decisions
WHEN NEW.entry_kind = 'negative_result'
BEGIN
    SELECT CASE WHEN NOT EXISTS (
        SELECT 1 FROM decisions WHERE decision_id = NEW.basis_decision_id AND entry_kind = 'decision'
    ) THEN RAISE(ABORT, 'negative_result basis must reference an existing non-negative decision') END;
END;

CREATE TRIGGER IF NOT EXISTS trg_decisions_immutable_upd
BEFORE UPDATE ON decisions
BEGIN
    SELECT RAISE(ABORT, 'decisions table is append-only; record changes via decision_events');
END;

CREATE TRIGGER IF NOT EXISTS trg_decisions_immutable_del
BEFORE DELETE ON decisions
BEGIN
    SELECT RAISE(ABORT, 'decisions table is append-only');
END;

CREATE TABLE IF NOT EXISTS decision_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id TEXT NOT NULL,
    new_state TEXT NOT NULL CHECK (new_state IN ('active', 'pruned', 'reopened')),
    reason TEXT NOT NULL CHECK (
        reason IN (
            'genesis', 'resource_exhausted', 'superseded', 'contradicted',
            'out_of_scope', 'duplicate', 'external_constraint', 'investigator_error',
            'new_evidence', 'scope_change', 'investigator_reconsideration', 'error_correction', 'other'
        )
    ),
    superseded_by_id TEXT,
    verdict_override TEXT CHECK (verdict_override IS NULL OR verdict_override IN ('positive', 'negative', 'inconclusive', 'unverifiable')),
    FOREIGN KEY (decision_id) REFERENCES decisions(decision_id),
    FOREIGN KEY (superseded_by_id) REFERENCES decisions(decision_id)
) STRICT;

CREATE TRIGGER IF NOT EXISTS trg_decision_events_immutable_upd
BEFORE UPDATE ON decision_events
BEGIN
    SELECT RAISE(ABORT, 'decision_events log is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_decision_events_immutable_del
BEFORE DELETE ON decision_events
BEGIN
    SELECT RAISE(ABORT, 'decision_events log is append-only');
END;

CREATE TABLE IF NOT EXISTS decision_corrections (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    decision_id TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN ('positive', 'negative', 'inconclusive', 'unverifiable')),
    rationale TEXT NOT NULL CHECK (length(trim(rationale)) > 0 AND length(rationale) <= 4096),
    artifact_id TEXT,
    FOREIGN KEY (decision_id) REFERENCES decisions(decision_id),
    FOREIGN KEY (artifact_id) REFERENCES artifacts(artifact_id)
) STRICT;

CREATE TRIGGER IF NOT EXISTS trg_decision_corrections_immutable_upd
BEFORE UPDATE ON decision_corrections
BEGIN
    SELECT RAISE(ABORT, 'decision_corrections log is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_decision_corrections_immutable_del
BEFORE DELETE ON decision_corrections
BEGIN
    SELECT RAISE(ABORT, 'decision_corrections log is append-only');
END;

CREATE TABLE IF NOT EXISTS doi_watch_state (
    watcher TEXT NOT NULL CHECK (length(trim(watcher)) > 0),
    item_key TEXT NOT NULL CHECK (length(trim(item_key)) > 0),
    current_status TEXT NOT NULL DEFAULT 'unknown' CHECK (current_status IN ('retracted', 'not_retracted', 'unknown')),
    confirmed_retracted INTEGER CHECK (confirmed_retracted IS NULL OR confirmed_retracted IN (0, 1)),
    signals_json TEXT NOT NULL DEFAULT '[]',
    reserved_seq INTEGER NOT NULL DEFAULT 0 CHECK (reserved_seq >= 0),
    applied_seq INTEGER NOT NULL DEFAULT 0 CHECK (applied_seq >= 0),
    confirmed_seq INTEGER NOT NULL DEFAULT 0 CHECK (confirmed_seq >= 0),
    observation_version INTEGER NOT NULL DEFAULT 0 CHECK (observation_version >= 0),
    truncated INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1)),
    last_error TEXT,
    unacked_delta_json TEXT,
    PRIMARY KEY (watcher, item_key)
) STRICT;

CREATE TABLE IF NOT EXISTS doi_watch_commits (
    watcher TEXT NOT NULL CHECK (length(trim(watcher)) > 0),
    item_key TEXT NOT NULL CHECK (length(trim(item_key)) > 0),
    seq INTEGER NOT NULL CHECK (seq >= 1),
    commit_digest TEXT NOT NULL CHECK (length(commit_digest) = 64 AND commit_digest NOT GLOB '*[^0-9a-f]*'),
    snapshot_json TEXT NOT NULL CHECK (length(snapshot_json) >= 2),
    PRIMARY KEY (watcher, item_key, seq)
) STRICT;

CREATE TABLE IF NOT EXISTS kernel_executions (
    execution_id TEXT PRIMARY KEY CHECK (length(trim(execution_id)) > 0),
    tool_name TEXT NOT NULL CHECK (length(trim(tool_name)) > 0),
    kernel_version TEXT NOT NULL CHECK (length(trim(kernel_version)) > 0),
    verification_scope TEXT NOT NULL CHECK (length(trim(verification_scope)) > 0),
    consistent INTEGER CHECK (consistent IN (0, 1)),
    executed_at TEXT NOT NULL CHECK (length(trim(executed_at)) > 0),
    inputs_json TEXT NOT NULL CHECK (length(inputs_json) >= 2),
    inputs_sha256 TEXT NOT NULL CHECK (length(inputs_sha256) = 64 AND inputs_sha256 NOT GLOB '*[^0-9a-f]*'),
    outputs_json TEXT NOT NULL CHECK (length(outputs_json) >= 2),
    outputs_sha256 TEXT NOT NULL CHECK (length(outputs_sha256) = 64 AND outputs_sha256 NOT GLOB '*[^0-9a-f]*'),
    auth_hmac TEXT NOT NULL CHECK (length(auth_hmac) = 64 AND auth_hmac NOT GLOB '*[^0-9a-f]*')
) STRICT;

CREATE TRIGGER IF NOT EXISTS trg_kernel_executions_immutable_upd
BEFORE UPDATE ON kernel_executions
BEGIN
    SELECT RAISE(ABORT, 'kernel_executions table is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_kernel_executions_immutable_del
BEFORE DELETE ON kernel_executions
BEGIN
    SELECT RAISE(ABORT, 'kernel_executions table is append-only');
END;

CREATE TABLE IF NOT EXISTS artifact_execution_bindings (
    artifact_id TEXT PRIMARY KEY REFERENCES artifacts(artifact_id),
    execution_id TEXT NOT NULL REFERENCES kernel_executions(execution_id),
    verification_scope TEXT NOT NULL CHECK (length(trim(verification_scope)) > 0),
    provenance_tier TEXT NOT NULL CHECK (provenance_tier IN ('kernel_executed', 'external_unverified')),
    ingest_bound_claim_id TEXT,
    binding_hmac TEXT NOT NULL CHECK (length(binding_hmac) = 64 AND binding_hmac NOT GLOB '*[^0-9a-f]*')
) STRICT;

CREATE TRIGGER IF NOT EXISTS trg_artifact_exec_bindings_immutable_upd
BEFORE UPDATE ON artifact_execution_bindings
BEGIN
    SELECT RAISE(ABORT, 'artifact_execution_bindings table is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_artifact_exec_bindings_immutable_del
BEFORE DELETE ON artifact_execution_bindings
BEGIN
    SELECT RAISE(ABORT, 'artifact_execution_bindings table is append-only');
END;

CREATE TABLE IF NOT EXISTS _imported_artifact_meta (
    artifact_id TEXT PRIMARY KEY REFERENCES artifacts(artifact_id),
    original_kind TEXT NOT NULL DEFAULT 'computed_evidence',
    payload_sha256 TEXT,
    receipt_digest TEXT,
    manifest_sha256 TEXT,
    manifest_is_lineage INTEGER NOT NULL DEFAULT 0 CHECK (manifest_is_lineage IN (0, 1))
) STRICT;

CREATE TABLE IF NOT EXISTS _imported_ceg_anchor_meta (
    artifact_id TEXT NOT NULL REFERENCES artifacts(artifact_id),
    locator TEXT NOT NULL DEFAULT '',
    profile_json TEXT NOT NULL DEFAULT '{{}}',
    PRIMARY KEY (artifact_id, locator)
) STRICT;

CREATE TABLE IF NOT EXISTS _imported_ceg_unlinked_anchors (
    anchor_id TEXT PRIMARY KEY,
    ord_idx INTEGER NOT NULL DEFAULT 0,
    artifact_id TEXT REFERENCES artifacts(artifact_id),
    anchor_json TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS _imported_ceg_claim_meta (
    claim_id TEXT PRIMARY KEY REFERENCES claims(claim_id),
    claim_extra_json TEXT NOT NULL DEFAULT '{{}}'
) STRICT;

CREATE TABLE IF NOT EXISTS _imported_ceg_edge_meta (
    claim_id TEXT NOT NULL,
    artifact_id TEXT NOT NULL,
    locator TEXT NOT NULL DEFAULT '',
    edge_extra_json TEXT NOT NULL DEFAULT '{{}}',
    PRIMARY KEY (claim_id, artifact_id, locator),
    FOREIGN KEY (claim_id, artifact_id, locator) REFERENCES claim_evidence(claim_id, artifact_id, locator)
) STRICT;

CREATE TABLE IF NOT EXISTS _imported_ceg_relation_meta (
    src_claim_id TEXT NOT NULL,
    dst_claim_id TEXT NOT NULL,
    relation TEXT NOT NULL,
    rel_extra_json TEXT NOT NULL DEFAULT '{{}}',
    PRIMARY KEY (src_claim_id, dst_claim_id, relation),
    FOREIGN KEY (src_claim_id, dst_claim_id, relation) REFERENCES claim_edges(src_claim_id, dst_claim_id, relation)
) STRICT;

CREATE TABLE IF NOT EXISTS _imported_ceg_uncertainties (
    item_id TEXT PRIMARY KEY,
    ord_idx INTEGER NOT NULL DEFAULT 0,
    subject_claim_id TEXT REFERENCES claims(claim_id),
    unc_json TEXT NOT NULL
) STRICT;

CREATE TABLE IF NOT EXISTS _imported_decision_meta (
    decision_id TEXT PRIMARY KEY REFERENCES decisions(decision_id),
    decision_extra_json TEXT NOT NULL DEFAULT '{{}}'
) STRICT;

CREATE TABLE IF NOT EXISTS _decision_bases (
    ord_idx INTEGER NOT NULL DEFAULT 0,
    decision_id TEXT NOT NULL REFERENCES decisions(decision_id),
    basis_kind TEXT NOT NULL CHECK (basis_kind IN ('decision', 'negative_result')),
    basis_id TEXT NOT NULL REFERENCES decisions(decision_id),
    basis_extra_json TEXT NOT NULL DEFAULT '{{}}',
    CHECK (decision_id != basis_id),
    PRIMARY KEY (decision_id, basis_kind, basis_id)
) STRICT;

CREATE TABLE IF NOT EXISTS _decision_forks (
    decision_id TEXT NOT NULL REFERENCES decisions(decision_id),
    alternative_id TEXT NOT NULL REFERENCES decisions(decision_id),
    relation TEXT NOT NULL CHECK (relation IN ('considered', 'explored', 'deferred', 'rejected')),
    fork_extra_json TEXT NOT NULL DEFAULT '{{}}',
    CHECK (decision_id != alternative_id),
    PRIMARY KEY (decision_id, alternative_id, relation)
) STRICT;

CREATE TABLE IF NOT EXISTS _decision_event_meta (
    event_seq INTEGER PRIMARY KEY REFERENCES decision_events(seq),
    event_extra_json TEXT NOT NULL DEFAULT '{{}}'
) STRICT;

CREATE TABLE IF NOT EXISTS _decision_correction_meta (
    corr_seq INTEGER PRIMARY KEY REFERENCES decision_corrections(seq),
    corr_extra_json TEXT NOT NULL DEFAULT '{{}}'
) STRICT;

CREATE TABLE IF NOT EXISTS _imported_ledger_manifest (
    manifest_key TEXT PRIMARY KEY,
    expected_sha256 TEXT NOT NULL,
    artifact_id TEXT REFERENCES artifacts(artifact_id)
) STRICT;

CREATE TABLE IF NOT EXISTS _imported_ledger_uncertainties (
    item_id TEXT PRIMARY KEY,
    ord_idx INTEGER NOT NULL DEFAULT 0,
    subject_decision_id TEXT REFERENCES decisions(decision_id),
    unc_json TEXT NOT NULL
) STRICT;
"""

SCHEMA_SQL = f"""
PRAGMA application_id = {ARK_SQLITE_APP_ID};
PRAGMA user_version = {ARK_SQLITE_USER_VERSION};
""" + _SCHEMA_DDL


def _key_text(value: str, field: str) -> str:
    """Reject controls before normalization can strip them or SQLite dumps can truncate at NUL."""
    if type(value) is not str:
        raise ValueError(f"{field} must be a string")
    if re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", value):
        raise ValueError(f"{field} must not contain NUL, other control characters or surrogate code points")
    return value


def _watch_name(watcher: str) -> str:
    return _require_str_id(_key_text(watcher, "watcher").strip(), "watcher")


def _validated_doi(raw: str) -> str:
    norm = normalize_doi(raw)
    if not norm or not DOI_RE.fullmatch(norm) or normalize_doi(norm) != norm:
        raise ValueError(f"Invalid DOI: {raw!r}")
    return norm


def _watch_key(watcher: str, item_key: str) -> str:
    raw = _key_text(item_key, "item_key")
    return _validated_doi(raw) if watcher == "retraction" else _require_str_id(raw, "item_key")


class ResearchStateDB(_StateCegDecisionMixin):
    """Single-file ACID research ledger, claim-evidence graph, provenance DAG, and watcher store."""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        *,
        readonly: bool = False,
        root: Optional[str | Path] = None,
    ) -> None:
        self.readonly = bool(readonly)
        self.root = Path(root) if root is not None else None
        raw_path = str(db_path)
        if raw_path == ":memory:":
            if self.readonly:
                raise ValueError("Cannot open transient ':memory:' database in read-only mode")
            self.db_path = ":memory:"
            self._resolved_path: Optional[Path] = None
        else:
            self._resolved_path = safe_path(raw_path, root=self.root)
            self.db_path = str(self._resolved_path)

        self._lock = threading.RLock()
        self._tls = threading.local()
        self._conns: list[sqlite3.Connection] = []
        self._closed = False
        self._mem_conn: Optional[sqlite3.Connection] = None

        if self.db_path == ":memory:":
            conn = sqlite3.connect(":memory:", timeout=10.0, isolation_level=None)
            configure_sqlite_connection(conn, readonly=False)
            conn.executescript(SCHEMA_SQL)
            self._mem_conn = conn
        elif self.readonly:
            # Verify database exists and carries ARK3 identity immediately without mutating anything
            conn = self._get_conn()
            assert conn is not None
        else:
            assert self._resolved_path is not None
            self._resolved_path.parent.mkdir(parents=True, exist_ok=True)
            self._resolved_path = safe_path(self._resolved_path, root=self.root)
            self.db_path = str(self._resolved_path)

            def _cold_init() -> None:
                with _SQLITE_INIT_LOCK:
                    conn = self._get_conn()
                    verify_or_claim_sqlite_identity(conn, readonly=False)
                    cur_mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
                    if cur_mode != "wal":
                        conn.execute("PRAGMA journal_mode = WAL")
                    conn.execute("PRAGMA synchronous = NORMAL")
                    prior_user_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        stmt_buf = ""
                        # Rewriting identical identity PRAGMAs increments SQLite's file change counter.
                        schema = _SCHEMA_DDL if prior_user_ver == ARK_SQLITE_USER_VERSION else SCHEMA_SQL
                        for raw_line in schema.splitlines(keepends=True):
                            if not stmt_buf.strip() and (not raw_line.strip() or raw_line.lstrip().startswith("--")):
                                continue
                            stmt_buf += raw_line
                            if sqlite3.complete_statement(stmt_buf):
                                conn.execute(stmt_buf)
                                stmt_buf = ""
                        if stmt_buf.strip():
                            conn.execute(stmt_buf)
                        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(doi_watch_state)").fetchall()}
                        if "confirmed_seq" not in cols:
                            conn.execute("ALTER TABLE doi_watch_state ADD COLUMN confirmed_seq INTEGER NOT NULL DEFAULT 0")
                            conn.execute(
                                "UPDATE doi_watch_state SET confirmed_seq = applied_seq WHERE confirmed_retracted IS NOT NULL AND confirmed_seq = 0"
                            )
                        ce_sql_row = conn.execute(
                            "SELECT sql FROM sqlite_master WHERE type='table' AND name='claim_edges'"
                        ).fetchone()
                        ce_trg_row = conn.execute(
                            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='trg_claim_edges_no_cycle'"
                        ).fetchone()
                        ce_sql = str(ce_sql_row[0] or "") if ce_sql_row else ""
                        ce_trg_sql = str(ce_trg_row[0] or "") if ce_trg_row else ""
                        if (0 < prior_user_ver < ARK_SQLITE_USER_VERSION) or ("corroborates" not in ce_sql) or ("WHEN NEW.relation" not in ce_trg_sql):
                            conn.execute("DROP TRIGGER IF EXISTS trg_claim_edges_no_cycle")
                            conn.execute("DROP TRIGGER IF EXISTS trg_claim_edges_immutable_upd")
                            conn.execute("DROP TRIGGER IF EXISTS trg_claim_edges_immutable_del")
                            conn.execute(
                                """
                                CREATE TABLE claim_edges_v4 (
                                    src_claim_id TEXT NOT NULL,
                                    dst_claim_id TEXT NOT NULL,
                                    relation TEXT NOT NULL CHECK (relation IN ('depends_on', 'refines', 'contradicts', 'corroborates', 'cites')),
                                    CHECK (src_claim_id != dst_claim_id),
                                    PRIMARY KEY (src_claim_id, dst_claim_id, relation),
                                    FOREIGN KEY (src_claim_id) REFERENCES claims(claim_id),
                                    FOREIGN KEY (dst_claim_id) REFERENCES claims(claim_id)
                                ) STRICT
                                """
                            )
                            conn.execute(
                                "INSERT INTO claim_edges_v4 (src_claim_id, dst_claim_id, relation) SELECT src_claim_id, dst_claim_id, relation FROM claim_edges"
                            )
                            conn.execute("DROP TABLE claim_edges")
                            conn.execute("ALTER TABLE claim_edges_v4 RENAME TO claim_edges")
                            conn.execute(
                                """
                                CREATE TRIGGER trg_claim_edges_no_cycle
                                BEFORE INSERT ON claim_edges
                                WHEN NEW.relation IN ('depends_on', 'refines')
                                BEGIN
                                    SELECT CASE WHEN EXISTS (
                                        WITH RECURSIVE reach(node) AS (
                                            SELECT NEW.dst_claim_id
                                            UNION
                                            SELECT e.dst_claim_id FROM claim_edges e
                                            JOIN reach r ON e.src_claim_id = r.node
                                            WHERE e.relation IN ('depends_on', 'refines')
                                        )
                                        SELECT 1 FROM reach WHERE node = NEW.src_claim_id
                                    ) THEN RAISE(ABORT, 'Cycle detected in claim_edges') END;
                                END
                                """
                            )
                            conn.execute(
                                """
                                CREATE TRIGGER trg_claim_edges_immutable_upd
                                BEFORE UPDATE ON claim_edges
                                BEGIN
                                    SELECT RAISE(ABORT, 'claim_edges table is append-only');
                                END
                                """
                            )
                            conn.execute(
                                """
                                CREATE TRIGGER trg_claim_edges_immutable_del
                                BEFORE DELETE ON claim_edges
                                BEGIN
                                    SELECT RAISE(ABORT, 'claim_edges table is append-only');
                                END
                                """
                            )
                            # Backfill legacy v3 decision_events.verdict_override rows for decisions without explicit corrections
                            legacy_overrides = conn.execute(
                                """
                                SELECT decision_id, new_state, reason, verdict_override
                                FROM decision_events
                                WHERE verdict_override IS NOT NULL
                                  AND decision_id NOT IN (SELECT DISTINCT decision_id FROM decision_corrections)
                                ORDER BY seq ASC
                                """
                            ).fetchall()
                            for ov_row in legacy_overrides:
                                conn.execute(
                                    """
                                    INSERT INTO decision_corrections (decision_id, verdict, rationale, artifact_id)
                                    VALUES (?, ?, ?, NULL)
                                    """,
                                    (
                                        str(ov_row["decision_id"]),
                                        str(ov_row["verdict_override"]),
                                        f"Lifecycle transition ({ov_row['new_state']}:{ov_row['reason']}) verdict override",
                                    ),
                                )
                            conn.execute(f"PRAGMA user_version = {ARK_SQLITE_USER_VERSION}")
                        conn.execute("COMMIT")
                    except BaseException:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                        raise

            run_with_sqlite_retry(_cold_init)

    def __enter__(self) -> "ResearchStateDB":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _get_conn(self) -> sqlite3.Connection:
        if self._closed:
            raise RuntimeError("ResearchStateDB is closed")
        if self._mem_conn is not None:
            configure_sqlite_connection(self._mem_conn, readonly=False)
            return self._mem_conn
        conn = getattr(self._tls, "conn", None)
        if conn is not None:
            configure_sqlite_connection(conn, readonly=self.readonly)
            return conn
        assert self._resolved_path is not None
        checked = safe_path(self._resolved_path, root=self.root)
        if self.readonly:
            if not checked.is_file():
                raise FileNotFoundError(f"Research state database not found: {checked}")
            conn = sqlite3.connect(checked.as_uri() + "?mode=ro", uri=True, timeout=10.0, isolation_level=None)
            try:
                configure_sqlite_connection(conn, readonly=True)
                verify_or_claim_sqlite_identity(conn, readonly=True)
            except BaseException:
                conn.close()
                raise
        else:
            conn = sqlite3.connect(str(checked), timeout=10.0, isolation_level=None)
            try:
                configure_sqlite_connection(conn, readonly=False)
                conn.execute("PRAGMA synchronous = NORMAL")
            except BaseException:
                conn.close()
                raise
        with self._lock:
            self._conns.append(conn)
        self._tls.conn = conn
        return conn

    def close(self) -> None:
        with self._lock:
            self._closed = True
            if self._mem_conn is not None:
                self._mem_conn.close()
                self._mem_conn = None
            for c in self._conns:
                try:
                    c.close()
                except Exception:
                    pass
            self._conns.clear()
            if hasattr(self._tls, "conn"):
                delattr(self._tls, "conn")

    def _tx_depth(self) -> int:
        return int(getattr(self._tls, "tx_depth", 0))

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Explicit reentrant write unit-of-work; nested calls use SQLite SAVEPOINTs."""
        if self.readonly:
            raise PermissionError("Cannot start a write transaction on a read-only ResearchStateDB")
        conn = self._get_conn()
        depth = self._tx_depth()
        if depth == 0:
            run_with_sqlite_retry(lambda: conn.execute("BEGIN IMMEDIATE"))
            self._tls.tx_depth = 1
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                self._tls.tx_depth = 0
        else:
            sp = f"uow_sp_{depth}"
            conn.execute(f"SAVEPOINT {sp}")
            self._tls.tx_depth = depth + 1
            try:
                yield conn
                conn.execute(f"RELEASE SAVEPOINT {sp}")
            except BaseException:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                conn.execute(f"RELEASE SAVEPOINT {sp}")
                raise
            finally:
                self._tls.tx_depth = depth

    @contextmanager
    def _read_snapshot(self) -> Iterator[sqlite3.Connection]:
        """Consistent MVCC read transaction preventing torn reads across multi-table SELECTs."""
        conn = self._get_conn()
        if conn.in_transaction or self._tx_depth() > 0:
            yield conn
            return
        conn.execute("BEGIN DEFERRED")
        try:
            yield conn
        finally:
            if conn.in_transaction:
                conn.execute("COMMIT")

    @staticmethod
    def _assert_acyclic(conn: sqlite3.Connection, table: str, src_col: str, dst_col: str, start: str, target: str) -> None:
        if start == target:
            raise ValueError(f"Self-loop rejected in {table}: {start!r}")
        row = conn.execute(
            f"""
            WITH RECURSIVE reach(node) AS (
                SELECT ?
                UNION
                SELECT e.{dst_col} FROM {table} e JOIN reach r ON e.{src_col} = r.node
            )
            SELECT 1 FROM reach WHERE node = ? LIMIT 1
            """,
            (target, start),
        ).fetchone()
        if row is not None:
            raise ValueError(f"Cycle detected in {table}: adding {start!r} -> {target!r} creates a loop")

    @staticmethod
    def _validate_artifact_semantics(
        artifact_id: Any,
        kind: Any,
        payload: Any,
        expected_sha256: Optional[str] = None,
        *,
        authoritative_artifacts: Optional[Mapping[str, tuple[str, str, Any]]] = None,
        receipts: Any = None,
        content_payloads: Any = None,
    ) -> tuple[str, str, str, str]:
        aid = _require_str_id(artifact_id, "artifact_id")
        k = _require_trimmed_text(kind, "kind")
        if k not in ALLOWED_ARTIFACT_KINDS:
            raise ValueError(f"Unknown artifact kind {k!r}; allowed={sorted(ALLOWED_ARTIFACT_KINDS)}")
        pmap = _require_mapping(payload, "payload")
        plain_payload = thaw(pmap)
        dec_cp = decode_content_payloads_map(content_payloads) if content_payloads is not None else None
        schema_file = KIND_SCHEMA_MAP.get(k)
        if schema_file is not None:
            errs = list(validate_schema(plain_payload, schema_file))
            if not errs and k == "claim_evidence_graph":
                errs.extend(
                    validate_ceg_semantics(
                        dict(plain_payload),
                        receipts=receipts,
                        content_payloads=content_payloads,
                        authoritative_artifacts=authoritative_artifacts,
                    )["semantic_errors"]
                )
            elif not errs and k == "decision_ledger":
                errs.extend(
                    validate_decision_ledger_semantics(
                        plain_payload,
                        receipts=receipts,
                        content_payloads=content_payloads,
                        authoritative_artifacts=authoritative_artifacts,
                    )
                )
            elif not errs and k == "lineage_receipt":
                errs.extend(validate_lineage_receipt_semantics(plain_payload, decoded_content=dec_cp))
            elif not errs and k == "computation_artifact":
                errs.extend(validate_computation_artifact_semantics(plain_payload))
            if errs:
                raise ValueError(f"Schema validation failed for {k} ({aid}): {'; '.join(errs[:5])}")
        elif k in ("computed_evidence", "table_cell", "statistic_artifact"):
            has_concrete_val = bool(plain_payload) and any(v is not None for v in plain_payload.values())
            if not has_concrete_val:
                raise ValueError(f"Artifact kind {k!r} ({aid}) requires at least one non-null concrete field value")
        cjson = canonical_json(plain_payload)
        digest = sha256_hex(cjson)
        if expected_sha256 is not None:
            exp = _require_trimmed_text(expected_sha256, "payload_sha256").lower()
            if exp != digest:
                raise ValueError(f"Payload SHA-256 mismatch on {aid!r}: expected {exp}, computed {digest}")
        return aid, k, cjson, digest

    @staticmethod
    def _check_artifact_replay(conn, aid, k, digest):
        existing = conn.execute(
            "SELECT payload_sha256, kind FROM artifacts WHERE artifact_id = ?", (aid,)
        ).fetchone()
        if existing is not None and (existing["payload_sha256"] != digest or existing["kind"] != k):
            raise ValueError(
                f"Artifact collision for {aid!r}: stored kind={existing['kind']!r}/sha={existing['payload_sha256'][:12]} "
                f"vs incoming kind={k!r}/sha={digest[:12]}"
            )
        return existing is not None

    @staticmethod
    def _artifact_authority(conn, kind):
        if str(kind).strip() not in ("claim_evidence_graph", "decision_ledger"):
            return None
        return {
            r["artifact_id"]: (r["kind"], r["payload_sha256"], json.loads(r["payload_json"]))
            for r in conn.execute("SELECT artifact_id, kind, payload_sha256, payload_json FROM artifacts")
        }

    def _admit_artifact_in_tx(
        self,
        conn: sqlite3.Connection,
        artifact_id: Any,
        kind: Any,
        payload: Any,
        *,
        expected_sha256: Optional[str] = None,
        parents: Iterable[Any] = (),
        relation: Any = "derived_from",
        receipts: Any = None,
        content_payloads: Any = None,
    ) -> Mapping[str, Any]:
        aid, k, cjson, digest = self._validate_artifact_semantics(
            artifact_id,
            kind,
            payload,
            expected_sha256,
            authoritative_artifacts=self._artifact_authority(conn, kind),
            receipts=receipts,
            content_payloads=content_payloads,
        )
        rel = _require_trimmed_text(relation, "relation")
        if rel not in ALLOWED_LINEAGE_RELATIONS:
            raise ValueError(f"Invalid lineage relation {rel!r}; allowed={sorted(ALLOWED_LINEAGE_RELATIONS)}")
        parent_ids = [_require_str_id(pid, "parent_id") for pid in parents]

        replayed = self._check_artifact_replay(conn, aid, k, digest)
        if not replayed:
            conn.execute(
                "INSERT INTO artifacts (artifact_id, kind, payload_json, payload_sha256) VALUES (?, ?, ?, ?)",
                (aid, k, cjson, digest),
            )

        for pid in parent_ids:
            self._assert_acyclic(conn, "lineage_edges", "child_id", "parent_id", aid, pid)
            conn.execute(
                """
                INSERT INTO lineage_edges (child_id, parent_id, relation)
                VALUES (?, ?, ?)
                ON CONFLICT(child_id, parent_id, relation) DO NOTHING
                """,
                (aid, pid, rel),
            )
        return freeze({
            "artifact_id": aid,
            "kind": k,
            "status": "accepted",
            "replayed": replayed,
            "payload_sha256": digest,
        })

    def register_work(
        self,
        work_id: str,
        title: str,
        *,
        doi: Optional[str] = None,
        arxiv_id: Optional[str] = None,
        year: Optional[int] = None,
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> Mapping[str, Any]:
        wid = _require_str_id(work_id, "work_id")
        clean_title = nfc_compact(_require_trimmed_text(title, "title"))
        norm_doi = _validated_doi(_key_text(doi, "doi")) if doi is not None else None
        norm_arxiv = None
        if arxiv_id is not None:
            # Keep accepting uppercase version markers on modern identifiers.
            raw_ax = _key_text(arxiv_id, "arxiv_id").lower()
            parsed_ax = normalize_identifier(raw_ax)
            if parsed_ax["type"] != "arxiv":
                raise ValueError(f"Invalid arxiv_id: {arxiv_id!r}")
            norm_arxiv = str(parsed_ax["value"]).lower()
        if year is not None and (type(year) is not int):
            raise TypeError("year must be int or None")
        meta_json = canonical_json(metadata or {})

        with self.transaction() as conn:
            existing = conn.execute("SELECT title, doi, arxiv_id FROM works WHERE work_id = ?", (wid,)).fetchone()
            if existing is not None:
                if existing["title"] != clean_title or existing["doi"] != norm_doi or existing["arxiv_id"] != norm_arxiv:
                    raise ValueError(f"Conflicting work registration for {wid!r}")
            else:
                conn.execute(
                    "INSERT INTO works (work_id, doi, arxiv_id, title, year, metadata_json) VALUES (?, ?, ?, ?, ?, ?)",
                    (wid, norm_doi, norm_arxiv, clean_title, year, meta_json),
                )
        return freeze({"work_id": wid, "title": clean_title, "doi": norm_doi, "arxiv_id": norm_arxiv})

    def extract_authoritative_artifacts(self) -> dict[str, tuple[str, str, Any]]:
        with self._read_snapshot() as conn:
            imp_map: dict[str, dict[str, Any]] = {}
            has_imp = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_imported_artifact_meta'"
                ).fetchone()
                is not None
            )
            if has_imp:
                for ir in conn.execute("SELECT * FROM _imported_artifact_meta").fetchall():
                    imp_map[str(ir["artifact_id"])] = dict(ir)
            out: dict[str, tuple[str, str, Any]] = {}
            undigested_im: list[dict[str, Any]] = []
            for r in conn.execute("SELECT artifact_id, kind, payload_sha256, payload_json FROM artifacts").fetchall():
                aid = str(r["artifact_id"])
                if aid in imp_map:
                    im = imp_map[aid]
                    if not (im.get("payload_sha256") or im.get("manifest_sha256") or im.get("receipt_digest")):
                        undigested_im.append(im)
                    eff_sha = str(im.get("payload_sha256") or im.get("manifest_sha256") or im.get("receipt_digest") or r["payload_sha256"])
                    out[aid] = ("_imported_placeholder", eff_sha, im)
                else:
                    out[aid] = (str(r["kind"]), str(r["payload_sha256"]), json.loads(str(r["payload_json"])))
            has_lman = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='_imported_ledger_manifest'"
                ).fetchone()
                is not None
            )
            if has_lman:
                for mr in conn.execute("SELECT manifest_key, expected_sha256, artifact_id FROM _imported_ledger_manifest WHERE artifact_id IS NULL").fetchall():
                    mk = str(mr["manifest_key"])
                    ms = str(mr["expected_sha256"]).lower()
                    out[f"_manifest_claim:{mk}"] = ("_imported_manifest_claim", ms, {"manifest_key": mk, "expected_sha256": ms})
            add_decision_authority(self, conn, out, undigested_im)
        return out

    def register_artifact(
        self,
        artifact_id: str,
        kind: str,
        payload: Mapping[str, Any],
        *,
        receipts: Any = None,
        content_payloads: Any = None,
    ) -> Mapping[str, Any]:
        with self.transaction() as conn:
            return self._admit_artifact_in_tx(
                conn,
                artifact_id,
                kind,
                payload,
                receipts=receipts,
                content_payloads=content_payloads,
            )

    def batch_ingest(self, items: Iterable[Mapping[str, Any]], atomic: bool = True) -> tuple[Mapping[str, Any], ...]:
        if type(atomic) is not bool:
            raise TypeError(f"atomic must be bool, got {type(atomic).__name__}")
        batch = list(items)
        if atomic:
            batch = prepare_atomic_artifact_batch(batch)
        out: list[Mapping[str, Any]] = []
        with self.transaction() as conn:
            for idx, item in enumerate(batch):
                if not isinstance(item, collections.abc.Mapping):
                    if atomic:
                        raise TypeError(f"items[{idx}] must be an object/mapping")
                    out.append(freeze({"artifact_id": "", "status": "rejected", "error": "item must be an object/mapping"}))
                    continue
                sp = f"batch_sp_{idx}"
                conn.execute(f"SAVEPOINT {sp}")
                try:
                    rec = self._admit_artifact_in_tx(
                        conn,
                        item.get("artifact_id"),
                        item.get("kind"),
                        item.get("payload"),
                        expected_sha256=item.get("payload_sha256"),
                        parents=item.get("parents") or (),
                        relation=item.get("relation", "derived_from"),
                        receipts=item.get("receipts"),
                        content_payloads=item.get("content_payloads"),
                    )
                    conn.execute(f"RELEASE SAVEPOINT {sp}")
                    out.append(rec)
                except Exception as exc:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                    conn.execute(f"RELEASE SAVEPOINT {sp}")
                    if atomic:
                        raise
                    raw_id = item.get("artifact_id")
                    safe_id = raw_id if type(raw_id) is str else ""
                    out.append(freeze({"artifact_id": safe_id, "status": "rejected", "error": str(exc)}))
        return tuple(out)

    def trace_lineage(self, artifact_id: str, *, max_vm_steps: int = 500_000) -> tuple[str, ...]:
        aid = _require_str_id(artifact_id, "artifact_id")
        with self._read_snapshot() as conn:
            steps = 0

            def _budget() -> int:
                nonlocal steps
                steps += 1
                return 1 if steps > max_vm_steps else 0

            conn.set_progress_handler(_budget, 1000)
            try:
                rows = conn.execute(
                    """
                    WITH RECURSIVE anc(id) AS (
                        SELECT parent_id FROM lineage_edges WHERE child_id = ?
                        UNION
                        SELECT e.parent_id FROM lineage_edges e JOIN anc a ON e.child_id = a.id
                    )
                    SELECT id FROM anc ORDER BY id
                    """,
                    (aid,),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc).lower():
                    raise RuntimeError(f"Lineage trace exceeded VM step budget for {aid!r}") from exc
                raise
            finally:
                conn.set_progress_handler(None, 0)
            return tuple(str(r["id"]) for r in rows)

    def trace_lineage_verified(self, artifact_id: str, *, max_vm_steps: int = 500_000) -> dict[str, Any]:
        """Trace ancestor DAG and verify stored payload SHA-256 integrity inside a single MVCC read snapshot."""
        aid = _require_str_id(artifact_id, "artifact_id")
        with self._read_snapshot() as conn:
            steps = 0

            def _budget() -> int:
                nonlocal steps
                steps += 1
                return 1 if steps > max_vm_steps else 0

            conn.set_progress_handler(_budget, 1000)
            try:
                anc_rows = conn.execute(
                    """
                    WITH RECURSIVE anc(id) AS (
                        SELECT parent_id FROM lineage_edges WHERE child_id = ?
                        UNION
                        SELECT e.parent_id FROM lineage_edges e JOIN anc a ON e.child_id = a.id
                    )
                    SELECT id FROM anc ORDER BY id
                    """,
                    (aid,),
                ).fetchall()
            except sqlite3.OperationalError as exc:
                if "interrupted" in str(exc).lower():
                    raise RuntimeError(f"Lineage trace exceeded VM step budget for {aid!r}") from exc
                raise
            finally:
                conn.set_progress_handler(None, 0)

            ancestors = tuple(str(r["id"]) for r in anc_rows)
            all_nodes = (aid, *ancestors)
            art_rows = {
                str(r["artifact_id"]): (str(r["payload_json"]), str(r["payload_sha256"]))
                for r in conn.execute(
                    f"SELECT artifact_id, payload_json, payload_sha256 FROM artifacts WHERE artifact_id IN ({','.join('?' for _ in all_nodes)})",
                    all_nodes,
                ).fetchall()
            }
            if aid not in art_rows:
                return {
                    "artifact_id": aid,
                    "ancestors": list(ancestors),
                    "root_ancestors": [],
                    "chain_length": 0,
                    "verification_status": "missing_input",
                }
            edge_rows = conn.execute(
                f"SELECT child_id, parent_id FROM lineage_edges WHERE child_id IN ({','.join('?' for _ in all_nodes)})",
                all_nodes,
            ).fetchall()

        all_nodes_set = set(all_nodes)
        parents_map: dict[str, list[str]] = {n: [] for n in all_nodes}
        unclosed_edge = False
        for er in edge_rows:
            c_id, p_id = str(er["child_id"]), str(er["parent_id"])
            if p_id not in all_nodes_set:
                unclosed_edge = True
            if c_id in parents_map:
                parents_map[c_id].append(p_id)

        missing_any = unclosed_edge or any(n not in art_rows for n in all_nodes)
        corrupted_any = False
        for n in all_nodes:
            if n in art_rows:
                p_json, p_sha = art_rows[n]
                if sha256_hex(p_json) != p_sha.lower():
                    corrupted_any = True
                    break

        if corrupted_any:
            v_status = "corrupted"
        elif missing_any:
            v_status = "missing_input"
        else:
            v_status = "intact"

        roots = sorted(n for n in ancestors if not parents_map.get(n))
        memo_depth: dict[str, int] = {}

        def _depth(node: str, visiting: set[str]) -> int:
            if node in memo_depth:
                return memo_depth[node]
            ps = parents_map.get(node) or []
            if not ps:
                memo_depth[node] = 0
                return 0
            best = 0
            for p in ps:
                if p not in visiting:
                    best = max(best, 1 + _depth(p, visiting | {p}))
            memo_depth[node] = best
            return best

        chain_len = _depth(aid, {aid})
        return {
            "artifact_id": aid,
            "ancestors": list(ancestors),
            "root_ancestors": roots,
            "chain_length": chain_len,
            "verification_status": v_status,
        }

    def reserve_watch_seq(self, watcher: str, item_key: str) -> int:
        """Reserve a monotonic observation sequence BEFORE network I/O to enforce chronological CAS."""
        w = _watch_name(watcher)
        k = _watch_key(w, item_key)
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO doi_watch_state (watcher, item_key, reserved_seq)
                VALUES (?, ?, 1)
                ON CONFLICT(watcher, item_key) DO UPDATE SET reserved_seq = doi_watch_state.reserved_seq + 1
                """,
                (w, k),
            )
            row = conn.execute(
                "SELECT reserved_seq FROM doi_watch_state WHERE watcher = ? AND item_key = ?",
                (w, k),
            ).fetchone()
            return int(row["reserved_seq"])

    def commit_watch_observation(
        self,
        watcher: str,
        item_key: str,
        *,
        seq: int,
        status: str,
        signals: Iterable[str] = (),
        signals_complete: bool = True,
        truncated: bool = False,
        error: Optional[str] = None,
    ) -> Mapping[str, Any]:
        """CAS-merge a 3-state observation ('retracted' | 'not_retracted' | 'unknown') without erasing confirmed state."""
        w = _watch_name(watcher)
        k = _watch_key(w, item_key)
        if error is not None and (not isinstance(error, str) or "\x00" in error):
            raise ValueError("error must be None or a string without NUL")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
            raise ValueError(f"Watch observation seq must be a positive integer, got {seq!r}")
        if status not in ("retracted", "not_retracted", "unknown"):
            raise ValueError(f"Invalid watch observation status: {status!r}")
        sig_list = sorted({str(s) for s in signals if str(s).strip()})
        sig_json = canonical_json(sig_list)
        trunc_int = 1 if truncated else 0
        commit_digest = sha256_hex(
            canonical_json(
                {
                    "status": status,
                    "signals": sig_list,
                    "signals_complete": bool(signals_complete),
                    "truncated": bool(truncated),
                }
            )
        )

        with self.transaction() as conn:
            prior_commit = conn.execute(
                "SELECT commit_digest, snapshot_json FROM doi_watch_commits WHERE watcher = ? AND item_key = ? AND seq = ?",
                (w, k, seq),
            ).fetchone()
            if prior_commit is not None:
                if str(prior_commit["commit_digest"]) != commit_digest:
                    raise ValueError(
                        f"Conflicting watch observation replay for ({w!r}, {k!r}, seq={seq})"
                    )
                idem = json.loads(str(prior_commit["snapshot_json"]))
                idem["changed"] = False
                return freeze(idem)

            prev = conn.execute(
                """
                SELECT current_status, confirmed_retracted, signals_json, reserved_seq, applied_seq,
                       confirmed_seq, observation_version, truncated, last_error, unacked_delta_json
                FROM doi_watch_state WHERE watcher = ? AND item_key = ?
                """,
                (w, k),
            ).fetchone()

            prev_applied = int(prev["applied_seq"]) if prev is not None else 0
            prev_conf_seq = int(prev["confirmed_seq"]) if prev is not None else 0
            prev_conf = prev["confirmed_retracted"] if prev is not None else None
            prev_sigs_list = json.loads(str(prev["signals_json"])) if prev is not None else []
            prev_sigs = canonical_json(prev_sigs_list)
            prev_ver = int(prev["observation_version"]) if prev is not None else 0
            prev_unacked = prev["unacked_delta_json"] if prev is not None else None
            prev_status = str(prev["current_status"]) if prev is not None else "unknown"

            is_stale = (status == "unknown" and seq < prev_applied) or (
                status != "unknown" and seq < prev_conf_seq
            )
            if prev is not None and is_stale:
                stale_obj = {
                    "doi": k,
                    "changed": False,
                    "stale_ignored": True,
                    "status": prev_status,
                    "is_retracted": bool(prev_conf) if prev_conf is not None else None,
                    "version": prev_ver,
                    "signals": prev_sigs_list,
                    "truncated": bool(trunc_int),
                }
                conn.execute(
                    "INSERT INTO doi_watch_commits (watcher, item_key, seq, commit_digest, snapshot_json) VALUES (?, ?, ?, ?, ?)",
                    (w, k, seq, commit_digest, canonical_json(stale_obj)),
                )
                return freeze(stale_obj)

            new_applied = max(prev_applied, seq)
            eff_trunc = int(prev["truncated"]) if (prev is not None and seq < prev_applied) else trunc_int
            eff_error = prev["last_error"] if (prev is not None and seq < prev_applied) else error
            if status == "unknown":
                # Offline or unavailable observation: NEVER overwrite confirmed_retracted or prior signals
                new_conf = prev_conf
                new_conf_seq = prev_conf_seq
                merged_sigs = sorted(set(prev_sigs_list) | set(sig_list)) if sig_list else prev_sigs_list
                new_sigs = canonical_json(merged_sigs)
                new_current_status = "unknown"
                changed = new_sigs != prev_sigs
                new_ver = prev_ver + 1 if changed else prev_ver
            else:
                obs_flag = 1 if status == "retracted" else 0
                # If a newer unknown observation already arrived (seq < prev_applied), keep current_status='unknown'
                # while recording the newly confirmed historical truth at confirmed_seq = seq and preserving newer diagnostics.
                new_current_status = prev_status if seq < prev_applied else status
                new_conf = obs_flag
                new_conf_seq = max(prev_conf_seq, seq)
                if seq < prev_applied or not signals_complete:
                    merged_sigs = sorted(set(prev_sigs_list) | set(sig_list))
                else:
                    merged_sigs = sig_list
                new_sigs = canonical_json(merged_sigs)
                changed = (prev_conf is None) or (int(prev_conf) != obs_flag) or (prev_sigs != new_sigs)
                new_ver = prev_ver + 1 if (changed or prev_ver == 0) else prev_ver

            delta_obj = {
                "doi": k,
                "changed": changed,
                "stale_ignored": False,
                "status": new_current_status,
                "is_retracted": bool(new_conf) if new_conf is not None else None,
                "version": new_ver,
                "signals": json.loads(new_sigs),
                "truncated": bool(eff_trunc),
                "error": eff_error,
            }
            new_unacked = canonical_json(delta_obj) if changed else prev_unacked
            new_reserved = max(seq, int(prev["reserved_seq"]) if prev is not None else seq)

            conn.execute(
                """
                INSERT INTO doi_watch_state (
                    watcher, item_key, current_status, confirmed_retracted, signals_json,
                    reserved_seq, applied_seq, confirmed_seq, observation_version, truncated, last_error, unacked_delta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(watcher, item_key) DO UPDATE SET
                    current_status = excluded.current_status,
                    confirmed_retracted = excluded.confirmed_retracted,
                    signals_json = excluded.signals_json,
                    reserved_seq = excluded.reserved_seq,
                    applied_seq = excluded.applied_seq,
                    confirmed_seq = excluded.confirmed_seq,
                    observation_version = excluded.observation_version,
                    truncated = excluded.truncated,
                    last_error = excluded.last_error,
                    unacked_delta_json = excluded.unacked_delta_json
                """,
                (
                    w, k, new_current_status, new_conf, new_sigs,
                    new_reserved, new_applied, new_conf_seq, new_ver, eff_trunc, eff_error, new_unacked,
                ),
            )
            conn.execute(
                "INSERT INTO doi_watch_commits (watcher, item_key, seq, commit_digest, snapshot_json) VALUES (?, ?, ?, ?, ?)",
                (w, k, seq, commit_digest, canonical_json(delta_obj)),
            )
            return freeze(delta_obj)

    def drain_unacked_watch_deltas(self, watcher: str, keys: Optional[Iterable[str]] = None) -> list[dict[str, Any]]:
        """Atomically fetch and acknowledge pending watch deltas so partial batch timeouts never drop alerts."""
        w = _watch_name(watcher)
        normalize = _validated_doi if w == "retraction" else str.strip
        key_filter = {normalize(_key_text(k, "item_key")) for k in keys} if keys is not None else None
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT item_key, unacked_delta_json FROM doi_watch_state WHERE watcher = ? AND unacked_delta_json IS NOT NULL ORDER BY item_key",
                (w,),
            ).fetchall()
            deltas: list[dict[str, Any]] = []
            for r in rows:
                ik = str(r["item_key"])
                if key_filter is not None and ik not in key_filter:
                    continue
                deltas.append(json.loads(str(r["unacked_delta_json"])))
                conn.execute(
                    "UPDATE doi_watch_state SET unacked_delta_json = NULL WHERE watcher = ? AND item_key = ?",
                    (w, ik),
                )
            return deltas

    def update_doi_watch(self, watcher: str, doi: str, is_retracted: Optional[bool], signals: Iterable[str] = ()) -> Mapping[str, Any]:
        """Convenience single-step wrapper over reserve_watch_seq + commit_watch_observation."""
        seq = self.reserve_watch_seq(watcher, doi)
        status = "unknown" if is_retracted is None else ("retracted" if is_retracted else "not_retracted")
        res = self.commit_watch_observation(watcher, doi, seq=seq, status=status, signals=signals)
        if res["changed"]:
            self.drain_unacked_watch_deltas(watcher, [doi])
        return res

    def import_legacy_watch_json(self, watcher: str, legacy_payload: Any) -> dict[str, Any]:
        """One-time migration helper importing v2.4.x JSON watch state into SQLite STRICT tables."""
        return self._apply_legacy_watch(*self._prepare_legacy_watch(watcher, legacy_payload))

    @staticmethod
    def _prepare_legacy_watch(watcher: str, legacy_payload: Any) -> tuple[str, dict[str, _LegacyWatchSpec], int]:
        w = _watch_name(watcher)
        by_norm: dict[str, _LegacyWatchSpec] = {}
        unchanged = 0
        if w == "retraction":
            if not isinstance(legacy_payload, Mapping):
                raise ValueError("Legacy retraction watch JSON must be a JSON object mapping DOI -> snapshot")
            items = legacy_payload.get("dois", legacy_payload.get("items", legacy_payload))
            if not isinstance(items, Mapping):
                raise ValueError("Legacy retraction 'dois' or 'items' must be a JSON object")
            for key, entry in items.items():
                if key in ("schema_version", "updated_at", "watcher"):
                    continue
                norm_doi = _watch_key(w, key)
                spec = _legacy_retraction_spec(key, entry)
                if norm_doi not in by_norm:
                    by_norm[norm_doi] = spec
                elif by_norm[norm_doi] != spec:
                    raise ValueError(f"Conflicting legacy retraction snapshots for {norm_doi!r}")
                else:
                    unchanged += 1
        else:
            seen_list = legacy_payload
            if isinstance(legacy_payload, Mapping):
                if "seen_ids" not in legacy_payload and "seen" not in legacy_payload:
                    raise ValueError("Legacy literature watch JSON object must contain 'seen_ids' or 'seen'")
                seen_list = legacy_payload.get("seen_ids", legacy_payload.get("seen"))
                if isinstance(seen_list, Mapping):
                    seen_list = list(seen_list)
            if not isinstance(seen_list, (list, tuple)):
                raise ValueError("Legacy literature seen list must be an array")
            for raw_id in seen_list:
                sid = canonical_literature_watch_key(_key_text(raw_id, "raw_id"))
                if sid in by_norm:
                    unchanged += 1
                elif sid:
                    by_norm[_watch_key(w, sid)] = (False, "not_retracted", 0, ("legacy_import",), 0)
        return w, by_norm, unchanged

    def _apply_legacy_watch(self, w: str, by_norm: dict[str, _LegacyWatchSpec], unchanged: int) -> dict[str, Any]:
        # Compare the state after observation and acknowledgement, not just the input.
        pending = []
        with self._read_snapshot() as conn:
            for key, spec in by_norm.items():
                prev = conn.execute(
                    "SELECT current_status, confirmed_retracted, signals_json, truncated, last_error, unacked_delta_json "
                    "FROM doi_watch_state WHERE watcher = ? AND item_key = ?", (w, key),
                ).fetchone()
                if prev is not None:
                    if w == "retraction":
                        retained, status, conf, sigs, trunc = spec
                        if status == "unknown" and not retained:
                            conf = prev["confirmed_retracted"]
                            sigs = tuple(sorted(set(json.loads(prev["signals_json"])) | set(sigs)))
                        matches = tuple(prev) == (status, conf, canonical_json(sigs), trunc, None, None)
                    else:
                        matches = prev["unacked_delta_json"] is None
                    if matches:
                        unchanged += 1
                        continue
                pending.append((key, spec))

        if pending:
            with self.transaction():
                for key, (retained, status, conf, sigs, trunc) in pending:
                    if retained:
                        seq = self.reserve_watch_seq(w, key)
                        base = "retracted" if conf else "not_retracted"
                        self.commit_watch_observation(w, key, seq=seq, status=base, signals=sigs, truncated=bool(trunc))
                    seq = self.reserve_watch_seq(w, key)
                    self.commit_watch_observation(w, key, seq=seq, status=status, signals=sigs, truncated=bool(trunc))
                    self.drain_unacked_watch_deltas(w, [key])
        return {"watcher": w, "imported_count": len(pending), "unchanged_count": unchanged}

    def _store_scope_id(self) -> str:
        if self.db_path == ":memory:":
            return f"memory:{id(self)}"
        assert self._resolved_path is not None
        return f"file:{os.path.normcase(str(self._resolved_path))}"

    def record_kernel_execution(
        self,
        execution_id: str,
        tool_name: str,
        kernel_version: str,
        verification_scope: str,
        consistent: Optional[bool],
        executed_at: str,
        inputs: Mapping[str, Any],
        outputs: Mapping[str, Any],
    ) -> dict[str, Any]:
        eid = _require_str_id(execution_id, "execution_id")
        tname = _require_trimmed_text(tool_name, "tool_name")
        kver = _require_trimmed_text(kernel_version, "kernel_version")
        vscope = _require_trimmed_text(verification_scope, "verification_scope")
        exec_at = _require_trimmed_text(executed_at, "executed_at")
        cons_int: Optional[int] = None
        if consistent is not None:
            if type(consistent) is not bool:
                raise TypeError("consistent must be bool or None")
            cons_int = 1 if consistent else 0
        in_json = canonical_json(inputs)
        in_sha = sha256_hex(in_json)
        out_json = canonical_json(outputs)
        out_sha = sha256_hex(out_json)
        expected_id = compute_kernel_execution_id(tname, kver, vscope, consistent, exec_at, in_sha, out_sha)
        if eid != expected_id:
            raise ValueError(f"Invalid execution_id {eid!r}; expected {expected_id!r}")
        store_scope = self._store_scope_id()
        mac = _compute_kernel_exec_hmac(
            store_scope, eid, tname, kver, vscope, consistent, exec_at, in_sha, out_sha
        )
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM kernel_executions WHERE execution_id = ?",
                (eid,),
            ).fetchone()
            if existing is not None:
                verified_existing = _verify_execution_row_dict(existing, store_scope=store_scope)
                if (
                    verified_existing["tool_name"] != tname
                    or verified_existing["kernel_version"] != kver
                    or verified_existing["verification_scope"] != vscope
                    or verified_existing["consistent"] != consistent
                    or verified_existing["executed_at"] != exec_at
                    or verified_existing["inputs_sha256"] != in_sha
                    or verified_existing["outputs_sha256"] != out_sha
                ):
                    raise ValueError(f"Execution receipt collision/tamper on execution_id {eid!r}")
            else:
                conn.execute(
                    """
                    INSERT INTO kernel_executions
                    (execution_id, tool_name, kernel_version, verification_scope, consistent, executed_at, inputs_json, inputs_sha256, outputs_json, outputs_sha256, auth_hmac)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (eid, tname, kver, vscope, cons_int, exec_at, in_json, in_sha, out_json, out_sha, mac),
                )
        return {
            "execution_id": eid,
            "tool_name": tname,
            "kernel_version": kver,
            "verification_scope": vscope,
            "consistent": consistent,
            "executed_at": exec_at,
            "inputs_sha256": in_sha,
            "outputs_sha256": out_sha,
        }

    def get_kernel_execution(self, execution_id: str) -> Optional[dict[str, Any]]:
        eid = _require_str_id(execution_id, "execution_id")
        with self._read_snapshot() as conn:
            has_tbl = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kernel_executions'"
                ).fetchone()
                is not None
            )
            if not has_tbl:
                return None
            row = conn.execute("SELECT * FROM kernel_executions WHERE execution_id = ?", (eid,)).fetchone()
        if row is None:
            return None
        return _verify_execution_row_dict(row, store_scope=self._store_scope_id())

    def bind_artifact_execution(
        self,
        artifact_id: str,
        execution_id: str,
        verification_scope: str,
        provenance_tier: str = "kernel_executed",
        ingest_bound_claim_id: Optional[str] = None,
    ) -> None:
        aid = _require_str_id(artifact_id, "artifact_id")
        eid = _require_str_id(execution_id, "execution_id")
        vscope = _require_trimmed_text(verification_scope, "verification_scope")
        ptier = _require_trimmed_text(provenance_tier, "provenance_tier")
        ibc = _require_str_id(ingest_bound_claim_id, "ingest_bound_claim_id") if ingest_bound_claim_id is not None else None
        if ptier != "kernel_executed":
            raise ValueError(f"Execution binding provenance_tier must be 'kernel_executed', got {ptier!r}")
        store_scope = self._store_scope_id()
        with self.transaction() as conn:
            art_row = conn.execute(
                "SELECT kind, payload_json, payload_sha256 FROM artifacts WHERE artifact_id = ?", (aid,)
            ).fetchone()
            if art_row is None:
                raise ValueError(f"Cannot bind execution to non-existent artifact_id {aid!r}")
            ak_b = str(art_row["kind"])
            psha = str(art_row["payload_sha256"])
            live_obj = json.loads(str(art_row["payload_json"]))
            if not isinstance(live_obj, Mapping):
                raise ValueError(f"Artifact {aid!r} payload_json must be a JSON object")
            live_sha = sha256_hex(canonical_json(live_obj))
            if live_sha != psha:
                raise ValueError(f"Artifact {aid!r} payload_json does not match stored payload_sha256")
            ke_row = conn.execute("SELECT * FROM kernel_executions WHERE execution_id = ?", (eid,)).fetchone()
            if ke_row is None:
                raise ValueError(f"Cannot bind unknown execution_id {eid!r}")
            verified_ke = _verify_execution_row_dict(ke_row, store_scope=store_scope)
            if verified_ke["verification_scope"] != vscope:
                raise ValueError(f"Verification scope mismatch on execution binding {eid!r}")
            resolve_executed_artifact_payload(ak_b, verified_ke, live_obj)
            bmac = _compute_binding_hmac(store_scope, aid, ak_b, live_sha, eid, vscope, ptier, ibc)
            existing = conn.execute(
                "SELECT execution_id, verification_scope, provenance_tier, ingest_bound_claim_id, binding_hmac FROM artifact_execution_bindings WHERE artifact_id = ?",
                (aid,),
            ).fetchone()
            if existing is not None:
                if (
                    str(existing["execution_id"]) != eid
                    or str(existing["verification_scope"]) != vscope
                    or str(existing["provenance_tier"]) != ptier
                    or existing["ingest_bound_claim_id"] != ibc
                    or not hmac.compare_digest(str(existing["binding_hmac"]), bmac)
                ):
                    raise ValueError(f"Conflicting execution binding on artifact_id {aid!r}")
                return
            conn.execute(
                """
                INSERT INTO artifact_execution_bindings
                (artifact_id, execution_id, verification_scope, provenance_tier, ingest_bound_claim_id, binding_hmac)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (aid, eid, vscope, ptier, ibc, bmac),
            )

    def snapshot_digest(self) -> str:
        """Deterministic order-invariant SHA-256 digest of all authoritative tables under one read snapshot."""
        tables = (
            "works",
            "artifacts",
            "lineage_edges",
            "claims",
            "claim_evidence",
            "claim_edges",
            "decisions",
            "decision_events",
            "decision_corrections",
            "doi_watch_state",
            "doi_watch_commits",
        )
        with self._read_snapshot() as conn:
            dump: dict[str, Any] = {"schema_version": ARK_SQLITE_USER_VERSION}
            for tbl in tables:
                rows = conn.execute(f"SELECT * FROM {tbl}").fetchall()
                dump[tbl] = sorted((dict(r) for r in rows), key=canonical_json)
            has_bind = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='artifact_execution_bindings'"
                ).fetchone()
                is not None
            )
            if has_bind:
                b_rows = conn.execute(
                    """
                    SELECT artifact_id, execution_id, verification_scope, provenance_tier, ingest_bound_claim_id
                    FROM artifact_execution_bindings
                    ORDER BY artifact_id
                    """
                ).fetchall()
                if b_rows:
                    dump["artifact_execution_bindings"] = [dict(r) for r in b_rows]
                    ke_rows = conn.execute(
                        """
                        SELECT execution_id, tool_name, kernel_version, verification_scope, consistent, executed_at, inputs_sha256, outputs_sha256
                        FROM kernel_executions
                        WHERE execution_id IN (SELECT execution_id FROM artifact_execution_bindings)
                        ORDER BY execution_id
                        """
                    ).fetchall()
                    dump["bound_kernel_executions"] = [dict(r) for r in ke_rows]
            for opt_tbl in (
                "_imported_artifact_meta",
                "_imported_ceg_anchor_meta",
                "_imported_ceg_unlinked_anchors",
                "_imported_ceg_claim_meta",
                "_imported_ceg_edge_meta",
                "_imported_ceg_relation_meta",
                "_imported_ceg_uncertainties",
                "_imported_decision_meta",
                "_decision_bases",
                "_decision_forks",
                "_decision_event_meta",
                "_decision_correction_meta",
                "_imported_ledger_manifest",
                "_imported_ledger_uncertainties",
            ):
                exists_row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (opt_tbl,)
                ).fetchone()
                if exists_row is not None:
                    opt_rows = conn.execute(f"SELECT * FROM {opt_tbl}").fetchall()
                    if opt_rows:
                        dump[opt_tbl] = sorted((dict(r) for r in opt_rows), key=canonical_json)
            return sha256_hex(canonical_json(dump))
