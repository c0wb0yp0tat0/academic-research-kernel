"""Pure semantic, referential, and receipt-binding validators for Lineage, Decision Ledgers, and CEGs."""
from __future__ import annotations

import json
import re
from typing import Any, Mapping, Optional, Sequence

from ._state_execution_auth import (
    ALLOWED_DECISION_VERDICTS, _CEG_RECEIPTS_KEY, _CEG_SNAPSHOT_KEY, _VALID_TRANSITIONS, _TIMELINE_KEY,
    ArtifactRevision, ceg_merge_errors, timeline_merge_errors, collect_artifact_declarations,
    is_portable_id, normalized_claim_relation, portable_text_errors, resolve_anchor_effective_artifact_id,
    sqlite_text_length,
)
from ._stdlib import canonical_json, document_identifier_errors, identifier_error, nfc_compact, sha256_hex, thaw, validate_schema


_LegacyWatchSpec = tuple[bool, str, Optional[int], tuple[str, ...], int]


def _legacy_retraction_spec(doi: str, entry: Any) -> _LegacyWatchSpec:
    """Canonicalize a snapshot independently of any prior database confirmation."""
    if not isinstance(entry, Mapping):
        raise ValueError(f"Legacy retraction entry for {doi!r} must be a JSON object")
    for field in ("is_retracted", "current_observation", "truncated"):
        value = entry.get(field)
        if value is not None and not isinstance(value, bool):
            raise ValueError(f"Legacy {field} for {doi!r} must be boolean or null")
    prior, current = entry.get("is_retracted"), entry.get("current_observation")
    if prior is not None and current is not None and prior != current:
        raise ValueError(f"Contradictory legacy retraction snapshot for {doi!r}")
    verification = entry.get("verification_status")
    if verification is not None and (not isinstance(verification, str) or "\x00" in verification):
        raise ValueError(f"Legacy verification_status for {doi!r} must be a string without NUL or null")
    signals = entry.get("signals")
    if signals is not None and not isinstance(signals, (list, tuple, set)):
        raise ValueError(f"Legacy signals for {doi!r} must be a list, tuple, set or null")
    if any(not isinstance(s, str) or re.search(r"[\x00\ud800-\udfff]", s) for s in signals or ()):
        raise ValueError(f"Legacy signals for {doi!r} must be UTF-8 strings without NUL")
    sigs = tuple(sorted({s.strip() for s in signals or () if s.strip()}))
    retained = prior is not None and (
        ("current_observation" in entry and current is None) or (verification or "").strip().lower() == "retained_prior"
    )
    confirmed = prior if current is None else current
    status = "unknown" if retained or confirmed is None else ("retracted" if confirmed else "not_retracted")
    return retained, status, None if confirmed is None else int(confirmed), sigs, int(entry.get("truncated") or False)


