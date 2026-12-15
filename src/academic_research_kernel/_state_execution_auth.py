"""Authenticated kernel execution receipts, canonical payload builders, and shared state constants."""
from __future__ import annotations

import collections.abc
import hashlib
import hmac
import json
import os
import re
import secrets
from collections import Counter
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Optional

from ._stdlib import canonical_json, identifier_error, nfc_compact, normalize_doi, sha256_hex, thaw
from ._stdlib import require_identifier as _require_str_id

ALLOWED_CLAIM_STATUSES: frozenset[str] = frozenset({"supported", "contested", "unresolved", "refuted"})
ALLOWED_EVIDENCE_STANCES: frozenset[str] = frozenset({"supports", "contradicts", "qualifies"})
ALLOWED_CLAIM_RELATIONS: frozenset[str] = frozenset({"depends_on", "refines", "contradicts", "corroborates", "cites"})
ALLOWED_DECISION_VERDICTS: frozenset[str] = frozenset({"positive", "negative", "inconclusive", "unverifiable"})

PRUNE_REASONS: frozenset[str] = frozenset({
    "resource_exhausted", "superseded", "contradicted", "out_of_scope", "duplicate",
    "external_constraint", "investigator_error", "other",
})
REOPEN_REASONS: frozenset[str] = frozenset({
    "new_evidence", "scope_change", "investigator_reconsideration", "error_correction", "other",
})

_VALID_TRANSITIONS: Mapping[Optional[str], frozenset[str]] = {
    None: frozenset({"active", "pruned"}),
    "active": frozenset({"pruned"}),
    "pruned": frozenset({"reopened"}),
    "reopened": frozenset({"pruned"}),
}

_PROCESS_EXEC_SECRET: bytes = secrets.token_bytes(32)


def _get_kernel_exec_secret(*, require_persistent: bool = False) -> bytes:
    """Return HMAC key for kernel execution receipts.

    File-backed SQLite stores require an explicit 64-hex-char ``ARK_EXECUTION_KEY_HEX`` so
    authenticated receipts survive across process restarts; the random process key is
    restricted strictly to ephemeral ``:memory:`` sessions.
    """
    env_hex = (os.environ.get("ARK_EXECUTION_KEY_HEX") or "").strip()
    if env_hex:
        if len(env_hex) != 64 or not re.fullmatch(r"[0-9a-fA-F]{64}", env_hex):
            raise ValueError("ARK_EXECUTION_KEY_HEX must be exactly 64 hex characters (32 bytes)")
        return bytes.fromhex(env_hex)
    if require_persistent:
        raise ValueError(
            "Persistent file-backed kernel execution receipts require ARK_EXECUTION_KEY_HEX "
            "(64 hex characters); ephemeral keys are only permitted for :memory: sessions"
        )
    return _PROCESS_EXEC_SECRET


def compute_kernel_execution_id(
    tool_name: str,
    kernel_version: str,
    verification_scope: str,
    consistent: Optional[bool],
    executed_at: str,
    inputs_sha256: str,
    outputs_sha256: str,
) -> str:
    return f"kexec-{sha256_hex(canonical_json([tool_name, kernel_version, verification_scope, consistent, executed_at, inputs_sha256, outputs_sha256]))[:24]}"


def _compute_kernel_exec_hmac(
    store_scope: str,
    execution_id: str,
    tool_name: str,
    kernel_version: str,
    verification_scope: str,
    consistent: Optional[bool],
    executed_at: str,
    inputs_sha256: str,
    outputs_sha256: str,
) -> str:
    msg = canonical_json(
        [store_scope, execution_id, tool_name, kernel_version, verification_scope, consistent, executed_at, inputs_sha256, outputs_sha256]
    ).encode("utf-8")
    secret = _get_kernel_exec_secret(require_persistent=not store_scope.startswith("memory:"))
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def _compute_binding_hmac(
    store_scope: str,
    artifact_id: str,
    artifact_kind: str,
    payload_sha256: str,
    execution_id: str,
    verification_scope: str,
    provenance_tier: str,
    ingest_bound_claim_id: Optional[str],
) -> str:
    msg = canonical_json(
        [store_scope, artifact_id, artifact_kind, payload_sha256, execution_id, verification_scope, provenance_tier, ingest_bound_claim_id]
    ).encode("utf-8")
    secret = _get_kernel_exec_secret(require_persistent=not store_scope.startswith("memory:"))
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def _verify_execution_row_dict(row: Mapping[str, Any], *, store_scope: str) -> dict[str, Any]:
    eid = str(row["execution_id"])
    tname = str(row["tool_name"])
    kver = str(row["kernel_version"])
    vscope = str(row["verification_scope"])
    cons_raw = row["consistent"]
    cons: Optional[bool] = None if cons_raw is None else bool(cons_raw)
    exec_at = str(row["executed_at"])
    in_raw = str(row["inputs_json"])
    out_raw = str(row["outputs_json"])
    in_sha_stored = str(row["inputs_sha256"])
    out_sha_stored = str(row["outputs_sha256"])
    mac_stored = str(row["auth_hmac"])

    in_obj = json.loads(in_raw)
    out_obj = json.loads(out_raw)
    if sha256_hex(canonical_json(in_obj)) != in_sha_stored:
        raise ValueError(f"Tampered inputs_json digest on kernel execution {eid!r}")
    if sha256_hex(canonical_json(out_obj)) != out_sha_stored:
        raise ValueError(f"Tampered outputs_json digest on kernel execution {eid!r}")
    expected_id = compute_kernel_execution_id(tname, kver, vscope, cons, exec_at, in_sha_stored, out_sha_stored)
    if eid != expected_id:
        raise ValueError(f"Tampered execution_id tuple on kernel execution {eid!r}")
    expected_mac = _compute_kernel_exec_hmac(
        store_scope, eid, tname, kver, vscope, cons, exec_at, in_sha_stored, out_sha_stored
    )
    if not hmac.compare_digest(mac_stored, expected_mac):
        raise ValueError(f"Unauthenticated kernel execution {eid!r}: HMAC verification failed")
    return {
        "execution_id": eid,
        "tool_name": tname,
        "kernel_version": kver,
        "verification_scope": vscope,
        "consistent": cons,
        "executed_at": exec_at,
        "inputs": in_obj,
        "inputs_sha256": in_sha_stored,
        "outputs": out_obj,
        "outputs_sha256": out_sha_stored,
    }


_QUANT_EXECUTION_TOOLS = frozenset(
    {"academic_recompute_statistics", "academic_check_percentage", "academic_table_forensics"}
)
_BIB_EXECUTION_TOOLS = frozenset({"academic_verify_source", "academic_retraction_watch"})


def canonical_payload_from_execution(eff_kind: str, exec_rec: Mapping[str, Any]) -> dict[str, Any]:
    tname = str(exec_rec["tool_name"])
    k_cons = exec_rec.get("consistent")
    inputs = dict(exec_rec.get("inputs") or {})
    outputs = dict(exec_rec.get("outputs") or {})
    exec_at = str(exec_rec.get("executed_at") or "2026-01-01T00:00:00Z")

    if eff_kind == "quantitative_audit":
        assertion: dict[str, Any] = {
            "statistic": tname,
            "consistent": k_cons,
            "inputs": inputs,
            "recomputed": {
                k: v
                for k, v in outputs.items()
                if k not in ("execution_id", "verification_scope")
            },
            "formula": f"kernel_execution:{tname}",
            "reported": {
                k: inputs[k]
                for k in ("p_value", "p_value_literal", "percent", "ci_estimate", "check_sd", "reported_n")
                if k in inputs
            },
            "library": f"academic-research-kernel/{exec_rec['kernel_version']}",
            "note": f"Derived from kernel execution {exec_rec['execution_id']} ({exec_rec['verification_scope']})",
        }
        if isinstance(k_cons, bool):
            assertion["discrepancy_detected"] = not k_cons
        return {"assertions": [assertion]}

    k_stance = "supports" if k_cons is True else ("contradicts" if k_cons is False else "qualifies")
    status_map = {"supports": "supported", "contradicts": "contradicted", "qualifies": "unverifiable"}
    norm_info = outputs.get("normalized") if isinstance(outputs.get("normalized"), Mapping) else {}
    id_type = str(norm_info.get("type") or "doi")
    id_val = outputs.get("target_doi") or norm_info.get("value") or inputs.get("identifier")
    identifiers_map: dict[str, Any] = {"doi": None, "arxiv_id": None, "openalex_id": None, "pmid": None}
    if id_type in identifiers_map and isinstance(id_val, str):
        identifiers_map[id_type] = id_val

    sources_list: list[dict[str, Any]] = []
    raw_sources = outputs.get("sources")
    if isinstance(raw_sources, Mapping) and raw_sources:
        for s_name, s_obj in raw_sources.items():
            if isinstance(s_obj, Mapping):
                st_s = str(s_obj.get("status") or "failed")
                if st_s not in ("ok", "failed", "skipped"):
                    st_s = "failed"
                src_entry: dict[str, Any] = {
                    "source": str(s_name),
                    "queried_at": str(s_obj.get("queried_at") or exec_at),
                    "status": st_s,
                    "raw_identifier": str(id_val) if isinstance(id_val, str) else None,
                }
                if s_obj.get("mode"):
                    src_entry["coverage"] = str(s_obj["mode"])
                sources_list.append(src_entry)
    if not sources_list:
        sources_list.append(
            {
                "source": tname,
                "queried_at": exec_at,
                "status": "ok" if k_cons is not None else "skipped",
                "raw_identifier": str(id_val) if isinstance(id_val, str) else None,
            }
        )

    return {
        "schema_version": "1.0",
        "query": str(inputs.get("identifier") or canonical_json(inputs.get("dois") or tname)),
        "identifiers": identifiers_map,
        "sources": sources_list,
        "claims": [
            {
                "claim": f"{exec_rec['verification_scope']}:{id_val or tname}",
                "evidence_type": "metadata",
                "source": str(exec_rec["verification_scope"]),
                "support_status": status_map[k_stance],
            }
        ],
        "generated_at": exec_at,
    }


OMIT_PAYLOAD = object()


def resolve_executed_artifact_payload(
    kind: Optional[str],
    exec_rec: Mapping[str, Any],
    caller_payload: Any = OMIT_PAYLOAD,
) -> tuple[str, dict[str, Any]]:
    tname = str(exec_rec["tool_name"])
    eff_kind = str(kind or ("quantitative_audit" if tname in _QUANT_EXECUTION_TOOLS else "evidence_receipt"))
    if eff_kind == "quantitative_audit" and tname not in _QUANT_EXECUTION_TOOLS:
        raise ValueError(f"Kernel execution {exec_rec['execution_id']!r} from tool {tname!r} cannot back quantitative_audit")
    if eff_kind == "evidence_receipt" and tname not in _BIB_EXECUTION_TOOLS:
        raise ValueError(f"Kernel execution {exec_rec['execution_id']!r} from tool {tname!r} cannot back evidence_receipt")
    if eff_kind not in ("quantitative_audit", "evidence_receipt"):
        raise ValueError(f"Kernel execution binding unsupported for artifact kind {eff_kind!r}")

    canonical_pay = canonical_payload_from_execution(eff_kind, exec_rec)
    if caller_payload is not OMIT_PAYLOAD:
        if not isinstance(caller_payload, Mapping):
            raise ValueError("payload must be a JSON object")
        if canonical_json(caller_payload) != canonical_json(canonical_pay):
            raise ValueError(
                f"Execution receipt tamper/mismatch: supplied payload does not match canonical kernel execution payload ({exec_rec['execution_id']})"
            )
    return eff_kind, canonical_pay


