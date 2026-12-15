"""Claim-Evidence Graph (CEG) and Research Decision Ledger mixin methods for ResearchStateDB."""
from __future__ import annotations

import hmac
import json
import re
from typing import Any, Iterable, Mapping, Optional

from ._state_execution_auth import (
    anchor_profiles_by_id,
    ALLOWED_CLAIM_RELATIONS,
    ALLOWED_CLAIM_STATUSES,
    ALLOWED_DECISION_VERDICTS,
    ALLOWED_EVIDENCE_STANCES,
    PRUNE_REASONS,
    REOPEN_REASONS,
    _VALID_TRANSITIONS,
    _compute_binding_hmac,
    _require_mapping,
    _require_str_id,
    _require_trimmed_text,
    _verify_execution_row_dict,
    artifact_metadata,
    ceg_anchor_binding,
    ceg_anchor_bindings,
    ceg_anchor_collision,
    default_anchor_id as _default_anchor_id,
    legacy_ledger_corrections,
    materialize_legacy_corrections_before_append,
    ordered_ledger_correction_rows,
    ordered_ledger_event_rows,
    profile_metadata,
    resolve_executed_artifact_payload,
)
from ._state_portable_io import (
    _ALLOWED_ANCHOR_TYPES,
    _ALLOWED_CLAIM_TYPES,
    _StatePortableIOMixin,
    _ceg_default_uncertainty,
    _ceg_preflight_authority,
    _sort_display,
    _compute_art_manifest_shas,
    _opt_table_rows,
    _sanitize_business_metadata,
)
from ._state_validators import (
    assess_decision_ledger_verification,
    validate_ceg_semantics,
    validate_decision_ledger_semantics,
)
from ._stdlib import canonical_json, freeze, nfc_compact, sha256_hex, thaw, validate_schema