def canonical_evidence_claim_digest(claim_item: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 digest of a claim item inside an AcademicEvidenceReceipt."""
    payload = {
        "claim": claim_item.get("claim", ""),
        "evidence_type": claim_item.get("evidence_type", ""),
        "locator": claim_item.get("locator", ""),
        "source": claim_item.get("source", ""),
        "support_status": claim_item.get("support_status", ""),
    }
    return sha256_hex(canonical_json(payload))


_HEX64_LOWER_RE = re.compile(r"^[0-9a-f]{64}\Z")


def validate_receipt_ref_dict(rref: Any) -> list[str]:
    """Validate a ReceiptRef dictionary against the canonical oneOf contract."""
    if not isinstance(rref, Mapping):
        return ["ReceiptRef must be a JSON object"]
    rk = rref.get("kind")
    if rk == "lineage":
        extra = set(rref.keys()) - {"kind", "schema_version", "receipt_id", "receipt_digest", "locator"}
        if extra:
            return [f"Lineage ReceiptRef contains unsupported fields: {sorted(extra)!r}"]
        if rref.get("schema_version") != "lineage-receipt-1.0":
            return [f"Lineage ReceiptRef requires schema_version='lineage-receipt-1.0', got {rref.get('schema_version')!r}"]
        rid = rref.get("receipt_id")
        rdig = rref.get("receipt_digest")
        if error := identifier_error(rid, "Lineage ReceiptRef receipt_id"):
            return [error]
        if not isinstance(rdig, str) or not _HEX64_LOWER_RE.fullmatch(rdig):
            return ["Lineage ReceiptRef requires lowercase 64-hex receipt_digest"]
        if "locator" in rref and not isinstance(rref["locator"], str):
            return ["Lineage ReceiptRef locator must be a string"]
        return []
    if rk == "academic_evidence":
        extra = set(rref.keys()) - {"kind", "schema_version", "claim_digest", "payload_sha256", "locator"}
        if extra:
            return [f"AcademicEvidence ReceiptRef contains unsupported fields: {sorted(extra)!r}"]
        if rref.get("schema_version") != "1.0":
            return [f"AcademicEvidence ReceiptRef requires schema_version='1.0', got {rref.get('schema_version')!r}"]
        cdig = rref.get("claim_digest")
        psha = rref.get("payload_sha256")
        if not isinstance(cdig, str) or not _HEX64_LOWER_RE.fullmatch(cdig):
            return ["AcademicEvidence ReceiptRef requires lowercase 64-hex claim_digest"]
        if not isinstance(psha, str) or not _HEX64_LOWER_RE.fullmatch(psha):
            return ["AcademicEvidence ReceiptRef requires lowercase 64-hex payload_sha256"]
        if "locator" in rref and not isinstance(rref["locator"], str):
            return ["AcademicEvidence ReceiptRef locator must be a string"]
        return []
    return [f"Unsupported ReceiptRef kind: {rk!r}"]


def validate_computation_artifact_semantics(doc: Any) -> list[str]:
    """Reject vacuous or self-contradictory `verified: True` computation artifacts while preserving unverified placeholders."""
    if not isinstance(doc, Mapping):
        return ["ComputationArtifact must be a JSON object"]
    if doc.get("verified") is True:
        if "result" not in doc or doc["result"] is None:
            return ["ComputationArtifact with verified=True requires a non-null 'result'"]
        res_v = doc["result"]
        if isinstance(res_v, str) and not res_v.strip():
            return ["ComputationArtifact with verified=True must not have an empty or whitespace-only 'result'"]
        if isinstance(res_v, (Sequence, Mapping)) and not isinstance(res_v, (str, bytes, bytearray)) and len(res_v) == 0:
            return ["ComputationArtifact with verified=True must not have an empty container 'result'"]
        verr = doc.get("verification_error")
        if verr is not None:
            return ["ComputationArtifact with verified=True must not carry 'verification_error'"]
    return []


def validate_academic_evidence_payload(payload: Any) -> list[str]:
    """Validate an AcademicEvidence physical receipt against legacy-academic-evidence.schema.json and inner claim digests."""
    if not isinstance(payload, Mapping):
        return ["AcademicEvidence payload must be a JSON object"]
    plain = thaw(payload)
    errs = list(validate_schema(plain, "legacy-academic-evidence.schema.json"))
    if errs:
        return errs
    for idx, ci in enumerate(plain.get("claims") or ()):
        if isinstance(ci, Mapping) and "claim_digest" in ci:
            comp_cd = canonical_evidence_claim_digest(ci)
            if str(ci["claim_digest"]).lower() != comp_cd:
                errs.append(f"AcademicEvidence claims[{idx}] inner claim_digest mismatch")
    return errs


def decode_content_payloads_map(
    content_payloads: Any,
    *,
    max_bytes: int = 10 * 1024 * 1024,
) -> dict[str, bytes]:
    """Decode and validate legacy MCP base64 entity content_payloads map."""
    import base64
    import binascii

    if content_payloads is None:
        return {}
    if not isinstance(content_payloads, Mapping):
        raise ValueError("content_payloads must be a dictionary mapping entity IDs to base64 strings")
    out: dict[str, bytes] = {}
    total = 0
    max_enc_len = 4 * ((max_bytes + 2) // 3)
    for eid, enc in content_payloads.items():
        if identifier_error(eid, "content_payloads entity ID") or not isinstance(enc, str):
            raise ValueError("content_payloads must map non-empty string entity IDs to base64 strings")
        if len(enc) > max_enc_len:
            raise ValueError("content_payloads exceeds verification byte budget")
        try:
            raw_b = base64.b64decode(enc, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"content_payloads[{eid!r}] is not valid base64") from exc
        total += len(raw_b)
        if total > max_bytes:
            raise ValueError("content_payloads exceeds verification byte budget")
        out[eid] = raw_b
    return out


def validate_lineage_receipt_semantics(
    doc: Mapping[str, Any],
    *,
    decoded_content: Optional[Mapping[str, bytes]] = None,
    strict_unknown_entities: bool = True,
) -> list[str]:
    """Verify structural DAG closure, status invariants, dual digests, and optional entity bytes on lineage-receipt-1.0."""
    errs = list(validate_schema(doc, "lineage-receipt.schema.json"))
    if errs or not isinstance(doc, Mapping):
        return errs or ["Lineage receipt must be a JSON object"]

    errs.extend(document_identifier_errors(doc, "lineage_receipt"))
    if errs:
        return errs
    data = thaw(doc)
    target_id = str(data.get("target_id") or "")
    entities = list(data.get("entities") or [])
    activities = list(data.get("activities") or [])
    edges = list(data.get("edges") or [])
    trace_steps = list(data.get("trace_steps") or [])
    roots_decl = list(data.get("root_ancestors") or [])
    v_status = str(data.get("verification_status") or "")
    t_status = str(data.get("topology_status") or "")
    c_status = str(data.get("content_verification") or "")
    err_detail = str(data.get("error_detail") or "")

    ent_by_id: dict[str, dict[str, Any]] = {}
    for idx, ent in enumerate(entities):
        raw_eid = ent.get("id")
        if raw_eid in ent_by_id:
            errs.append(f"Duplicate entity id at entities[{idx}]: {raw_eid!r}")
        else:
            ent_by_id[raw_eid] = ent

    act_by_id: dict[str, dict[str, Any]] = {}
    for idx, act in enumerate(activities):
        raw_aid = act.get("id")
        if raw_aid in act_by_id or raw_aid in ent_by_id:
            errs.append(f"Duplicate or entity-colliding activity id at activities[{idx}]: {raw_aid!r}")
        else:
            act_by_id[raw_aid] = act

    if errs:
        return errs

    edge_key = lambda edge: (
        edge.get("type", ""),
        edge.get("source_id", ""),
        edge.get("target_id", ""),
        edge.get("activity_id") or "",
        canonical_json(edge.get("metadata", {})),
    )
    lineage_payload = {
        "protocol": "lineage-receipt-1.0",
        "target_id": target_id,
        "root_ancestors": sorted(roots_decl),
        "entities": sorted(entities, key=lambda item: item["id"]),
        "activities": sorted(activities, key=lambda item: item["id"]),
        "edges": sorted(edges, key=edge_key),
        "trace_steps": trace_steps,
    }
    recomputed_lineage = sha256_hex(canonical_json(lineage_payload))
    declared_lineage = str(data.get("lineage_digest") or "").lower()
    missing_input_form = (
        declared_lineage == "0" * 64
        and v_status == "missing_input"
        and t_status == "missing_input"
        and c_status == "unchecked"
        and not roots_decl
        and not entities
        and not activities
        and not edges
        and not trace_steps
    )
    exp_lineage = declared_lineage if missing_input_form else recomputed_lineage
    if declared_lineage != exp_lineage:
        errs.append(f"Lineage digest mismatch: declared {declared_lineage!r}, recomputed {exp_lineage!r}")
    if data.get("content_digest") is not None and str(data["content_digest"]).lower() != exp_lineage:
        errs.append("Lineage content_digest alias disagrees with lineage_digest")

    receipt_base = {
        "lineage_digest": exp_lineage,
        "target_id": target_id,
        "verification_status": v_status,
        "topology_status": t_status,
        "content_verification": c_status,
        "error_detail": err_detail,
    }
    possible_by_mode = {
        mode: sha256_hex(canonical_json(dict(receipt_base, check_on_disk_hashes=mode)))
        for mode in (False, True)
    }
    declared_receipt = str(data.get("receipt_digest") or "").lower()
    matching_modes = [m for m, dig in possible_by_mode.items() if dig == declared_receipt]
    if not matching_modes:
        errs.append("Lineage receipt_digest does not match canonical verification metadata digest")
    if data.get("receipt_id") != f"rec-{declared_receipt[:32]}":
        errs.append(f"Lineage receipt_id {data.get('receipt_id')!r} != expected 'rec-{declared_receipt[:32]}'")

    # Structural & topological validation
    if t_status != "missing_input" and target_id not in ent_by_id:
        errs.append(f"Lineage target_id {target_id!r} missing from entities while topology_status={t_status!r}")
        return errs

    if t_status == "missing_input":
        if v_status != "missing_input" or c_status != "unchecked" or roots_decl or trace_steps:
            errs.append("missing_input topology requires verification_status='missing_input', content_verification='unchecked', and empty roots/steps")
        return errs

    parents_by_child: dict[str, set[str]] = {}
    used_by_act: dict[str, set[str]] = {}
    gen_by_act: dict[str, set[str]] = {}
    endpoint_broken = False
    self_loop = False
    for idx, e in enumerate(edges):
        et = str(e.get("type") or "")
        src = str(e.get("source_id") or "")
        tgt = str(e.get("target_id") or "")
        act_ref = e.get("activity_id")
        if et == "used":
            if src not in act_by_id or tgt not in ent_by_id:
                endpoint_broken = True
            else:
                parents_by_child.setdefault(src, set()).add(tgt)
                used_by_act.setdefault(src, set()).add(tgt)
        elif et == "generated":
            if src not in act_by_id or tgt not in ent_by_id:
                endpoint_broken = True
            else:
                parents_by_child.setdefault(tgt, set()).add(src)
                gen_by_act.setdefault(src, set()).add(tgt)
        elif et == "derived_from":
            if src not in ent_by_id or tgt not in ent_by_id:
                endpoint_broken = True
            elif src == tgt:
                self_loop = True
            else:
                parents_by_child.setdefault(src, set()).add(tgt)
            if act_ref:
                if str(act_ref) not in act_by_id:
                    endpoint_broken = True
                else:
                    parents_by_child.setdefault(src, set()).add(str(act_ref))

    for aid, act in act_by_id.items():
        sid = act.get("script_id")
        if sid:
            if str(sid) not in ent_by_id or ent_by_id[str(sid)].get("type") != "code_file":
                endpoint_broken = True
            else:
                parents_by_child.setdefault(aid, set()).add(str(sid))

    # Global cycle detection across ALL nodes in the receipt (including disconnected components)
    global_state: dict[str, int] = {}
    has_global_cycle = self_loop
    for start_n in sorted(set(ent_by_id) | set(act_by_id)):
        if has_global_cycle:
            break
        if global_state.get(start_n, 0) != 0:
            continue
        global_state[start_n] = 1
        g_stack: list[tuple[str, list[str], int]] = [(start_n, sorted(parents_by_child.get(start_n, ())), 0)]
        while g_stack and not has_global_cycle:
            cur_g, ups_g, idx_g = g_stack[-1]
            if idx_g >= len(ups_g):
                global_state[cur_g] = 2
                g_stack.pop()
                continue
            g_stack[-1] = (cur_g, ups_g, idx_g + 1)
            up_g = ups_g[idx_g]
            st_g = global_state.get(up_g, 0)
            if st_g == 1:
                has_global_cycle = True
                break
            if st_g == 0:
                global_state[up_g] = 1
                g_stack.append((up_g, sorted(parents_by_child.get(up_g, ())), 0))

    # DFS reachability & cycle check from target_id
    state_dfs: dict[str, int] = {target_id: 1}
    visited: set[str] = {target_id}
    stack_dfs: list[tuple[str, list[str], int]] = [(target_id, sorted(parents_by_child.get(target_id, ())), 0)]
    has_cycle = self_loop
    while stack_dfs and not has_cycle:
        cur_n, ups, idx_u = stack_dfs[-1]
        if idx_u >= len(ups):
            state_dfs[cur_n] = 2
            stack_dfs.pop()
            continue
        stack_dfs[-1] = (cur_n, ups, idx_u + 1)
        up = ups[idx_u]
        st_u = state_dfs.get(up, 0)
        if st_u == 1:
            has_cycle = True
            break
        visited.add(up)
        if st_u == 0:
            state_dfs[up] = 1
            stack_dfs.append((up, sorted(parents_by_child.get(up, ())), 0))

    if t_status != "valid_dag":
        if t_status == "cycle_detected" and not (has_cycle or has_global_cycle):
            errs.append("Lineage declares topology_status='cycle_detected' on an acyclic graph")
        elif t_status == "broken_chain" and not endpoint_broken:
            errs.append("Lineage declares topology_status='broken_chain' without broken references")
        if v_status != t_status:
            errs.append(f"Invalid lineage topology {t_status!r} requires verification_status={t_status!r}, got {v_status!r}")
        if c_status != "unchecked":
            errs.append(f"Invalid lineage topology {t_status!r} requires content_verification='unchecked', got {c_status!r}")
        if roots_decl or trace_steps:
            errs.append(f"Invalid lineage topology {t_status!r} must have empty root_ancestors and trace_steps")
    else:
        if endpoint_broken:
            errs.append("Lineage declares topology_status='valid_dag' despite broken entity/activity references")
        if has_cycle or has_global_cycle:
            errs.append("Lineage declares topology_status='valid_dag' despite cycle in lineage graph")
        all_declared_nodes = set(ent_by_id) | set(act_by_id)
        if all_declared_nodes - visited:
            errs.append(f"Lineage declares disconnected nodes outside target closure: {sorted(all_declared_nodes - visited)!r}")
        seen_ts_acts: set[str] = set()
        for idx_ts, ts in enumerate(trace_steps, 1):
            if not isinstance(ts, Mapping):
                errs.append(f"trace_steps[{idx_ts - 1}] must be an object")
                continue
            sn = ts.get("step_number")
            ts_aid = str(ts.get("activity_id") or "")
            inps = list(ts.get("inputs") or [])
            outs = list(ts.get("outputs") or [])
            if type(sn) is not int or sn != idx_ts:
                errs.append(f"trace_steps[{idx_ts - 1}] step_number {sn!r} != expected {idx_ts}")
            if ts_aid not in act_by_id or ts_aid in seen_ts_acts:
                errs.append(f"trace_steps[{idx_ts - 1}] references unknown or duplicate activity_id {ts_aid!r}")
                continue
            seen_ts_acts.add(ts_aid)
            if any(x not in ent_by_id for x in inps) or any(x not in ent_by_id for x in outs):
                errs.append(f"trace_steps[{idx_ts - 1}] inputs/outputs reference unknown entity")
            if sorted(inps) != sorted(used_by_act.get(ts_aid, ())):
                errs.append(f"trace_steps[{idx_ts - 1}] inputs mismatch used edges for {ts_aid!r}")
            if sorted(outs) != sorted(gen_by_act.get(ts_aid, ())):
                errs.append(f"trace_steps[{idx_ts - 1}] outputs mismatch generated edges for {ts_aid!r}")
        if act_by_id and seen_ts_acts != set(act_by_id):
            errs.append("Lineage valid_dag trace_steps must cover every declared activity")
        if c_status == "hash_mismatch" and v_status != "hash_mismatch":
            errs.append(f"content_verification='hash_mismatch' requires verification_status='hash_mismatch', got {v_status!r}")
        if c_status == "missing_artifact" and v_status != "missing_artifact":
            errs.append(f"content_verification='missing_artifact' requires verification_status='missing_artifact', got {v_status!r}")
        if v_status == "intact" and c_status != "fully_verified":
            errs.append(f"Lineage declares verification_status='intact' with incompatible content_verification={c_status!r}")
        if c_status == "fully_verified" and v_status != "intact":
            errs.append(f"Lineage declares content_verification='fully_verified' with incompatible verification_status={v_status!r}")
        if not errs:
            def _has_up_ent(en: str) -> bool:
                seen_q: set[str] = set()
                q = list(parents_by_child.get(en, ()))
                while q:
                    u = q.pop()
                    if u in seen_q:
                        continue
                    seen_q.add(u)
                    if u in ent_by_id and u != en:
                        return True
                    q.extend(parents_by_child.get(u, ()))
                return False

            closure_ents = sorted(n for n in visited if n in ent_by_id)
            exp_roots = [] if c_status in ("hash_mismatch", "missing_artifact") else sorted(n for n in closure_ents if not _has_up_ent(n))
            if roots_decl != exp_roots:
                errs.append(f"Lineage root_ancestors mismatch: declared {roots_decl!r}, expected {exp_roots!r}")
            ents_with_sha = [n for n in closure_ents if ent_by_id[n].get("sha256")]
            if c_status == "fully_verified" and (not closure_ents or len(ents_with_sha) != len(closure_ents)):
                errs.append("Lineage declares content_verification='fully_verified' without sha256 on all closure entities")

    if decoded_content is not None:
        for eid_c, raw_b in decoded_content.items():
            if eid_c not in ent_by_id:
                if strict_unknown_entities:
                    errs.append(f"content_payloads references unknown entity_id {eid_c!r}")
                continue
            exp_ent_sha = str(ent_by_id[eid_c].get("sha256") or "").lower()
            act_ent_sha = sha256_hex(raw_b)
            if exp_ent_sha and act_ent_sha != exp_ent_sha and c_status != "hash_mismatch":
                errs.append(f"Entity {eid_c!r} content_payloads SHA-256 mismatch: expected {exp_ent_sha}, computed {act_ent_sha}")

    return errs


def _duplicate_keys(rows, group, *fields):
    seen = set()
    errors = []
    for idx, row in enumerate(rows if isinstance(rows, list) else ()):
        if not isinstance(row, Mapping) or not all(isinstance(row.get(k), str) for k in fields):
            continue  # Schema validation reports missing/malformed fields.
        key = tuple(row[k] for k in fields)
        if key in seen:
            errors.append(f"Duplicate {group} key {key!r} at {group}[{idx}]")
        seen.add(key)
    return errors


def _supplied_payloads(receipts, content_payloads, errors):
    decoded = None
    if content_payloads is not None:
        try:
            decoded = decode_content_payloads_map(content_payloads)
        except ValueError as exc:
            errors.append(str(exc))
    supplied = {}
    if receipts is not None:
        if not isinstance(receipts, Mapping):
            errors.append("receipts must be a JSON object mapping receipt keys to receipt payloads")
        else:
            for key, payload in receipts.items():
                if identifier_error(key, "receipts key") or not isinstance(payload, Mapping):
                    errors.append(f"receipts[{key!r}] must map a non-empty string key to a JSON object")
                else:
                    supplied[key] = payload
    return supplied, decoded


def _inline_authority(declarations, receipts, decoded, known_content_keys, errors, authority):
    """Keep raw/canonical payload hashes separate from the lineage verification-body hash."""
    entries = {}
    for aid, decl in declarations.by_id.items():
        p = receipts.get(aid)
        db_entry = authority.get(aid) if authority is not None else None
        kind = ArtifactRevision.from_authority(db_entry).kind
        if kind == "unknown" and len(decl.kinds) == 1:
            kind = next(iter(decl.kinds))
        if kind == "unknown" and decl.receipts:
            kind = "lineage_receipt"
        if p is not None:
            # Only infer from shape in the absence of a registered or declared kind.
            if kind == "unknown":
                if p.get("protocol") == "lineage-receipt-1.0":
                    kind = "lineage_receipt"
                elif p.get("schema_version") == "1.0" and isinstance(p.get("claims"), list):
                    kind = "evidence_receipt"
            if kind == "lineage_receipt":
                errors.extend(validate_lineage_receipt_semantics(p, decoded_content=decoded, strict_unknown_entities=False))
                known_content_keys.update(e["id"] for e in (p.get("entities") or ()) if isinstance(e, Mapping) and isinstance(e.get("id"), str))
            elif kind == "evidence_receipt":
                errors.extend(validate_academic_evidence_payload(p))
            entries[aid] = (kind, sha256_hex(canonical_json(p)), p)
        # For an ID used only by a lineage ReceiptRef, content_payloads names
        # the receipt's entities, not the receipt itself. The ref verifier owns it.
        lineage = kind == "lineage_receipt"
        if decoded is not None and aid in decoded and not (lineage and decl.references and not decl.payloads and not decl.explicit_id):
            known_content_keys.add(aid)
            sha = sha256_hex(decoded[aid])
            if aid in entries and entries[aid][1] != sha:
                errors.append(f"content_payloads[{aid!r}] SHA-256 mismatch vs supplied receipt")
            else:
                entries.setdefault(aid, ("unknown", sha, None))
    return entries


def _academic_db_status(authority, claim, sha, *, ledger_mode=False, receipt_ref=False):
    """Distinguish an unknown external claim from contradictory evidence already in the DB."""
    manifest = authority.get(f"_manifest_claim:{claim}")
    if manifest is not None and manifest[0] != "_imported_manifest_claim":
        manifest = None
    manifest_conflict = manifest is not None and manifest[1].lower() != sha
    # A ledger can store only one manifest digest per claim. A CEG can cite
    # another physical edition, but still rejects a conflicting pin if none matches.
    if ledger_mode and manifest_conflict:
        return "conflict"
    cited_editions = authority.get(_CEG_RECEIPTS_KEY, (None, None, {}))[2] if ledger_mode else {}
    other_editions = set(cited_editions.get(claim, ())) - {sha}
    physical = False
    placeholder = manifest is not None
    conflict = manifest_conflict
    claim_placeholder = f"_placeholder_claim:{claim}"
    for aid, (kind, digest, payload) in authority.items():
        if aid in (_TIMELINE_KEY, _CEG_RECEIPTS_KEY, _CEG_SNAPSHOT_KEY) or kind == "_imported_manifest_claim":
            continue
        if kind == "_imported_placeholder":
            pinned = payload.get("payload_sha256") if isinstance(payload, Mapping) else None
            placeholder |= pinned == sha
            conflict |= aid == claim_placeholder and bool(pinned) and pinned != sha
            continue
        same_payload = digest.lower() == sha
        if kind == "evidence_receipt" and isinstance(payload, Mapping) and not validate_academic_evidence_payload(payload):
            has_claim = any(canonical_evidence_claim_digest(c) == claim for c in payload["claims"])
            if has_claim:
                other_editions.discard(digest.lower())
                physical |= same_payload
                if physical and not other_editions:
                    return "physical"
            conflict |= has_claim
        conflict |= receipt_ref and same_payload
    if other_editions:
        return "conflict"
    return "conflict" if conflict else "placeholder" if placeholder else "absent"


def assess_decision_ledger_verification(
    doc: Mapping[str, Any],
    *,
    receipts: Optional[Mapping[str, Any]] = None,
    content_payloads: Optional[Mapping[str, Any]] = None,
    authoritative_artifacts: Optional[Mapping[str, tuple[str, str, Any]]] = None,
    require_db_presence: bool = False,
) -> tuple[list[str], str]:
    """Preflight external references; only the DB's own persisted ledger requires their presence."""
    if errors := document_identifier_errors(doc, "decision_ledger"):
        return errors, "validation_failed"
    declarations = collect_artifact_declarations(doc, graph=False) if isinstance(doc, Mapping) else None
    return _assess_ledger_records(doc, receipts=receipts, content_payloads=content_payloads,
                                  authoritative_artifacts=authoritative_artifacts, declarations=declarations,
                                  require_db_presence=require_db_presence)


def _assess_ledger_records(
    doc: Mapping[str, Any],
    *,
    receipts: Optional[Mapping[str, Any]] = None,
    content_payloads: Optional[Mapping[str, Any]] = None,
    authoritative_artifacts: Optional[Mapping[str, tuple[str, str, Any]]] = None,
    declarations=None,
    require_db_presence: bool = False,
) -> tuple[list[str], str]:
    errs = list(validate_schema(doc, "decision-ledger-receipt.schema.json"))
    if not isinstance(doc, Mapping):
        return (errs or ["Ledger must be a JSON object"]), "validation_failed"

    errs.extend(portable_text_errors(doc, graph=False))
    decs = doc.get("decisions")
    bases = doc.get("bases")
    forks = doc.get("forks")
    events = doc.get("state_events")
    corrs = doc.get("corrections")
    uncerts = doc.get("uncertainties")
    errs.extend(_duplicate_keys(bases, "bases", "decision_id", "basis_kind", "basis_id"))
    errs.extend(_duplicate_keys(forks, "forks", "decision_id", "alternative_id", "relation"))
    errs.extend(_duplicate_keys(events, "state_events", "event_id"))
    errs.extend(_duplicate_keys(corrs, "corrections", "correction_id"))
    errs.extend(_duplicate_keys(uncerts, "uncertainties", "item_id"))
    v_manifest = doc.get("verification_manifest") if isinstance(doc.get("verification_manifest"), Mapping) else {}
    every_ref_physically_verified = bool(v_manifest) and (authoritative_artifacts is not None or receipts is not None)
    ext_receipts, dec_content = _supplied_payloads(receipts, content_payloads, errs)

    missing_receipt_subjects = {
        str(u.get("subject_id") or "")
        for u in (uncerts if isinstance(uncerts, list) else ())
        if isinstance(u, Mapping) and u.get("kind") == "missing_receipt"
    }

    def _lineage_status_usable(l_doc: Mapping[str, Any]) -> bool:
        return (
            l_doc.get("topology_status") == "valid_dag"
            and l_doc.get("verification_status") not in ("hash_mismatch", "missing_artifact", "missing_input", "broken_chain", "cycle_detected")
            and l_doc.get("content_verification") not in ("hash_mismatch", "missing_artifact")
        )

    known_content_keys: set[str] = set()

    def _record_lineage_entities(l_doc: Mapping[str, Any]) -> None:
        for ent_i in (l_doc.get("entities") or ()):
            if isinstance(ent_i, Mapping) and not identifier_error(ent_i.get("id"), "entity id"):
                known_content_keys.add(ent_i["id"])

    inline = {}
    if declarations is not None:
        inline = _inline_authority(declarations, ext_receipts, dec_content, known_content_keys, errs, authoritative_artifacts)
        _, conflicts = declarations.resolve(authoritative_artifacts, inline=inline, require_db_presence=require_db_presence)
        errs.extend(conflicts)
        physical = authoritative_artifacts if authoritative_artifacts is not None else inline
        if declarations.unattributed or any(d.records and (aid not in physical or physical[aid][0] in
                ("_imported_placeholder", "_imported_manifest_claim")) for aid, d in declarations.by_id.items()):
            every_ref_physically_verified = False

    # An external preflight can encounter new IDs; the persisted ledger cannot.
    if authoritative_artifacts is not None:
        for m_key, m_sha in v_manifest.items():
            mk_s = str(m_key)
            ms_s = str(m_sha).lower()
            if mk_s in authoritative_artifacts:
                db_kind, db_sha, db_pay = authoritative_artifacts[mk_s]
                if db_kind == "_imported_placeholder" and isinstance(db_pay, Mapping):
                    every_ref_physically_verified = False
                    continue
                if db_kind == "lineage_receipt" and isinstance(db_pay, Mapping):
                    _record_lineage_entities(db_pay)
                else:
                    known_content_keys.add(mk_s)
                exp_db_dig = (
                    str(db_pay.get("receipt_digest") or "").lower()
                    if (db_kind == "lineage_receipt" and isinstance(db_pay, Mapping))
                    else db_sha.lower()
                )
                if exp_db_dig != ms_s:
                    errs.append(
                        f"verification_manifest[{mk_s!r}] digest {ms_s[:12]} disagrees with stored DB artifact digest {exp_db_dig[:12]}"
                    )
                elif db_kind == "lineage_receipt" and isinstance(db_pay, Mapping):
                    l_errs_db_m = validate_lineage_receipt_semantics(
                        db_pay, decoded_content=dec_content, strict_unknown_entities=False
                    )
                    if l_errs_db_m or not _lineage_status_usable(db_pay):
                        errs.append(
                            f"verification_manifest[{mk_s!r}] references failed or content-mismatched lineage_receipt ({db_pay.get('verification_status')!r})"
                        )
                elif dec_content is not None and mk_s in dec_content and sha256_hex(dec_content[mk_s]) != ms_s:
                    errs.append(f"verification_manifest[{mk_s!r}] content_payloads SHA-256 mismatch")
            else:
                status = _academic_db_status(authoritative_artifacts, mk_s, ms_s, ledger_mode=True)
                if status != "physical":
                    every_ref_physically_verified = False
                    if status == "conflict" or (require_db_presence and status == "absent"):
                        errs.append(f"verification_manifest[{mk_s!r}] references unregistered artifact or unverified claim_digest in DB")

    if receipts is not None:
        for m_key, m_sha in v_manifest.items():
            mk_s = str(m_key)
            ms_s = str(m_sha).lower()
            if mk_s in ext_receipts:
                phys_m = ext_receipts[mk_s]
                kind = inline.get(mk_s, ("unknown",))[0]
                if kind == "lineage_receipt":
                    _record_lineage_entities(phys_m)
                    l_errs_m = validate_lineage_receipt_semantics(
                        phys_m, decoded_content=dec_content, strict_unknown_entities=False
                    )
                    if l_errs_m or str(phys_m.get("receipt_digest") or "").lower() != ms_s or not _lineage_status_usable(phys_m):
                        errs.append(f"verification_manifest[{mk_s!r}] lineage receipt failed verification")
                elif kind == "evidence_receipt":
                    if (
                        validate_academic_evidence_payload(phys_m)
                        or sha256_hex(canonical_json(phys_m)) != ms_s
                        or (not (declarations and declarations.by_id.get(mk_s) and declarations.by_id[mk_s].records)
                            and not any(isinstance(ci, Mapping) and canonical_evidence_claim_digest(ci) == mk_s for ci in phys_m["claims"]))
                    ):
                        errs.append(f"verification_manifest[{mk_s!r}] academic_evidence failed verification")
                elif sha256_hex(canonical_json(phys_m)) != ms_s:
                    errs.append(f"verification_manifest[{mk_s!r}] artifact SHA-256 mismatch")
                else:
                    known_content_keys.add(mk_s)
                    if dec_content is not None and mk_s in dec_content and sha256_hex(dec_content[mk_s]) != ms_s:
                        errs.append(f"verification_manifest[{mk_s!r}] content_payloads SHA-256 mismatch")
            else:
                matched_m_ae = False
                for _, phys_cand in ext_receipts.items():
                    if sha256_hex(canonical_json(phys_cand)) == ms_s and not validate_academic_evidence_payload(phys_cand):
                        if any(isinstance(ci, Mapping) and canonical_evidence_claim_digest(ci) == mk_s for ci in phys_cand["claims"]):
                            matched_m_ae = True
                            break
                if not matched_m_ae:
                    errs.append(f"verification_manifest[{mk_s!r}] missing from supplied receipts")

    def _check_receipt_ref(rref: Any, ctx: str, subject_id: str = "") -> bool:
        nonlocal every_ref_physically_verified
        ref_errs = validate_receipt_ref_dict(rref)
        if ref_errs:
            errs.append(f"{ctx} invalid receipt_ref: {ref_errs[0]}")
            return False
        if rref.get("kind") == "lineage":
            rid = str(rref.get("receipt_id") or "")
            rdig = str(rref.get("receipt_digest") or "").lower()
            if rid not in v_manifest:
                every_ref_physically_verified = False
                if subject_id not in missing_receipt_subjects:
                    errs.append(f"{ctx} lineage receipt_id {rid!r} missing from verification_manifest")
                return False
            if str(v_manifest.get(rid)).lower() != rdig:
                errs.append(f"{ctx} lineage receipt_digest mismatch for {rid!r}")
                return False
            if authoritative_artifacts is not None and rid not in authoritative_artifacts:
                every_ref_physically_verified = False
                if require_db_presence:
                    errs.append(f"{ctx} lineage receipt_id {rid!r} does not exist in authoritative state DB")
            if authoritative_artifacts is not None and rid in authoritative_artifacts:
                db_kind, db_sha, db_pay = authoritative_artifacts[rid]
                if db_kind == "_imported_placeholder" and isinstance(db_pay, Mapping):
                    every_ref_physically_verified = False
                    is_lin_ph = (
                        bool(db_pay.get("manifest_is_lineage"))
                        or db_pay.get("original_kind") == "lineage_receipt"
                        or db_pay.get("receipt_digest") is not None
                    )
                    known_lin = (
                        (db_pay.get("receipt_digest") or db_pay.get("manifest_sha256"))
                        if is_lin_ph
                        else (db_pay.get("manifest_sha256") or db_pay.get("payload_sha256"))
                    )
                    if isinstance(known_lin, str) and known_lin and known_lin.lower() != rdig:
                        errs.append(f"{ctx} lineage receipt_digest {rdig[:12]} != DB placeholder digest {known_lin.lower()[:12]} for {rid!r}")
                        return False
                    return True
                if db_kind == "lineage_receipt" and isinstance(db_pay, Mapping):
                    _record_lineage_entities(db_pay)
                else:
                    known_content_keys.add(rid)
                exp_db_dig = (
                    str(db_pay.get("receipt_digest") or "").lower()
                    if (db_kind == "lineage_receipt" and isinstance(db_pay, Mapping))
                    else db_sha.lower()
                )
                if exp_db_dig != rdig:
                    errs.append(f"{ctx} lineage receipt_digest {rdig[:12]} != DB artifact digest {exp_db_dig[:12]} for {rid!r}")
                    return False
                if db_kind == "lineage_receipt" and isinstance(db_pay, Mapping):
                    l_errs_db_r = validate_lineage_receipt_semantics(
                        db_pay, decoded_content=dec_content, strict_unknown_entities=False
                    )
                    if l_errs_db_r or not _lineage_status_usable(db_pay):
                        errs.append(
                            f"{ctx} lineage_receipt {rid!r} failed verification or status={db_pay.get('verification_status')!r}"
                        )
                        return False
                elif dec_content is not None and rid in dec_content and sha256_hex(dec_content[rid]) != rdig:
                    errs.append(f"{ctx} content_payloads[{rid!r}] SHA-256 mismatch vs DB artifact")
                    return False
            elif receipts is not None or dec_content is not None:
                if rid in ext_receipts:
                    phys = ext_receipts[rid]
                    if inline.get(rid, ("unknown",))[0] == "lineage_receipt":
                        _record_lineage_entities(phys)
                        l_errs = validate_lineage_receipt_semantics(
                            phys, decoded_content=dec_content, strict_unknown_entities=False
                        )
                        if l_errs or str(phys.get("receipt_digest") or "").lower() != rdig or not _lineage_status_usable(phys):
                            errs.append(f"{ctx} physical lineage receipt failed verification for {rid!r}")
                            return False
                    elif sha256_hex(canonical_json(phys)) != rdig:
                        errs.append(f"{ctx} physical artifact payload SHA-256 mismatch for {rid!r}")
                        return False
                    else:
                        known_content_keys.add(rid)
                        if dec_content is not None and rid in dec_content and sha256_hex(dec_content[rid]) != rdig:
                            errs.append(f"{ctx} content_payloads[{rid!r}] SHA-256 mismatch")
                            return False
                else:
                    every_ref_physically_verified = False
                    if receipts is not None and subject_id not in missing_receipt_subjects:
                        errs.append(f"{ctx} lineage receipt_id {rid!r} missing from supplied receipts")
                        return False
            else:
                every_ref_physically_verified = False
            return True
        if rref.get("kind") == "academic_evidence":
            cdig = str(rref.get("claim_digest") or "").lower()
            psha = str(rref.get("payload_sha256") or "").lower()
            if not cdig or not psha:
                errs.append(f"{ctx} academic_evidence receipt_ref missing claim_digest or payload_sha256")
                return False
            if cdig not in v_manifest or str(v_manifest.get(cdig)).lower() != psha:
                every_ref_physically_verified = False
                if subject_id not in missing_receipt_subjects:
                    errs.append(f"{ctx} academic_evidence claim_digest {cdig!r} not verified in verification_manifest")
                return False
            if authoritative_artifacts is not None:
                status = _academic_db_status(authoritative_artifacts, cdig, psha, ledger_mode=True, receipt_ref=True)
                if status != "physical":
                    every_ref_physically_verified = False
                    if status == "conflict" or (require_db_presence and status == "absent"):
                        errs.append(f"{ctx} academic_evidence ({cdig[:12]}, {psha[:12]}) not backed by any registered receipt in DB")
                        return False
            if receipts is not None:
                cand_obj = ext_receipts.get(cdig) or ext_receipts.get(psha)
                if cand_obj is None:
                    for v_cand in ext_receipts.values():
                        if sha256_hex(canonical_json(v_cand)) == psha:
                            cand_obj = v_cand
                            break
                if cand_obj is None:
                    every_ref_physically_verified = False
                    if subject_id not in missing_receipt_subjects:
                        errs.append(f"{ctx} academic_evidence ({cdig[:12]}, {psha[:12]}) missing from supplied receipts")
                    return False
                if (
                    validate_academic_evidence_payload(cand_obj)
                    or sha256_hex(canonical_json(cand_obj)) != psha
                    or not any(isinstance(ci, Mapping) and canonical_evidence_claim_digest(ci) == cdig for ci in (cand_obj.get("claims") or []))
                ):
                    errs.append(f"{ctx} physical academic_evidence payload failed verification for {cdig[:12]}")
                    return False
            elif authoritative_artifacts is None:
                every_ref_physically_verified = False
            return True
        errs.append(f"{ctx} unsupported receipt_ref kind {rref.get('kind')!r}")
        return False

    dec_by_id: dict[str, Mapping[str, Any]] = {}
    replayed_verdict_by_id: dict[str, str] = {}
    exported_verdict_by_id: dict[str, str] = {}
    if isinstance(decs, list):
        for idx, d in enumerate(decs):
            if not isinstance(d, Mapping):
                continue
            did = str(d.get("id") or d.get("decision_id") or "")
            if did in dec_by_id:
                errs.append(f"Duplicate decision id {did!r} at decisions[{idx}]")
            elif did:
                dec_by_id[did] = d
                title_raw = str(d.get("title") or "")
                exp_ntitle = nfc_compact(title_raw)
                if "\0" in title_raw or not 1 <= sqlite_text_length(exp_ntitle) <= 512:
                    errs.append(f"decisions[{idx}] normalized title must contain 1 to 512 storable characters without NUL")
                if d.get("normalized_title") != exp_ntitle:
                    errs.append(f"decisions[{idx}] normalized_title mismatch on {did!r}")
                ek_d = str(d.get("entry_kind") or "")
                act_d = str(d.get("decision_action") if ek_d != "negative_result" else (d.get("decision_type") or "negative_result"))
                exp_ddig_v3 = sha256_hex(canonical_json({"id": did, "entry_kind": ek_d, "action": act_d, "title": exp_ntitle}))
                exp_ddig_v2 = sha256_hex(
                    canonical_json(
                        {
                            "version": 1,
                            "text": exp_ntitle,
                            "context_work_id": d.get("context_work_id"),
                            "locator": d.get("locator"),
                            "decision_type": "negative_result" if ek_d == "negative_result" else act_d,
                        }
                    )
                )
                if d.get("decision_digest") not in (exp_ddig_v3, exp_ddig_v2):
                    errs.append(f"decisions[{idx}] decision_digest mismatch on {did!r}")
                meta_d0 = d.get("metadata") if isinstance(d.get("metadata"), Mapping) else {}
                raw_init_v = meta_d0.get("initial_verdict")
                raw_exp_v = meta_d0.get("verdict")
                if raw_init_v is not None and (not isinstance(raw_init_v, str) or raw_init_v not in ALLOWED_DECISION_VERDICTS):
                    errs.append(f"decisions[{idx}] illegal metadata.initial_verdict={raw_init_v!r} on {did!r}")
                if raw_exp_v is not None and (not isinstance(raw_exp_v, str) or raw_exp_v not in ALLOWED_DECISION_VERDICTS):
                    errs.append(f"decisions[{idx}] illegal metadata.verdict={raw_exp_v!r} on {did!r}")
                init_v = str(raw_init_v if raw_init_v is not None else (raw_exp_v if raw_exp_v is not None else "inconclusive"))
                exp_v = str(raw_exp_v if raw_exp_v is not None else init_v)
                replayed_verdict_by_id[did] = init_v
                exported_verdict_by_id[did] = exp_v

    genesis = {}
    for event in events if isinstance(events, list) else ():
        if isinstance(event, Mapping) and event.get("from_state") is None and type(event.get("sequence")) is int:
            genesis.setdefault(str(event.get("decision_id")), event["sequence"])
    neg_with_basis: set[str] = set()
    basis_adj: dict[str, set[str]] = {}
    if isinstance(bases, list):
        for idx, b in enumerate(bases):
            if not isinstance(b, Mapping):
                continue
            did = str(b.get("decision_id") or "")
            bid = str(b.get("basis_id") or "")
            if did not in dec_by_id:
                errs.append(f"bases[{idx}] references unknown decision_id {did!r}")
            if bid not in dec_by_id:
                errs.append(f"bases[{idx}] references unknown basis_id {bid!r}")
            if did and did == bid:
                errs.append(f"bases[{idx}] self-basis on {did!r}")
            elif did in dec_by_id and bid in dec_by_id:
                basis_adj.setdefault(did, set()).add(bid)
            if b.get("receipt_ref") is not None:
                _check_receipt_ref(b.get("receipt_ref"), f"bases[{idx}]")
            if did in dec_by_id and bid in dec_by_id:
                basis = dec_by_id[bid]
                kind = basis.get("entry_kind") or ("negative_result" if basis.get("decision_type") == "negative_result" else "decision")
                if b.get("basis_kind") != kind:
                    errs.append(f"bases[{idx}] basis_kind disagrees with entry_kind of {bid!r}")
                if dec_by_id[did].get("entry_kind") == "negative_result":
                    if did in genesis and bid in genesis and genesis[bid] > genesis[did]:
                        errs.append(f"negative_result {did!r} cites later basis {bid!r} in state_events")
                    if kind != "decision":
                        errs.append(f"negative_result {did!r} basis {bid!r} must be entry_kind='decision'")
                    else:
                        neg_with_basis.add(did)

    if basis_adj:
        color: dict[str, int] = {}

        def _has_basis_cycle(u: str) -> Optional[str]:
            color[u] = 1
            for v in sorted(basis_adj.get(u, ())):
                st_v = color.get(v, 0)
                if st_v == 1:
                    return v
                if st_v == 0:
                    found = _has_basis_cycle(v)
                    if found is not None:
                        return found
            color[u] = 2
            return None

        for start_d in sorted(basis_adj):
            if color.get(start_d, 0) == 0:
                cyc_node = _has_basis_cycle(start_d)
                if cyc_node is not None:
                    errs.append(f"cycle detected in decision bases involving {cyc_node!r}")
                    break

    for did, d in dec_by_id.items():
        if d.get("entry_kind") == "negative_result" and did not in neg_with_basis:
            errs.append(f"negative_result {did!r} has no valid basisEdge to a prior decision")

    if isinstance(forks, list):
        for idx, fk in enumerate(forks):
            if not isinstance(fk, Mapping):
                continue
            did = str(fk.get("decision_id") or "")
            aid = str(fk.get("alternative_id") or "")
            if did not in dec_by_id:
                errs.append(f"forks[{idx}] references unknown decision_id {did!r}")
            if aid not in dec_by_id:
                errs.append(f"forks[{idx}] references unknown alternative_id {aid!r}")
            if did and did == aid:
                errs.append(f"forks[{idx}] self-fork on {did!r}")
            if fk.get("receipt_ref") is not None:
                _check_receipt_ref(fk.get("receipt_ref"), f"forks[{idx}]")

    cur_state: dict[str, str] = {}
    if isinstance(events, list):
        seen_seq: set[int] = set()
        prev_seq = 0
        sup_adj: dict[str, set[str]] = {}
        for idx, ev in enumerate(events):
            if not isinstance(ev, Mapping):
                continue
            seq = ev.get("sequence")
            if isinstance(seq, int) and not isinstance(seq, bool):
                if seq in seen_seq or seq <= prev_seq:
                    errs.append(f"state_events[{idx}] has non-monotonic or duplicate sequence {seq}")
                seen_seq.add(seq)
                prev_seq = max(prev_seq, seq)
            did = str(ev.get("decision_id") or "")
            if did not in dec_by_id:
                errs.append(f"state_events[{idx}] references unknown decision_id {did!r}")
                continue
            if ev.get("receipt_ref") is not None:
                _check_receipt_ref(ev.get("receipt_ref"), f"state_events[{idx}]")
            from_st = ev.get("from_state")
            to_st = str(ev.get("to_state") or "")
            prior = cur_state.get(did)
            if prior is None:
                if from_st is not None:
                    errs.append(f"Initial event for {did!r} must omit from_state, got {from_st!r}")
                if to_st not in _VALID_TRANSITIONS[None]:
                    errs.append(f"Illegal initial state {to_st!r} for {did!r}")
            else:
                if from_st != prior:
                    errs.append(f"Event state mismatch on {did!r}: expected from_state={prior!r}, got {from_st!r}")
                if to_st not in _VALID_TRANSITIONS.get(prior, frozenset()):
                    errs.append(f"Illegal transition {prior!r} -> {to_st!r} on {did!r}")
            if ev.get("reason") == "superseded" or "alternative_ref" in ev:
                alt = str(ev.get("alternative_ref") or "")
                if alt not in dec_by_id or alt == did:
                    errs.append(f"Event {ev.get('event_id')!r} requires valid distinct alternative_ref")
                else:
                    sup_adj.setdefault(did, set()).add(alt)
            if ev.get("caused_by") is not None and str(ev.get("caused_by")) not in dec_by_id:
                errs.append(f"state_events[{idx}] caused_by references unknown decision {ev.get('caused_by')!r}")
            ev_meta = ev.get("metadata")
            if isinstance(ev_meta, Mapping) and "verdict_override" in ev_meta and ev_meta["verdict_override"] is not None:
                vo = ev_meta["verdict_override"]
                if not isinstance(vo, str) or vo not in ALLOWED_DECISION_VERDICTS:
                    errs.append(f"state_events[{idx}] illegal metadata.verdict_override={vo!r}")
            cur_state[did] = to_st

        # Check supersession cycles
        color: dict[str, int] = {}
        for start in sorted(sup_adj):
            if color.get(start, 0) != 0:
                continue
            stack = [(start, sorted(sup_adj.get(start, ())), 0)]
            color[start] = 1
            while stack:
                node, nbrs, pos = stack[-1]
                if pos >= len(nbrs):
                    color[node] = 2
                    stack.pop()
                    continue
                nxt = nbrs[pos]
                stack[-1] = (node, nbrs, pos + 1)
                st_c = color.get(nxt, 0)
                if st_c == 1:
                    errs.append(f"Cycle detected in supersession chain involving {nxt!r}")
                    break
                if st_c == 0:
                    color[nxt] = 1
                    stack.append((nxt, sorted(sup_adj.get(nxt, ())), 0))

    missing_genesis_dids = [did for did in dec_by_id if did not in cur_state]

    if isinstance(corrs, list):
        seen_cseq: set[int] = set()
        prev_cseq = 0
        for idx, c in enumerate(corrs):
            if not isinstance(c, Mapping):
                continue
            did = str(c.get("decision_id") or "")
            if did not in dec_by_id:
                errs.append(f"corrections[{idx}] references unknown decision_id {did!r}")
            if c.get("receipt_ref") is not None:
                _check_receipt_ref(c.get("receipt_ref"), f"corrections[{idx}]")
            cseq = c.get("sequence")
            if isinstance(cseq, int) and not isinstance(cseq, bool):
                if cseq in seen_cseq or cseq <= prev_cseq:
                    errs.append(f"corrections[{idx}] has non-monotonic or duplicate sequence {cseq}")
                seen_cseq.add(cseq)
                prev_cseq = max(prev_cseq, cseq)
            verd_c = str(c.get("verdict") or "")
            if verd_c not in ALLOWED_DECISION_VERDICTS:
                errs.append(f"corrections[{idx}] illegal verdict={verd_c!r} on {did!r}")
            rat_c = str(c.get("rationale") or "")
            # SQLite trim removes ASCII spaces; SQL dumps truncate TEXT at the first NUL.
            if "\0" in rat_c or not rat_c.strip(" ") or len(rat_c) > 4096:
                errs.append(f"corrections[{idx}] rationale must contain text storable in the correction log without NUL")
            rref_c = c.get("receipt_ref")
            c_art_id = str(rref_c.get("receipt_id")) if isinstance(rref_c, Mapping) and rref_c.get("kind") == "lineage" and rref_c.get("receipt_id") else None
            exp_odig_v3 = sha256_hex(canonical_json([did, verd_c, rat_c, c_art_id]))
            rref_tup = (
                (
                    str(rref_c.get("kind") or ""),
                    str(rref_c.get("schema_version") or ""),
                    str(rref_c.get("receipt_id") or ""),
                    str(rref_c.get("receipt_digest") or ""),
                    str(rref_c.get("claim_digest") or ""),
                    str(rref_c.get("payload_sha256") or ""),
                    str(rref_c.get("locator") or ""),
                )
                if isinstance(rref_c, Mapping)
                else ()
            )
            exp_odig_v2 = sha256_hex(
                canonical_json(
                    {
                        "version": 1,
                        "verdict": verd_c,
                        "rationale": nfc_compact(rat_c),
                        "receipt": list(rref_tup),
                        "locator": c.get("locator"),
                    }
                )
            )
            if c.get("outcome_digest") not in (exp_odig_v3, exp_odig_v2):
                errs.append(f"corrections[{idx}] outcome_digest mismatch on {did!r}")
            if did in replayed_verdict_by_id and verd_c:
                replayed_verdict_by_id[did] = verd_c

    for did, exp_v in exported_verdict_by_id.items():
        rep_v = replayed_verdict_by_id.get(did)
        if rep_v is not None and exp_v != rep_v:
            errs.append(f"Decision {did!r} exported metadata.verdict={exp_v!r} disagrees with replayed correction outcome {rep_v!r}")

    # Verify verification_digest and ledger_digest integrity (v3.0 + v2.4 legacy compatible)
    try:
        exp_v_digest_v3 = sha256_hex(canonical_json(v_manifest))
        body_v3 = {
            "protocol": doc.get("protocol"),
            "verification_digest": doc.get("verification_digest"),
            "verification_manifest": v_manifest,
            "decisions": decs,
            "bases": bases,
            "forks": forks,
            "state_events": events,
            "corrections": corrs,
            "uncertainties": uncerts,
        }
        exp_l_digest_v3 = sha256_hex(canonical_json(body_v3))
        matches_v3 = doc.get("verification_digest") == exp_v_digest_v3 and doc.get("ledger_digest") == exp_l_digest_v3
        if matches_v3 and doc.get("ledger_id") != "dl-" + exp_l_digest_v3[:16]:
            errs.append(f"ledger_id mismatch: expected dl-{exp_l_digest_v3[:16]}")

        def _canon_raw_v2(rec_d: Mapping[str, Any]) -> dict[str, Any]:
            res_r: dict[str, Any] = {}
            for k_r, v_r in rec_d.items():
                if k_r == "metadata":
                    if isinstance(v_r, Mapping) and len(v_r) > 0:
                        res_r["metadata"] = dict(thaw(v_r))
                    continue
                if v_r is None:
                    continue
                if v_r == "" and k_r in ("locator", "context_work_id", "caused_by", "alternative_ref", "stop_reason", "closed_by", "reason"):
                    continue
                if k_r == "receipt_ref" and isinstance(v_r, Mapping):
                    res_r["receipt_ref"] = _canon_raw_v2(v_r)
                else:
                    res_r[k_r] = thaw(v_r)
            return res_r

        def _canon_dec_v2(d_item: Mapping[str, Any]) -> dict[str, Any]:
            ek_i = str(d_item.get("entry_kind") or ("negative_result" if d_item.get("decision_type") == "negative_result" else "decision"))
            act_i = d_item.get("decision_action")
            if act_i is None and ek_i != "negative_result":
                act_i = d_item.get("decision_type") or "explore"
            res_d: dict[str, Any] = {
                "id": d_item["id"],
                "title": d_item["title"],
                "normalized_title": nfc_compact(str(d_item["title"])),
                "entry_kind": ek_i,
                "decision_digest": d_item.get("decision_digest"),
            }
            if act_i is not None:
                res_d["decision_action"] = act_i
            if d_item.get("context_work_id"):
                res_d["context_work_id"] = d_item["context_work_id"]
            if d_item.get("locator"):
                res_d["locator"] = d_item["locator"]
            meta_i = d_item.get("metadata")
            if isinstance(meta_i, Mapping) and len(meta_i) > 0:
                res_d["metadata"] = dict(thaw(meta_i))
            return res_d

        matches_v2 = False
        if not matches_v3 and isinstance(decs, list) and isinstance(bases, list) and isinstance(forks, list) and isinstance(events, list) and isinstance(corrs, list):
            payload_v2 = {
                "protocol": doc.get("protocol"),
                "ledger_id": doc.get("ledger_id"),
                "decisions": sorted((_canon_dec_v2(d) for d in decs if isinstance(d, Mapping)), key=lambda x: x["id"]),
                "bases": sorted((_canon_raw_v2(e) for e in bases if isinstance(e, Mapping)), key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False)),
                "forks": sorted((_canon_raw_v2(e) for e in forks if isinstance(e, Mapping)), key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False)),
                "state_events": sorted((_canon_raw_v2(e) for e in events if isinstance(e, Mapping)), key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False)),
                "corrections": sorted((_canon_raw_v2(e) for e in corrs if isinstance(e, Mapping)), key=lambda x: json.dumps(x, sort_keys=True, ensure_ascii=False)),
            }
            exp_l_digest_v2 = sha256_hex(canonical_json(payload_v2))
            exp_v_digest_v2 = sha256_hex(canonical_json({"ledger_digest": exp_l_digest_v2, "receipts": v_manifest}))
            matches_v2 = doc.get("ledger_digest") == exp_l_digest_v2 and doc.get("verification_digest") == exp_v_digest_v2

        if matches_v2 and not is_portable_id(doc.get("ledger_id")):
            errs.append("ledger_id must be a non-empty, unpadded legacy identifier")
        if not matches_v2:
            for did_mg in missing_genesis_dids:
                errs.append(f"Decision {did_mg!r} missing genesis event in state_events")
        if not (matches_v3 or matches_v2):
            if doc.get("verification_digest") != exp_v_digest_v3:
                errs.append(f"verification_digest mismatch: expected {exp_v_digest_v3}, got {doc.get('verification_digest')!r}")
            if doc.get("ledger_digest") != exp_l_digest_v3:
                errs.append(f"ledger_digest mismatch: expected {exp_l_digest_v3}, got {doc.get('ledger_digest')!r}")
    except Exception as exc:
        errs.append(f"Digest recomputation error: {exc}")

    if dec_content and (authoritative_artifacts is not None or receipts is not None):
        unknown_cp = sorted(set(dec_content) - known_content_keys)
        if unknown_cp:
            errs.append(f"content_payloads references unknown entity/artifact IDs: {unknown_cp!r}")

    if not errs and authoritative_artifacts is not None and _TIMELINE_KEY in authoritative_artifacts:
        errs.extend(timeline_merge_errors(doc, authoritative_artifacts[_TIMELINE_KEY][2]))
    if errs:
        scope = "validation_failed"
    elif every_ref_physically_verified:
        scope = "payload_verified"
    else:
        scope = "structure_and_self_consistency_only"
    return errs, scope