def canonical_literature_watch_key(raw: Any) -> str:
    """Canonical deduplication identity shared by live literature-watch and legacy v2.4.x JSON import."""
    if isinstance(raw, Mapping):
        doi = normalize_doi(str(raw.get("doi") or ""))
        if doi:
            return doi
        oid = str(raw.get("id") or "").strip().lower()
        if oid:
            return oid
        return re.sub(r"\s+", " ", str(raw.get("title") or "").strip().lower())
    s = str(raw or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low.startswith("doi:"):
        return normalize_doi(s[4:])
    if low.startswith("id:"):
        return s[3:].strip().lower()
    if low.startswith("title:"):
        return re.sub(r"\s+", " ", s[6:].strip().lower())
    nd = normalize_doi(s)
    if nd:
        return nd
    return re.sub(r"\s+", " ", low)


ALLOWED_PORTABLE_ARTIFACT_KINDS: frozenset[str] = frozenset({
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

_LOWER_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")


def is_strict_lower_hex64(value: Any) -> bool:
    return type(value) is str and len(value) == 64 and all(ch in _LOWER_HEX_CHARS for ch in value)


def is_portable_id(value: Any) -> bool:
    """An ID must reach SQLite unchanged and must not collide with internal NUL keys."""
    return identifier_error(value, "identifier") is None


def sqlite_text_length(value: str) -> int:
    """SQLite length(TEXT) measures code points only up to the first NUL."""
    return len(value.partition("\0")[0])


def portable_text_errors(doc: Mapping[str, Any], *, graph: bool) -> list[str]:
    """Validate identifier and descriptive fields not constrained by the JSON schemas."""
    errors = []
    groups = ("claims", "evidence_anchors", "support_edges", "claim_relations") if graph else (
        "decisions", "bases", "forks", "state_events", "corrections")
    for group in (*groups, "uncertainties"):
        rows = doc.get(group)
        for index, row in enumerate(rows if isinstance(rows, (list, tuple)) else ()):
            if not isinstance(row, Mapping):
                continue
            if group == "uncertainties" and isinstance(row.get("reason"), str) and not row["reason"].strip():
                errors.append(f"{group}[{index}].reason must contain non-whitespace text")
            for key, value in row.items():
                if key not in ("text", "title", "locator", "rationale") and isinstance(value, str) and "\0" in value:
                    errors.append(f"{group}[{index}].{key} must not contain NUL")
            for entry in (row, row.get("receipt_ref")):
                loc = entry.get("locator") if isinstance(entry, Mapping) else None
                # Empty graph locators intentionally denote an unknown location.
                if isinstance(loc, str) and (loc or not graph) and (not loc.strip() or "\0" in loc):
                    errors.append(f"{group}[{index}].locator must contain non-whitespace text without NUL")
    return errors


def validate_reserved_metadata_fields(meta: Any, label: str) -> list[str]:
    if not isinstance(meta, collections.abc.Mapping):
        return []
    errs: list[str] = []
    for dfield in ("artifact_sha256", "lineage_receipt_digest"):
        if dfield in meta and meta[dfield] is not None:
            if not is_strict_lower_hex64(meta[dfield]):
                errs.append(f"{label} metadata.{dfield} must be a lowercase 64-char hex SHA-256 digest")
    if "artifact_kind" in meta and meta["artifact_kind"] is not None:
        ak = meta["artifact_kind"]
        if type(ak) is not str or ak not in ALLOWED_PORTABLE_ARTIFACT_KINDS:
            errs.append(f"{label} metadata.artifact_kind {ak!r} is not a valid artifact kind")
    return errs


def normalized_claim_relation(row: Mapping[str, Any]) -> str:
    rel = str(row.get("relation_type") or row.get("relation") or "depends_on").strip()
    return {"supports": "corroborates", "refutes": "contradicts"}.get(rel, rel)


def resolve_anchor_effective_artifact_id(
    e_obj: Mapping[str, Any],
    anchor_id: str,
    referenced_ev_ids: Any,
) -> tuple[str, bool]:
    emeta = e_obj.get("metadata") if isinstance(e_obj.get("metadata"), collections.abc.Mapping) else {}
    raw_exp = emeta.get("artifact_id")
    explicit_aid = raw_exp if not identifier_error(raw_exp, "artifact_id") else ""
    if explicit_aid:
        return explicit_aid, True
    has_sig = (
        anchor_id in referenced_ev_ids
        or ("content_sha256" in e_obj and e_obj["content_sha256"] is not None)
        or ("receipt_ref" in e_obj and e_obj["receipt_ref"] is not None)
        or (emeta.get("artifact_sha256") is not None)
        or (emeta.get("lineage_receipt_digest") is not None)
        or (emeta.get("artifact_kind") is not None)
    )
    return (anchor_id if has_sig else ""), False


@dataclass(frozen=True)
class ArtifactRevision:
    """A manifest without an identified kind is not proof of either digest domain."""

    kind: str = "unknown"
    payload: str | None = None
    receipt: str | None = None
    manifest: str | None = None

    @classmethod
    def from_placeholder(cls, data: Mapping[str, Any]) -> ArtifactRevision:
        kind = data.get("original_kind") or "unknown"
        if data.get("manifest_is_lineage") or data.get("receipt_digest"):
            kind = "lineage_receipt"
        return cls(kind, data.get("payload_sha256"), data.get("receipt_digest"), data.get("manifest_sha256"))

    @classmethod
    def from_authority(cls, entry: tuple[str, str, Any] | None) -> ArtifactRevision:
        if entry is None:
            return cls()
        kind, sha, data = entry
        if kind == "_imported_placeholder":
            # The artifacts row contains a local surrogate, NOT revision evidence.
            return cls.from_placeholder(data)
        receipt = data.get("receipt_digest") if kind == "lineage_receipt" and isinstance(data, Mapping) else None
        return cls(kind, sha.lower(), receipt)


@dataclass
class _ArtifactDeclaration:
    kinds: set[str] = field(default_factory=set)
    payloads: set[str] = field(default_factory=set)
    receipts: set[str] = field(default_factory=set)
    references: set[str] = field(default_factory=set)
    manifest: str | None = None
    explicit_id: bool = False
    records: list[tuple[str, Mapping[str, Any]]] = field(default_factory=list)

    def resolve(self, aid: str, entry: tuple[str, str, Any] | None, replay: Callable | None) -> ArtifactRevision:
        def unique(values, domain):
            concrete = {v for v in values if v is not None}
            if len(concrete) > 1:
                raise ValueError(f"Artifact collision for {aid!r}: conflicting {domain}")
            return next(iter(concrete), None)

        known = ArtifactRevision.from_authority(entry)
        kind = unique(self.kinds | ({known.kind} if known.kind != "unknown" else set()), "artifact kinds")
        outer = unique(self.payloads, "payload digests")
        inner = unique(self.receipts, "lineage receipt digests")
        reference = unique(self.references, "receipt_ref digests")
        # Native ledgers also use a lineage-shaped ReceiptRef for ordinary artifacts:
        # for those kinds its value is the outer hash, not a second digest domain.
        if inner or (reference and not kind and reference != (outer or known.payload)):
            kind = unique((kind, "lineage_receipt"), "lineage and non-lineage kinds")
        if kind == "lineage_receipt":
            inner = unique((inner, reference, self.manifest), "lineage receipt/manifest digests")
            known_outer = known.payload
            known_inner = unique((known.receipt, known.manifest), "stored lineage receipt/manifest digests")
        else:
            outer = unique((outer, reference, self.manifest), "payload/manifest digests")
            known_outer = unique((known.payload, known.manifest), "stored payload/manifest digests")
            known_inner = known.receipt
        payload = unique((known_outer, outer), "payload digests")
        receipt = unique((known_inner, inner), "lineage receipt digests")
        if payload is not None and payload == receipt:
            # The outer hash covers the complete receipt, including its inner digest.
            # The verification-body digest cannot stand in for that payload hash.
            raise ValueError(f"Artifact collision for {aid!r}: lineage receipt digest used as payload digest")
        manifest = unique((known.manifest, self.manifest), "manifest digests")
        if entry and not ((outer and outer == known_outer) or (inner and inner == known_inner)):
            # With no evidence on either side, only exact replay of already-stored imported records is valid.
            both_empty = not (outer or inner or known_outer or known_inner)
            stored_replay = (
                entry[2].get("_replay_counts")
                if (entry[0] == "_imported_placeholder" and isinstance(entry[2], Mapping))
                else None
            )
            is_replay_ok = (
                replay(self.records)
                if replay is not None
                else (records_are_portable_replay(self.records, stored_replay) if stored_replay is not None else True)
            )
            if not (both_empty and entry[0] == "_imported_placeholder" and is_replay_ok):
                raise ValueError(f"Artifact collision for {aid!r}: undetermined artifact revision (no comparable digest)")
        if not kind and not (known.payload or self.payloads):
            payload = None  # Keep a legacy manifest-only declaration neutral until its kind is known.
        return ArtifactRevision(kind or "unknown", payload, receipt, manifest)


@dataclass
class DocumentArtifactDeclarations:
    by_id: dict[str, _ArtifactDeclaration] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    unattributed: bool = False

    def resolve(self, authority=None, *, inline=None, require_db_presence=False, replay=None):
        revisions: dict[str, ArtifactRevision] = {}
        errors = self.errors.copy()
        for aid, decl in self.by_id.items():
            entry = authority.get(aid) if authority is not None else None
            if entry and entry[0] == "_imported_manifest_claim":
                entry = None  # A claim digest is not an artifact identifier.
            if require_db_presence and decl.records and entry is None:
                errors.append(f"Declared artifact_id {aid!r} not in authoritative DB")
            supplied = inline.get(aid) if inline is not None else None
            try:
                if entry is not None and supplied is not None:
                    # First compare the original document with the DB. Inline bytes cannot
                    # turn an unprovable replay into one. Then bind both digest domains
                    # from that result when checking the independent supplied payload.
                    known = decl.resolve(aid, entry, replay)
                    decl = replace(decl, kinds=decl.kinds | ({known.kind} if known.kind != "unknown" else set()),
                                   payloads=decl.payloads | ({known.payload} if known.payload else set()),
                                   receipts=decl.receipts | ({known.receipt} if known.receipt else set()))
                revisions[aid] = decl.resolve(aid, supplied or entry, replay)
            except ValueError as exc:
                errors.append(str(exc))
        return revisions, errors


def collect_artifact_declarations(doc: Mapping[str, Any], *, graph: bool) -> DocumentArtifactDeclarations:
    """Collect all declarations before filtering metadata; never infer an execution binding."""
    fmt_tag = "ceg" if graph else "dl"
    groups = (("claims", "evidence_anchors", "support_edges", "claim_relations", "uncertainties") if graph else
              ("decisions", "bases", "forks", "state_events", "corrections", "uncertainties"))
    records = {}
    for group in groups:
        value = doc.get(group)
        if isinstance(value, Mapping):
            items = value.items()
        else:
            items = enumerate(value) if isinstance(value, (list, tuple)) else ()
        records[group] = [(str(key) if isinstance(value, Mapping) else str(row.get("id") or row.get("evidence_id") or ""), row)
                          for key, row in items if isinstance(row, Mapping)]

    def edge_target(row):
        return str(row.get("evidence_id") or row.get("source_id") or row.get("source") or "")

    linked = {edge_target(row) for _, row in records.get("support_edges", ())}
    anchors = {key: resolve_anchor_effective_artifact_id(row, key, linked)[0] for key, row in records.get("evidence_anchors", ())}
    result = DocumentArtifactDeclarations()
    for group, rows in records.items():
        for key, row in rows:
            label = f"{group}[{key!r}]"
            meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
            result.errors.extend(validate_reserved_metadata_fields(meta, label))
            rr = row.get("receipt_ref") if isinstance(row.get("receipt_ref"), Mapping) else {}
            rid = rr.get("receipt_id") if rr.get("kind") == "lineage" and isinstance(rr.get("receipt_id"), str) else None
            anchor_aid = anchors.get(key) if group == "evidence_anchors" else anchors.get(edge_target(row)) if group == "support_edges" else None
            explicit = meta.get("artifact_id")
            if explicit is not None and identifier_error(explicit, "artifact_id"):
                result.errors.append(f"{label} metadata.artifact_id must be a non-empty, unpadded string")
                continue
            aid = explicit or (row.get("artifact_id") if group == "decisions" else None) or anchor_aid or rid
            if group == "support_edges" and explicit and anchor_aid and explicit != anchor_aid:
                result.errors.append(f"{label} metadata.artifact_id disagrees with its evidence anchor")
            for target in {t for t in (aid, rid, anchor_aid) if isinstance(t, str) and t}:
                result.by_id.setdefault(target, _ArtifactDeclaration()).records.append((f"{fmt_tag}:{group}", row))
            if rid and is_strict_lower_hex64(rr.get("receipt_digest")):
                result.by_id[rid].references.add(rr["receipt_digest"])
            academic_sha = rr.get("payload_sha256") if rr.get("kind") == "academic_evidence" else None
            if not isinstance(aid, str) or not aid:
                # An academic claim digest isn't an artifact ID, but its reference still
                # names a payload. Check a local outer hash without creating an artifact.
                if academic_sha and meta.get("artifact_sha256") not in (None, academic_sha):
                    result.errors.append(f"{label} metadata.artifact_sha256 disagrees with academic_evidence payload_sha256")
                if any(meta.get(k) is not None for k in ("artifact_kind", "lineage_receipt_digest", "artifact_sha256")):
                    if not academic_sha or meta.get("artifact_kind") or meta.get("lineage_receipt_digest"):
                        result.unattributed = True
                    if meta.get("lineage_receipt_digest") and meta.get("artifact_kind") not in (None, "lineage_receipt"):
                        result.errors.append(f"{label} non-lineage kind carries lineage_receipt_digest")
                continue
            decl = result.by_id[aid]
            decl.explicit_id |= bool(explicit)
            if is_strict_lower_hex64(meta.get("artifact_sha256")):
                decl.payloads.add(meta["artifact_sha256"])
            if is_strict_lower_hex64(meta.get("lineage_receipt_digest")):
                decl.receipts.add(meta["lineage_receipt_digest"])
            if isinstance(meta.get("artifact_kind"), str):
                decl.kinds.add(meta["artifact_kind"])
            if is_strict_lower_hex64(academic_sha):
                decl.payloads.add(academic_sha)
                decl.kinds.add("evidence_receipt")
            if group == "evidence_anchors":
                if row.get("content_sha256") is not None:
                    if is_strict_lower_hex64(row["content_sha256"]):
                        decl.payloads.add(row["content_sha256"])
                    else:
                        result.errors.append(f"{label} content_sha256 must be a lowercase 64-char hex SHA-256 digest")
                if row.get("anchor_type") == "lineage_receipt":
                    decl.kinds.add("lineage_receipt")
                elif not meta.get("artifact_kind"):
                    scope = meta.get("verification_scope")
                    if scope in ("bibliographic_or_evidence_receipt_unverified", "bibliographic_or_evidence_receipt"):
                        decl.kinds.add("evidence_receipt")
                    elif scope in ("statistical_numerical_consistency_unverified", "statistical_numerical_consistency"):
                        decl.kinds.add("quantitative_audit")
    manifest = doc.get("verification_manifest")
    if not graph and isinstance(manifest, Mapping):
        for aid, value in manifest.items():
            if not is_strict_lower_hex64(value):
                result.errors.append(f"verification_manifest[{aid!r}] must be a lowercase 64-char hex SHA-256 digest")
            else:
                result.by_id.setdefault(aid, _ArtifactDeclaration()).manifest = value
    return result


RESERVED_PROVENANCE_META_KEYS: frozenset[str] = frozenset({
    "artifact_id",
    "artifact_kind",
    "artifact_provenance_tier",
    "edge_provenance_tier",
    "bound_at_ingest",
    "verification_scope",
    "execution_id",
    "unauthenticated_execution_binding",
    "artifact_sha256",
    "lineage_receipt_digest",
})


def sanitize_business_metadata(meta: Any, *, drop_keys: Any = ()) -> dict[str, Any]:
    if not isinstance(meta, Mapping):
        return {}
    extra_drop = set(drop_keys)
    return {
        str(k): thaw(v)
        for k, v in meta.items()
        if str(k) not in RESERVED_PROVENANCE_META_KEYS
        and str(k) not in extra_drop
        and not str(k).startswith("_ark_")
    }


def artifact_metadata(meta: Any) -> dict[str, Any]:
    """The four portable declarations, never scope, trust tier, or an execution id."""
    keys = ("artifact_id", "artifact_kind", "artifact_sha256", "lineage_receipt_digest")
    return {k: meta[k] for k in keys if meta.get(k) is not None} if isinstance(meta, Mapping) else {}


def profile_metadata(meta: Any, *, drop_keys: Any = ()) -> dict[str, Any]:
    return {**sanitize_business_metadata(meta, drop_keys=drop_keys), **artifact_metadata(meta)}


def portable_record_fingerprint(tag_group: str, row: Mapping[str, Any]) -> str:
    if isinstance(row.get("metadata"), Mapping):
        row = {**row, "metadata": profile_metadata(row["metadata"])}
    return canonical_json([tag_group, row])


# A NUL cannot occur in a registered artifact ID. Keep the same entry shape
# across Python and the file-MCP JSON boundary without reserving user IDs.
_TIMELINE_KEY = "_decision_timeline\0"
_CEG_RECEIPTS_KEY = "_ceg_academic_receipts\0"
_CEG_SNAPSHOT_KEY = "_ceg_snapshot\0"

_CEG_ALLOWED_CLAIM_TYPES = frozenset({
    "empirical_finding", "theoretical_claim", "benchmark_result", "methodological_assertion", "generic_claim",
})


def claim_display_fields(claim, meta, status, raw, normalized):
    """Only store differences from the native projection, in both preflight and import."""
    extra = {}
    if declared := artifact_metadata(meta):
        extra["declared_artifact"] = declared
    if raw != normalized:
        extra["raw_text"] = raw
    nested = meta.get("claim_type")
    fallback = nested if isinstance(nested, str) and nested in _CEG_ALLOWED_CLAIM_TYPES else "generic_claim"
    if "claim_type" not in claim:
        extra["omit_claim_type"] = True
    elif claim["claim_type"] != fallback:
        extra["claim_type"] = claim["claim_type"]
    if "metadata" not in claim:
        extra["omit_metadata"] = True
    elif "status" not in meta:
        extra["omit_meta_status"] = True
    elif meta["status"] != status:
        extra["meta_status"] = thaw(meta["status"])
    if claim.get("claim_digest") and claim["claim_digest"] != sha256_hex(normalized):
        extra["claim_digest"] = claim["claim_digest"]
    for key in ("target_work_id", "locator", "entities"):
        if key in claim:
            extra[key] = thaw(claim[key])
    return extra


def ledger_default_uncertainty(did, ek, act, art_id, has_basis):
    if art_id:
        return None
    if ek == "negative_result":
        kind = "unsupported_negative_result"
        reason = "Negative result recorded without empirical artifact_id receipt"
    elif ek == "decision" and act in ("commit", "abandon", "revise") and not has_basis:
        kind = "decision_without_basis"
        reason = f"Decision action {act!r} recorded without basis_decision_id or artifact_id"
    else:
        return None
    return {"item_id": f"unc-{sha256_hex(canonical_json([kind, did]))[:16]}", "subject_id": did,
            "kind": kind, "reason": reason, "needs_human": True}


def ledger_edge_extra(row):
    extra = {}
    if isinstance(row.get("receipt_ref"), Mapping):
        extra["receipt_ref"] = thaw(row["receipt_ref"])
    if isinstance(row.get("metadata"), Mapping):
        extra["metadata"] = profile_metadata(row["metadata"])
    return extra


def ledger_decision_fields(did, d, has_basis, v_manifest, input_lunc_ids):
    has_dmeta = "metadata" in d and isinstance(d.get("metadata"), Mapping)
    dmeta = dict(d["metadata"]) if has_dmeta else {}
    art_id = str(dmeta.get("artifact_id") or d.get("artifact_id") or "") or None
    ek = str(d.get("entry_kind") or ("negative_result" if d.get("decision_type") == "negative_result" else "decision"))
    act = "negative_result" if ek == "negative_result" else str(d.get("decision_action") or d.get("decision_type") or "explore")
    init_verdict = str(dmeta.get("initial_verdict") or dmeta.get("verdict") or "inconclusive")
    if init_verdict not in ALLOWED_DECISION_VERDICTS:
        init_verdict = "inconclusive"
    raw_title_val = d.get("title")
    raw_title_in = str(raw_title_val) if raw_title_val is not None else did
    title_clean = nfc_compact(raw_title_in)
    clean_meta = sanitize_business_metadata(dmeta, drop_keys=("initial_verdict", "verdict"))
    meta_json = canonical_json(clean_meta)

    d_doc_fields: dict[str, Any] = {}
    if not art_id and (declared := artifact_metadata(dmeta)):
        d_doc_fields["declared_artifact"] = declared
    if art_id and art_id not in v_manifest:
        d_doc_fields["omit_manifest_entry"] = True
    if raw_title_in != title_clean:
        d_doc_fields["raw_title"] = raw_title_in
    default_uncertainty = ledger_default_uncertainty(did, ek, act, art_id, has_basis)
    if default_uncertainty and default_uncertainty["item_id"] not in input_lunc_ids:
        d_doc_fields["suppress_auto_unc"] = True
    for opt_dk in ("context_work_id", "locator"):
        if opt_dk in d and isinstance(d[opt_dk], str):
            d_doc_fields[opt_dk] = d[opt_dk]
    if "decision_type" not in d:
        d_doc_fields["omit_decision_type"] = True
    elif d["decision_type"] != act:
        d_doc_fields["decision_type"] = d["decision_type"]
    if "decision_action" not in d:
        d_doc_fields["omit_decision_action"] = True
    if not has_dmeta:
        d_doc_fields["omit_metadata"] = True
    else:
        if "initial_verdict" not in dmeta:
            d_doc_fields["omit_initial_verdict"] = True
        if "verdict" not in dmeta:
            d_doc_fields["omit_verdict"] = True
        if art_id:
            if "artifact_id" not in dmeta:
                d_doc_fields["omit_meta_artifact_id"] = True
            if dmeta.get("artifact_kind") is None:
                d_doc_fields["omit_meta_artifact_kind"] = True
            has_in_asha = is_strict_lower_hex64(dmeta.get("artifact_sha256"))
            # Presence belongs to the document, even if a later graph identifies its kind.
            if dmeta.get("artifact_kind") == "lineage_receipt":
                if not has_in_asha:
                    d_doc_fields["omit_meta_artifact_sha256"] = True
            elif has_in_asha:
                d_doc_fields["emit_meta_artifact_sha256"] = True
            elif dmeta.get("artifact_kind") is None:
                d_doc_fields["omit_meta_artifact_sha256"] = True
            if is_strict_lower_hex64(dmeta.get("lineage_receipt_digest")):
                d_doc_fields["emit_meta_lrd"] = True
    return [ek, act, title_clean, init_verdict, art_id, meta_json], d_doc_fields


def ledger_event_rows(events_raw):
    prev_st_sim: dict[str, str] = {}
    normalized_global_events: list[tuple[str, int, str, str, str, Optional[str], Optional[str], dict[str, Any], str]] = []
    for idx_ev1, ev in enumerate(events_raw, 1):
        did_e = str(ev.get("decision_id") or "")
        if not did_e:
            continue
        to_st = str(ev.get("to_state") or "active").strip()
        sup_e = str(ev.get("alternative_ref") or "") or None
        has_ev_meta = "metadata" in ev and isinstance(ev.get("metadata"), Mapping)
        em_ev = dict(ev["metadata"]) if has_ev_meta else {}
        vo_e = str(em_ev["verdict_override"]) if em_ev.get("verdict_override") in ALLOWED_DECISION_VERDICTS else None
        rsn_n = str(ev.get("reason") or "other").strip()
        from_sim = prev_st_sim.get(did_e)
        if from_sim is None and (to_st == "active" or (rsn_n == "other" and sup_e is None)):
            rsn_n = "genesis"
        prev_st_sim[did_e] = to_st
        ev_seq_in = int(ev.get("sequence", idx_ev1))
        default_ev_id = "evt-" + sha256_hex(canonical_json([ev_seq_in, did_e, from_sim, to_st, rsn_n, sup_e, vo_e]))[:32]
        raw_eid_in = str(ev.get("event_id") or "")
        eff_eid_in = raw_eid_in or default_ev_id

        ev_sem_ext: dict[str, Any] = {}
        if "caused_by" in ev and isinstance(ev["caused_by"], str):
            ev_sem_ext["caused_by"] = ev["caused_by"]
        if isinstance(ev.get("receipt_ref"), Mapping):
            ev_sem_ext["receipt_ref"] = thaw(ev["receipt_ref"])
        clean_ev_m = profile_metadata(em_ev, drop_keys=("verdict_override",))
        if clean_ev_m:
            ev_sem_ext["metadata"] = clean_ev_m
        elif has_ev_meta and "verdict_override" not in em_ev:
            ev_sem_ext["has_empty_metadata"] = True
        if "verdict_override" in em_ev and em_ev["verdict_override"] is None:
            ev_sem_ext["explicit_null_override"] = True
        if ("reason" not in ev or ev.get("reason") is None) and to_st == "reopened":
            ev_sem_ext["omitted_reason"] = True
        if "reason" in ev and isinstance(ev["reason"], str) and to_st not in ("pruned", "reopened"):
            ev_sem_ext["explicit_reason"] = ev["reason"]

        ev_sem_json = canonical_json(ev_sem_ext)
        ev_store_ext = dict(ev_sem_ext)
        if ev_seq_in != idx_ev1:
            ev_store_ext["ext_sequence"] = ev_seq_in
        if eff_eid_in != default_ev_id:
            ev_store_ext["raw_event_id"] = eff_eid_in

        normalized_global_events.append((did_e, ev_seq_in, eff_eid_in, to_st, rsn_n, sup_e, vo_e, ev_store_ext, ev_sem_json))

    return normalized_global_events


def ledger_correction_rows(corrs_raw):
    normalized_global_corrs: list[tuple[str, int, str, str, str, Optional[str], Optional[str], dict[str, Any], str]] = []
    for c in corrs_raw:
        did_c = str(c.get("decision_id") or "")
        verd_c = str(c.get("verdict") or "").strip()
        rat_c = str(c.get("rationale") or "")
        if not did_c or verd_c not in ALLOWED_DECISION_VERDICTS or not rat_c:
            continue
        seq_c = int(c["sequence"])
        odig_c = str(c.get("outcome_digest") or "")
        rref_c = thaw(c["receipt_ref"]) if isinstance(c.get("receipt_ref"), Mapping) else None
        c_art = (
            str(rref_c.get("receipt_id") or "") or None
            if isinstance(rref_c, Mapping) and rref_c.get("kind") == "lineage"
            else None
        )
        c_rsha = (
            str(rref_c.get("receipt_digest") or "").strip() or None
            if isinstance(rref_c, Mapping) and rref_c.get("kind") == "lineage"
            else None
        )
        c_sem_ext: dict[str, Any] = {}
        if "locator" in c and isinstance(c["locator"], str):
            c_sem_ext["locator"] = c["locator"]
        if isinstance(rref_c, Mapping):
            default_c_rref = (
                {
                    "kind": "lineage",
                    "schema_version": "lineage-receipt-1.0",
                    "receipt_id": c_art,
                    "receipt_digest": c_rsha.lower(),
                }
                if (c_art and c_rsha)
                else None
            )
            if rref_c != default_c_rref:
                c_sem_ext["receipt_ref"] = rref_c
        if "metadata" in c and isinstance(c["metadata"], Mapping):
            c_sem_ext["metadata"] = profile_metadata(c["metadata"])
        exp_odig_v3 = sha256_hex(canonical_json([did_c, verd_c, rat_c, c_art]))
        if odig_c and odig_c != exp_odig_v3:
            c_sem_ext["raw_outcome_digest"] = odig_c
        c_sem_json = canonical_json(c_sem_ext)
        eff_cid_in = str(c["correction_id"])
        normalized_global_corrs.append((did_c, seq_c, eff_cid_in, verd_c, rat_c, c_art, c_rsha, c_sem_ext, c_sem_json))

    return normalized_global_corrs


def store_portable_ledger_correction(conn, row):
    did, sequence, correction_id, verdict, rationale, artifact_id, _, extra, _ = row
    cur = conn.execute(
        "INSERT INTO decision_corrections (decision_id, verdict, rationale, artifact_id) VALUES (?, ?, ?, ?)",
        (did, verdict, rationale, artifact_id),
    )
    conn.execute(
        "INSERT INTO _decision_correction_meta (corr_seq, corr_extra_json) VALUES (?, ?)",
        (cur.lastrowid, canonical_json({**extra, "ext_sequence": sequence, "raw_correction_id": correction_id})),
    )


def _event_correction(seq, did, verdict, rationale, receipt=None):
    """A historical correction's identity comes from its event, not a subsequently linked receipt."""
    original = sha256_hex(canonical_json([did, verdict, rationale, None]))
    row = {"correction_id": "corr-" + sha256_hex(canonical_json(["override", seq, did, original]))[:32],
           "decision_id": did, "verdict": verdict, "rationale": rationale, "outcome_digest": original, "sequence": seq}
    if receipt is not None:
        row["receipt_ref"] = dict(receipt)
        if receipt["kind"] == "lineage":
            row["outcome_digest"] = sha256_hex(canonical_json([did, verdict, rationale, receipt["receipt_id"]]))
    return row


def uncertainty_import_rows(rows, incoming_subjects):
    incoming = {}
    for idx, row in enumerate(rows):
        item = dict(row)
        if isinstance(item.get("metadata"), Mapping):
            item["metadata"] = profile_metadata(item["metadata"])
        uid = str(item.get("item_id") or "")
        sid = str(item.get("subject_id") or "")
        if uid:
            incoming[uid] = (idx, sid if sid in incoming_subjects else None, canonical_json(item))

    return incoming


def uncertainty_merge_errors(incoming, stored, defaults, shared, label, incoming_subjects, stored_subjects, *, exported=True):
    subjects = incoming_subjects | stored_subjects
    new_subjects, prior_only = incoming_subjects - stored_subjects, stored_subjects - incoming_subjects
    if new_subjects and any(sid is None and str(json.loads(body).get("subject_id")) in new_subjects
                            and incoming.get(uid, (0, 0, None))[2] != body for uid, (_, sid, body) in stored.items()):
        return [f"{label} uncertainty collision on import: differs from existing DB history"]
    # Even an item-only peer must agree with a known owner. Compare the
    # owner's export, since derived items need not have physical rows.
    if exported and prior_only and any(
        sid is None and str(json.loads(body).get("subject_id")) in prior_only
        and stored.get(uid, (0, 0, None))[2] != body for uid, (_, sid, body) in incoming.items()
    ):
        return [f"{label} uncertainty collision on import: differs from existing DB history"]
    if shared:
        owned = {uid: body for uid, (_, sid, body) in (*stored.items(), *incoming.items())
                 if sid is not None and sid not in shared}
        def shared_custom(items):
            return {uid: body for uid, (_, sid, body) in items.items()
                    if defaults.get(uid) != body and (sid in shared or (
                        sid is None and owned.get(uid) != body
                        and str(json.loads(body).get("subject_id")) in subjects))}
        if shared_custom(stored) != shared_custom(incoming):
            return [f"{label} uncertainty collision on import: differs from existing DB history"]
    return [f"{label} uncertainty collision on import for {uid!r}"
            for uid in sorted(incoming.keys() & stored.keys()) if incoming[uid][2] != stored[uid][2]]


def ledger_derived_receipt_updates(history, incoming, decision_ids, stored_decisions):
    """Plan receipt-only enrichment of native legacy corrections, never portable peers."""
    retained, updates, errors = set(), [], []
    for did in sorted(decision_ids & history.keys()):
        events, rows = history[did], incoming.get(did, [])
        if not rows and not any(has_receipt for *_, has_receipt, _ in events):
            continue
        error = f"Decision collision on import for {did!r}: different derived correction history"
        if len(events) != len(rows):
            errors.append(error)
            continue
        for (ordinal, event_seq, verdict, rationale, _, extra_json), row in zip(events, rows):
            extra = json.loads(extra_json)
            ref = row.get("receipt_ref")
            prior = extra.get("derived_correction_receipt")
            # Older importers sometimes kept portable corrections as event-only
            # rows. They still represent an explicit, immutable peer payload.
            if ((prior != ref and (prior is not None or stored_decisions[did]["imported"]))
                    or row != _event_correction(ordinal, did, verdict, rationale, ref)):
                errors.append(error)
                break
            if ref != prior:
                updates.append((event_seq, canonical_json({**extra, "derived_correction_receipt": ref})))
        else:
            retained.add(did)
    return retained, updates, errors


def ordered_ledger_event_rows(e_rows, ev_extra_by_seq):
    tagged = []
    max_out = 0
    for er in e_rows:
        seq = int(er["seq"])
        ev_ext = ev_extra_by_seq.get(seq) or {}
        out_seq = int(ev_ext["ext_sequence"]) if "ext_sequence" in ev_ext else max(seq, max_out + 1)
        if out_seq > max_out:
            max_out = out_seq
        tagged.append((out_seq, seq, er))
    tagged.sort(key=lambda t: (t[0], t[1]))
    return [(out_seq, er) for out_seq, _, er in tagged]


def ordered_ledger_correction_rows(c_rows, corr_extra_by_seq, base_offset: int):
    tagged = []
    max_out = base_offset
    for idx, cr in enumerate(c_rows, 1):
        db_cseq = int(cr["seq"])
        c_ext = corr_extra_by_seq.get(db_cseq) or {}
        out_cseq = int(c_ext["ext_sequence"]) if "ext_sequence" in c_ext else max(base_offset + idx, max_out + 1)
        if out_cseq > max_out:
            max_out = out_cseq
        tagged.append((out_cseq, db_cseq, cr))
    tagged.sort(key=lambda t: (t[0], t[1]))
    return [(out_cseq, cr) for out_cseq, _, cr in tagged]


def legacy_ledger_corrections(ordered_events, event_meta, explicit_dids):
    """Recover the original correction prefix for pre-fix event-only SQLite histories."""
    result = []
    for _, ev in ordered_events:
        seq, did, verdict = ev["seq"], ev["decision_id"], ev["verdict_override"]
        extra = event_meta.get(seq, {})
        if verdict is not None and did not in explicit_dids and not extra.get("portable_override"):
            rationale = f"Lifecycle transition ({ev['new_state']}:{ev['reason']}) verdict override"
            result.append((seq, _event_correction(len(result) + 1, did, verdict, rationale,
                                                 extra.get("derived_correction_receipt"))))
    return result


def materialize_legacy_corrections_before_append(conn, did):
    # Appending a physical correction would hide this decision's legacy overrides
    # and shift the old prefix. Pin its whole projection, not just this decision.
    if not conn.execute(
        "SELECT 1 FROM decision_events e LEFT JOIN _decision_event_meta m ON m.event_seq=e.seq "
        "WHERE e.decision_id=? AND e.verdict_override IS NOT NULL "
        "AND COALESCE(json_extract(m.event_extra_json, '$.portable_override'), 0)=0 "
        "AND NOT EXISTS (SELECT 1 FROM decision_corrections c WHERE c.decision_id=e.decision_id) LIMIT 1",
        (did,),
    ).fetchone():
        return
    event_meta = {r["event_seq"]: json.loads(r["event_extra_json"])
                  for r in opt_table_rows(conn, "_decision_event_meta")}
    corr_meta = {r["corr_seq"]: json.loads(r["corr_extra_json"])
                 for r in opt_table_rows(conn, "_decision_correction_meta")}
    events = list(conn.execute("SELECT * FROM decision_events ORDER BY seq"))
    corrections = list(conn.execute("SELECT * FROM decision_corrections ORDER BY seq"))
    legacy = legacy_ledger_corrections(ordered_ledger_event_rows(events, event_meta), event_meta,
                                       {r["decision_id"] for r in corrections})
    for public_seq, row in ordered_ledger_correction_rows(corrections, corr_meta, len(legacy)):
        physical_seq = row["seq"]
        extra = corr_meta.get(physical_seq, {})
        if "ext_sequence" not in extra:
            conn.execute(
                "INSERT INTO _decision_correction_meta (corr_seq, corr_extra_json) VALUES (?, ?) "
                "ON CONFLICT(corr_seq) DO UPDATE SET corr_extra_json=excluded.corr_extra_json",
                (physical_seq, canonical_json({**extra, "ext_sequence": public_seq})),
            )
    for row in ledger_correction_rows([row for _, row in legacy]):
        store_portable_ledger_correction(conn, row)


def _timeline_snapshot(conn, ledger):
    # Exports supply public IDs and sequences. Store the SQL profiles too: projections
    # can omit storage flags, and a projected correction may be backed by an event.
    decision_meta = {r["decision_id"]: json.loads(r["decision_extra_json"])
                     for r in opt_table_rows(conn, "_imported_decision_meta")}
    decisions = {}
    for r in conn.execute("SELECT * FROM decisions"):
        did = r["decision_id"]
        extra = decision_meta.get(did, {})
        meta = json.loads(r["metadata_json"])
        if isinstance(meta, Mapping):
            meta = sanitize_business_metadata(meta, drop_keys=("initial_verdict", "verdict"))
        row = [r["entry_kind"], r["action"], nfc_compact(r["title"]), r["verdict"], r["artifact_id"], canonical_json(meta)]
        fields = {k: v for k, v in extra.items() if k not in ("uses_bases_table", "ord_idx", "peer_order", "basis_receipt_ref", "basis_metadata")}
        decisions[did] = {"row": row, "fields": fields, "imported": did in decision_meta}

    bases = {}
    for r in opt_table_rows(conn, "_decision_bases"):
        bases.setdefault(r["decision_id"], []).append([r["basis_kind"], r["basis_id"], r["basis_extra_json"]])
    for row in ledger["bases"]:
        did = row["decision_id"]
        if did not in bases and not decision_meta.get(did, {}).get("uses_bases_table"):
            bases[did] = [[row["basis_kind"], row["basis_id"], canonical_json(ledger_edge_extra(row))]]

    event_meta = {int(r["event_seq"]): json.loads(r["event_extra_json"]) for r in opt_table_rows(conn, "_decision_event_meta")}
    corr_meta = {int(r["corr_seq"]): json.loads(r["corr_extra_json"]) for r in opt_table_rows(conn, "_decision_correction_meta")}
    corr_rows = list(conn.execute("SELECT * FROM decision_corrections ORDER BY seq"))
    explicit_dids = {r["decision_id"] for r in corr_rows}
    stored_events, stored_corrections, derived = [], [], {}
    raw_e_rows = list(conn.execute("SELECT * FROM decision_events ORDER BY seq"))
    ordered_e_rows = ordered_ledger_event_rows(raw_e_rows, event_meta)
    legacy = legacy_ledger_corrections(ordered_e_rows, event_meta, explicit_dids)
    for seq, row in legacy:
        extra = event_meta.get(seq, {})
        derived.setdefault(row["decision_id"], []).append([
            row["sequence"], seq, row["verdict"], row["rationale"],
            "derived_correction_receipt" in extra, canonical_json(extra),
        ])
    for row, (_, r) in zip(ledger["state_events"], ordered_e_rows, strict=True):
        did, seq, state, reason, override = r["decision_id"], r["seq"], r["new_state"], r["reason"], r["verdict_override"]
        extra = event_meta.get(seq, {})
        internal = ("raw_event_id", "orig_seq", "ext_sequence", "derived_correction_receipt", "portable_override")
        sem = {k: v for k, v in extra.items() if k not in internal}
        stored_events.append([did, row["sequence"], row["event_id"], state, reason, r["superseded_by_id"], override, canonical_json(sem)])
    ordered_c_rows = ordered_ledger_correction_rows(corr_rows, corr_meta, len(legacy))
    for row, (_, r) in zip(ledger["corrections"][len(legacy):], ordered_c_rows, strict=True):
        extra = corr_meta.get(r["seq"], {})
        sem = {k: v for k, v in extra.items() if k not in ("raw_correction_id", "orig_seq", "ext_sequence")}
        stored_corrections.append([r["decision_id"], row["sequence"], row["correction_id"], r["verdict"],
                                   r["rationale"], r["artifact_id"], canonical_json(sem)])

    forks = []
    for r in opt_table_rows(conn, "_decision_forks"):
        extra = json.loads(r["fork_extra_json"])
        sem = {k: v for k, v in extra.items() if k != "ord_idx"} if isinstance(extra, Mapping) else {}
        forks.append([r["decision_id"], r["alternative_id"], r["relation"], canonical_json(sem)])
    return {
        "digest": ledger["ledger_digest"],
        "decisions": decisions,
        "bases": bases,
        "forks": forks,
        "state_events": stored_events,
        "corrections": stored_corrections,
        "correction_order": [[r["decision_id"], r["sequence"], r["correction_id"]] for r in ledger["corrections"]],
        "derived": derived,
        "artifact_manifest_shas": compute_art_manifest_shas(conn, {
            r["artifact_id"]: dict(r) for r in opt_table_rows(conn, "_imported_artifact_meta")
        }),
        "manifest": {r["manifest_key"]: r["expected_sha256"].lower() for r in opt_table_rows(conn, "_imported_ledger_manifest")},
        "uncertainties": uncertainty_import_rows(ledger["uncertainties"], decisions),
    }


def ceg_anchor_binding(artifact_id, locator, profile=None, *, linked=True):
    """Identity fields only; presentation fields and order do not bind a source."""
    profile = profile or {}
    kind = profile.get("anchor_type") or ("evidence_receipt" if linked else "direct_observation")
    ref = profile.get("receipt_ref")
    return artifact_id, locator, kind, canonical_json(ref) if ref is not None else None


def ceg_anchor_collision(bindings, anchor_id, binding):
    if anchor_id in bindings and bindings[anchor_id] != binding:
        return f"Anchor collision on CEG for {anchor_id!r}: already bound to a different artifact, locator, anchor type, or receipt"
    return None


def ceg_anchor_bindings(evidence_rows, linked_rows, unlinked_rows, edge_rows):
    """Read the anchor namespace before any export-by-ID can hide a conflict."""
    bindings = {}
    linked_by_pair = {}
    unlinked = {}

    def register(anchor_id, binding):
        if error := ceg_anchor_collision(bindings, anchor_id, binding):
            raise ValueError(error)
        bindings[anchor_id] = binding

    def profiles(row, column, group):
        obj = json.loads(row[column])
        if isinstance(obj, Mapping):
            items = obj.get(group, [obj])
            if isinstance(items, list) and items and all(isinstance(p, Mapping) for p in items):
                return items
        raise ValueError(f"CEG anchor binding mismatch: malformed {group} profile")

    for row in linked_rows:
        aid, loc = row["artifact_id"], row["locator"]
        ids = linked_by_pair.setdefault((aid, loc), set())
        for profile in profiles(row, "profile_json", "anchors"):
            anchor_id = profile.get("anchor_id") or default_anchor_id(aid, loc)
            register(anchor_id, ceg_anchor_binding(aid, loc, profile))
            if anchor_id in ids:
                raise ValueError(f"Anchor collision on CEG for {anchor_id!r}: duplicate anchor profile")
            ids.add(anchor_id)
    for row in unlinked_rows:
        profile = json.loads(row["anchor_json"])
        if not isinstance(profile, Mapping):
            raise ValueError("CEG anchor binding mismatch: malformed unlinked profile")
        anchor_id, aid = row["anchor_id"], row["artifact_id"]
        if anchor_id in bindings:
            raise ValueError(f"Anchor collision on CEG for {anchor_id!r}: both linked and unlinked")
        register(anchor_id, ceg_anchor_binding(aid, profile.get("locator", ""), profile, linked=False))
        unlinked[anchor_id] = row["anchor_json"]

    edge_meta = {(r["claim_id"], r["artifact_id"], r["locator"]): r for r in edge_rows}
    for row in evidence_rows:
        cid, aid, loc = row["claim_id"], row["artifact_id"], row["locator"]
        sidecar = edge_meta.get((cid, aid, loc))
        default_id = default_anchor_id(aid, loc)
        ids = linked_by_pair.get((aid, loc))
        targets = ({edge.get("evidence_id") or default_id for edge in profiles(sidecar, "edge_extra_json", "edges")}
                   if sidecar is not None else {default_id})
        for target in targets:
            if target == default_id and (sidecar is None or target not in (ids or ())):
                register(target, ceg_anchor_binding(aid, loc))
                if target in unlinked:
                    raise ValueError(f"Anchor collision on CEG for {target!r}: both linked and unlinked")
            elif target not in (ids or ()):
                raise ValueError(f"CEG anchor binding mismatch: claim {cid!r} points to {target!r} outside its stored artifact and locator")
    return bindings, unlinked


def _ceg_snapshot(conn, ceg):
    claim_meta = {
        str(r["claim_id"]): json.loads(str(r["claim_extra_json"]))
        for r in opt_table_rows(conn, "_imported_ceg_claim_meta")
    }
    ev_rows = list(conn.execute("SELECT claim_id, artifact_id, locator, stance FROM claim_evidence"))
    ev_keys_by_claim: dict[str, list[list[str]]] = {}
    for r in ev_rows:
        cid_e, aid_e, loc_e = str(r["claim_id"]), str(r["artifact_id"]), str(r["locator"])
        ev_keys_by_claim.setdefault(cid_e, []).append([aid_e, loc_e])
    for k in ev_keys_by_claim:
        ev_keys_by_claim[k].sort()

    rel_by_src: dict[str, list[list[str]]] = {}
    rel_profiles: dict[str, str] = {}
    rel_meta_map = {
        (str(r["src_claim_id"]), str(r["dst_claim_id"]), str(r["relation"])): json.loads(str(r["rel_extra_json"]))
        for r in opt_table_rows(conn, "_imported_ceg_relation_meta")
    }
    for r in conn.execute("SELECT src_claim_id, dst_claim_id, relation FROM claim_edges"):
        sc, tc, rt = str(r["src_claim_id"]), str(r["dst_claim_id"]), str(r["relation"])
        norm_rt = "corroborates" if rt == "supports" else rt
        rel_by_src.setdefault(sc, []).append([tc, norm_rt])
        rloaded = rel_meta_map.get((sc, tc, rt), {})
        rsem = {k: v for k, v in rloaded.items() if k != "ord_idx"} if isinstance(rloaded, Mapping) else {}
        rel_profiles[canonical_json([sc, tc, rt])] = canonical_json(rsem)
    for k in rel_by_src:
        rel_by_src[k].sort()

    claims = {}
    for r in conn.execute("SELECT claim_id, claim_text, status, metadata_json FROM claims"):
        cid = str(r["claim_id"])
        raw_meta = json.loads(str(r["metadata_json"]))
        clean_meta = sanitize_business_metadata(raw_meta, drop_keys=("status",)) if isinstance(raw_meta, Mapping) else raw_meta
        cext = claim_meta.get(cid, {})
        cext_sem = {k: v for k, v in cext.items() if k not in ("ord_idx", "peer_order")} if isinstance(cext, Mapping) else {}
        claims[cid] = {
            "ntxt": nfc_compact(str(r["claim_text"])),
            "status": str(r["status"]),
            "meta_json": canonical_json(clean_meta),
            "extra": cext_sem,
            "imported": cid in claim_meta,
            "ev_keys": ev_keys_by_claim.get(cid, []),
            "rels": rel_by_src.get(cid, []),
        }

    edge_rows = opt_table_rows(conn, "_imported_ceg_edge_meta")
    edge_meta_map = {
        (str(r["claim_id"]), str(r["artifact_id"]), str(r["locator"])): json.loads(str(r["edge_extra_json"]))
        for r in edge_rows
    }
    edges = {}
    for r in ev_rows:
        cid_e, aid_e, loc_e, st_e = str(r["claim_id"]), str(r["artifact_id"]), str(r["locator"]), str(r["stance"])
        eobj = edge_meta_map.get((cid_e, aid_e, loc_e), {})
        edges[canonical_json([cid_e, aid_e, loc_e])] = [st_e, norm_edge_list_sem(eobj, aid_e, loc_e, st_e)]

    anchor_rows = opt_table_rows(conn, "_imported_ceg_anchor_meta")
    unlinked_rows = opt_table_rows(conn, "_imported_ceg_unlinked_anchors")
    anchors_by_id, unlinked = ceg_anchor_bindings(ev_rows, anchor_rows, unlinked_rows, edge_rows)
    # The raw index detects corrupt bindings before export can hide them; compare
    # the actual rendered profiles by ID, including implicit native defaults.
    anchor_profiles = {a["id"]: linked_anchor_profile(a, a["id"])
                       for a in ceg["evidence_anchors"] if a["id"] not in unlinked}

    return {
        "digest": ceg["graph_digest"],
        "claims": claims,
        "edges": edges,
        "relations": rel_profiles,
        "anchors_by_id": anchors_by_id,
        "anchor_profiles": anchor_profiles,
        "unlinked_anchors": unlinked,
        "uncertainties": (exported_uncs := uncertainty_import_rows(ceg.get("uncertainties") or [], claims)),
        # Keep implicit owner defaults visible while letting physical rows (including legacy NULL FKs) win.
        "stored_uncertainties": {**exported_uncs, **{r["item_id"]: (r["ord_idx"], r["subject_claim_id"], r["unc_json"])
                                 for r in opt_table_rows(conn, "_imported_ceg_uncertainties")}},
    }


def ceg_merge_errors(doc: Mapping[str, Any], snapshot: Mapping[str, Any]) -> list[str]:
    ceg_root = doc.get("ceg") if isinstance(doc.get("ceg"), Mapping) else doc
    raw_claims = ceg_root.get("claims") or []
    raw_anchors = ceg_root.get("evidence_anchors") if ceg_root.get("evidence_anchors") is not None else (ceg_root.get("evidence") or [])
    raw_edges = ceg_root.get("support_edges") if ceg_root.get("support_edges") is not None else (ceg_root.get("edges") or [])
    raw_rels = ceg_root.get("claim_relations") or []
    raw_uncs = ceg_root.get("uncertainties") or []

    claims_list = [{"id": k, **v} if isinstance(v, Mapping) else {} for k, v in raw_claims.items()] if isinstance(raw_claims, Mapping) else (list(raw_claims) if isinstance(raw_claims, list) else [])
    anchors_list = [{"id": k, **v} if isinstance(v, Mapping) else {} for k, v in raw_anchors.items()] if isinstance(raw_anchors, Mapping) else (list(raw_anchors) if isinstance(raw_anchors, list) else [])
    edges_list = list(raw_edges.values()) if isinstance(raw_edges, Mapping) else (list(raw_edges) if isinstance(raw_edges, list) else [])
    rels_list = list(raw_rels.values()) if isinstance(raw_rels, Mapping) else (list(raw_rels) if isinstance(raw_rels, list) else [])
    uncs_list = list(raw_uncs) if isinstance(raw_uncs, list) else []

    support_to_stance = {
        "supported": "supports", "supports": "supports", "support": "supports", "verified_by": "supports",
        "contradicted": "contradicts", "contradicts": "contradicts", "refuted": "contradicts", "refutes": "contradicts",
    }
    referenced_ev_ids = {eid for edge in edges_list if isinstance(edge, Mapping)
                         and (eid := str(edge.get("evidence_id") or edge.get("source_id") or ""))}

    errors: list[str] = []
    stored_anchors_by_id = snapshot["anchors_by_id"]
    stored_unlinked = snapshot["unlinked_anchors"]
    stored_anchor_profiles = snapshot.get("anchor_profiles") or {}
    ev_id_to_art: dict[str, tuple[Optional[str], str]] = {}

    for anc in anchors_list:
        if not isinstance(anc, Mapping):
            continue
        ev_id = str(anc.get("id") or anc.get("evidence_id") or "")
        if not ev_id:
            continue
        has_meta = "metadata" in anc and isinstance(anc.get("metadata"), Mapping)
        ameta = dict(anc["metadata"]) if has_meta else {}
        is_linked = ev_id in referenced_ev_ids
        resolved_aid, _ = resolve_anchor_effective_artifact_id(anc, ev_id, referenced_ev_ids)
        art_id: Optional[str] = resolved_aid if resolved_aid else None
        loc = str(anc.get("locator") or "")
        rref_anc = thaw(anc["receipt_ref"]) if isinstance(anc.get("receipt_ref"), Mapping) else None
        extra_ameta = sanitize_business_metadata(ameta)
        collision = ceg_anchor_collision(stored_anchors_by_id, ev_id, ceg_anchor_binding(art_id, loc, anc, linked=is_linked))
        if collision:
            errors.append(collision)
        if is_linked and art_id is not None:
            if ev_id in stored_unlinked:
                errors.append(f"Anchor collision on CEG import for {ev_id!r}: already unlinked")
            old_profile = stored_anchor_profiles.get(ev_id)
            if old_profile is not None and canonical_json(old_profile) != canonical_json(linked_anchor_profile(anc, ev_id)):
                errors.append(f"Anchor collision on CEG import for {ev_id!r}: conflicting anchor profile")
        else:
            u_prof: dict[str, Any] = {
                "anchor_type": str(anc.get("anchor_type") or "direct_observation"),
                "has_metadata": has_meta,
            }
            if has_meta and art_id is not None:
                u_sys_ak = sorted(
                    k for k in ("artifact_id", "artifact_kind", "artifact_provenance_tier", "verification_scope")
                    if k in ameta and ameta[k] is not None
                )
                if u_sys_ak != ["artifact_id", "artifact_kind", "artifact_provenance_tier", "verification_scope"]:
                    u_prof["present_sys_keys"] = u_sys_ak
            if "locator" in anc and isinstance(anc["locator"], str):
                u_prof["locator"] = anc["locator"]
            if extra_ameta:
                u_prof["extra_metadata"] = extra_ameta
            if "content_sha256" not in anc:
                u_prof["omit_content_sha256"] = True
            if is_strict_lower_hex64(ameta.get("artifact_sha256")):
                u_prof["emit_meta_asha"] = True
            if is_strict_lower_hex64(ameta.get("lineage_receipt_digest")):
                u_prof["emit_meta_lrd"] = True
            for opt_uk in ("source_work_id", "excerpt"):
                if opt_uk in anc and isinstance(anc[opt_uk], str):
                    u_prof[opt_uk] = anc[opt_uk]
            if isinstance(rref_anc, Mapping):
                u_prof["receipt_ref"] = dict(rref_anc)
            if ev_id in stored_anchors_by_id and stored_unlinked.get(ev_id) != canonical_json(u_prof):
                errors.append(f"Anchor collision on CEG import for {ev_id!r}")
        ev_id_to_art[ev_id] = (art_id, loc)

    incoming_ev_by_claim: dict[str, dict[tuple[str, str], str]] = {}
    incoming_edge_lists: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    stances_for_claim: dict[str, set[str]] = {}
    for idx_edge, edge in enumerate(edges_list):
        if not isinstance(edge, Mapping):
            continue
        cid_e = str(edge.get("claim_id") or edge.get("target_claim_id") or "")
        ev_id_e = str(edge.get("evidence_id") or edge.get("source_id") or "")
        if not cid_e or not ev_id_e or ev_id_e not in ev_id_to_art:
            continue
        art_e_opt, anc_loc_e = ev_id_to_art[ev_id_e]
        if art_e_opt is None:
            continue
        raw_sup_e = str(edge.get("support_status") or edge.get("status") or "qualifies").strip().lower()
        stance_e = support_to_stance.get(raw_sup_e, "qualifies")
        stances_for_claim.setdefault(cid_e, set()).add(stance_e)
        loc_final_e = str(edge.get("locator") if edge.get("locator") is not None else anc_loc_e)
        incoming_ev_by_claim.setdefault(cid_e, {}).setdefault((art_e_opt, loc_final_e), stance_e)
        has_emeta = "metadata" in edge and isinstance(edge.get("metadata"), Mapping)
        emeta_raw = dict(edge["metadata"]) if has_emeta else {}
        clean_emeta = profile_metadata(emeta_raw)
        e_item: dict[str, Any] = {
            "ord_idx": idx_edge,
            "evidence_id": ev_id_e,
            "stance": stance_e,
            "raw_support_status": raw_sup_e,
        }
        if not has_emeta:
            e_item["omit_metadata"] = True
        else:
            sys_ek = sorted(
                k for k in ("artifact_provenance_tier", "bound_at_ingest", "edge_provenance_tier", "verification_scope")
                if k in emeta_raw and emeta_raw[k] is not None
            )
            if sys_ek != ["artifact_provenance_tier", "bound_at_ingest", "edge_provenance_tier", "verification_scope"]:
                e_item["present_sys_keys"] = sys_ek
        if clean_emeta:
            e_item["extra_metadata"] = clean_emeta
        if isinstance(edge.get("receipt_ref"), Mapping):
            e_item["receipt_ref"] = thaw(edge["receipt_ref"])
        incoming_edge_lists.setdefault((cid_e, art_e_opt, loc_final_e), []).append(e_item)

    incoming_rel_by_src: dict[str, set[tuple[str, str]]] = {}
    incoming_rel_profiles: dict[tuple[str, str, str], str] = {}
    for rel in rels_list:
        if not isinstance(rel, Mapping):
            continue
        sc = str(rel.get("source_claim_id") or rel.get("src_claim_id") or "")
        tc = str(rel.get("target_claim_id") or rel.get("dst_claim_id") or "")
        db_rt = normalized_claim_relation(rel)
        if sc and tc and db_rt in ALLOWED_CLAIM_RELATIONS:
            incoming_rel_by_src.setdefault(sc, set()).add((tc, db_rt))
            r_sem_in: dict[str, Any] = {}
            if "evidence_refs" in rel and isinstance(rel["evidence_refs"], list):
                r_sem_in["evidence_refs"] = [str(x) for x in rel["evidence_refs"]]
            if "metadata" in rel and isinstance(rel["metadata"], Mapping):
                r_sem_in["metadata"] = profile_metadata(rel["metadata"])
            incoming_rel_profiles[(sc, tc, db_rt)] = canonical_json(r_sem_in)

    contra_batch_pre = {
        sc for sc, rts in incoming_rel_by_src.items() for _, rt in rts if rt == "contradicts"
    } | {
        tc for _, rts in incoming_rel_by_src.items() for tc, rt in rts if rt == "contradicts"
    }
    input_unc_ids = {
        str(u.get("item_id") or "")
        for u in uncs_list
        if isinstance(u, Mapping) and str(u.get("item_id") or "")
    }

    stored_claims = snapshot.get("claims") or {}
    incoming_claim_ids: set[str] = set()
    shared_claims: set[str] = set()
    default_uncs_by_id: dict[str, str] = {}

    for cobj in claims_list:
        if not isinstance(cobj, Mapping):
            continue
        cid = str(cobj.get("id") or cobj.get("claim_id") or "")
        raw_txt_val = cobj.get("text") if cobj.get("text") is not None else cobj.get("statement")
        raw_txt_in = str(raw_txt_val) if raw_txt_val is not None else ""
        ntxt = nfc_compact(raw_txt_in)
        if not cid or not ntxt:
            continue
        incoming_claim_ids.add(cid)
        has_cmeta = "metadata" in cobj and isinstance(cobj.get("metadata"), Mapping)
        cmeta_raw = dict(cobj["metadata"]) if has_cmeta else {}
        has_explicit_st = (cobj.get("status") is not None) or (cmeta_raw.get("status") is not None)
        if has_explicit_st:
            raw_st = str(cobj.get("status") or cmeta_raw.get("status")).strip().lower()
            st_db = raw_st if raw_st in ALLOWED_CLAIM_STATUSES else "unresolved"
        else:
            c_stances = stances_for_claim.get(cid, set())
            if ("supports" in c_stances and "contradicts" in c_stances) or (cid in contra_batch_pre):
                st_db = "contested"
            elif "supports" in c_stances:
                st_db = "supported"
            elif "contradicts" in c_stances:
                st_db = "refuted"
            else:
                st_db = "unresolved"
        clean_cmeta = sanitize_business_metadata(cmeta_raw, drop_keys=("status",))
        cmeta_store_json = canonical_json(clean_cmeta)

        c_sem_extra = claim_display_fields(cobj, cmeta_raw, st_db, raw_txt_in, ntxt)
        if st_db == "contested" or cid in contra_batch_pre:
            exp_auto_uid = f"unc-{sha256_hex(canonical_json(['unresolved_contradiction', cid]))[:16]}"
            if exp_auto_uid not in input_unc_ids:
                c_sem_extra["suppress_auto_unc"] = True
            else:
                default_uncs_by_id[exp_auto_uid] = canonical_json({
                    "item_id": exp_auto_uid,
                    "subject_id": cid,
                    "kind": "unresolved_contradiction",
                    "reason": "Claim has conflicting evidence or unresolved contradiction edges",
                    "needs_human": True,
                })
        elif st_db == "unresolved":
            exp_auto_uid = f"unc-{sha256_hex(canonical_json(['unverifiable_claim', cid]))[:16]}"
            if exp_auto_uid not in input_unc_ids:
                c_sem_extra["suppress_auto_unc"] = True
            else:
                default_uncs_by_id[exp_auto_uid] = canonical_json({
                    "item_id": exp_auto_uid,
                    "subject_id": cid,
                    "kind": "unverifiable_claim",
                    "reason": "Claim has no supporting or contradicting empirical evidence attached",
                    "needs_human": True,
                })

        if cid in stored_claims:
            shared_claims.add(cid)
            old_c = stored_claims[cid]
            prev_extra = dict(old_c["extra"])
            if not old_c.get("imported", True) and "raw_text" in c_sem_extra:
                prev_extra.setdefault("raw_text", c_sem_extra["raw_text"])
            inc_ev_keys = sorted([a, l] for (a, l) in (incoming_ev_by_claim.get(cid) or {}).keys())
            inc_rels = sorted(
                [tc, "corroborates" if rt == "supports" else rt]
                for tc, rt in incoming_rel_by_src.get(cid, set())
            )
            if (
                old_c["ntxt"] != ntxt
                or old_c["status"] != st_db
                or old_c["meta_json"] != cmeta_store_json
                or canonical_json(prev_extra) != canonical_json(c_sem_extra)
                or old_c["ev_keys"] != inc_ev_keys
                or old_c["rels"] != inc_rels
            ):
                errors.append(f"Claim collision on CEG import for {cid!r}: differs from existing DB history")

    stored_edges = snapshot.get("edges") or {}
    for cid_e, ev_loc_map in incoming_ev_by_claim.items():
        for (art_id, loc_e), stance in sorted(ev_loc_map.items()):
            ekey = canonical_json([cid_e, art_id, loc_e])
            if ekey in stored_edges:
                db_stance, ex_esem = stored_edges[ekey]
                e_items = incoming_edge_lists.get((cid_e, art_id, loc_e)) or []
                e_sem_json = norm_edge_list_sem({"edges": e_items}, art_id, loc_e, stance)
                same_e = ex_esem == e_sem_json or sorted(map(canonical_json, json.loads(ex_esem))) == sorted(map(canonical_json, json.loads(e_sem_json)))
                if not any(item["stance"] == db_stance for item in e_items) or not same_e:
                    errors.append(f"Support-edge stance collision on ({cid_e!r}, {art_id!r}, {loc_e!r})")

    stored_rels = snapshot.get("relations") or {}
    for (sc, tc, rt), r_sem_json in sorted(incoming_rel_profiles.items()):
        rkey = canonical_json([sc, tc, rt])
        if rkey in stored_rels and stored_rels[rkey] != r_sem_json:
            errors.append(f"Claim relation collision on ({sc!r}, {tc!r}, {rt!r})")

    inc_uncs = uncertainty_import_rows(uncs_list, incoming_claim_ids)
    for key in ("uncertainties", "stored_uncertainties"):
        if key in snapshot:
            errors.extend(uncertainty_merge_errors(
                inc_uncs, snapshot[key], default_uncs_by_id, shared_claims, "CEG",
                incoming_claim_ids, set(stored_claims.keys()), exported=(key == "uncertainties"),
            ))
    return list(dict.fromkeys(errors))


def add_decision_authority(db, conn, authority, undigested):
    # Only a typed receipt_ref on a persisted anchor or support edge pins a
    # graph edition. A similarly shaped object in business metadata does not.
    editions: dict[str, set[str]] = {}
    for table, column, group in (
        ("_imported_ceg_anchor_meta", "profile_json", "anchors"),
        ("_imported_ceg_unlinked_anchors", "anchor_json", None),
        ("_imported_ceg_edge_meta", "edge_extra_json", "edges"),
    ):
        for row in opt_table_rows(conn, table):
            profile = json.loads(row[column])
            if not isinstance(profile, Mapping):
                continue
            items = profile.get(group)
            for item in (items if isinstance(items, list) else [profile]):
                ref = item.get("receipt_ref") if isinstance(item, Mapping) else None
                if isinstance(ref, Mapping) and ref.get("kind") == "academic_evidence":
                    claim, sha = ref.get("claim_digest"), ref.get("payload_sha256")
                    if is_strict_lower_hex64(claim) and is_strict_lower_hex64(sha):
                        editions.setdefault(claim, set()).add(sha)
    if editions:
        authority[_CEG_RECEIPTS_KEY] = ("_ceg_academic_receipts", "", {k: sorted(v) for k, v in editions.items()})
    has_ceg_history = conn.execute("SELECT 1 FROM claims LIMIT 1").fetchone() is not None or any(
        opt_table_rows(conn, table)
        for table in ("_imported_ceg_anchor_meta", "_imported_ceg_unlinked_anchors", "_imported_ceg_uncertainties")
    )
    has_history = conn.execute("SELECT 1 FROM decisions LIMIT 1").fetchone() is not None
    has_side_history = has_history or any(opt_table_rows(conn, table) for table in
                                        ("_imported_ledger_manifest", "_imported_ledger_uncertainties"))
    if not undigested and not has_side_history and not has_ceg_history:
        return
    ceg_export = db.export_ceg_dict() if (has_ceg_history or undigested) else None
    if has_ceg_history and ceg_export is not None:
        authority[_CEG_SNAPSHOT_KEY] = ("_ceg_snapshot", "", _ceg_snapshot(conn, ceg_export))
    ledger = db.export_decision_ledger_dict() if (has_side_history or undigested) else None
    if has_side_history and ledger is not None:
        authority[_TIMELINE_KEY] = ("_decision_timeline", "", _timeline_snapshot(conn, ledger))
    if undigested:
        counts = build_portable_replay_counts(ceg_export, ledger)
        for placeholder in undigested:
            placeholder["_replay_counts"] = counts


def _ledger_rows_by_decision(rows):
    result = {}
    for did, *profile in rows:
        result.setdefault(did, []).append(profile)
    return result


def timeline_merge_errors(doc, timeline):
    """Compare storage profiles and the projected chronology before any import writes."""
    stored_decisions = timeline["decisions"]
    decisions = {str(d["id"]): d for d in doc["decisions"]}
    shared = decisions.keys() & stored_decisions.keys()
    manifest = doc["verification_manifest"]
    incoming_bases = _ledger_rows_by_decision([
        [b["decision_id"], b["basis_kind"], b["basis_id"], canonical_json(ledger_edge_extra(b))]
        for b in doc["bases"]
    ])
    uncertainties = uncertainty_import_rows(doc["uncertainties"], decisions)
    defaults = {}
    profiles = {}
    for did, row in decisions.items():
        has_basis = did in incoming_bases
        fields, extra = ledger_decision_fields(did, row, has_basis, manifest, uncertainties)
        profiles[did] = fields, extra
        if not extra.get("suppress_auto_unc"):
            ek, act, _, _, art_id, _ = fields
            item = ledger_default_uncertainty(did, ek, act, art_id, has_basis)
            if item is not None:
                defaults[item["item_id"]] = canonical_json(item)

    incoming_event_rows = ledger_event_rows(doc["state_events"])
    incoming_correction_rows = ledger_correction_rows(doc["corrections"])
    corr_docs_by_dec = {}
    for row in doc["corrections"]:
        corr_docs_by_dec.setdefault(row["decision_id"], []).append(row)
    retained, _, derived_errors = ledger_derived_receipt_updates(timeline["derived"], corr_docs_by_dec, shared, stored_decisions)
    errors = []
    for group, identifier, stored, incoming in (
        ("state_events", "event_id", timeline["state_events"], incoming_event_rows),
        ("corrections", "correction_id", timeline["correction_order"], incoming_correction_rows),
    ):
        if ([[r[0], r[1]] for r in stored if r[0] in shared] !=
                [[r[0], r[1]] for r in incoming if r[0] in shared]):
            errors.append(f"Decision collision: {group} chronology differs from existing DB history")
        added = [r for r in incoming if r[0] not in stored_decisions]
        projected = sorted([r[1] for r in stored] + [r[1] for r in added])
        if any(a >= b for a, b in zip(projected, projected[1:])):
            errors.append(f"Decision collision: merging {group} would produce non-monotonic or duplicate sequences")
        if {r[2] for r in stored}.intersection(r[2] for r in added):
            errors.append(f"Decision collision: merging {group} would duplicate a stored {identifier}")

    errors.extend(derived_errors)
    events_before = _ledger_rows_by_decision(timeline["state_events"])
    events_after = _ledger_rows_by_decision([(*r[:7], r[-1]) for r in incoming_event_rows])
    corrs_before = _ledger_rows_by_decision(timeline["corrections"])
    corrs_after = _ledger_rows_by_decision([(*r[:6], r[-1]) for r in incoming_correction_rows if r[0] not in retained])
    for did in sorted(shared):
        fields, extra = profiles[did]
        old = stored_decisions[did]
        previous = dict(old["fields"])
        # The first authored spelling may be recorded against a native (never-imported) row only.
        if not old.get("imported", True) and "raw_title" in extra:
            previous.setdefault("raw_title", extra["raw_title"])
        art_id = fields[4]
        if art_id and art_id not in timeline["artifact_manifest_shas"] and extra.get("omit_manifest_entry"):
            previous.setdefault("omit_manifest_entry", True)
        if (old["row"] != fields or canonical_json(previous) != canonical_json(extra)
                or sorted(timeline["bases"].get(did, [])) != sorted(incoming_bases.get(did, []))
                or events_before.get(did) != events_after.get(did) or corrs_before.get(did) != corrs_after.get(did)):
            errors.append(f"Decision collision on import for {did!r}: differs from existing DB history")

    forks_before = {(d, a, rel): extra for d, a, rel, extra in timeline["forks"]}
    forks_after = {(r["decision_id"], r["alternative_id"], r["relation"]): canonical_json(ledger_edge_extra(r))
                   for r in doc["forks"]}
    if ({k: v for k, v in forks_before.items() if k[0] in shared and k[1] in shared} !=
            {k: v for k, v in forks_after.items() if k[0] in shared and k[1] in shared}):
        errors.append("Decision fork collision on import: differs from existing DB history")
    else:
        errors.extend(f"Decision fork collision on import for {k!r}"
                      for k in sorted(forks_before.keys() & forks_after.keys()) if forks_before[k] != forks_after[k])
    errors.extend(uncertainty_merge_errors(
        uncertainties, timeline["uncertainties"], defaults, shared, "Decision Ledger",
        set(decisions.keys()), set(stored_decisions.keys()),
    ))
    errors.extend(f"Artifact collision on Decision Ledger import for manifest key {key!r}"
                  for key in sorted(manifest.keys() & timeline["manifest"].keys())
                  if manifest[key].lower() != timeline["manifest"][key])
    return list(dict.fromkeys(errors))


def build_portable_replay_counts(ceg_doc: Optional[Mapping[str, Any]] = None, dl_doc: Optional[Mapping[str, Any]] = None) -> Counter[str]:
    counts: Counter[str] = Counter()
    for tag, doc in (("ceg", ceg_doc), ("dl", dl_doc)):
        if isinstance(doc, Mapping):
            for group, rows in doc.items():
                if isinstance(rows, list):
                    for row in rows:
                        if isinstance(row, Mapping):
                            counts[portable_record_fingerprint(f"{tag}:{group}", row)] += 1
    return counts


def records_are_portable_replay(records: list[tuple[str, Mapping[str, Any]]], prior: Mapping[str, int]) -> bool:
    needed = Counter(portable_record_fingerprint(tg, row) for tg, row in records)
    return bool(needed) and all(prior.get(k, 0) >= cnt for k, cnt in needed.items())


def opt_table_rows(conn: Any, table_name: str, order_clause: str = "") -> list[Any]:
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)).fetchone() is None:
        return []
    return list(conn.execute(f"SELECT * FROM {table_name}" + (f" ORDER BY {order_clause}" if order_clause else "")).fetchall())


def default_anchor_id(art_id: str, loc: str) -> str:
    ev_prefix = "ev-quant-" if art_id.startswith("results-") else "ev-"
    return ev_prefix + sha256_hex(canonical_json([art_id, loc]))[:20]


def compute_art_manifest_shas(conn: Any, imp_art_by_id: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    art_shas: dict[str, str] = {}
    for r in conn.execute("SELECT artifact_id, kind, payload_sha256, payload_json FROM artifacts").fetchall():
        aid_r = str(r["artifact_id"])
        if aid_r in imp_art_by_id:
            rev = ArtifactRevision.from_placeholder(imp_art_by_id[aid_r])
            eff_m = rev.manifest or (rev.receipt if rev.kind == "lineage_receipt" else rev.payload)
            if eff_m:
                art_shas[aid_r] = str(eff_m).lower()
        elif str(r["kind"]) == "lineage_receipt":
            try:
                p_obj = json.loads(str(r["payload_json"]))
            except Exception:
                p_obj = None
            if isinstance(p_obj, Mapping) and p_obj.get("receipt_digest"):
                art_shas[aid_r] = str(p_obj["receipt_digest"]).lower()
        else:
            art_shas[aid_r] = str(r["payload_sha256"]).lower()
    return art_shas


def linked_anchor_profile(anc: Mapping[str, Any], ev_id: str) -> dict[str, Any]:
    """Build the shared portable profile, excluding document-local order."""
    has_meta = "metadata" in anc and isinstance(anc.get("metadata"), Mapping)
    ameta = anc["metadata"] if has_meta else {}
    extra_ameta = sanitize_business_metadata(ameta)
    rref_anc = thaw(anc["receipt_ref"]) if isinstance(anc.get("receipt_ref"), Mapping) else None
    prof_dict: dict[str, Any] = {"anchor_id": ev_id}
    if extra_ameta:
        prof_dict["extra_metadata"] = extra_ameta
    if not has_meta:
        prof_dict["omit_metadata"] = True
    else:
        sys_ak = sorted(
            k for k in ("artifact_id", "artifact_kind", "artifact_provenance_tier", "verification_scope")
            if k in ameta and ameta[k] is not None
        )
        if sys_ak != ["artifact_id", "artifact_kind", "artifact_provenance_tier", "verification_scope"]:
            prof_dict["present_sys_keys"] = sys_ak
    if "locator" not in anc:
        prof_dict["omit_locator"] = True
    if "content_sha256" not in anc:
        prof_dict["omit_content_sha256"] = True
    if is_strict_lower_hex64(ameta.get("artifact_sha256")):
        prof_dict["emit_meta_asha"] = True
    if is_strict_lower_hex64(ameta.get("lineage_receipt_digest")):
        prof_dict["emit_meta_lrd"] = True
    atype_in = anc.get("anchor_type")
    if isinstance(atype_in, str) and atype_in and atype_in != "evidence_receipt":
        prof_dict["anchor_type"] = atype_in
    for opt_k in ("source_work_id", "excerpt"):
        if opt_k in anc and isinstance(anc[opt_k], str):
            prof_dict[opt_k] = anc[opt_k]
    if isinstance(rref_anc, Mapping):
        prof_dict["receipt_ref"] = dict(rref_anc)
    return prof_dict


def anchor_profiles_by_id(p_obj: Any, art_id: str, loc: str) -> dict[str, dict[str, Any]]:
    """Read both the current location bucket and the legacy single-profile row."""
    if isinstance(p_obj, Mapping) and isinstance(p_obj.get("anchors"), list):
        items = p_obj["anchors"]
    else:
        items = [p_obj] if p_obj else []
    default_id = default_anchor_id(art_id, loc)
    profiles = {}
    for item in items:
        if isinstance(item, Mapping):
            anchor_id = str(item.get("anchor_id") or default_id)
            profiles[anchor_id] = {**item, "anchor_id": anchor_id}
    return profiles


def norm_edge_list_sem(e_obj: Any, art_k: str, loc_k: str, db_stance: str) -> str:
    st_map = {"supports": "supported", "contradicts": "contradicted", "qualifies": "unverifiable"}
    if isinstance(e_obj, Mapping) and isinstance(e_obj.get("edges"), list):
        items = e_obj["edges"]
    elif isinstance(e_obj, Mapping) and e_obj:
        it0 = dict(e_obj)
        it0.setdefault("evidence_id", default_anchor_id(art_k, loc_k))
        it0.setdefault("stance", db_stance)
        it0.setdefault("raw_support_status", st_map.get(db_stance, "unverifiable"))
        items = [it0]
    else:
        items = [{
            "evidence_id": default_anchor_id(art_k, loc_k),
            "stance": db_stance,
            "raw_support_status": st_map.get(db_stance, "unverifiable"),
        }]
    return canonical_json([{k: v for k, v in it.items() if k != "ord_idx"} for it in items if isinstance(it, Mapping)])


def _require_trimmed_text(value: Any, field_name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{field_name} must be str, got {type(value).__name__}: {value!r}")
    if "\r" in value or "\n" in value or "\x00" in value:
        raise ValueError(f"{field_name} must not contain control/newline characters: {value!r}")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} must be a non-empty string")
    return cleaned


def _require_mapping(value: Any, field_name: str) -> Mapping[str, Any]:
    if not isinstance(value, collections.abc.Mapping):
        raise TypeError(f"{field_name} must be a JSON object/mapping, got {type(value).__name__}")
    return value