def _reconcile_claim_display(conn, cid, previous, current, *, new_contradiction=False):
    """Retire only the previous default's display copy, never a curated note."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='_imported_ceg_claim_meta'").fetchone():
        return
    row = conn.execute("SELECT claim_extra_json FROM _imported_ceg_claim_meta WHERE claim_id=?", (cid,)).fetchone()
    if row is None:
        return
    profile = json.loads(row[0])
    contradicted = conn.execute(
        "SELECT 1 FROM claim_edges WHERE relation='contradicts' AND (src_claim_id=? OR dst_claim_id=?) LIMIT 1",
        (cid, cid),
    ).fetchone() is not None
    old = _ceg_default_uncertainty(cid, previous, contradicted)
    new = _ceg_default_uncertainty(cid, current, contradicted or new_contradiction)
    if new_contradiction and old == new and previous == current:
        return
    if old and old != new and not profile.get("suppress_auto_unc"):
        # A non-natural authored order can materialize the exact default in the
        # item table. Match the full body under the pre-edit effective status.
        conn.execute("DELETE FROM _imported_ceg_uncertainties WHERE item_id=? AND unc_json=?",
                     (old["item_id"], canonical_json(old)))
    original_size = len(profile)
    # A new contradiction can change portable inference even when native
    # status stays unresolved. Export the row's status, not its old omission.
    profile.pop("omit_metadata", None)
    profile.pop("omit_meta_status", None)
    profile.pop("meta_status", None)
    if old != new:
        profile.pop("suppress_auto_unc", None)
    if len(profile) != original_size:
        conn.execute("UPDATE _imported_ceg_claim_meta SET claim_extra_json=? WHERE claim_id=?",
                     (canonical_json(profile), cid))


class _StateCegDecisionMixin(_StatePortableIOMixin):
    """Extracted CEG and Decision Ledger methods mixed into ResearchStateDB."""

    def add_claim(
        self,
        claim_id: str,
        claim_text: str,
        status: Optional[str] = None,
        evidence: Iterable[tuple[str, str, str]] = (),
        depends_on: Iterable[str] = (),
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> Mapping[str, Any]:
        return self._add_claim(claim_id, claim_text, status, evidence, depends_on, metadata)

    @staticmethod
    def _claim_inputs(claim_id, claim_text, evidence):
        cid = _require_str_id(claim_id, "claim_id")
        if type(claim_text) is not str or "\0" in claim_text or not nfc_compact(claim_text):
            raise ValueError("claim_text must be a non-empty string without NUL")
        norm = nfc_compact(claim_text)
        digest = sha256_hex(norm)
        ev_list: list[tuple[str, str, str]] = []
        for idx, tup in enumerate(evidence):
            if not isinstance(tup, (list, tuple)) or len(tup) != 3:
                raise ValueError(f"evidence[{idx}] must be a 3-tuple (artifact_id, stance, locator)")
            ev_aid = _require_str_id(tup[0], f"evidence[{idx}].artifact_id")
            ev_stance = _require_trimmed_text(tup[1], f"evidence[{idx}].stance")
            if ev_stance not in ALLOWED_EVIDENCE_STANCES:
                raise ValueError(f"Invalid evidence stance {ev_stance!r}")
            if type(tup[2]) is not str:
                raise TypeError(f"evidence[{idx}].locator must be str")
            if tup[2] and (not tup[2].strip() or "\0" in tup[2]):
                raise ValueError(f"evidence[{idx}].locator must contain non-whitespace text without NUL")
            ev_list.append((ev_aid, ev_stance, tup[2]))
        return cid, norm, digest, ev_list

    @staticmethod
    def _check_claim_target(conn, cid, digest, ev_list, *, portable=False):
        """Check immutable text, anchor ownership and stances before binding any new artifact."""
        if ev_list and not portable:
            stored_edges = _opt_table_rows(conn, "claim_evidence")
            bindings, unlinked = ceg_anchor_bindings(
                stored_edges, _opt_table_rows(conn, "_imported_ceg_anchor_meta"),
                _opt_table_rows(conn, "_imported_ceg_unlinked_anchors"), _opt_table_rows(conn, "_imported_ceg_edge_meta"),
            )
            existing_pairs = {(r["artifact_id"], r["locator"]): r["stance"] for r in stored_edges if r["claim_id"] == cid}
            for aid, stance, loc in ev_list:
                if (aid, loc) in existing_pairs:
                    if existing_pairs[aid, loc] != stance:
                        raise ValueError(f"Conflicting evidence stance on ({cid!r}, {aid!r}, {loc!r}): "
                                         f"stored={existing_pairs[aid, loc]!r} vs incoming={stance!r}")
                    continue  # Replaying an existing edge does not create a new anchor binding.
                anchor_id = _default_anchor_id(aid, loc)
                binding = ceg_anchor_binding(aid, loc)
                if error := ceg_anchor_collision(bindings, anchor_id, binding):
                    raise ValueError(error)
                if anchor_id in unlinked:
                    raise ValueError(f"Anchor collision on CEG for {anchor_id!r}: already unlinked")
                bindings[anchor_id] = binding
                existing_pairs[aid, loc] = stance
        existing = conn.execute(
            "SELECT claim_text, claim_digest, status FROM claims WHERE claim_id = ?", (cid,)
        ).fetchone()
        if existing is not None and existing["claim_digest"] != digest:
            raise ValueError(
                f"Immutable claim collision for {cid!r}: cannot overwrite existing claim text {existing['claim_text']!r}"
            )
        return existing

    def _add_claim(
        self, claim_id, claim_text, status=None, evidence=(), depends_on=(), metadata=None, *, portable=False,
    ) -> Mapping[str, Any]:
        cid, norm, digest, ev_list = self._claim_inputs(claim_id, claim_text, evidence)
        dep_list = [_require_str_id(d, "depends_on") for d in depends_on]
        # Native status belongs to the claim row, never to a second metadata field.
        clean_in_meta = (_sanitize_business_metadata(metadata, drop_keys=("status",))
                         if isinstance(metadata, Mapping) else (metadata or {}))
        meta_json = canonical_json(clean_in_meta)
        resolved_status = _require_trimmed_text(status, "status") if status is not None else "unresolved"
        if resolved_status not in ALLOWED_CLAIM_STATUSES:
            raise ValueError(f"Invalid claim status {resolved_status!r}")

        with self.transaction() as conn:
            existing = self._check_claim_target(conn, cid, digest, ev_list, portable=portable)
            if existing is not None:
                if status is not None and existing["status"] != resolved_status:
                    raise ValueError(
                        f"Conflicting status registration for {cid!r}: stored={existing['status']!r} vs incoming={resolved_status!r}"
                    )
                resolved_status = str(existing["status"])

            stances = {stance for _, stance, _ in ev_list}
            if existing is not None:
                stances.update(r[0] for r in conn.execute("SELECT stance FROM claim_evidence WHERE claim_id = ?", (cid,)))
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='_imported_ceg_edge_meta'").fetchone() is not None:
                    for er_m in conn.execute("SELECT edge_extra_json FROM _imported_ceg_edge_meta WHERE claim_id = ?", (cid,)).fetchall():
                        e_obj_m = json.loads(str(er_m["edge_extra_json"]))
                        e_list_m = (
                            e_obj_m.get("edges")
                            if isinstance(e_obj_m, Mapping) and isinstance(e_obj_m.get("edges"), list)
                            else ([e_obj_m] if isinstance(e_obj_m, Mapping) else [])
                        )
                        for eit_m in e_list_m:
                            if isinstance(eit_m, Mapping) and eit_m.get("stance") in ALLOWED_EVIDENCE_STANCES:
                                stances.add(str(eit_m["stance"]))
            final_status = resolved_status
            if "contradicts" in stances:
                final_status = "contested" if "supports" in stances else "refuted"
            elif "supports" in stances and resolved_status == "unresolved" and status is None:
                final_status = "supported"
            elif existing is None and resolved_status == "supported" and "supports" not in stances:
                final_status = "unresolved"
            if isinstance(metadata, Mapping) and "status" in metadata and metadata["status"] != final_status:
                raise ValueError("metadata.status must match the claim status; use the status argument")

            if existing is None:
                conn.execute(
                    "INSERT INTO claims (claim_id, claim_text, claim_digest, status, metadata_json) VALUES (?, ?, ?, ?, ?)",
                    (cid, norm, digest, final_status, meta_json),
                )
            else:
                if final_status != resolved_status:
                    conn.execute("UPDATE claims SET status = ? WHERE claim_id = ?", (final_status, cid))
                # Explicit unresolved status can survive new supporting evidence.
                pin_status = status is not None and final_status == "unresolved" and "supports" in stances
                if not portable and (final_status != resolved_status or pin_status):
                    _reconcile_claim_display(conn, cid, resolved_status, final_status)

            for ev_aid, ev_stance, ev_loc in ev_list:
                prev_ev = conn.execute(
                    "SELECT stance FROM claim_evidence WHERE claim_id = ? AND artifact_id = ? AND locator = ?",
                    (cid, ev_aid, ev_loc),
                ).fetchone()
                if prev_ev is not None:
                    if prev_ev["stance"] != ev_stance:
                        raise ValueError(
                            f"Conflicting evidence stance on ({cid!r}, {ev_aid!r}, {ev_loc!r}): "
                            f"stored={prev_ev['stance']!r} vs incoming={ev_stance!r}"
                        )
                else:
                    conn.execute(
                        "INSERT INTO claim_evidence (claim_id, artifact_id, stance, locator) VALUES (?, ?, ?, ?)",
                        (cid, ev_aid, ev_stance, ev_loc),
                    )

            for dst in dep_list:
                if cid == dst:
                    raise ValueError(f"Cycle detected in claim_edges: adding {cid!r} -> {dst!r} creates a loop")
                cyc_row = conn.execute(
                    """
                    WITH RECURSIVE reach(node) AS (
                        SELECT ?
                        UNION
                        SELECT e.dst_claim_id FROM claim_edges e
                        JOIN reach r ON e.src_claim_id = r.node
                        WHERE e.relation IN ('depends_on', 'refines')
                    )
                    SELECT 1 FROM reach WHERE node = ? LIMIT 1
                    """,
                    (dst, cid),
                ).fetchone()
                if cyc_row is not None:
                    raise ValueError(f"Cycle detected in claim_edges: adding {cid!r} -> {dst!r} creates a loop")
                conn.execute(
                    """
                    INSERT INTO claim_edges (src_claim_id, dst_claim_id, relation)
                    VALUES (?, ?, 'depends_on')
                    ON CONFLICT(src_claim_id, dst_claim_id, relation) DO NOTHING
                    """,
                    (cid, dst),
                )
        return freeze({"claim_id": cid, "claim_digest": digest, "status": final_status})

    def attach_claim_evidence(self, claim_id: str, artifact_id: str, stance: str, locator: str = "") -> Mapping[str, Any]:
        """Attach verified evidence to an existing claim and reconcile support/contestation status."""
        return self._attach_claim_evidence(claim_id, artifact_id, stance, locator)

    def _attach_claim_evidence(self, claim_id, artifact_id, stance, locator, *, portable=False):
        cid = _require_str_id(claim_id, "claim_id")
        with self.transaction() as conn:
            row = conn.execute("SELECT claim_text FROM claims WHERE claim_id = ?", (cid,)).fetchone()
            if row is None:
                raise ValueError(f"Unknown target claim_id {cid!r}")
            return self._add_claim(cid, str(row["claim_text"]), evidence=[(artifact_id, stance, locator)], portable=portable)

    def add_claim_relation(self, src_claim_id: str, dst_claim_id: str, relation: str = "depends_on") -> Mapping[str, Any]:
        """Link two existing claims via depends_on, refines, contradicts, corroborates, or cites."""
        return self._add_claim_relation(src_claim_id, dst_claim_id, relation, portable=False)

    def _add_claim_relation(self, src_claim_id, dst_claim_id, relation, *, portable):
        src = _require_str_id(src_claim_id, "src_claim_id")
        dst = _require_str_id(dst_claim_id, "dst_claim_id")
        rel = _require_trimmed_text(relation, "relation")
        if rel not in ("depends_on", "refines", "contradicts", "corroborates", "cites"):
            raise ValueError(f"Invalid claim relation {rel!r}")
        if src == dst:
            raise ValueError("Claim cannot link to itself")
        with self.transaction() as conn:
            statuses = {}
            for cid in (src, dst):
                row = conn.execute("SELECT status FROM claims WHERE claim_id = ?", (cid,)).fetchone()
                if row is None:
                    raise ValueError(f"Unknown claim_id {cid!r}")
                statuses[cid] = row["status"]
            if rel == "contradicts" and not portable:
                for cid, status in statuses.items():
                    _reconcile_claim_display(conn, cid, status, "contested" if status == "supported" else status,
                                             new_contradiction=True)
            if rel in ("depends_on", "refines"):
                row = conn.execute(
                    """
                    WITH RECURSIVE reach(node) AS (
                        SELECT ?
                        UNION
                        SELECT e.dst_claim_id FROM claim_edges e
                        JOIN reach r ON e.src_claim_id = r.node
                        WHERE e.relation IN ('depends_on', 'refines')
                    )
                    SELECT 1 FROM reach WHERE node = ? LIMIT 1
                    """,
                    (dst, src),
                ).fetchone()
                if row is not None:
                    raise ValueError(f"Cycle detected in claim_edges: adding {src!r} -> {dst!r} ({rel}) creates a loop")
            conn.execute(
                """
                INSERT INTO claim_edges (src_claim_id, dst_claim_id, relation)
                VALUES (?, ?, ?)
                ON CONFLICT(src_claim_id, dst_claim_id, relation) DO NOTHING
                """,
                (src, dst, rel),
            )
            if rel == "contradicts":
                conn.execute(
                    "UPDATE claims SET status = 'contested' WHERE claim_id IN (?, ?) AND status = 'supported'",
                    (src, dst),
                )
        return freeze({"source_claim_id": src, "target_claim_id": dst, "relation_type": rel})

    @staticmethod
    def _decision_key(value, field="decision_id"):
        did = _require_str_id(value, field)
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", did):
            raise ValueError(f"Invalid {field} format {did!r} (must match ^[a-z0-9][a-z0-9._-]{{0,63}}$)")
        return did

    @classmethod
    def _record_inputs(cls, decision_id, title, ek, verdict, basis_id, initial_state):
        did = cls._decision_key(decision_id)
        if type(title) is not str or "\0" in title or not nfc_compact(title):
            raise ValueError("title must be a non-empty string without NUL")
        clean_title = nfc_compact(title)
        if len(clean_title) > 512:
            raise ValueError("title must be at most 512 characters after normalization")
        verd = _require_trimmed_text(verdict, "verdict")
        if verd not in ALLOWED_DECISION_VERDICTS:
            raise ValueError(f"Invalid verdict {verd!r}")
        init_st = _require_trimmed_text(initial_state, "initial_state")
        if init_st not in _VALID_TRANSITIONS[None]:
            raise ValueError(f"Invalid genesis initial_state {init_st!r}; allowed={sorted(_VALID_TRANSITIONS[None])}")
        if basis_id is not None:
            cls._decision_key(basis_id, "basis_decision_id")
        if basis_id == did:
            raise ValueError("decision cannot reference itself as basis")
        if ek == "negative_result" and not basis_id:
            raise ValueError("negative_result requires basis_decision_id referencing a prior non-negative decision")
        return did, clean_title, verd, init_st

    @staticmethod
    def _check_record_target(conn, did, ek, basis_id):
        if conn.execute("SELECT 1 FROM decisions WHERE decision_id = ?", (did,)).fetchone():
            raise ValueError(f"Duplicate decision_id {did!r}")
        if basis_id is not None:
            basis = conn.execute("SELECT entry_kind FROM decisions WHERE decision_id = ?", (basis_id,)).fetchone()
            if basis is None:
                raise ValueError(f"Unknown basis_decision_id {basis_id!r}")
            if ek == "negative_result" and basis["entry_kind"] != "decision":
                raise ValueError("negative_result basis must be an existing non-negative decision")

    def record_decision(
        self,
        decision_id: str,
        title: str,
        entry_kind: str = "decision",
        action: str = "explore",
        verdict: str = "inconclusive",
        basis_decision_id: Optional[str] = None,
        artifact_id: Optional[str] = None,
        initial_state: str = "active",
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> Mapping[str, Any]:
        ek = _require_trimmed_text(entry_kind, "entry_kind")
        act = _require_trimmed_text(action, "action")
        if ek == "negative_result" or act == "negative_result":
            act = "negative_result"
            ek = "negative_result"

        basis_id = basis_decision_id
        did, clean_title, verd, init_st = self._record_inputs(decision_id, title, ek, verdict, basis_id, initial_state)
        art_id = _require_str_id(artifact_id, "artifact_id") if artifact_id is not None else None
        clean_meta = (
            _sanitize_business_metadata(metadata, drop_keys=("initial_verdict", "verdict"))
            if isinstance(metadata, Mapping)
            else (metadata or {})
        )
        meta_json = canonical_json(clean_meta)

        with self.transaction() as conn:
            self._check_record_target(conn, did, ek, basis_id)
            conn.execute(
                """
                INSERT INTO decisions
                (decision_id, entry_kind, action, title, verdict, basis_decision_id, artifact_id, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (did, ek, act, clean_title, verd, basis_id, art_id, meta_json),
            )
            conn.execute(
                "INSERT INTO decision_events (decision_id, new_state, reason) VALUES (?, ?, 'genesis')",
                (did, init_st),
            )
        return freeze({"decision_id": did, "entry_kind": ek, "action": act, "state": init_st, "verdict": verd})

    def transition_decision(
        self,
        decision_id: str,
        new_state: str,
        reason: str,
        superseded_by_id: Optional[str] = None,
        verdict_override: Optional[str] = None,
    ) -> Mapping[str, Any]:
        did = _require_str_id(decision_id, "decision_id")
        nst = _require_trimmed_text(new_state, "new_state")
        rsn = _require_trimmed_text(reason, "reason")
        sup_id = _require_str_id(superseded_by_id, "superseded_by_id") if superseded_by_id is not None else None
        v_over = _require_trimmed_text(verdict_override, "verdict_override") if verdict_override is not None else None
        if v_over is not None and v_over not in ("positive", "negative", "inconclusive", "unverifiable"):
            raise ValueError(f"Invalid verdict_override {v_over!r}")

        if sup_id is not None and (nst, rsn) != ("pruned", "superseded"):
            raise ValueError("superseded_by_id requires a pruned transition with reason 'superseded'")
        if rsn == "genesis":
            raise ValueError("Reason 'genesis' is reserved exclusively for initial decision creation")
        if nst == "pruned" and rsn not in PRUNE_REASONS:
            raise ValueError(f"Invalid prune reason {rsn!r}; allowed={sorted(PRUNE_REASONS)}")
        if nst == "reopened" and rsn not in REOPEN_REASONS:
            raise ValueError(f"Invalid reopen reason {rsn!r}; allowed={sorted(REOPEN_REASONS)}")

        with self.transaction() as conn:
            last = conn.execute(
                "SELECT new_state FROM decision_events WHERE decision_id = ? ORDER BY seq DESC LIMIT 1",
                (did,),
            ).fetchone()
            if last is None:
                raise ValueError(f"Unknown decision_id {did!r}")
            cur_state = str(last["new_state"])
            if nst not in _VALID_TRANSITIONS.get(cur_state, frozenset()):
                raise ValueError(f"Illegal state transition {cur_state!r} -> {nst!r}")
            if rsn == "superseded" and sup_id is None:
                raise ValueError("Reason 'superseded' requires superseded_by_id")
            if sup_id is not None:
                if sup_id == did:
                    raise ValueError("Decision cannot supersede itself")
                if not conn.execute("SELECT 1 FROM decisions WHERE decision_id = ?", (sup_id,)).fetchone():
                    raise ValueError(f"Unknown superseded_by_id {sup_id!r}")
                row = conn.execute(
                    """
                    WITH RECURSIVE sup(node) AS (
                        SELECT ?
                        UNION
                        SELECT e.superseded_by_id FROM decision_events e
                        JOIN sup r ON e.decision_id = r.node
                        WHERE e.superseded_by_id IS NOT NULL
                    )
                    SELECT 1 FROM sup WHERE node = ? LIMIT 1
                    """,
                    (sup_id, did),
                ).fetchone()
                if row is not None:
                    raise ValueError("Cycle detected in abandonment/supersession chain")
            if v_over is not None:
                materialize_legacy_corrections_before_append(conn, did)
            conn.execute(
                """
                INSERT INTO decision_events (decision_id, new_state, reason, superseded_by_id, verdict_override)
                VALUES (?, ?, ?, ?, ?)
                """,
                (did, nst, rsn, sup_id, v_over),
            )
            if v_over is not None:
                conn.execute(
                    "INSERT INTO decision_corrections (decision_id, verdict, rationale, artifact_id) VALUES (?, ?, ?, ?)",
                    (did, v_over, f"Lifecycle transition ({nst}:{rsn}) verdict override", None),
                )
        return freeze({"decision_id": did, "state": nst, "reason": rsn})

    def _extract_verified_execution_bindings_from_conn(
        self, conn: sqlite3.Connection
    ) -> tuple[dict[str, dict[str, Any]], set[str], dict[str, str]]:
        art_kind_rows = conn.execute("SELECT artifact_id, kind, payload_json, payload_sha256 FROM artifacts").fetchall()
        has_exec_tbl = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kernel_executions'"
            ).fetchone()
            is not None
        )
        has_exec_bindings = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='artifact_execution_bindings'"
            ).fetchone()
            is not None
        )
        ke_rows = (
            conn.execute(
                """
                SELECT * FROM kernel_executions
                WHERE execution_id IN (SELECT execution_id FROM artifact_execution_bindings)
                """
            ).fetchall()
            if (has_exec_tbl and has_exec_bindings)
            else []
        )
        bind_rows = (
            conn.execute("SELECT * FROM artifact_execution_bindings").fetchall()
            if has_exec_bindings
            else []
        )
        store_scope = self._store_scope_id()
        art_kinds = {str(r["artifact_id"]): str(r["kind"]) for r in art_kind_rows}
        bound_art_ids = {str(r["artifact_id"]) for r in bind_rows}
        art_live_shas: dict[str, Optional[str]] = {}
        for r in art_kind_rows:
            aid_r = str(r["artifact_id"])
            if aid_r not in bound_art_ids:
                continue
            stored_sha = str(r["payload_sha256"])
            try:
                recomp_sha = sha256_hex(canonical_json(json.loads(str(r["payload_json"]))))
                art_live_shas[aid_r] = recomp_sha if recomp_sha == stored_sha else None
            except Exception:
                art_live_shas[aid_r] = None

        verified_ke: dict[str, dict[str, Any]] = {}
        for kr in ke_rows:
            try:
                vk = _verify_execution_row_dict(kr, store_scope=store_scope)
                verified_ke[vk["execution_id"]] = vk
            except Exception:
                continue

        exec_bindings: dict[str, dict[str, Any]] = {}
        tampered_binding_artifacts: set[str] = set()
        for r in bind_rows:
            aid_b = str(r["artifact_id"])
            eid_b = str(r["execution_id"])
            vsc_b = str(r["verification_scope"])
            pt_b = str(r["provenance_tier"])
            ibc_b = str(r["ingest_bound_claim_id"]) if r["ingest_bound_claim_id"] is not None else None
            bmac = str(r["binding_hmac"])
            live_sha = art_live_shas.get(aid_b)
            ak_b = art_kinds.get(aid_b, "")
            if live_sha is not None and eid_b in verified_ke:
                try:
                    expected_bmac = _compute_binding_hmac(
                        store_scope, aid_b, ak_b, live_sha, eid_b, vsc_b, pt_b, ibc_b
                    )
                except ValueError:
                    expected_bmac = ""
                if (
                    pt_b == "kernel_executed"
                    and expected_bmac
                    and hmac.compare_digest(bmac, expected_bmac)
                    and verified_ke[eid_b]["verification_scope"] == vsc_b
                ):
                    try:
                        _, expected_pay = resolve_executed_artifact_payload(ak_b, verified_ke[eid_b])
                        expected_pay_sha = sha256_hex(canonical_json(expected_pay))
                    except Exception:
                        expected_pay_sha = None
                    if expected_pay_sha is not None and live_sha == expected_pay_sha:
                        cons_v = verified_ke[eid_b]["consistent"]
                        ib_stance = "supports" if cons_v is True else ("contradicts" if cons_v is False else "qualifies")
                        exec_bindings[aid_b] = {
                            "execution_id": eid_b,
                            "verification_scope": vsc_b,
                            "artifact_provenance_tier": pt_b,
                            "artifact_sha256": live_sha,
                            "ingest_bound_claim_id": ibc_b,
                            "ingest_bound_stance": ib_stance,
                        }
                        continue
            tampered_binding_artifacts.add(aid_b)
        return exec_bindings, tampered_binding_artifacts, art_kinds

    @classmethod
    def _correction_inputs(cls, decision_id, verdict, rationale):
        did = cls._decision_key(decision_id)
        verd = _require_trimmed_text(verdict, "verdict")
        if verd not in ALLOWED_DECISION_VERDICTS:
            raise ValueError(f"Invalid verdict {verd!r}")
        if type(rationale) is not str or "\0" in rationale or not nfc_compact(rationale) or len(rationale) > 4096:
            raise ValueError("rationale must be non-empty text of at most 4096 characters without NUL")
        return did, verd

    @staticmethod
    def _check_correction_target(conn, did):
        if conn.execute("SELECT 1 FROM decisions WHERE decision_id = ?", (did,)).fetchone() is None:
            raise ValueError(f"Unknown decision_id {did!r}")

    def correct_decision_outcome(
        self,
        decision_id: str,
        verdict: str,
        rationale: str,
        artifact_id: Optional[str] = None,
    ) -> Mapping[str, Any]:
        """Append an independent outcome correction without mutating lifecycle state."""
        did, verd = self._correction_inputs(decision_id, verdict, rationale)
        art_id = _require_str_id(artifact_id, "artifact_id") if artifact_id is not None else None
        with self.transaction() as conn:
            self._check_correction_target(conn, did)
            materialize_legacy_corrections_before_append(conn, did)
            cur = conn.execute(
                "INSERT INTO decision_corrections (decision_id, verdict, rationale, artifact_id) VALUES (?, ?, ?, ?)",
                (did, verd, rationale, art_id),
            )
            seq = int(cur.lastrowid or 1)
        return freeze({"decision_id": did, "verdict": verd, "rationale": rationale, "sequence": seq})

    def validate_decisions(self) -> dict[str, Any]:
        """Validate raw SQLite decision tables, event transitions, referential integrity, and exported schema."""
        errors: list[str] = []
        with self._read_snapshot() as conn:
            d_rows = conn.execute("SELECT * FROM decisions ORDER BY decision_id ASC").fetchall()
            e_rows = conn.execute("SELECT * FROM decision_events ORDER BY seq ASC").fetchall()
            c_rows = conn.execute("SELECT * FROM decision_corrections ORDER BY seq ASC").fetchall()
            for table, rowid, parent, _ in conn.execute("PRAGMA foreign_key_check"):
                if parent == "artifacts" and table in ("decisions", "decision_corrections", "_imported_ledger_manifest"):
                    errors.append(f"{table} row {rowid} references a missing artifact in the authoritative DB")

        dec_by_id = {str(r["decision_id"]): dict(r) for r in d_rows}
        for did, d in dec_by_id.items():
            if not re.fullmatch(r"^[a-z0-9][a-z0-9._-]{0,63}$", did):
                errors.append(f"Invalid decision_id format {did!r} (must match ^[a-z0-9][a-z0-9._-]{{0,63}}$)")
            b_id = d.get("basis_decision_id")
            if d["entry_kind"] == "negative_result":
                if not b_id or str(b_id) not in dec_by_id:
                    errors.append(f"negative_result {did!r} missing valid basis_decision_id")
                elif dec_by_id[str(b_id)]["entry_kind"] != "decision":
                    errors.append(f"negative_result {did!r} basis {b_id!r} must be entry_kind='decision'")
            elif b_id is not None and str(b_id) not in dec_by_id:
                errors.append(f"decision {did!r} references unknown basis_decision_id {b_id!r}")

        seen_seqs: set[int] = set()
        last_seq = 0
        state_by_dec: dict[str, str] = {}
        sup_adj: dict[str, set[str]] = {}
        for er in e_rows:
            seq = int(er["seq"])
            if seq <= last_seq or seq in seen_seqs:
                errors.append(f"Non-monotonic or duplicate event sequence {seq}")
            seen_seqs.add(seq)
            last_seq = max(last_seq, seq)
            did = str(er["decision_id"])
            if did not in dec_by_id:
                errors.append(f"Event seq={seq} references unknown decision_id {did!r}")
                continue
            nst = str(er["new_state"])
            rsn = str(er["reason"])
            sup_id = str(er["superseded_by_id"]) if er["superseded_by_id"] is not None else None
            prev_st = state_by_dec.get(did)
            if prev_st is None:
                # Native genesis uses a sentinel; portable pruned rows can retain the authored reason.
                if rsn != "genesis" and not (nst == "pruned" and rsn in PRUNE_REASONS):
                    errors.append(f"Invalid initial reason {rsn!r} for {did!r}")
                if nst not in _VALID_TRANSITIONS[None]:
                    errors.append(f"Invalid genesis state {nst!r} for {did!r}")
            else:
                if rsn == "genesis":
                    errors.append(f"Non-initial event seq={seq} for {did!r} cannot use reason='genesis'")
                if nst not in _VALID_TRANSITIONS.get(prev_st, frozenset()):
                    errors.append(f"Illegal state transition {prev_st!r} -> {nst!r} on {did!r} at seq={seq}")
                if nst == "pruned" and rsn not in PRUNE_REASONS:
                    errors.append(f"Invalid prune reason {rsn!r} on {did!r} at seq={seq}")
                if nst == "reopened" and rsn not in REOPEN_REASONS:
                    errors.append(f"Invalid reopen reason {rsn!r} on {did!r} at seq={seq}")
            if rsn == "superseded" or sup_id is not None:
                if nst != "pruned" or not sup_id or sup_id not in dec_by_id or sup_id == did:
                    errors.append(f"Invalid superseded_by_id {sup_id!r} on {did!r} at seq={seq}")
                else:
                    sup_adj.setdefault(did, set()).add(sup_id)
            state_by_dec[did] = nst

        for did in dec_by_id:
            if did not in state_by_dec:
                errors.append(f"Decision {did!r} has no genesis event in decision_events")

        for cr in c_rows:
            if str(cr["decision_id"]) not in dec_by_id:
                errors.append(f"Correction seq={cr['seq']} references unknown decision_id {cr['decision_id']!r}")

        scope = "validation_failed"
        if not errors:
            exported = self.export_decision_ledger_dict()
            auth_arts = self.extract_authoritative_artifacts()
            sem_errs, scope = assess_decision_ledger_verification(exported, authoritative_artifacts=auth_arts, require_db_presence=True)
            errors.extend(sem_errs)
            if errors:
                scope = "validation_failed"

        return {
            "valid": len(errors) == 0,
            "errors": errors,
            "verification_scope": scope,
            "decision_count": len(d_rows),
            "event_count": len(e_rows),
            "correction_count": len(c_rows),
        }

    def extract_verified_execution_bindings(self) -> dict[str, dict[str, Any]]:
        """Cryptographically verify kernel_executions + artifact_execution_bindings against live stored payloads."""
        with self._read_snapshot() as conn:
            exec_bindings, _, _ = self._extract_verified_execution_bindings_from_conn(conn)
        return dict(exec_bindings)

    def validate_ceg(self, data=None, *, receipts=None, content_payloads=None, strict_provenance=False) -> dict[str, Any]:
        """Validate persisted CEG bindings and optionally preflight a portable graph against them."""
        summary = {"kernel_executed_support_edges": 0, "external_unverified_support_edges": 0, "unverified_support_claim_ids": []}
        try:
            with self._read_snapshot():
                doc = self.export_ceg_dict() if data is None else thaw(data)
                errors = list(validate_schema(doc, "claim-evidence-graph.schema.json"))
                sem = validate_ceg_semantics(
                    doc, receipts=receipts, content_payloads=content_payloads,
                    authoritative_artifacts=_ceg_preflight_authority(self), strict_provenance=strict_provenance,
                    verified_execution_bindings=self.extract_verified_execution_bindings(),
                )
                errors.extend(sem["semantic_errors"])
                summary = sem["provenance_summary"]
        except (TypeError, ValueError) as exc:
            errors = [str(exc)]
        return {"valid": not errors, "errors": errors, "provenance_summary": summary}

    def export_ceg_dict(self) -> dict[str, Any]:
        """Export complete authoritative Claim-Evidence Graph in canonical claim-evidence-graph-1.0 format."""
        with self._read_snapshot() as conn:
            c_rows = conn.execute("SELECT * FROM claims ORDER BY claim_id").fetchall()
            ev_rows = conn.execute("SELECT * FROM claim_evidence ORDER BY claim_id, artifact_id, locator").fetchall()
            ce_rows = conn.execute("SELECT * FROM claim_edges ORDER BY src_claim_id, dst_claim_id, relation").fetchall()
            art_rows = conn.execute("SELECT artifact_id, kind, payload_sha256, payload_json FROM artifacts").fetchall()
            exec_bindings, tampered_binding_artifacts, art_kinds = self._extract_verified_execution_bindings_from_conn(conn)
            imp_art_rows = _opt_table_rows(conn, "_imported_artifact_meta")
            imp_anc_rows = _opt_table_rows(conn, "_imported_ceg_anchor_meta")
            imp_unl_rows = _opt_table_rows(conn, "_imported_ceg_unlinked_anchors", "ord_idx ASC, anchor_id ASC")
            imp_clm_rows = _opt_table_rows(conn, "_imported_ceg_claim_meta")
            imp_edg_rows = _opt_table_rows(conn, "_imported_ceg_edge_meta")
            imp_rel_rows = _opt_table_rows(conn, "_imported_ceg_relation_meta")
            imp_unc_rows = _opt_table_rows(conn, "_imported_ceg_uncertainties", "ord_idx ASC, item_id ASC")
            ceg_anchor_bindings(ev_rows, imp_anc_rows, imp_unl_rows, imp_edg_rows)

        imp_art_by_id: dict[str, dict[str, Any]] = {str(r["artifact_id"]): dict(r) for r in imp_art_rows}
        art_anchor_profiles = {}
        for r in imp_anc_rows:
            aid, loc = str(r["artifact_id"]), str(r["locator"])
            art_anchor_profiles[aid, loc] = anchor_profiles_by_id(json.loads(r["profile_json"]), aid, loc)
        imp_claim_extra: dict[str, dict[str, Any]] = {
            str(r["claim_id"]): dict(json.loads(str(r["claim_extra_json"]))) for r in imp_clm_rows
        }
        imp_edge_extra: dict[tuple[str, str, str], dict[str, Any]] = {
            (str(r["claim_id"]), str(r["artifact_id"]), str(r["locator"])): dict(json.loads(str(r["edge_extra_json"])))
            for r in imp_edg_rows
        }
        imp_rel_extra: dict[tuple[str, str, str], dict[str, Any]] = {
            (str(r["src_claim_id"]), str(r["dst_claim_id"]), str(r["relation"])): dict(json.loads(str(r["rel_extra_json"])))
            for r in imp_rel_rows
        }

        art_eff_shas: dict[str, Optional[str]] = {}
        art_lineage_digests: dict[str, str] = {}
        eff_art_kinds: dict[str, str] = dict(art_kinds)
        for ar in art_rows:
            aid_a = str(ar["artifact_id"])
            if aid_a in imp_art_by_id:
                im = imp_art_by_id[aid_a]
                eff_art_kinds[aid_a] = str(im.get("original_kind") or "computed_evidence")
                psha = im.get("payload_sha256")
                art_eff_shas[aid_a] = str(psha).lower() if isinstance(psha, str) and len(psha) == 64 else None
                rdig = im.get("receipt_digest")
                if isinstance(rdig, str) and len(rdig) == 64:
                    art_lineage_digests[aid_a] = str(rdig).lower()
            else:
                art_eff_shas[aid_a] = str(ar["payload_sha256"]).lower()
                if str(ar["kind"]) == "lineage_receipt":
                    try:
                        p_obj = json.loads(str(ar["payload_json"]))
                    except Exception:
                        p_obj = None
                    if isinstance(p_obj, Mapping) and isinstance(p_obj.get("receipt_digest"), str) and len(p_obj["receipt_digest"]) == 64:
                        art_lineage_digests[aid_a] = str(p_obj["receipt_digest"]).lower()

        def _art_tier_and_scope(art_s: str) -> tuple[str, str, Optional[dict[str, Any]]]:
            eb_a = exec_bindings.get(art_s)
            if eb_a is not None:
                return str(eb_a["artifact_provenance_tier"]), str(eb_a["verification_scope"]), eb_a
            ak_a = eff_art_kinds.get(art_s, "")
            v_sc = (
                "statistical_numerical_consistency_unverified"
                if ak_a == "quantitative_audit"
                else (
                    "bibliographic_or_evidence_receipt_unverified"
                    if ak_a == "evidence_receipt"
                    else "external_assertion_unscoped"
                )
            )
            return "external_unverified", v_sc, None

        claims_with_ord: list[tuple[int, int, str, dict[str, Any], Any]] = []
        for idx_cr, r in enumerate(c_rows):
            cid_cur = str(r["claim_id"])
            c_ext = imp_claim_extra.get(cid_cur) or {}
            raw_meta = json.loads(str(r["metadata_json"]))
            meta_out = _sanitize_business_metadata(raw_meta) if isinstance(raw_meta, dict) else {"value": raw_meta}
            meta_out.update(artifact_metadata(c_ext.get("declared_artifact")))
            if not c_ext.get("omit_meta_status"):
                meta_out["status"] = c_ext.get("meta_status", str(r["status"]))
            txt = str(c_ext["raw_text"]) if isinstance(c_ext.get("raw_text"), str) else str(r["claim_text"])
            ctype_cand = c_ext.get("claim_type") or meta_out.get("claim_type") or "generic_claim"
            c_entry: dict[str, Any] = {
                "id": cid_cur,
                "text": txt,
                "normalized_text": nfc_compact(txt),
                "claim_digest": str(c_ext.get("claim_digest") or r["claim_digest"]),
            }
            if not c_ext.get("omit_claim_type"):
                c_entry["claim_type"] = (ctype_cand if isinstance(ctype_cand, str) and ctype_cand in _ALLOWED_CLAIM_TYPES
                                         else "generic_claim")
            if not c_ext.get("omit_metadata"):
                c_entry["metadata"] = meta_out
            for opt_ck in ("target_work_id", "locator"):
                if opt_ck in c_ext and isinstance(c_ext[opt_ck], str):
                    c_entry[opt_ck] = c_ext[opt_ck]
            if "entities" in c_ext and isinstance(c_ext["entities"], list):
                c_entry["entities"] = list(c_ext["entities"])
            c_ord = int(c_ext["ord_idx"]) if isinstance(c_ext.get("ord_idx"), int) else None
            claims_with_ord.append((0 if c_ord is not None else 1, c_ord if c_ord is not None else idx_cr, cid_cur, c_entry, r))
        claims_with_ord.sort(key=lambda t: (t[0], t[1], t[2]))
        claims = [t[3] for t in claims_with_ord]
        ordered_c_rows = [t[4] for t in claims_with_ord]

        evidence_by_id: dict[str, tuple[int, int, dict[str, Any]]] = {}
        anc_seq_fallback = 0
        edges_with_ord: list[tuple[int, int, dict[str, Any]]] = []
        edg_seq_fallback = 0
        stance_to_support = {"supports": "supported", "contradicts": "contradicted", "qualifies": "unverifiable"}
        for r in ev_rows:
            art_s = str(r["artifact_id"])
            loc_s = str(r["locator"])
            cid_edge = str(r["claim_id"])
            art_tier, v_scope, eb = _art_tier_and_scope(art_s)

            def _make_auth_edge_meta(stance_val: str) -> dict[str, Any]:
                if eb is not None:
                    bound_at_ingest = bool(
                        eb["ingest_bound_claim_id"] is not None
                        and cid_edge == eb["ingest_bound_claim_id"]
                        and loc_s == ""
                        and stance_val == eb["ingest_bound_stance"]
                    )
                    return {
                        "artifact_provenance_tier": art_tier,
                        "edge_provenance_tier": "caller_asserted_binding",
                        "bound_at_ingest": bound_at_ingest,
                        "verification_scope": v_scope,
                        "execution_id": eb["execution_id"],
                    }
                am_out: dict[str, Any] = {
                    "artifact_provenance_tier": art_tier,
                    "edge_provenance_tier": "caller_asserted_binding",
                    "bound_at_ingest": False,
                    "verification_scope": v_scope,
                }
                if art_s in tampered_binding_artifacts:
                    am_out["unauthenticated_execution_binding"] = True
                return am_out

            edg_raw_meta = imp_edge_extra.get((cid_edge, art_s, loc_s)) or {}
            if isinstance(edg_raw_meta.get("edges"), list):
                edg_items = [dict(x) for x in edg_raw_meta["edges"] if isinstance(x, Mapping)]
            else:
                edg_items = [edg_raw_meta]

            # The edge owns the reference. A shared physical locator is not an anchor identity.
            default_ev_for_edge = _default_anchor_id(art_s, loc_s)
            imported_profiles = art_anchor_profiles.get((art_s, loc_s), {})
            bound_ids = {str(item.get("evidence_id") or default_ev_for_edge) for item in edg_items}
            for ev_id in sorted(bound_ids):
                prof = imported_profiles.get(ev_id, {})
                if ev_id not in evidence_by_id:
                    extra_meta = _sanitize_business_metadata(prof.get("extra_metadata"))
                    ak_anc = eff_art_kinds.get(art_s, "")
                    full_sys_anc: dict[str, Any] = {
                        "artifact_id": art_s,
                        "artifact_provenance_tier": art_tier,
                        "verification_scope": v_scope,
                    }
                    if ak_anc and ak_anc != "unknown":
                        full_sys_anc["artifact_kind"] = ak_anc
                    if eb is None and isinstance(prof.get("present_sys_keys"), list):
                        allow_ak = set(prof["present_sys_keys"])
                        sys_anc = {k: v for k, v in full_sys_anc.items() if k in allow_ak}
                    else:
                        sys_anc = full_sys_anc
                    anc_meta: dict[str, Any] = {**extra_meta, **sys_anc}
                    if eb is not None:
                        anc_meta["execution_id"] = eb["execution_id"]
                    eff_sha = art_eff_shas.get(art_s)
                    if isinstance(eff_sha, str) and len(eff_sha) == 64 and prof.get("emit_meta_asha") is True:
                        anc_meta["artifact_sha256"] = eff_sha
                    lrd_val = art_lineage_digests.get(art_s)
                    if lrd_val and (ev_id not in imported_profiles or prof.get("emit_meta_lrd") is True):
                        anc_meta["lineage_receipt_digest"] = lrd_val
                    raw_atype = str(prof.get("anchor_type") or "evidence_receipt")
                    anc_entry: dict[str, Any] = {
                        "id": ev_id,
                        "anchor_type": raw_atype if raw_atype in _ALLOWED_ANCHOR_TYPES else "evidence_receipt",
                    }
                    if not prof.get("omit_locator"):
                        anc_entry["locator"] = loc_s
                    if not prof.get("omit_metadata"):
                        anc_entry["metadata"] = anc_meta
                    for opt_k in ("source_work_id", "excerpt"):
                        if opt_k in prof and isinstance(prof[opt_k], str):
                            anc_entry[opt_k] = prof[opt_k]
                    if isinstance(prof.get("receipt_ref"), Mapping):
                        anc_entry["receipt_ref"] = dict(prof["receipt_ref"])
                    if isinstance(eff_sha, str) and len(eff_sha) == 64 and not prof.get("omit_content_sha256"):
                        anc_entry["content_sha256"] = eff_sha
                    a_ord = int(prof["ord_idx"]) if isinstance(prof.get("ord_idx"), int) else None
                    evidence_by_id[ev_id] = (0 if a_ord is not None else 1, a_ord if a_ord is not None else anc_seq_fallback, anc_entry)
                    anc_seq_fallback += 1

            for edg_prof in edg_items:
                e_stance = str(edg_prof.get("stance") or r["stance"])
                raw_sup_stored = str(edg_prof.get("raw_support_status") or "")
                if raw_sup_stored in ("supported", "contradicted", "unverifiable", "out_of_scope"):
                    sup_st = raw_sup_stored
                elif raw_sup_stored == "out_of_scope" and e_stance == "qualifies":
                    sup_st = "out_of_scope"
                else:
                    sup_st = stance_to_support[e_stance]
                edge_target_ev = str(edg_prof.get("evidence_id") or default_ev_for_edge)
                s_edge_entry: dict[str, Any] = {
                    "evidence_id": edge_target_ev,
                    "claim_id": cid_edge,
                    "support_status": sup_st,
                }
                auth_em = _make_auth_edge_meta(e_stance)
                clean_extra_edg = profile_metadata(edg_prof.get("extra_metadata"))
                can_omit_sys = eb is None and art_s not in tampered_binding_artifacts
                if not (can_omit_sys and edg_prof.get("omit_metadata")):
                    if can_omit_sys and isinstance(edg_prof.get("present_sys_keys"), list):
                        allow_ek = set(edg_prof["present_sys_keys"])
                        sys_em = {k: v for k, v in auth_em.items() if k in allow_ek}
                    else:
                        sys_em = auth_em
                    s_edge_entry["metadata"] = {**clean_extra_edg, **sys_em}
                if isinstance(edg_prof.get("receipt_ref"), Mapping):
                    s_edge_entry["receipt_ref"] = dict(edg_prof["receipt_ref"])
                e_ord = int(edg_prof["ord_idx"]) if isinstance(edg_prof.get("ord_idx"), int) else None
                edges_with_ord.append((0 if e_ord is not None else 1, e_ord if e_ord is not None else edg_seq_fallback, s_edge_entry))
                edg_seq_fallback += 1

        edges_with_ord.sort(key=lambda t: (t[0], t[1], t[2]["claim_id"], t[2]["evidence_id"]))
        support_edges = [t[2] for t in edges_with_ord]

        for ur in imp_unl_rows:
            u_aid = str(ur["anchor_id"])
            if u_aid in evidence_by_id:
                continue
            u_prof = json.loads(str(ur["anchor_json"]))
            if not isinstance(u_prof, Mapping):
                continue
            u_art_ref = str(ur["artifact_id"]) if ur["artifact_id"] is not None else None
            raw_at_u = str(u_prof.get("anchor_type") or "direct_observation")
            u_entry: dict[str, Any] = {
                "id": u_aid,
                "anchor_type": raw_at_u if raw_at_u in _ALLOWED_ANCHOR_TYPES else "direct_observation",
            }
            if "locator" in u_prof and isinstance(u_prof["locator"], str):
                u_entry["locator"] = u_prof["locator"]
            for opt_uk in ("source_work_id", "excerpt"):
                if opt_uk in u_prof and isinstance(u_prof[opt_uk], str):
                    u_entry[opt_uk] = u_prof[opt_uk]
            if isinstance(u_prof.get("receipt_ref"), Mapping):
                u_entry["receipt_ref"] = dict(u_prof["receipt_ref"])
            if u_art_ref is not None:
                u_tier, u_scope, u_eb = _art_tier_and_scope(u_art_ref)
                u_eff_sha = art_eff_shas.get(u_art_ref)
                if u_prof.get("has_metadata", True):
                    u_ak = eff_art_kinds.get(u_art_ref, "")
                    u_full_sys: dict[str, Any] = {
                        "artifact_id": u_art_ref,
                        "artifact_provenance_tier": u_tier,
                        "verification_scope": u_scope,
                    }
                    if u_ak and u_ak != "unknown":
                        u_full_sys["artifact_kind"] = u_ak
                    if u_eb is None and isinstance(u_prof.get("present_sys_keys"), list):
                        u_allow = set(u_prof["present_sys_keys"])
                        u_sys = {k: v for k, v in u_full_sys.items() if k in u_allow}
                    else:
                        u_sys = u_full_sys
                    u_meta: dict[str, Any] = {
                        **_sanitize_business_metadata(u_prof.get("extra_metadata")),
                        **u_sys,
                    }
                    if u_eb is not None:
                        u_meta["execution_id"] = u_eb["execution_id"]
                    if isinstance(u_eff_sha, str) and len(u_eff_sha) == 64 and u_prof.get("emit_meta_asha") is True:
                        u_meta["artifact_sha256"] = u_eff_sha
                    u_lrd = art_lineage_digests.get(u_art_ref)
                    if u_lrd and u_prof.get("emit_meta_lrd") is True:
                        u_meta["lineage_receipt_digest"] = u_lrd
                    u_entry["metadata"] = u_meta
                if isinstance(u_eff_sha, str) and len(u_eff_sha) == 64 and not u_prof.get("omit_content_sha256"):
                    u_entry["content_sha256"] = u_eff_sha
            elif u_prof.get("has_metadata"):
                u_entry["metadata"] = _sanitize_business_metadata(u_prof.get("extra_metadata"))
            evidence_by_id[u_aid] = (0, int(ur["ord_idx"]), u_entry)

        # Preserve a portable document's explicit order, but break peer ordinal ties by ID.
        all_anchors_sorted = sorted(evidence_by_id.values(), key=lambda t: (t[0], t[1], t[2]["id"]))
        evidence_anchors = [t[2] for t in all_anchors_sorted]

        rel_map = {
            "depends_on": "depends_on",
            "supports": "corroborates",
            "corroborates": "corroborates",
            "cites": "cites",
            "refines": "refines",
            "contradicts": "contradicts",
        }
        rels_with_ord: list[tuple[int, int, dict[str, Any]]] = []
        for idx_rr, r in enumerate(ce_rows):
            sc_r = str(r["src_claim_id"])
            tc_r = str(r["dst_claim_id"])
            db_rel = str(r["relation"])
            cr_entry: dict[str, Any] = {
                "source_claim_id": sc_r,
                "target_claim_id": tc_r,
                "relation_type": rel_map.get(db_rel, "depends_on"),
            }
            r_ext = imp_rel_extra.get((sc_r, tc_r, db_rel)) or {}
            if "evidence_refs" in r_ext and isinstance(r_ext["evidence_refs"], list):
                cr_entry["evidence_refs"] = list(r_ext["evidence_refs"])
            if "metadata" in r_ext and isinstance(r_ext["metadata"], Mapping):
                cr_entry["metadata"] = profile_metadata(r_ext["metadata"])
            r_ord = int(r_ext["ord_idx"]) if isinstance(r_ext.get("ord_idx"), int) else None
            rels_with_ord.append((0 if r_ord is not None else 1, r_ord if r_ord is not None else idx_rr, cr_entry))
        rels_with_ord.sort(key=lambda t: (t[0], t[1]))
        claim_relations = [t[2] for t in rels_with_ord]

        contra_claims = {
            cr["source_claim_id"] for cr in claim_relations if cr["relation_type"] == "contradicts"
        } | {
            cr["target_claim_id"] for cr in claim_relations if cr["relation_type"] == "contradicts"
        }
        uncertainties: list[dict[str, Any]] = []
        seen_unc_ids: set[str] = set()
        custom_unc_by_id: dict[str, dict[str, Any]] = {}
        custom_unc_ordered: list[dict[str, Any]] = []
        for cur_u in imp_unc_rows:
            u_obj = json.loads(str(cur_u["unc_json"]))
            if isinstance(u_obj, Mapping):
                u_clean = dict(u_obj)
                if "metadata" in u_clean and isinstance(u_clean["metadata"], Mapping):
                    u_clean["metadata"] = profile_metadata(u_clean["metadata"])
                uid_c = str(u_clean.get("item_id") or cur_u["item_id"])
                custom_unc_by_id[uid_c] = u_clean
                custom_unc_ordered.append(u_clean)

        for r in ordered_c_rows:
            cid_s = str(r["claim_id"])
            if (imp_claim_extra.get(cid_s) or {}).get("suppress_auto_unc"):
                continue
            default = _ceg_default_uncertainty(cid_s, r["status"], cid_s in contra_claims)
            if default and default["item_id"] not in custom_unc_by_id:
                uncertainties.append(default)
                seen_unc_ids.add(default["item_id"])

        for u_c in custom_unc_ordered:
            uid_extra = str(u_c.get("item_id") or "")
            if uid_extra and uid_extra not in seen_unc_ids:
                uncertainties.append(u_c)
                seen_unc_ids.add(uid_extra)

        body_for_digest = {
            "protocol": "claim-evidence-graph-1.0",
            "claims": claims,
            "evidence_anchors": evidence_anchors,
            "support_edges": support_edges,
            "claim_relations": claim_relations,
            "uncertainties": uncertainties,
        }
        if any(profile.get("peer_order") == "canonical" for profile in imp_claim_extra.values()):
            _sort_display(body_for_digest)
        g_digest = sha256_hex(canonical_json(body_for_digest))
        return {
            "protocol": "claim-evidence-graph-1.0",
            "graph_id": f"ceg-{g_digest[:16]}",
            "graph_digest": g_digest,
            "claims": claims,
            "evidence_anchors": evidence_anchors,
            "support_edges": support_edges,
            "claim_relations": claim_relations,
            "uncertainties": uncertainties,
        }

    def export_decision_ledger_dict(self) -> dict[str, Any]:
        """Export schema-compliant decision-ledger-1.0 receipt from SQLite STRICT tables."""
        with self._read_snapshot() as conn:
            d_rows = conn.execute("SELECT * FROM decisions ORDER BY decision_id ASC").fetchall()
            e_rows = conn.execute("SELECT * FROM decision_events ORDER BY seq ASC").fetchall()
            c_rows = conn.execute("SELECT * FROM decision_corrections ORDER BY seq ASC").fetchall()
            imp_art_rows = _opt_table_rows(conn, "_imported_artifact_meta")
            imp_dec_rows = _opt_table_rows(conn, "_imported_decision_meta")
            base_rows = _opt_table_rows(conn, "_decision_bases", "ord_idx ASC, decision_id ASC, basis_kind ASC, basis_id ASC")
            fork_rows = _opt_table_rows(conn, "_decision_forks", "decision_id ASC, alternative_id ASC, relation ASC")
            ev_meta_rows = _opt_table_rows(conn, "_decision_event_meta")
            corr_meta_rows = _opt_table_rows(conn, "_decision_correction_meta")
            lman_rows = _opt_table_rows(conn, "_imported_ledger_manifest")
            lunc_rows = _opt_table_rows(conn, "_imported_ledger_uncertainties", "ord_idx ASC, item_id ASC")
            imp_art_by_id: dict[str, dict[str, Any]] = {str(r["artifact_id"]): dict(r) for r in imp_art_rows}
            art_shas = _compute_art_manifest_shas(conn, imp_art_by_id)
            dl_art_kinds: dict[str, str] = {}
            dl_art_pshas: dict[str, Optional[str]] = {}
            dl_art_rdigs: dict[str, Optional[str]] = {}
            for ar_d in conn.execute("SELECT artifact_id, kind, payload_sha256 FROM artifacts").fetchall():
                aid_d = str(ar_d["artifact_id"])
                if aid_d in imp_art_by_id:
                    im_d = imp_art_by_id[aid_d]
                    dl_art_kinds[aid_d] = str(im_d.get("original_kind") or "unknown")
                    p_d = im_d.get("payload_sha256")
                    r_d = im_d.get("receipt_digest")
                    dl_art_pshas[aid_d] = str(p_d).lower() if isinstance(p_d, str) and len(p_d) == 64 else None
                    dl_art_rdigs[aid_d] = str(r_d).lower() if isinstance(r_d, str) and len(r_d) == 64 else None
                else:
                    dl_art_kinds[aid_d] = str(ar_d["kind"])
                    dl_art_pshas[aid_d] = str(ar_d["payload_sha256"]).lower()
                    dl_art_rdigs[aid_d] = art_shas.get(aid_d) if str(ar_d["kind"]) == "lineage_receipt" else None

        imp_dec_extra: dict[str, dict[str, Any]] = {
            str(r["decision_id"]): dict(json.loads(str(r["decision_extra_json"]))) for r in imp_dec_rows
        }
        bases_by_dec_tbl: dict[str, list[Any]] = {}
        for br in base_rows:
            bases_by_dec_tbl.setdefault(str(br["decision_id"]), []).append(br)
        ev_extra_by_seq: dict[int, dict[str, Any]] = {
            int(r["event_seq"]): dict(json.loads(str(r["event_extra_json"]))) for r in ev_meta_rows
        }
        corr_extra_by_seq: dict[int, dict[str, Any]] = {
            int(r["corr_seq"]): dict(json.loads(str(r["corr_extra_json"]))) for r in corr_meta_rows
        }

        decisions_out: list[dict[str, Any]] = []
        bases_out: list[dict[str, Any]] = []
        auto_uncertainties: list[dict[str, Any]] = []
        v_manifest: dict[str, str] = {}

        for mr in lman_rows:
            mk_l = str(mr["manifest_key"])
            aid_l = str(mr["artifact_id"]) if mr["artifact_id"] is not None else None
            if aid_l and aid_l in art_shas:
                v_manifest[mk_l] = art_shas[aid_l]
            else:
                v_manifest[mk_l] = str(mr["expected_sha256"]).lower()

        eff_verdict_by_dec: dict[str, str] = {str(r["decision_id"]): str(r["verdict"]) for r in d_rows}
        decs_with_explicit_corr: set[str] = {str(cr["decision_id"]) for cr in c_rows}
        ordered_e_rows = ordered_ledger_event_rows(e_rows, ev_extra_by_seq)
        legacy = legacy_ledger_corrections(ordered_e_rows, ev_extra_by_seq, decs_with_explicit_corr)
        ordered_c_rows = ordered_ledger_correction_rows(c_rows, corr_extra_by_seq, len(legacy))
        for _, row in legacy:
            eff_verdict_by_dec[row["decision_id"]] = row["verdict"]
        for _, cr in ordered_c_rows:
            eff_verdict_by_dec[str(cr["decision_id"])] = str(cr["verdict"])

        decision_kinds = {str(row["decision_id"]): str(row["entry_kind"]) for row in d_rows}
        explicit_bases_ordered: list[tuple[int, dict[str, Any]]] = []
        native_bases_fallback: list[dict[str, Any]] = []

        d_rows_ordered = sorted(
            enumerate(d_rows),
            key=lambda pair: (
                0 if isinstance((imp_dec_extra.get(str(pair[1]["decision_id"])) or {}).get("ord_idx"), int) else 1,
                int((imp_dec_extra.get(str(pair[1]["decision_id"])) or {}).get("ord_idx", pair[0])),
                str(pair[1]["decision_id"]),
            ),
        )

        for _, r in d_rows_ordered:
            did = str(r["decision_id"])
            d_ext = imp_dec_extra.get(did) or {}
            ek = str(r["entry_kind"])
            act = str(r["action"])
            title = str(d_ext["raw_title"]) if isinstance(d_ext.get("raw_title"), str) else str(r["title"])
            ntitle = nfc_compact(title)
            art_id = str(r["artifact_id"]) if r["artifact_id"] is not None else None
            basis_id = str(r["basis_decision_id"]) if r["basis_decision_id"] is not None else None
            raw_meta = json.loads(str(r["metadata_json"]))
            meta_d = _sanitize_business_metadata(raw_meta, drop_keys=("initial_verdict", "verdict")) if isinstance(raw_meta, dict) else {"value": raw_meta}
            meta_d.update(artifact_metadata(d_ext.get("declared_artifact")))
            init_v = str(r["verdict"])
            eff_v = eff_verdict_by_dec.get(did, init_v)
            if not d_ext.get("omit_initial_verdict"):
                meta_d["initial_verdict"] = init_v
            if not d_ext.get("omit_verdict"):
                meta_d["verdict"] = eff_v
            if art_id:
                if not d_ext.get("omit_meta_artifact_id"):
                    meta_d["artifact_id"] = art_id
                ak_dl = dl_art_kinds.get(art_id, "unknown")
                if ak_dl and ak_dl != "unknown" and not d_ext.get("omit_meta_artifact_kind"):
                    meta_d["artifact_kind"] = ak_dl
                psha_dl = dl_art_pshas.get(art_id)
                if psha_dl and (
                    (ak_dl == "lineage_receipt" and not d_ext.get("omit_meta_artifact_sha256"))
                    or d_ext.get("emit_meta_artifact_sha256") is True
                ):
                    meta_d["artifact_sha256"] = psha_dl
                rdig_dl = dl_art_rdigs.get(art_id)
                if rdig_dl and d_ext.get("emit_meta_lrd") is True:
                    meta_d["lineage_receipt_digest"] = rdig_dl
                if art_id in art_shas and not d_ext.get("omit_manifest_entry"):
                    v_manifest[art_id] = art_shas[art_id]

            d_digest = sha256_hex(canonical_json({"id": did, "entry_kind": ek, "action": act, "title": ntitle}))
            d_obj: dict[str, Any] = {
                "id": did,
                "title": title,
                "normalized_title": ntitle,
            }
            if not d_ext.get("omit_decision_type"):
                d_obj["decision_type"] = d_ext.get("decision_type", "negative_result" if ek == "negative_result" else act)
            d_obj["entry_kind"] = ek
            if not d_ext.get("omit_decision_action"):
                d_obj["decision_action"] = None if ek == "negative_result" else act
            d_obj["decision_digest"] = d_digest
            if not d_ext.get("omit_metadata"):
                d_obj["metadata"] = meta_d
            for opt_dk in ("context_work_id", "locator"):
                if opt_dk in d_ext and isinstance(d_ext[opt_dk], str):
                    d_obj[opt_dk] = d_ext[opt_dk]
            decisions_out.append(d_obj)

            has_any_basis = bool(basis_id) or (did in bases_by_dec_tbl)
            if did in bases_by_dec_tbl or d_ext.get("uses_bases_table"):
                for br in bases_by_dec_tbl.get(did, ()):
                    b_ext = json.loads(str(br["basis_extra_json"]))
                    b_edge: dict[str, Any] = {
                        "decision_id": did,
                        "basis_kind": str(br["basis_kind"]),
                        "basis_id": str(br["basis_id"]),
                    }
                    if isinstance(b_ext, Mapping):
                        if isinstance(b_ext.get("receipt_ref"), Mapping):
                            rr_b = dict(b_ext["receipt_ref"])
                            b_edge["receipt_ref"] = rr_b
                            if rr_b.get("kind") == "lineage" and isinstance(rr_b.get("receipt_id"), str) and rr_b["receipt_id"] in art_shas:
                                v_manifest[rr_b["receipt_id"]] = art_shas[rr_b["receipt_id"]]
                        if "metadata" in b_ext and isinstance(b_ext["metadata"], Mapping):
                            b_edge["metadata"] = profile_metadata(b_ext["metadata"])
                    explicit_bases_ordered.append((int(br["ord_idx"]), b_edge))
            elif basis_id:
                b_edge = {
                    "decision_id": did,
                    "basis_kind": decision_kinds.get(basis_id, "decision"),
                    "basis_id": basis_id,
                }
                if art_id and art_id in art_shas:
                    b_edge["receipt_ref"] = {
                        "kind": "lineage",
                        "schema_version": "lineage-receipt-1.0",
                        "receipt_id": art_id,
                        "receipt_digest": art_shas[art_id],
                    }
                elif isinstance(d_ext.get("basis_receipt_ref"), Mapping):
                    b_edge["receipt_ref"] = dict(d_ext["basis_receipt_ref"])
                if isinstance(d_ext.get("basis_metadata"), Mapping):
                    b_edge["metadata"] = profile_metadata(d_ext["basis_metadata"])
                native_bases_fallback.append(b_edge)

            if not d_ext.get("suppress_auto_unc"):
                if ek == "negative_result" and not art_id:
                    uh = sha256_hex(canonical_json(["unsupported_negative_result", did]))[:16]
                    auto_uncertainties.append({
                        "item_id": f"unc-{uh}",
                        "subject_id": did,
                        "kind": "unsupported_negative_result",
                        "reason": "Negative result recorded without empirical artifact_id receipt",
                        "needs_human": True,
                    })
                elif ek == "decision" and act in ("commit", "abandon", "revise") and not has_any_basis and not art_id:
                    uh = sha256_hex(canonical_json(["decision_without_basis", did]))[:16]
                    auto_uncertainties.append({
                        "item_id": f"unc-{uh}",
                        "subject_id": did,
                        "kind": "decision_without_basis",
                        "reason": f"Decision action {act!r} recorded without basis_decision_id or artifact_id",
                        "needs_human": True,
                    })

        explicit_bases_ordered.sort(key=lambda x: x[0])
        bases_out = [x[1] for x in explicit_bases_ordered] + native_bases_fallback

        prev_state_by_dec: dict[str, str] = {}
        events_out: list[dict[str, Any]] = []
        for out_ev_seq, er in ordered_e_rows:
            seq = int(er["seq"])
            did = str(er["decision_id"])
            to_st = str(er["new_state"])
            rsn = str(er["reason"])
            sup_id = str(er["superseded_by_id"]) if er["superseded_by_id"] is not None else None
            v_over = str(er["verdict_override"]) if er["verdict_override"] is not None else None
            from_st = prev_state_by_dec.get(did)
            prev_state_by_dec[did] = to_st

            ev_ext = ev_extra_by_seq.get(seq) or {}
            ev_hash = sha256_hex(canonical_json([out_ev_seq, did, from_st, to_st, rsn, sup_id, v_over]))[:32]
            ev_id_out = f"evt-{ev_hash}"
            if isinstance(ev_ext.get("raw_event_id"), str) and ev_ext["raw_event_id"]:
                ev_id_out = ev_ext["raw_event_id"]
            ev_obj: dict[str, Any] = {
                "event_id": ev_id_out,
                "decision_id": did,
                "to_state": to_st,
                "sequence": out_ev_seq,
            }
            if from_st is not None:
                ev_obj["from_state"] = from_st
            if ev_ext.get("omitted_reason"):
                pass
            elif to_st in ("pruned", "reopened") and rsn != "genesis":
                ev_obj["reason"] = rsn
            elif to_st == "pruned" and rsn == "genesis":
                ev_obj["reason"] = "other"
            elif "explicit_reason" in ev_ext and isinstance(ev_ext["explicit_reason"], str):
                ev_obj["reason"] = ev_ext["explicit_reason"]
            if sup_id is not None and to_st == "pruned":
                ev_obj["alternative_ref"] = sup_id
            if "caused_by" in ev_ext and isinstance(ev_ext["caused_by"], str):
                ev_obj["caused_by"] = ev_ext["caused_by"]
            if isinstance(ev_ext.get("receipt_ref"), Mapping):
                rr_ev = dict(ev_ext["receipt_ref"])
                ev_obj["receipt_ref"] = rr_ev
                if rr_ev.get("kind") == "lineage" and isinstance(rr_ev.get("receipt_id"), str) and rr_ev["receipt_id"] in art_shas:
                    v_manifest[rr_ev["receipt_id"]] = art_shas[rr_ev["receipt_id"]]
            ev_meta_merged: dict[str, Any] = {}
            if "metadata" in ev_ext and isinstance(ev_ext["metadata"], Mapping):
                ev_meta_merged.update(profile_metadata(ev_ext["metadata"], drop_keys=("verdict_override",)))
            if ev_ext.get("explicit_null_override"):
                ev_meta_merged["verdict_override"] = None
            if v_over is not None:
                ev_meta_merged["verdict_override"] = v_over

            if ev_meta_merged or ev_ext.get("has_empty_metadata"):
                ev_obj["metadata"] = ev_meta_merged
            events_out.append(ev_obj)

        corrections_out = [row for _, row in legacy]
        for row in corrections_out:
            ref = row.get("receipt_ref")
            if ref and ref.get("kind") == "lineage" and ref["receipt_id"] in art_shas:
                v_manifest[ref["receipt_id"]] = art_shas[ref["receipt_id"]]
        for out_cseq, cr in ordered_c_rows:
            db_cseq = int(cr["seq"])
            c_ext = corr_extra_by_seq.get(db_cseq) or {}
            did = str(cr["decision_id"])
            verd = str(cr["verdict"])
            rat = str(cr["rationale"])
            c_art = str(cr["artifact_id"]) if cr["artifact_id"] is not None else None
            if c_art and c_art in art_shas:
                v_manifest[c_art] = art_shas[c_art]
            o_dig = str(c_ext.get("raw_outcome_digest") or sha256_hex(canonical_json([did, verd, rat, c_art])))
            c_hash = sha256_hex(canonical_json(["explicit", db_cseq, out_cseq, did, o_dig]))[:32]
            cid_out = f"corr-{c_hash}"
            if isinstance(c_ext.get("raw_correction_id"), str) and c_ext["raw_correction_id"]:
                cid_out = c_ext["raw_correction_id"]
            c_obj: dict[str, Any] = {
                "correction_id": cid_out,
                "decision_id": did,
                "verdict": verd,
                "rationale": rat,
                "outcome_digest": o_dig,
                "sequence": out_cseq,
            }
            if "locator" in c_ext and isinstance(c_ext["locator"], str):
                c_obj["locator"] = c_ext["locator"]
            if isinstance(c_ext.get("receipt_ref"), Mapping):
                c_obj["receipt_ref"] = dict(c_ext["receipt_ref"])
            elif c_art and c_art in art_shas:
                c_obj["receipt_ref"] = {
                    "kind": "lineage",
                    "schema_version": "lineage-receipt-1.0",
                    "receipt_id": c_art,
                    "receipt_digest": art_shas[c_art],
                }
            if "metadata" in c_ext and isinstance(c_ext["metadata"], Mapping):
                c_obj["metadata"] = profile_metadata(c_ext["metadata"])
            corrections_out.append(c_obj)

        forks_with_ord: list[tuple[int, int, dict[str, Any]]] = []
        f_seq = 0
        for fr in fork_rows:
            f_ext = json.loads(str(fr["fork_extra_json"]))
            f_entry: dict[str, Any] = {
                "decision_id": str(fr["decision_id"]),
                "alternative_id": str(fr["alternative_id"]),
                "relation": str(fr["relation"]),
            }
            f_ord: Optional[int] = None
            if isinstance(f_ext, Mapping):
                if isinstance(f_ext.get("ord_idx"), int):
                    f_ord = int(f_ext["ord_idx"])
                if isinstance(f_ext.get("receipt_ref"), Mapping):
                    rr_fk = dict(f_ext["receipt_ref"])
                    f_entry["receipt_ref"] = rr_fk
                    if rr_fk.get("kind") == "lineage" and isinstance(rr_fk.get("receipt_id"), str) and rr_fk["receipt_id"] in art_shas:
                        v_manifest[rr_fk["receipt_id"]] = art_shas[rr_fk["receipt_id"]]
                if "metadata" in f_ext and isinstance(f_ext["metadata"], Mapping):
                    f_entry["metadata"] = profile_metadata(f_ext["metadata"])
            forks_with_ord.append((0 if f_ord is not None else 1, f_ord if f_ord is not None else f_seq, f_entry))
            f_seq += 1
        forks_with_ord.sort(key=lambda t: (t[0], t[1]))
        forks_out = [t[2] for t in forks_with_ord]

        custom_lunc_by_id: dict[str, dict[str, Any]] = {}
        custom_lunc_ordered: list[dict[str, Any]] = []
        for lur in lunc_rows:
            lu_obj = json.loads(str(lur["unc_json"]))
            if isinstance(lu_obj, Mapping):
                lu_clean = dict(lu_obj)
                if "metadata" in lu_clean and isinstance(lu_clean["metadata"], Mapping):
                    lu_clean["metadata"] = profile_metadata(lu_clean["metadata"])
                luid = str(lu_clean.get("item_id") or lur["item_id"])
                custom_lunc_by_id[luid] = lu_clean
                custom_lunc_ordered.append(lu_clean)

        uncertainties_out: list[dict[str, Any]] = []
        seen_lunc: set[str] = set()
        for au in auto_uncertainties:
            au_id = str(au["item_id"])
            if au_id not in custom_lunc_by_id:
                uncertainties_out.append(au)
                seen_lunc.add(au_id)
        for cu in custom_lunc_ordered:
            cu_id = str(cu.get("item_id") or "")
            if cu_id and cu_id not in seen_lunc:
                uncertainties_out.append(cu)
                seen_lunc.add(cu_id)

        v_digest = sha256_hex(canonical_json(v_manifest))
        body = {
            "protocol": "decision-ledger-1.0",
            "verification_digest": v_digest,
            "verification_manifest": v_manifest,
            "decisions": decisions_out,
            "bases": bases_out,
            "forks": forks_out,
            "state_events": events_out,
            "corrections": corrections_out,
            "uncertainties": uncertainties_out,
        }
        if any(profile.get("peer_order") == "canonical" for profile in imp_dec_extra.values()):
            _sort_display(body)
        l_digest = sha256_hex(canonical_json(body))
        return {
            "protocol": "decision-ledger-1.0",
            "ledger_id": f"dl-{l_digest[:16]}",
            "ledger_digest": l_digest,
            **body,
        }