def validate_decision_ledger_semantics(
    doc: Mapping[str, Any],
    *,
    receipts: Optional[Mapping[str, Any]] = None,
    content_payloads: Optional[Mapping[str, Any]] = None,
    authoritative_artifacts: Optional[Mapping[str, tuple[str, str, Any]]] = None,
) -> list[str]:
    """Validate schema AND referential/lifecycle/enum/receipt invariants on a decision-ledger-1.0 JSON document."""
    errs, _ = assess_decision_ledger_verification(
        doc,
        receipts=receipts,
        content_payloads=content_payloads,
        authoritative_artifacts=authoritative_artifacts,
    )
    return errs


def validate_ceg_semantics(
    data: Any,
    *,
    receipts: dict[str, Any] | None = None,
    content_payloads: dict[str, Any] | None = None,
    authoritative_artifacts: Any = None,
    strict_provenance: bool = False,
    verified_execution_bindings: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Semantic, referential, and receipt-binding validator for Claim-Evidence Graphs."""
    if not isinstance(data, dict):
        raise ValueError("CEG must be a JSON object")
    ceg_root = data.get("ceg") if isinstance(data.get("ceg"), dict) else data
    raw_claims = ceg_root.get("claims")
    raw_edges = (
        ceg_root.get("support_edges")
        if ceg_root.get("support_edges") is not None
        else (ceg_root.get("edges") if ceg_root.get("edges") is not None else data.get("support_edges"))
    )
    raw_evidence = (
        ceg_root.get("evidence_anchors")
        if ceg_root.get("evidence_anchors") is not None
        else (
            ceg_root.get("evidence")
            if ceg_root.get("evidence") is not None
            else (
                data.get("evidence_anchors")
                if data.get("evidence_anchors") is not None
                else data.get("evidence")
            )
        )
    )
    raw_relations = ceg_root.get("claim_relations")

    claims_by_id: dict[str, dict[str, Any]] = {}
    semantic_errors = document_identifier_errors(data, "claim_evidence_graph")
    semantic_errors.extend(portable_text_errors(ceg_root, graph=True))
    if isinstance(raw_claims, dict):
        for cid, cobj in raw_claims.items():
            if not isinstance(cobj, dict):
                raise ValueError(f"Claim entry {cid!r} must be an object")
            cid_s = str(cid)
            if not cid_s:
                raise ValueError("Claim key must not be empty")
            if cid_s in claims_by_id:
                raise ValueError(f"Duplicate claim_id in CEG: {cid_s!r}")
            claims_by_id[cid_s] = cobj
    elif isinstance(raw_claims, list):
        for idx, cobj in enumerate(raw_claims):
            if not isinstance(cobj, dict):
                raise ValueError(f"claims[{idx}] must be an object")
            cid = str(cobj.get("id") or cobj.get("claim_id") or "")
            if not cid:
                raise ValueError(f"claims[{idx}] is missing 'id' / 'claim_id'")
            if cid in claims_by_id:
                raise ValueError(f"Duplicate claim_id in CEG: {cid!r}")
            claims_by_id[cid] = cobj
    else:
        raise ValueError("CEG must contain a 'claims' list or object")

    ext_receipts, dec_content = _supplied_payloads(receipts, content_payloads, semantic_errors)

    missing_receipt_subjects = {
        str(u.get("subject_id") or "")
        for u in (ceg_root.get("uncertainties") if isinstance(ceg_root.get("uncertainties"), list) else ())
        if isinstance(u, dict) and u.get("kind") == "missing_receipt"
    }

    def _lineage_usable(l_doc: dict[str, Any]) -> bool:
        return (
            l_doc.get("topology_status") == "valid_dag"
            and l_doc.get("verification_status") not in ("hash_mismatch", "missing_artifact", "missing_input", "broken_chain", "cycle_detected")
            and l_doc.get("content_verification") not in ("hash_mismatch", "missing_artifact")
        )

    _hex64_re = re.compile(r"^[0-9a-f]{64}\Z")
    known_content_keys: set[str] = set()

    def _record_lineage_ents_ceg(l_doc: dict[str, Any]) -> None:
        for ent_i in (l_doc.get("entities") or ()):
            if isinstance(ent_i, dict) and not identifier_error(ent_i.get("id"), "entity id"):
                known_content_keys.add(ent_i["id"])

    def _verify_one_ref(rref: Any, ctx: str, subject_id: str, authority) -> tuple[bool, bool]:
        if rref is None:
            return True, True
        ref_errs = validate_receipt_ref_dict(rref)
        if ref_errs:
            semantic_errors.append(f"{ctx} invalid receipt_ref: {ref_errs[0]}")
            return False, False
        rk = rref.get("kind")
        if rk == "lineage":
            rid = str(rref.get("receipt_id") or "")
            rdig = str(rref.get("receipt_digest") or "").lower()
            if rref.get("schema_version") != "lineage-receipt-1.0" or not rid or not _hex64_re.match(rdig):
                semantic_errors.append(f"{ctx} malformed lineage receipt_ref")
                return False, False
            if rref.get("claim_digest") is not None or rref.get("payload_sha256") is not None:
                semantic_errors.append(f"{ctx} lineage receipt_ref must not carry academic_evidence fields")
                return False, False
            if authority is not None:
                if rid not in authority:
                    return True, False  # A new external reference, not a verified receipt.
                db_kind, db_sha, db_pay = authority[rid]
                if db_kind == "_imported_placeholder" and isinstance(db_pay, Mapping):
                    imp_rd = db_pay.get("receipt_digest") or db_pay.get("manifest_sha256")
                    if isinstance(imp_rd, str) and imp_rd and imp_rd.lower() != rdig:
                        semantic_errors.append(f"{ctx} lineage receipt_digest mismatch vs imported placeholder {rid!r}")
                        return False, False
                    return True, False
                if db_kind == "lineage_receipt" and isinstance(db_pay, dict):
                    _record_lineage_ents_ceg(db_pay)
                    l_errs_db = validate_lineage_receipt_semantics(
                        db_pay, decoded_content=dec_content, strict_unknown_entities=False
                    )
                    if l_errs_db or str(db_pay.get("receipt_digest") or "").lower() != rdig:
                        semantic_errors.append(f"{ctx} lineage receipt verification failed vs DB lineage_receipt {rid!r}")
                        return False, False
                    if not _lineage_usable(db_pay):
                        semantic_errors.append(f"{ctx} lineage_receipt {rid!r} has failed status {db_pay.get('verification_status')!r}")
                        return False, False
                else:
                    known_content_keys.add(rid)
                    if str(db_sha).lower() != rdig:
                        semantic_errors.append(f"{ctx} lineage receipt_digest mismatch vs DB artifact {rid!r}")
                        return False, False
                    if dec_content is not None and rid in dec_content and sha256_hex(dec_content[rid]) != rdig:
                        semantic_errors.append(f"{ctx} content_payloads[{rid!r}] SHA-256 mismatch vs DB artifact")
                        return False, False
                return True, True
            if rid in ext_receipts:
                phys = ext_receipts[rid]
                if inline.get(rid, ("unknown",))[0] == "lineage_receipt":
                    _record_lineage_ents_ceg(phys)
                    l_errs = validate_lineage_receipt_semantics(
                        phys, decoded_content=dec_content, strict_unknown_entities=False
                    )
                    if l_errs or str(phys.get("receipt_digest") or "").lower() != rdig:
                        semantic_errors.append(f"{ctx} physical lineage receipt failed verification for {rid!r}")
                        return False, False
                    if not _lineage_usable(phys):
                        return True, False
                    return True, True
                if sha256_hex(canonical_json(phys)) == rdig:
                    known_content_keys.add(rid)
                    if dec_content is not None and rid in dec_content and sha256_hex(dec_content[rid]) != rdig:
                        semantic_errors.append(f"{ctx} content_payloads[{rid!r}] SHA-256 mismatch")
                        return False, False
                    return True, True
                semantic_errors.append(f"{ctx} physical artifact SHA-256 mismatch for {rid!r}")
                return False, False
            if receipts is not None and subject_id not in missing_receipt_subjects:
                semantic_errors.append(f"{ctx} lineage receipt_id {rid!r} missing from supplied receipts")
                return False, False
            return True, False
        if rk == "academic_evidence":
            cdig = str(rref.get("claim_digest") or "").lower()
            psha = str(rref.get("payload_sha256") or "").lower()
            if rref.get("schema_version") != "1.0" or not _hex64_re.match(cdig) or not _hex64_re.match(psha):
                semantic_errors.append(f"{ctx} malformed academic_evidence receipt_ref")
                return False, False
            if rref.get("receipt_id") is not None or rref.get("receipt_digest") is not None:
                semantic_errors.append(f"{ctx} academic_evidence receipt_ref must not carry lineage fields")
                return False, False
            if authority is not None:
                status = _academic_db_status(authority, cdig, psha, receipt_ref=True)
                if status == "conflict":
                    semantic_errors.append(f"{ctx} academic_evidence ({cdig[:12]}, {psha[:12]}) disagrees with authoritative DB")
                    return False, False
                return True, status == "physical"
            for cand in (ext_receipts.get(cdig), ext_receipts.get(psha), *ext_receipts.values()):
                if isinstance(cand, dict) and sha256_hex(canonical_json(cand)) == psha and not validate_academic_evidence_payload(cand):
                    if any(isinstance(ci, dict) and canonical_evidence_claim_digest(ci) == cdig for ci in cand["claims"]):
                        return True, True
            if cdig in ext_receipts or psha in ext_receipts:
                semantic_errors.append(f"{ctx} physical academic_evidence payload failed verification for {cdig[:12]}")
                return False, False
            if receipts is not None and subject_id not in missing_receipt_subjects:
                semantic_errors.append(f"{ctx} academic_evidence ({cdig[:12]}, {psha[:12]}) missing from supplied receipts")
                return False, False
            return True, False
        semantic_errors.append(f"{ctx} unsupported receipt_ref kind {rk!r}")
        return False, False

    def _verify_rref(rref: Any, ctx: str, subject_id: str = "") -> tuple[bool, bool]:
        ok, verified = _verify_one_ref(rref, ctx, subject_id, authoritative_artifacts)
        if rref is not None and receipts is not None and authoritative_artifacts is not None:
            inline_ok, inline_verified = _verify_one_ref(rref, ctx, subject_id, None)
            return ok and inline_ok, verified and inline_verified
        return ok, verified

    known_evidence_ids: set[str] | None = None
    anchor_verified_by_id: dict[str, bool] = {}
    anchor_art_id_by_id: dict[str, str] = {}
    anchor_exec_id_by_id: dict[str, str] = {}
    anchor_obj_by_id: dict[str, dict[str, Any]] = {}

    referenced_ev_ids_v: set[str] = set()
    if isinstance(raw_edges, dict):
        _pre_edge_iter: Any = raw_edges.values()
    elif isinstance(raw_edges, list):
        _pre_edge_iter = raw_edges
    else:
        _pre_edge_iter = ()
    for _pe in _pre_edge_iter:
        if isinstance(_pe, dict):
            _pe_id = str(_pe.get("evidence_id") or _pe.get("source_id") or _pe.get("source") or "")
            if _pe_id:
                referenced_ev_ids_v.add(_pe_id)

    def _resolve_anchor_effective_art_id(e_obj: dict[str, Any], anchor_id: str) -> tuple[str, bool]:
        return resolve_anchor_effective_artifact_id(e_obj, anchor_id, referenced_ev_ids_v)

    declarations = collect_artifact_declarations({**ceg_root, "evidence_anchors": raw_evidence, "support_edges": raw_edges}, graph=True)
    declaration_errors: list[str] = []
    inline = _inline_authority(declarations, ext_receipts, dec_content, known_content_keys, declaration_errors, authoritative_artifacts)
    _, conflicts = declarations.resolve(authoritative_artifacts, inline=inline)
    declaration_errors.extend(conflicts)
    semantic_errors.extend(declaration_errors)

    if isinstance(raw_evidence, dict):
        known_evidence_ids = set()
        for k, eobj in raw_evidence.items():
            ks = str(k)
            if not ks:
                semantic_errors.append("Empty evidence_anchor key")
            elif ks in known_evidence_ids:
                semantic_errors.append(f"Duplicate evidence_id in CEG: {ks!r}")
            else:
                known_evidence_ids.add(ks)
                _, c_ver = _verify_rref(eobj.get("receipt_ref") if isinstance(eobj, dict) else None, f"evidence_anchors[{ks!r}]", subject_id=ks)
                em_d = eobj.get("metadata") if isinstance(eobj, dict) and isinstance(eobj.get("metadata"), dict) else {}
                eff_aid_d, _ = _resolve_anchor_effective_art_id(eobj, ks) if isinstance(eobj, dict) else ("", False)
                anchor_art_id_by_id[ks] = eff_aid_d
                anchor_exec_id_by_id[ks] = str(em_d.get("execution_id") or "")
                anchor_verified_by_id[ks] = c_ver and not declaration_errors
                if isinstance(eobj, dict):
                    anchor_obj_by_id[ks] = eobj
    elif isinstance(raw_evidence, list):
        known_evidence_ids = set()
        for idx_e, e in enumerate(raw_evidence):
            if not isinstance(e, dict):
                semantic_errors.append(f"evidence_anchors[{idx_e}] must be an object")
                continue
            ks = str(e.get("id") or e.get("evidence_id") or "")
            if not ks:
                semantic_errors.append(f"evidence_anchors[{idx_e}] missing id")
            elif ks in known_evidence_ids:
                semantic_errors.append(f"Duplicate evidence_id in CEG: {ks!r}")
            else:
                known_evidence_ids.add(ks)
                _, c_ver = _verify_rref(e.get("receipt_ref"), f"evidence_anchors[{idx_e}]", subject_id=ks)
                em_l = e.get("metadata") if isinstance(e.get("metadata"), dict) else {}
                eff_aid_l, _ = _resolve_anchor_effective_art_id(e, ks)
                anchor_art_id_by_id[ks] = eff_aid_l
                anchor_exec_id_by_id[ks] = str(em_l.get("execution_id") or "")
                anchor_verified_by_id[ks] = c_ver and not declaration_errors
                anchor_obj_by_id[ks] = e

    pos_by_claim: dict[str, list[dict[str, Any]]] = {cid: [] for cid in claims_by_id}
    kernel_pos_by_claim: dict[str, int] = {cid: 0 for cid in claims_by_id}
    kernel_executed_support_edges = 0
    external_unverified_support_edges = 0
    neg_by_claim: dict[str, list[dict[str, Any]]] = {cid: [] for cid in claims_by_id}
    unresolved_by_claim: dict[str, int] = {cid: 0 for cid in claims_by_id}
    unverified_rref_by_claim: dict[str, int] = {cid: 0 for cid in claims_by_id}
    dangling_edges: list[dict[str, Any]] = []

    if raw_edges is not None:
        if isinstance(raw_edges, dict):
            edge_iter: list[Any] = list(raw_edges.values())
        elif isinstance(raw_edges, list):
            edge_iter = raw_edges
        else:
            raise ValueError("CEG edges / support_edges must be a list or object")
        for idx, edge in enumerate(edge_iter):
            if not isinstance(edge, dict):
                raise ValueError(f"edges[{idx}] must be an object")
            cid = str(edge.get("claim_id") or edge.get("target_claim_id") or edge.get("target") or "")
            ev_id = str(edge.get("evidence_id") or edge.get("source_id") or edge.get("source") or "")
            claim_missing = (not cid) or (cid not in claims_by_id)
            if claim_missing:
                dangling_edges.append({"edge_index": idx, "reason": "unknown_claim_id", "claim_id": cid or None})
                semantic_errors.append(f"dangling support edge[{idx}]: unknown claim_id {cid!r}")
            endpoint_problem = None
            if not ev_id:
                endpoint_problem = "missing_evidence_id"
            elif known_evidence_ids is None:
                endpoint_problem = "evidence_collection_missing"
            elif ev_id not in known_evidence_ids:
                endpoint_problem = "unknown_evidence_id"
            if endpoint_problem is not None:
                dangling_edges.append({
                    "edge_index": idx,
                    "reason": endpoint_problem,
                    "claim_id": cid or None,
                    "evidence_id": ev_id or None,
                })
                semantic_errors.append(f"dangling support edge[{idx}]: {endpoint_problem} {ev_id!r}")
                if not claim_missing:
                    unresolved_by_claim[cid] += 1
                continue
            if claim_missing:
                continue
            _, edge_rref_ver = _verify_rref(edge.get("receipt_ref"), f"support_edges[{idx}]", subject_id=str(edge.get("id") or cid))
            is_rref_verified = anchor_verified_by_id.get(ev_id, True) and edge_rref_ver
            status = str(
                edge.get("support_status")
                if edge.get("support_status") is not None
                else (edge.get("status") or edge.get("relation") or edge.get("polarity") or "")
            ).strip().lower()
            if status in ("supported", "supports", "support", "verified_by"):
                if is_rref_verified:
                    pos_by_claim[cid].append(edge)
                    em_edge = edge.get("metadata") if isinstance(edge.get("metadata"), dict) else {}
                    anc_obj = anchor_obj_by_id.get(ev_id, {})
                    anc_meta = anc_obj.get("metadata") if isinstance(anc_obj.get("metadata"), dict) else {}
                    anc_art_id = anchor_art_id_by_id.get(ev_id, "")
                    edge_art_override = str(em_edge.get("artifact_id") or "") if "artifact_id" in em_edge else ""
                    anc_eid = anchor_exec_id_by_id.get(ev_id, "")
                    edge_eid = str(em_edge.get("execution_id") or "")
                    is_auth_ke = False
                    if (
                        verified_execution_bindings is not None
                        and anc_art_id
                        and (not edge_art_override or edge_art_override == anc_art_id)
                        and anc_art_id in verified_execution_bindings
                    ):
                        vb = verified_execution_bindings[anc_art_id]
                        exp_eid = str(vb.get("execution_id") or "")
                        exp_sha = str(vb.get("artifact_sha256") or "").lower()
                        ib_cid = vb.get("ingest_bound_claim_id")
                        ib_stance = vb.get("ingest_bound_stance")
                        eid_ok = (
                            bool(exp_eid)
                            and bool(anc_eid or edge_eid)
                            and (not anc_eid or anc_eid == exp_eid)
                            and (not edge_eid or edge_eid == exp_eid)
                        )
                        digests_ok = True
                        for cand_sha in (
                            anc_obj.get("content_sha256"),
                            anc_meta.get("artifact_sha256"),
                            em_edge.get("artifact_sha256"),
                            (anc_obj.get("receipt_ref") or {}).get("receipt_digest") if isinstance(anc_obj.get("receipt_ref"), dict) else None,
                            (anc_obj.get("receipt_ref") or {}).get("payload_sha256") if isinstance(anc_obj.get("receipt_ref"), dict) else None,
                            (edge.get("receipt_ref") or {}).get("receipt_digest") if isinstance(edge.get("receipt_ref"), dict) else None,
                            (edge.get("receipt_ref") or {}).get("payload_sha256") if isinstance(edge.get("receipt_ref"), dict) else None,
                        ):
                            if cand_sha is not None and (not exp_sha or str(cand_sha).lower() != exp_sha):
                                digests_ok = False
                                break
                        for rref_chk in (anc_obj.get("receipt_ref"), edge.get("receipt_ref")):
                            if isinstance(rref_chk, dict) and rref_chk.get("receipt_id") is not None:
                                if str(rref_chk["receipt_id"]) != anc_art_id:
                                    digests_ok = False
                                    break
                        ingest_ok = (ib_stance in (None, "supports")) and (ib_cid in (None, cid))
                        if eid_ok and digests_ok and ingest_ok:
                            is_auth_ke = True
                    if is_auth_ke:
                        kernel_executed_support_edges += 1
                        kernel_pos_by_claim[cid] += 1
                    else:
                        external_unverified_support_edges += 1
                else:
                    unverified_rref_by_claim[cid] += 1
                    external_unverified_support_edges += 1
            elif status in ("contradicted", "contradicts", "refuted", "refutes"):
                neg_by_claim[cid].append(edge)
            else:
                unresolved_by_claim[cid] += 1

    dep_adj: dict[str, set[str]] = {}
    contra_claim_ids: set[str] = set()
    rel_iter: list[Any] | None = (
        list(raw_relations.values())
        if isinstance(raw_relations, dict)
        else (raw_relations if isinstance(raw_relations, list) else None)
    )
    if rel_iter is not None:
        seen_relations = set()
        for idx_r, rel in enumerate(rel_iter):
            if not isinstance(rel, dict):
                semantic_errors.append(f"claim_relations[{idx_r}] must be an object")
                continue
            sc = str(rel.get("source_claim_id") or rel.get("src_claim_id") or "")
            tc = str(rel.get("target_claim_id") or rel.get("dst_claim_id") or "")
            rtype = normalized_claim_relation(rel)
            key = (sc, tc, rtype)
            if key in seen_relations:
                semantic_errors.append(f"Duplicate claim_relations key {key!r} at claim_relations[{idx_r}]")
            seen_relations.add(key)
            if not sc or sc not in claims_by_id:
                semantic_errors.append(f"dangling claim_relations[{idx_r}]: unknown source_claim_id {sc!r}")
            if not tc or tc not in claims_by_id:
                semantic_errors.append(f"dangling claim_relations[{idx_r}]: unknown target_claim_id {tc!r}")
            if sc and sc == tc:
                semantic_errors.append(f"claim_relations[{idx_r}]: self-loop {rtype} on {sc!r}")
            elif sc in claims_by_id and tc in claims_by_id:
                if rtype in ("depends_on", "entails", "refines"):
                    dep_adj.setdefault(sc, set()).add(tc)
                elif rtype == "contradicts":
                    contra_claim_ids.add(sc)
                    contra_claim_ids.add(tc)
            ev_refs = rel.get("evidence_refs")
            if isinstance(ev_refs, list) and known_evidence_ids is not None:
                for er in ev_refs:
                    ers = str(er)
                    if not ers or ers not in known_evidence_ids:
                        semantic_errors.append(f"dangling claim_relations[{idx_r}] evidence_ref: {ers!r}")

    uncert_conflict_ids: set[str] = set()
    uncert_unverifiable_ids: set[str] = set()
    raw_uncerts = ceg_root.get("uncertainties")
    semantic_errors.extend(_duplicate_keys(raw_uncerts, "uncertainties", "item_id"))
    if isinstance(raw_uncerts, list):
        for idx_u, u in enumerate(raw_uncerts):
            if isinstance(u, dict):
                sid = str(u.get("subject_id") or "")
                uk = str(u.get("kind") or "").strip()
                if sid:
                    if uk == "unresolved_contradiction":
                        uncert_conflict_ids.add(sid)
                    elif uk in ("unverifiable_claim", "missing_receipt", "ambiguous_locator", "generic_uncertainty"):
                        uncert_unverifiable_ids.add(sid)

    color: dict[str, int] = {}
    for start_c in sorted(dep_adj):
        if color.get(start_c, 0) != 0:
            continue
        stack_c: list[tuple[str, list[str], int]] = [(start_c, sorted(dep_adj.get(start_c, ())), 0)]
        color[start_c] = 1
        while stack_c:
            cur_c, nbrs, idx_n = stack_c[-1]
            if idx_n >= len(nbrs):
                color[cur_c] = 2
                stack_c.pop()
                continue
            stack_c[-1] = (cur_c, nbrs, idx_n + 1)
            nxt_c = nbrs[idx_n]
            st_c = color.get(nxt_c, 0)
            if st_c == 1:
                semantic_errors.append(f"claim_relations cycle detected involving {cur_c!r} -> {nxt_c!r}")
                break
            if st_c == 0:
                color[nxt_c] = 1
                stack_c.append((nxt_c, sorted(dep_adj.get(nxt_c, ())), 0))

    for cid, cobj in claims_by_id.items():
        raw_text = cobj.get("text") if cobj.get("text") is not None else cobj.get("statement")
        if not isinstance(raw_text, str) or "\0" in raw_text or not sqlite_text_length(nfc_compact(raw_text)):
            semantic_errors.append(f"claim {cid!r} text must contain storable non-whitespace text without NUL")

    if ceg_root.get("protocol") == "claim-evidence-graph-1.0":
        for cid, cobj in claims_by_id.items():
            raw_t = str(cobj.get("text") or "")
            exp_nt = nfc_compact(raw_t)
            if "normalized_text" in cobj and cobj.get("normalized_text") != exp_nt:
                semantic_errors.append(f"claim {cid!r} normalized_text disagrees with text")
            exp_cd_v3 = sha256_hex(exp_nt)
            exp_cd_v2 = sha256_hex(
                canonical_json(
                    {
                        "claim_type": cobj.get("claim_type", "empirical_finding"),
                        "locator": cobj.get("locator") or "",
                        "target_work_id": cobj.get("target_work_id") or "",
                        "text": exp_nt,
                    }
                )
            )
            if "claim_digest" in cobj and cobj.get("claim_digest") not in (exp_cd_v3, exp_cd_v2):
                semantic_errors.append(f"claim {cid!r} claim_digest mismatch (expected {exp_cd_v3})")
        if "graph_digest" in ceg_root:
            body_for_digest = {
                "protocol": "claim-evidence-graph-1.0",
                "claims": ceg_root.get("claims"),
                "evidence_anchors": ceg_root.get("evidence_anchors"),
                "support_edges": ceg_root.get("support_edges"),
                "claim_relations": ceg_root.get("claim_relations"),
                "uncertainties": ceg_root.get("uncertainties"),
            }
            exp_gd_v3 = sha256_hex(canonical_json(body_for_digest))
            exp_gd_v2 = sha256_hex(canonical_json(dict(body_for_digest, graph_id=ceg_root.get("graph_id"))))
            act_gd = ceg_root.get("graph_digest")
            if act_gd not in (exp_gd_v3, exp_gd_v2):
                semantic_errors.append(f"graph_digest mismatch (expected {exp_gd_v3}, got {act_gd!r})")
            gid_s = str(ceg_root.get("graph_id") or "")
            if act_gd == exp_gd_v3 and gid_s != f"ceg-{exp_gd_v3[:16]}":
                semantic_errors.append(f"graph_id {gid_s!r} disagrees with graph_digest prefix ceg-{exp_gd_v3[:16]}")
            elif act_gd == exp_gd_v2 and not is_portable_id(ceg_root.get("graph_id")):
                semantic_errors.append("graph_id must be a non-empty, unpadded legacy identifier")

    if dec_content and (authoritative_artifacts is not None or receipts is not None):
        unknown_cp = sorted(set(dec_content) - known_content_keys)
        if unknown_cp:
            semantic_errors.append(f"content_payloads references unknown entity/artifact IDs: {unknown_cp!r}")

    if not semantic_errors and isinstance(authoritative_artifacts, Mapping) and _CEG_SNAPSHOT_KEY in authoritative_artifacts:
        semantic_errors.extend(ceg_merge_errors(ceg_root, authoritative_artifacts[_CEG_SNAPSHOT_KEY][2]))

    unverified_support_claim_ids = sorted(
        cid
        for cid in claims_by_id
        if (len(pos_by_claim.get(cid, ())) + unverified_rref_by_claim.get(cid, 0)) > 0
        and kernel_pos_by_claim.get(cid, 0) == 0
    )
    if strict_provenance:
        if verified_execution_bindings is None:
            semantic_errors.append(
                "strict_provenance failed: an authoritative SQLite database (--db / db_path) is required to cryptographically authenticate kernel_executed bindings; inline JSON metadata cannot self-authenticate"
            )
        elif unverified_support_claim_ids:
            semantic_errors.append(
                f"strict_provenance failed: claims supported solely by caller-asserted external_unverified evidence: {unverified_support_claim_ids!r}"
            )

    has_graph_errors = bool(semantic_errors)
    anchors: list[dict[str, Any]] = []
    for cid, cobj in claims_by_id.items():
        raw_txt = str(cobj.get("text") or cobj.get("statement") or "").strip()
        norm_txt = " ".join(raw_txt.split()).rstrip(".").strip()
        meta_c = cobj.get("metadata") if isinstance(cobj.get("metadata"), dict) else {}
        c_status = str(cobj.get("support_status") or cobj.get("status") or meta_c.get("status") or "").strip().lower()
        pos_cnt = len(pos_by_claim.get(cid, ()))
        neg_cnt = len(neg_by_claim.get(cid, ()))
        unres_cnt = unresolved_by_claim.get(cid, 0)
        if has_graph_errors:
            anchor_status = "invalid_graph"
        elif (
            neg_cnt > 0
            or cid in contra_claim_ids
            or cid in uncert_conflict_ids
            or c_status in ("conflicted", "contested", "contradicted", "refuted")
        ):
            anchor_status = "conflicted"
        elif (
            pos_cnt > 0
            and norm_txt
            and unres_cnt == 0
            and cid not in uncert_unverifiable_ids
            and c_status not in ("unverifiable", "unresolved", "out_of_scope")
        ):
            anchor_status = "eligible"
        else:
            anchor_status = "unsupported"
        anchors.append({
            "claim_id": cid,
            "anchor_comment": f"% ark:claim={cid}",
            "anchor_status": anchor_status,
            "claim_status": c_status or "unknown",
            "normalized_text": norm_txt,
            "support_edge_count": pos_cnt,
            "contradiction_edge_count": neg_cnt,
            "unresolved_edge_count": unres_cnt,
        })

    return {
        "total_claims": len(anchors),
        "eligible_count": sum(1 for a in anchors if a["anchor_status"] == "eligible"),
        "conflicted_count": sum(1 for a in anchors if a["anchor_status"] == "conflicted"),
        "unsupported_count": sum(1 for a in anchors if a["anchor_status"] == "unsupported"),
        "dangling_edges": dangling_edges,
        "semantic_errors": semantic_errors,
        "provenance_summary": {
            "kernel_executed_support_edges": kernel_executed_support_edges,
            "external_unverified_support_edges": external_unverified_support_edges,
            "unverified_support_claim_ids": unverified_support_claim_ids,
        },
        "anchors": anchors,
    }
