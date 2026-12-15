"""Domain tool handlers, inline state/binding validators, and dispatch table for ARK MCP server."""
from __future__ import annotations

import collections
import collections.abc
from dataclasses import asdict
import datetime as dt
import json
from typing import Any, Mapping, Optional

from ._mcp_catalog import TOOL_ALIASES
from ._mcp_quant_handlers import QUANT_TOOL_HANDLERS
from ._stdlib import canonical_json, document_identifier_errors, identifier_error, normalize_identifier, require_identifier, safe_path, sha256_hex, thaw, validate_schema
import sys
from .state_db import ALLOWED_ARTIFACT_KINDS, ResearchStateDB


def _default_srv() -> Any:
    return sys.modules.get("academic_research_kernel.mcp_server") or sys.modules.get("__main__")


_ALLOWED_INLINE_STATE_KEYS: frozenset[str] = frozenset({
    "ceg",
    "ledger",
    "objects",
    "artifacts",
    "receipts",
    "uncertainties",
    "schema_version",
    "state_digest",
})
_ALLOWED_BINDING_KEYS: frozenset[str] = frozenset({
    "claim_id",
    "artifact_id",
})
_UNSUPPORTED_BINDING_HINTS: dict[str, str] = {
    "decision_id": "use 'decision_record' or 'decision_transition' (CLI 'ledger --action record-decision') to bind decision outcomes",
    "evidence_id": "use 'claim_evidence_add' to attach explicit evidence anchors",
    "work_id": "use 'research_object_resolve' or 'research_state_ingest' to register canonical works",
}


def _resolve_bound_claim_stance(kind: str, payload: Any, bound_claim_id: Optional[str]) -> Optional[str]:
    if bound_claim_id is None:
        return None
    if isinstance(payload, Mapping):
        if kind == "quantitative_audit":
            raw_items = payload.get("assertions") if "assertions" in payload else [payload]
            if not isinstance(raw_items, list) or not raw_items:
                raise ValueError("quantitative_audit assertions must be a non-empty array")
            verdicts: list[str] = []
            for idx, x in enumerate(raw_items):
                if not isinstance(x, Mapping):
                    raise ValueError(f"quantitative_audit assertion[{idx}] must be a JSON object")
                cid_raw = x.get("claim_id")
                if cid_raw is not None:
                    if not isinstance(cid_raw, str) or not cid_raw.strip() or cid_raw != cid_raw.strip():
                        raise ValueError(
                            f"quantitative_audit assertion[{idx}].claim_id must be a non-empty, unpadded string or null"
                        )
                    if cid_raw != bound_claim_id:
                        raise ValueError(
                            f"Bound claim_id mismatch: bindings.claim_id={bound_claim_id!r} cannot bind "
                            f"assertion[{idx}] targeting claim_id={cid_raw!r} (omit bindings.claim_id for multi-claim storage)"
                        )
                disc = x.get("discrepancy_detected") if type(x.get("discrepancy_detected")) is bool else None
                cons = x.get("consistent") if type(x.get("consistent")) is bool else None
                if disc is not None and cons is not None and disc == cons:
                    raise ValueError(
                        f"quantitative_audit assertion[{idx}] has contradictory discrepancy_detected={disc} and consistent={cons}"
                    )
                if disc is True or cons is False:
                    verdicts.append("contradicts")
                elif disc is False or cons is True:
                    verdicts.append("supports")
                else:
                    verdicts.append("qualifies")
            if "contradicts" in verdicts:
                return "contradicts"
            if verdicts and all(v == "supports" for v in verdicts):
                return "supports"
            return "qualifies"
        if kind == "evidence_receipt":
            claims = payload.get("claims")
            if isinstance(claims, list) and claims:
                for idx, x in enumerate(claims):
                    if isinstance(x, Mapping):
                        ec_id = x.get("claim_id") if x.get("claim_id") is not None else x.get("id")
                        if ec_id is not None and str(ec_id) != bound_claim_id:
                            raise ValueError(
                                f"Bound claim_id mismatch: bindings.claim_id={bound_claim_id!r} cannot bind "
                                f"evidence_receipt claims[{idx}] targeting {ec_id!r}"
                            )
                statuses = {str(x.get("support_status")) for x in claims if isinstance(x, Mapping)}
                if "contradicted" in statuses:
                    return "contradicts"
                if statuses == {"supported"}:
                    return "supports"
    return "qualifies"


def _validate_receipt_registry_map(reg: Any, *, label: str = "receipts", dec_content: Optional[Mapping[str, bytes]] = None) -> None:
    from .state_db import validate_academic_evidence_payload, validate_lineage_receipt_semantics

    if not isinstance(reg, Mapping):
        raise ValueError(f"{label} must be a JSON object")
    for rk, rv in reg.items():
        if identifier_error(rk, f"{label} key") or not isinstance(rv, Mapping) or not rv:
            raise ValueError(f"{label}[{rk!r}] must map a non-empty key to a non-empty receipt object")
        if rv.get("protocol") == "lineage-receipt-1.0":
            l_errs = validate_lineage_receipt_semantics(rv, decoded_content=dec_content, strict_unknown_entities=False)
            if l_errs:
                raise ValueError(f"Invalid lineage receipt in {label}[{rk!r}]: {l_errs[0]}")
        elif rv.get("schema_version") == "1.0" or "claims" in rv:
            ae_errs = validate_academic_evidence_payload(rv)
            if ae_errs:
                raise ValueError(f"Invalid academic_evidence receipt in {label}[{rk!r}]: {ae_errs[0]}")


def _validate_mcp_state_and_bindings(
    args: Mapping[str, Any],
    *,
    allow_inline_state: bool,
    srv: Any = None,
) -> tuple[Optional[str], Optional[str]]:
    from .state_db import decode_content_payloads_map

    dec_cp = decode_content_payloads_map(args["content_payloads"]) if args.get("content_payloads") is not None else None
    if args.get("receipts") is not None:
        _validate_receipt_registry_map(args["receipts"], label="receipts", dec_content=dec_cp)

    state = args.get("state")
    if state is not None:
        if not allow_inline_state:
            raise ValueError(
                "Inline 'state' snapshot mutation is not supported in v3.0 SQLite mode; "
                "use 'db_path' (or dry_run=True / research_artifact_validate)"
            )
        if not isinstance(state, Mapping):
            raise ValueError("'state' must be a JSON object")
        extra_sk = set(state.keys()) - _ALLOWED_INLINE_STATE_KEYS
        if extra_sk:
            raise ValueError(f"Unsupported 'state' fields: {sorted(extra_sk)!r}")
        if state.get("receipts") is not None:
            _validate_receipt_registry_map(state["receipts"], label="state.receipts", dec_content=dec_cp)
        eff_receipts = args.get("receipts") if args.get("receipts") is not None else state.get("receipts")
        if state.get("ceg") is not None:
            from .state_db import validate_ceg_semantics

            ceg_plain = thaw(state["ceg"])
            c_errs = list(validate_schema(ceg_plain, "claim-evidence-graph.schema.json"))
            if c_errs:
                raise ValueError(f"Invalid state.ceg schema: {c_errs[0]}")
            c_sem = validate_ceg_semantics(
                ceg_plain,
                receipts=thaw(eff_receipts) if eff_receipts is not None else None,
                content_payloads=args.get("content_payloads"),
            )
            if c_sem.get("semantic_errors"):
                sem_e = c_sem["semantic_errors"][0]
                raise ValueError(f"Invalid state.ceg semantics: {sem_e}")
        if state.get("ledger") is not None:
            from .state_db import validate_decision_ledger_semantics

            led_plain = thaw(state["ledger"])
            l_errs = list(validate_schema(led_plain, "decision-ledger.schema.json"))
            if not l_errs:
                l_errs = validate_decision_ledger_semantics(
                    led_plain,
                    receipts=eff_receipts,
                    content_payloads=args.get("content_payloads"),
                )
            if l_errs:
                raise ValueError(f"Invalid state.ledger: {l_errs[0]}")
        if state.get("uncertainties") is not None:
            uncs = state["uncertainties"]
            if not isinstance(uncs, list):
                raise ValueError("state.uncertainties must be a JSON array")
            for idx_u, u_item in enumerate(uncs):
                if (
                    not isinstance(u_item, Mapping)
                    or not all(isinstance(u_item.get(fk), str) and u_item[fk].strip() for fk in ("item_id", "subject_id", "kind", "reason"))
                    or type(u_item.get("needs_human")) is not bool
                ):
                    raise ValueError(f"Invalid state.uncertainties[{idx_u}] entry")
        if state.get("objects") is not None:
            objs = state["objects"]
            if not isinstance(objs, Mapping):
                raise ValueError("state.objects must be a JSON object")
            for ok_id, ov in objs.items():
                if (
                    not isinstance(ok_id, str)
                    or not ok_id.strip()
                    or not isinstance(ov, Mapping)
                    or ov.get("work_id") != ok_id
                    or not isinstance(ov.get("title"), str)
                    or not ov["title"].strip()
                ):
                    raise ValueError(f"Invalid state.objects[{ok_id!r}] canonical work entry")
        if state.get("artifacts") is not None:
            arts = state["artifacts"]
            if not isinstance(arts, Mapping):
                raise ValueError("state.artifacts must be a JSON object")
            for ak_id, av in arts.items():
                if not isinstance(ak_id, str) or not ak_id.strip() or not isinstance(av, Mapping):
                    raise ValueError(f"Invalid state.artifacts[{ak_id!r}] entry")
                a_kind = av.get("kind")
                a_pay = av.get("payload")
                if not isinstance(a_kind, str) or a_kind not in ALLOWED_ARTIFACT_KINDS or not isinstance(a_pay, Mapping):
                    raise ValueError(f"state.artifacts[{ak_id!r}] requires valid 'kind' and 'payload' object")
                ResearchStateDB._validate_artifact_semantics(
                    ak_id,
                    a_kind,
                    a_pay,
                    receipts=eff_receipts,
                    content_payloads=args.get("content_payloads"),
                )

    bindings = args.get("bindings")
    if bindings is None:
        return None, None
    if not isinstance(bindings, Mapping):
        raise ValueError("'bindings' must be a JSON object")
    extra_bk = set(bindings.keys()) - _ALLOWED_BINDING_KEYS
    if extra_bk:
        hints = [f"{k!r}: {_UNSUPPORTED_BINDING_HINTS[k]}" for k in sorted(extra_bk) if k in _UNSUPPORTED_BINDING_HINTS]
        suffix = f" ({'; '.join(hints)})" if hints else ""
        raise ValueError(
            f"Unsupported 'bindings' fields: {sorted(extra_bk)!r}; only ['artifact_id', 'claim_id'] are applied by artifact ingestion{suffix}"
        )
    norm_b: dict[str, str] = {}
    for bk, bv in bindings.items():
        if not isinstance(bv, str) or not bv.strip() or bv != bv.strip():
            raise ValueError(f"bindings[{bk!r}] must be a non-empty, unpadded string")
        norm_b[str(bk)] = bv
    if not norm_b:
        return None, None

    claim_ids: set[str] = set()
    artifact_ids: set[str] = set()
    if state is not None:
        ceg_obj = state.get("ceg")
        if isinstance(ceg_obj, Mapping):
            claim_ids = {str(c["id"]) for c in (ceg_obj.get("claims") or ()) if isinstance(c, Mapping) and c.get("id")}
        if isinstance(state.get("artifacts"), Mapping):
            artifact_ids = {str(k) for k in state["artifacts"].keys()}
    else:
        def _collect_from_db(db: ResearchStateDB) -> None:
            nonlocal claim_ids, artifact_ids
            ceg_d = db.export_ceg_dict()
            claim_ids = {str(c["id"]) for c in (ceg_d.get("claims") or ())}
            auth_map = db.extract_authoritative_artifacts()
            artifact_ids = {aid for aid, (kind, _, _) in auth_map.items()
                            if kind in ALLOWED_ARTIFACT_KINDS or kind == "_imported_placeholder"}

        active_srv = srv if srv is not None else _default_srv()
        raw_db = args.get("db_path")
        if raw_db is None or str(raw_db).strip() in ("", ":memory:"):
            _collect_from_db(active_srv.get_session_db())
        else:
            root = active_srv.authorized_workspace_root()
            resolved = safe_path(str(raw_db), root=root)
            if resolved.is_file():
                with ResearchStateDB(str(raw_db), readonly=True, root=root) as db_ro:
                    _collect_from_db(db_ro)

    lookup = {
        "claim_id": claim_ids,
        "artifact_id": artifact_ids,
    }
    for bk, bv in norm_b.items():
        if bv not in lookup[bk]:
            raise ValueError(f"Dangling binding: {bk} {bv!r} not found in target state")
    return norm_b.get("claim_id"), norm_b.get("artifact_id")



def _redact_blind_scan_report(rep: Mapping[str, Any]) -> dict[str, Any]:
    def _redact_list(items: Any, default_kind: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if isinstance(items, list):
            for idx, item in enumerate(items, 1):
                if not isinstance(item, dict):
                    continue
                pub: dict[str, Any] = {
                    "finding_id": idx,
                    "kind": str(item.get("kind") or default_kind),
                    "severity": str(item.get("severity") or ("warning" if default_kind == "warning" else "error")),
                    "matched": "[REDACTED]",
                }
                line_val = item.get("line")
                if type(line_val) is int and line_val >= 0:
                    pub["line"] = line_val
                out.append(pub)
        return out

    public_findings = _redact_list(rep.get("findings"), "leak")
    public_warnings = _redact_list(rep.get("warnings"), "warning")
    unsupported = rep.get("unsupported_files") or []
    skipped = rep.get("skipped_symlinks") or []
    return {
        "status": str(rep.get("status") or "incomplete"),
        "files_scanned": int(rep.get("files_scanned", 0)),
        "unsupported_file_count": len(unsupported) if isinstance(unsupported, list) else 0,
        "skipped_symlink_count": len(skipped) if isinstance(skipped, list) else 0,
        "leak_count": len(public_findings),
        "warning_count": len(public_warnings),
        "findings": public_findings,
        "warnings": public_warnings,
    }


def _trace_inline_lineage_graph(graph: Mapping[str, Any], target_id: str) -> dict[str, Any]:
    tid = require_identifier(target_id, "target_entity_id")
    if errors := document_identifier_errors(graph, "inline_lineage"):
        raise ValueError("; ".join(errors[:5]))
    raw_entities = graph.get("entities")
    raw_activities = graph.get("activities")
    declared_entities: set[str] | None = None
    declared_activities: set[str] = set()
    has_verified_hashes = False

    if isinstance(raw_entities, Mapping):
        declared_entities = {str(k) for k in raw_entities.keys() if str(k)}
    elif isinstance(raw_entities, list):
        declared_entities = set()
        for ent in raw_entities:
            if isinstance(ent, Mapping):
                eid = str(ent.get("id") or ent.get("entity_id") or ent.get("artifact_id") or "")
                if eid:
                    declared_entities.add(eid)
    if isinstance(raw_activities, Mapping):
        declared_activities = {str(k) for k in raw_activities.keys() if str(k)}
    elif isinstance(raw_activities, list):
        for act in raw_activities:
            if isinstance(act, Mapping):
                aid = str(act.get("id") or act.get("activity_id") or "")
                if aid:
                    declared_activities.add(aid)

    edges = graph.get("derivations") if graph.get("derivations") is not None else graph.get("edges")
    if edges is None:
        edges = []
    if not isinstance(edges, list):
        raise ValueError("lineage_graph edges/derivations must be a list")

    parents_by_child: dict[str, set[str]] = {}
    edge_nodes: set[str] = set()
    broken_refs: list[str] = []
    known_declared = (declared_entities | declared_activities) if declared_entities is not None else None

    for idx, e in enumerate(edges):
        if not isinstance(e, Mapping):
            raise ValueError(f"lineage_graph edge[{idx}] must be an object")
        etype = str(e.get("type") or e.get("relation") or "").strip().lower()
        if "child_id" in e or "parent_id" in e:
            c = str(e.get("child_id") or "")
            p = str(e.get("parent_id") or "")
        elif "source_id" in e and "target_id" in e:
            src = str(e.get("source_id") or "")
            tgt = str(e.get("target_id") or "")
            if etype in ("generated", "produces", "produced"):
                # activity -> generated entity: target depends on source
                c, p = tgt, src
            elif etype in ("derived_from", "used", "extracted_from", "recomputed_from", "verified_by", ""):
                # W3C PROV: derived/activity (source_id) -> upstream entity (target_id)
                c, p = src, tgt
            else:
                raise ValueError(f"Unsupported inline lineage edge type: {etype!r}")
        elif "derived_id" in e or "entity_id" in e:
            c = str(e.get("derived_id") or e.get("entity_id") or "")
            p = str(e.get("source_id") or e.get("used_id") or "")
        else:
            raise ValueError(f"Unrecognized inline lineage edge format at index {idx}")

        if not c or not p:
            broken_refs.append(f"edge[{idx}] has empty endpoint")
            continue
        edge_nodes.add(c)
        edge_nodes.add(p)
        if known_declared is not None and (c not in known_declared or p not in known_declared):
            broken_refs.append(f"edge[{idx}] references undeclared node ({c!r} -> {p!r})")
        parents_by_child.setdefault(c, set()).add(p)
        act_id = str(e.get("activity_id") or "")
        if act_id:
            edge_nodes.add(act_id)
            if known_declared is not None and act_id not in known_declared:
                broken_refs.append(f"edge[{idx}] references undeclared activity {act_id!r}")

    universe = known_declared if known_declared is not None else edge_nodes
    if tid not in universe:
        return {
            "artifact_id": tid,
            "target_id": tid,
            "ancestors": [],
            "root_ancestors": [],
            "chain_length": 0,
            "verification_status": "missing_input",
            "topology_status": "missing_input",
            "content_verification": "unchecked",
            "error_detail": f"Target {tid!r} not found in provenance graph",
        }

    # Explicit iterative DFS stack (avoids Python RecursionError on 1,000+ node chains)
    visited: set[str] = set()
    state: dict[str, int] = {tid: 1}  # 1 = active on stack, 2 = finished
    dfs_stack: list[tuple[str, list[str], int]] = [(tid, sorted(parents_by_child.get(tid, ())), 0)]
    has_cycle = False
    while dfs_stack:
        cur_n, ups, idx_u = dfs_stack[-1]
        if idx_u >= len(ups):
            state[cur_n] = 2
            dfs_stack.pop()
            continue
        dfs_stack[-1] = (cur_n, ups, idx_u + 1)
        up = ups[idx_u]
        up_state = state.get(up, 0)
        if up_state == 1:
            has_cycle = True
            break
        visited.add(up)
        if up_state == 0:
            state[up] = 1
            dfs_stack.append((up, sorted(parents_by_child.get(up, ())), 0))

    if has_cycle:
        return {
            "artifact_id": tid,
            "target_id": tid,
            "ancestors": sorted(visited),
            "root_ancestors": [],
            "chain_length": 0,
            "verification_status": "cycle_detected",
            "topology_status": "cycle_detected",
            "content_verification": "unchecked",
            "error_detail": f"Cycle detected in lineage closure of {tid!r}",
        }

    if broken_refs:
        return {
            "artifact_id": tid,
            "target_id": tid,
            "ancestors": sorted(visited),
            "root_ancestors": [],
            "chain_length": 0,
            "verification_status": "broken_chain",
            "topology_status": "broken_chain",
            "content_verification": "unchecked",
            "error_detail": "; ".join(broken_refs),
        }

    # Root ancestors = upstream entities with no further transitive upstream entity (traversing through activities)
    entity_filter = declared_entities if declared_entities is not None else (universe - declared_activities)

    def _has_upstream_entity(ent_node: str) -> bool:
        seen_a: set[str] = set()
        q_a = list(parents_by_child.get(ent_node, ()))
        while q_a:
            cand_u = q_a.pop()
            if cand_u in seen_a:
                continue
            seen_a.add(cand_u)
            if cand_u in entity_filter and cand_u != ent_node:
                return True
            q_a.extend(parents_by_child.get(cand_u, ()))
        return False

    roots = sorted(n for n in visited if n in entity_filter and not _has_upstream_entity(n))
    if not roots and tid in entity_filter and not _has_upstream_entity(tid):
        roots = [tid]

    v_status = "intact" if has_verified_hashes else "unchecked"
    return {
        "artifact_id": tid,
        "target_id": tid,
        "ancestors": sorted(visited),
        "root_ancestors": roots,
        "chain_length": len(visited) + 1,
        "verification_status": v_status,
        "topology_status": "valid_dag",
        "content_verification": v_status,
    }



def _tool_research_state_ingest(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    return srv._with_db(
        a,
        lambda db: {
            "receipts": db.batch_ingest(a["items"], atomic=a.get("atomic", True)),
            "state_digest": db.snapshot_digest(),
        },
    )


def _tool_research_artifact_ingest(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    is_dry = bool(a.get("dry_run", False))
    req_exec = bool(a.get("require_kernel_execution", False))
    exec_id_raw = a.get("execution_id")
    if req_exec and not exec_id_raw:
        raise ValueError(
            "research_artifact_ingest with require_kernel_execution=True requires a valid kernel 'execution_id'"
        )
    exec_rec: Optional[dict[str, Any]] = None
    if exec_id_raw is not None:
        exec_rec = srv._lookup_kernel_execution(a, str(exec_id_raw))

    bound_cid, bound_aid = _validate_mcp_state_and_bindings(a, allow_inline_state=is_dry, srv=srv)
    parents = [require_identifier(parent, "parent_id") for parent in (a.get("parents") or ())]
    if "envelope" in a and a["envelope"] is not None:
        if any(k in a and a[k] is not None for k in ("payload", "artifact_id", "kind")):
            raise ValueError("Cannot mix 'envelope' with top-level 'payload', 'artifact_id', or 'kind'")
        env = a["envelope"]
        if not isinstance(env, Mapping):
            raise ValueError("envelope must be a JSON object")
        env_errs = validate_schema(env, "research-artifact-envelope.schema.json")
        if env_errs:
            raise ValueError(f"Invalid artifact envelope: {'; '.join(env_errs[:5])}")
        env_id = str(env["artifact_id"])
        env_kind = str(env["artifact_kind"])
        env_sha = str(env["payload_sha256"]).lower()
        env_pay = env["payload"]
        if exec_rec is not None:
            _, _ = srv._resolve_executed_artifact_payload(env_kind, exec_rec, env_pay)
        comp_sha = sha256_hex(canonical_json(env_pay))
        if comp_sha != env_sha or env_id != f"art-{comp_sha[:32]}":
            raise ValueError("Artifact envelope payload_sha256 or artifact_id mismatch")
        auth_dry = srv._optional_auth_artifacts(a, allow_missing_file=True)
        ResearchStateDB._validate_artifact_semantics(
            env_id,
            env_kind,
            env_pay,
            env_sha,
            authoritative_artifacts=auth_dry,
            receipts=a.get("receipts"),
            content_payloads=a.get("content_payloads"),
        )
        bound_stance_env = _resolve_bound_claim_stance(env_kind, env_pay, bound_cid)
        if is_dry:
            return {
                "valid": True,
                "dry_run": True,
                "status": "validated_dry_run",
                "artifact_id": env_id,
                "artifact_kind": env_kind,
                "payload_sha256": comp_sha,
            }
        parents_env = parents
        if bound_aid and bound_aid not in parents_env and bound_aid != env_id:
            parents_env.append(bound_aid)
        item = {
            "artifact_id": env_id,
            "kind": env_kind,
            "payload": env_pay,
            "payload_sha256": env_sha,
            "parents": parents_env,
            "relation": a.get("relation", "derived_from"),
            "receipts": a.get("receipts"),
            "content_payloads": a.get("content_payloads"),
        }

        def _ingest_env(db: ResearchStateDB) -> dict[str, Any]:
            with db.transaction() as conn:
                rec0 = db.batch_ingest([item], atomic=True)[0]
                if exec_rec is not None:
                    db.bind_artifact_execution(
                        env_id,
                        str(exec_rec["execution_id"]),
                        str(exec_rec["verification_scope"]),
                        provenance_tier="kernel_executed",
                        ingest_bound_claim_id=bound_cid,
                    )
                if bound_cid and bound_stance_env is not None:
                    row_c = conn.execute("SELECT claim_text FROM claims WHERE claim_id = ?", (bound_cid,)).fetchone()
                    if row_c is None:
                        raise ValueError(f"Dangling binding: claim_id {bound_cid!r} not found in target state")
                    db.add_claim(bound_cid, str(row_c[0]), None, [(env_id, bound_stance_env, "")])
                return {"valid": True, "receipt": rec0, "state_digest": db.snapshot_digest()}

        return srv._with_db(a, _ingest_env)

    eff_art_id = a.get("artifact_id")
    eff_kind_raw = a.get("kind")
    has_caller_pay = "payload" in a
    eff_payload = a.get("payload")
    if exec_rec is not None:
        eff_kind_raw, eff_payload = srv._resolve_executed_artifact_payload(
            str(eff_kind_raw) if eff_kind_raw is not None else None,
            exec_rec,
            eff_payload,
            _has_caller_payload=has_caller_pay,
        )
        if eff_art_id is None:
            eff_art_id = f"results-{str(exec_rec['execution_id']).removeprefix('kexec-')}"
    if not all(x is not None for x in (eff_art_id, eff_kind_raw, eff_payload)):
        raise ValueError("research_artifact_ingest requires ('artifact_id', 'kind', 'payload'), 'execution_id', or 'envelope'")
    auth_dry_s = srv._optional_auth_artifacts(a, allow_missing_file=True)
    aid_d, k_d, _, sha_d = ResearchStateDB._validate_artifact_semantics(
        eff_art_id,
        eff_kind_raw,
        eff_payload,
        authoritative_artifacts=auth_dry_s,
        receipts=a.get("receipts"),
        content_payloads=a.get("content_payloads"),
    )
    bound_stance_raw = _resolve_bound_claim_stance(k_d, eff_payload, bound_cid)
    if is_dry:
        return {
            "valid": True,
            "dry_run": True,
            "status": "validated_dry_run",
            "artifact_id": aid_d,
            "artifact_kind": k_d,
            "payload_sha256": sha_d,
        }
    parents_raw = parents
    if bound_aid and bound_aid not in parents_raw and bound_aid != str(eff_art_id):
        parents_raw.append(bound_aid)
    item = {
        "artifact_id": eff_art_id,
        "kind": eff_kind_raw,
        "payload": eff_payload,
        "parents": parents_raw,
        "relation": a.get("relation", "derived_from"),
        "receipts": a.get("receipts"),
        "content_payloads": a.get("content_payloads"),
    }

    def _ingest_raw(db: ResearchStateDB) -> dict[str, Any]:
        with db.transaction() as conn:
            rec0 = db.batch_ingest([item], atomic=True)[0]
            if exec_rec is not None:
                db.bind_artifact_execution(
                    str(eff_art_id),
                    str(exec_rec["execution_id"]),
                    str(exec_rec["verification_scope"]),
                    provenance_tier="kernel_executed",
                    ingest_bound_claim_id=bound_cid,
                )
            if bound_cid and bound_stance_raw is not None:
                row_c = conn.execute("SELECT claim_text FROM claims WHERE claim_id = ?", (bound_cid,)).fetchone()
                if row_c is None:
                    raise ValueError(f"Dangling binding: claim_id {bound_cid!r} not found in target state")
                db.add_claim(
                    bound_cid,
                    str(row_c[0]),
                    None,
                    [(str(eff_art_id), bound_stance_raw, "")],
                )
            return {"receipt": rec0, "state_digest": db.snapshot_digest()}

    return srv._with_db(a, _ingest_raw)


def _tool_research_artifact_validate(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    req_exec_v = bool(a.get("require_kernel_execution", False))
    exec_id_v = a.get("execution_id")
    if req_exec_v and not exec_id_v:
        return {"valid": False, "errors": ["research_artifact_validate with require_kernel_execution=True requires 'execution_id'"]}
    exec_rec_v: Optional[dict[str, Any]] = None
    if exec_id_v is not None:
        try:
            exec_rec_v = srv._lookup_kernel_execution(a, str(exec_id_v))
        except Exception as exc:
            return {"valid": False, "errors": [str(exc)]}
    if "envelope" in a and a["envelope"] is not None:
        if any(k in a and a[k] is not None for k in ("payload", "artifact_id", "kind")):
            raise ValueError("Cannot mix 'envelope' with top-level 'payload', 'artifact_id', or 'kind'")
        env = a["envelope"]
        if not isinstance(env, Mapping):
            return {"valid": False, "errors": ["envelope must be a JSON object"]}
        env_errs = list(validate_schema(env, "research-artifact-envelope.schema.json"))
        if env_errs:
            return {"valid": False, "errors": env_errs}
        env_id = str(env["artifact_id"])
        env_kind = str(env["artifact_kind"])
        env_sha = str(env["payload_sha256"]).lower()
        env_pay = env["payload"]
        if exec_rec_v is not None:
            try:
                srv._resolve_executed_artifact_payload(env_kind, exec_rec_v, env_pay)
            except Exception as exc:
                return {"valid": False, "errors": [str(exc)]}
        comp_sha = sha256_hex(canonical_json(env_pay))
        if comp_sha != env_sha:
            return {"valid": False, "errors": [f"Envelope payload_sha256 mismatch: expected {env_sha}, computed {comp_sha}"]}
        if env_id != f"art-{comp_sha[:32]}":
            return {"valid": False, "errors": [f"Envelope artifact_id {env_id!r} != expected 'art-{comp_sha[:32]}'"]}
        try:
            bound_cid_ve, _ = _validate_mcp_state_and_bindings(a, allow_inline_state=True, srv=srv)
            auth_val_env = srv._optional_auth_artifacts(a)
            ResearchStateDB._validate_artifact_semantics(
                env_id,
                env_kind,
                env_pay,
                env_sha,
                authoritative_artifacts=auth_val_env,
                receipts=a.get("receipts"),
                content_payloads=a.get("content_payloads"),
            )
            _resolve_bound_claim_stance(env_kind, env_pay, bound_cid_ve)
            return {"valid": True, "errors": [], "artifact_id": env_id, "artifact_kind": env_kind, "payload_sha256": comp_sha}
        except Exception as exc:
            return {"valid": False, "errors": [str(exc)]}
    if "kind" not in a or "payload" not in a:
        return {"valid": False, "errors": ["research_artifact_validate requires ('kind', 'payload') or 'envelope'"]}
    kind = str(a["kind"])
    if kind not in ALLOWED_ARTIFACT_KINDS:
        return {"valid": False, "errors": [f"Unknown artifact kind: {kind!r}"]}
    schema_name = a.get("schema_name")
    if schema_name:
        errs = list(validate_schema(a["payload"], str(schema_name)))
        if errs:
            return {"valid": False, "errors": errs}
    try:
        if exec_rec_v is not None:
            srv._resolve_executed_artifact_payload(kind, exec_rec_v, a["payload"])
        bound_cid_vr, _ = _validate_mcp_state_and_bindings(a, allow_inline_state=True, srv=srv)
        auth_val = srv._optional_auth_artifacts(a)
        ResearchStateDB._validate_artifact_semantics(
            a.get("artifact_id", "probe"),
            kind,
            a["payload"],
            authoritative_artifacts=auth_val,
            receipts=a.get("receipts"),
            content_payloads=a.get("content_payloads"),
        )
        _resolve_bound_claim_stance(kind, a["payload"], bound_cid_vr)
        return {"valid": True, "errors": []}
    except Exception as exc:
        return {"valid": False, "errors": [str(exc)]}


def _tool_research_receipt_verify(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    from .state_db import (
        canonical_evidence_claim_digest,
        decode_content_payloads_map,
        validate_academic_evidence_payload,
        validate_lineage_receipt_semantics,
        validate_receipt_ref_dict,
    )

    dec_cp = decode_content_payloads_map(a["content_payloads"]) if a.get("content_payloads") is not None else None
    if "receipt_ref" in a and a["receipt_ref"] is not None:
        rref = a["receipt_ref"]
        target_payload = (
            a.get("receipt_payload")
            if isinstance(a.get("receipt_payload"), Mapping)
            else a.get("payload")
        )
        if not isinstance(rref, Mapping) or not isinstance(target_payload, Mapping):
            raise ValueError(
                "research_receipt_verify with receipt_ref requires JSON objects for receipt_ref and receipt_payload (or payload)"
            )
        ref_errs = validate_receipt_ref_dict(rref)
        if ref_errs:
            return {"valid": False, "errors": ref_errs}
        rk = rref.get("kind")
        if rk == "academic_evidence":
            cdig = str(rref["claim_digest"]).lower()
            expected = str(rref["payload_sha256"]).lower()
            actual = sha256_hex(canonical_json(target_payload))
            errs_ae = validate_academic_evidence_payload(target_payload)
            if actual != expected:
                errs_ae.append(f"AcademicEvidence payload_sha256 mismatch: expected {expected}, computed {actual}")
            if not errs_ae:
                matched_c = any(
                    isinstance(ci, Mapping) and canonical_evidence_claim_digest(ci) == cdig
                    for ci in (target_payload.get("claims") or ())
                )
                if not matched_c:
                    errs_ae.append(f"claim_digest {cdig} not found in receipt claims")
            return {
                "valid": len(errs_ae) == 0,
                "errors": errs_ae,
                "computed_sha256": actual,
                "expected_sha256": expected,
                "claim_digest": cdig,
            }
        rid = str(rref["receipt_id"])
        expected = str(rref["receipt_digest"]).lower()
        if target_payload.get("protocol") != "lineage-receipt-1.0":
            return {
                "valid": False,
                "errors": ["Lineage ReceiptRef requires a lineage-receipt-1.0 payload"],
                "expected_sha256": expected,
                "receipt_id": rid,
            }
        l_errs = validate_lineage_receipt_semantics(target_payload, decoded_content=dec_cp)
        actual_rdig = str(target_payload.get("receipt_digest") or "").lower()
        if target_payload.get("receipt_id") != rid:
            l_errs.append(f"Lineage receipt_id mismatch: expected {rid!r}, got {target_payload.get('receipt_id')!r}")
        if actual_rdig != expected:
            l_errs.append(f"Lineage receipt_digest mismatch: expected {expected}, got {actual_rdig}")
        return {
            "valid": len(l_errs) == 0,
            "errors": l_errs,
            "computed_sha256": actual_rdig,
            "expected_sha256": expected,
            "receipt_id": rid,
        }
    if not isinstance(a.get("payload"), Mapping) or not isinstance(a.get("expected_sha256"), str):
        raise ValueError("research_receipt_verify requires 'payload' and 'expected_sha256' (or 'receipt_ref' + 'receipt_payload')")
    actual = sha256_hex(canonical_json(a["payload"]))
    expected = str(a["expected_sha256"]).strip().lower()
    return {"valid": actual == expected, "computed_sha256": actual, "expected_sha256": expected}


def _tool_research_lineage_trace(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    inline_lg = a.get("lineage_graph") if isinstance(a.get("lineage_graph"), Mapping) else a.get("lineage")
    inline_tid = next((a[k] for k in ("target_entity_id", "target_id", "artifact_id") if k in a), None)
    if isinstance(inline_lg, Mapping):
        return _trace_inline_lineage_graph(inline_lg, inline_tid)
    aid = a.get("artifact_id") or a.get("target_entity_id") or a.get("target_id")
    if not aid:
        raise ValueError("research_lineage_trace requires artifact_id (or lineage_graph + target_entity_id)")
    return srv._with_db(
        a,
        lambda db: db.trace_lineage_verified(str(aid)),
        readonly=bool(a.get("db_path") and str(a.get("db_path")) != ":memory:"),
    )


def _tool_claim_evidence_add(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    ev = [
        (x["artifact_id"], x.get("stance", "supports"), x.get("locator", ""))
        if isinstance(x, Mapping)
        else tuple(x)
        for x in a.get("evidence", ())
    ]
    rels = list(a.get("relations") or ())
    for rel_item in rels:
        if isinstance(rel_item, Mapping):
            require_identifier(rel_item["target_claim_id"], "target_claim_id")

    def _add_ceg(db: ResearchStateDB) -> Mapping[str, Any]:
        with db.transaction():
            res_c = db.add_claim(
                a["claim_id"],
                a["claim_text"],
                a.get("status"),
                ev,
                a.get("depends_on", ()),
                metadata=a.get("metadata"),
            )
            for rel_item in rels:
                if isinstance(rel_item, Mapping):
                    db.add_claim_relation(
                        a["claim_id"],
                        str(rel_item["target_claim_id"]),
                        str(rel_item.get("relation") or rel_item.get("relation_type") or "depends_on"),
                    )
            if rels:
                ceg_now = db.export_ceg_dict()
                matched = next((c for c in ceg_now.get("claims", ()) if c.get("id") == a["claim_id"]), None)
                if matched and "metadata" in matched and "status" in matched["metadata"]:
                    res_out = dict(thaw(res_c))
                    res_out["status"] = matched["metadata"]["status"]
                    return res_out
            return res_c

    return srv._with_db(a, _add_ceg)


def _tool_claim_evidence_validate(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    ceg_doc = a.get("ceg") if a.get("ceg") is not None else a.get("graph")
    raw_path = a.get("db_path")
    if raw_path is not None and str(raw_path).strip() and (ceg_doc is None or isinstance(ceg_doc, Mapping)):
        try:
            return srv._with_db(a, lambda db: db.validate_ceg(
                ceg_doc, receipts=a.get("receipts"), content_payloads=a.get("content_payloads"),
                strict_provenance=bool(a.get("strict_provenance", False)),
            ), readonly=str(raw_path).strip() != ":memory:")
        except Exception as exc:
            return {"valid": False, "errors": [str(exc)], "provenance_summary": {
                "kernel_executed_support_edges": 0, "external_unverified_support_edges": 0, "unverified_support_claim_ids": [],
            }}
    if not isinstance(ceg_doc, Mapping):
        return {"valid": False, "errors": ["claim_evidence_validate requires a 'ceg' (or 'graph') object or 'db_path'"]}
    errs = list(validate_schema(ceg_doc, "claim-evidence-graph.schema.json"))
    prov_summary: dict[str, Any] = {
        "kernel_executed_support_edges": 0,
        "external_unverified_support_edges": 0,
        "unverified_support_claim_ids": [],
    }
    try:
        from .state_db import validate_ceg_semantics

        auth_ceg = srv._optional_auth_artifacts(a)
        ver_binds = srv._optional_verified_execution_bindings(a)
        sem = validate_ceg_semantics(
            dict(ceg_doc),
            receipts=dict(a["receipts"]) if isinstance(a.get("receipts"), Mapping) else a.get("receipts"),
            content_payloads=dict(a["content_payloads"]) if isinstance(a.get("content_payloads"), Mapping) else a.get("content_payloads"),
            authoritative_artifacts=auth_ceg,
            strict_provenance=bool(a.get("strict_provenance", False)),
            verified_execution_bindings=ver_binds,
        )
        errs.extend(sem["semantic_errors"])
        if isinstance(sem.get("provenance_summary"), dict):
            prov_summary = sem["provenance_summary"]
    except Exception as exc:
        errs.append(str(exc))
    return {"valid": len(errs) == 0, "errors": errs, "provenance_summary": prov_summary}


def _tool_claim_evidence_trace(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    inline_ceg = a.get("graph") if a.get("graph") is not None else a.get("ceg")
    if inline_ceg is not None:
        if not isinstance(inline_ceg, Mapping):
            raise ValueError("graph / ceg must be a JSON object")
        from .state_db import validate_ceg_semantics

        errs_c = list(validate_schema(inline_ceg, "claim-evidence-graph.schema.json"))
        sem_c = validate_ceg_semantics(
            dict(inline_ceg),
            receipts=dict(a["receipts"]) if isinstance(a.get("receipts"), Mapping) else a.get("receipts"),
            content_payloads=dict(a["content_payloads"]) if isinstance(a.get("content_payloads"), Mapping) else a.get("content_payloads"),
        )
        errs_c.extend(sem_c["semantic_errors"])
        if errs_c:
            raise ValueError(f"Invalid ClaimEvidenceGraph: {'; '.join(errs_c[:5])}")
        target_cid = a.get("claim_id")
        if target_cid:
            claims_l = inline_ceg.get("claims") or []
            s_edges = inline_ceg.get("support_edges") or []
            matched_cl = next((c for c in claims_l if isinstance(c, Mapping) and c.get("id") == target_cid), None)
            if matched_cl is None:
                raise ValueError(f"Unknown claim_id in graph: {target_cid!r}")
            matched_anc = next((anc for anc in sem_c["anchors"] if anc["claim_id"] == target_cid), None)
            edges_cl = [e for e in s_edges if isinstance(e, Mapping) and e.get("claim_id") == target_cid]
            return {
                "claim": matched_cl,
                "anchor": matched_anc,
                "support_edges": edges_cl,
                "status": matched_anc["anchor_status"] if matched_anc else "unknown",
            }
        return dict(inline_ceg)

    is_ro = bool(a.get("db_path") and str(a.get("db_path")) != ":memory:")

    def _trace_ceg(db: ResearchStateDB) -> dict[str, Any]:
        ceg = db.export_ceg_dict()
        target_cid = a.get("claim_id")
        if target_cid:
            matches = [c for c in ceg["claims"] if c["id"] == target_cid]
            edges = [e for e in ceg["support_edges"] if e["claim_id"] == target_cid]
            return {"claim": matches[0] if matches else None, "support_edges": edges}
        return ceg

    return srv._with_db(a, _trace_ceg, readonly=is_ro)


def _tool_decision_record(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    return srv._with_db(
        a,
        lambda db: db.record_decision(
            a["decision_id"],
            a["title"],
            entry_kind=a.get("entry_kind", "decision"),
            action=a.get("action", "explore"),
            verdict=a.get("verdict", "inconclusive"),
            basis_decision_id=a.get("basis_decision_id"),
            artifact_id=a.get("artifact_id"),
            initial_state=a.get("initial_state", "active"),
            metadata=a.get("metadata"),
        ),
    )


def _tool_decision_transition(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    return srv._with_db(
        a,
        lambda db: db.transition_decision(
            a["decision_id"],
            a["new_state"],
            a["reason"],
            a.get("superseded_by_id"),
            a.get("verdict_override"),
        ),
    )


def _tool_decision_ledger_validate(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    from ._state_validators import assess_decision_ledger_verification

    if "ledger" in a and a["ledger"] is not None:
        raw_rec = a.get("receipts")
        raw_cp = a.get("content_payloads")
        try:
            auth_dl = srv._optional_auth_artifacts(a)
            errs, scope = assess_decision_ledger_verification(
                a["ledger"],
                receipts=raw_rec,
                content_payloads=raw_cp,
                authoritative_artifacts=auth_dl,
            )
        except Exception as exc:
            errs = [str(exc)]
            scope = "validation_failed"
        return {
            "valid": len(errs) == 0,
            "errors": errs,
            "verification_scope": scope,
        }
    is_ro = bool(a.get("db_path") and str(a.get("db_path")) != ":memory:")
    return srv._with_db(a, lambda db: db.validate_decisions(), readonly=is_ro)


def _tool_decision_trace(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    if "ledger" in a and a["ledger"] is not None:
        from .state_db import validate_decision_ledger_semantics

        ledger_doc = a["ledger"]
        if not isinstance(ledger_doc, Mapping):
            raise ValueError("ledger must be a JSON object")
        errs_l = validate_decision_ledger_semantics(
            ledger_doc,
            receipts=a.get("receipts"),
            content_payloads=a.get("content_payloads"),
        )
        if errs_l:
            raise ValueError(f"Invalid DecisionLedger: {'; '.join(errs_l[:5])}")
        did_t = str(a["decision_id"])
        matched_d = next(
            (d for d in (ledger_doc.get("decisions") or []) if isinstance(d, Mapping) and str(d.get("id")) == did_t),
            None,
        )
        if matched_d is None:
            raise ValueError(f"Unknown decision_id in ledger: {did_t!r}")
        evs_d = [e for e in (ledger_doc.get("state_events") or []) if isinstance(e, Mapping) and str(e.get("decision_id")) == did_t]
        corrs_d = [c for c in (ledger_doc.get("corrections") or []) if isinstance(c, Mapping) and str(c.get("decision_id")) == did_t]
        bases_d = [b for b in (ledger_doc.get("bases") or []) if isinstance(b, Mapping) and str(b.get("decision_id")) == did_t]
        unc_d = [u for u in (ledger_doc.get("uncertainties") or []) if isinstance(u, Mapping) and str(u.get("subject_id")) == did_t]
        return {
            "decision": matched_d,
            "events": evs_d,
            "corrections": corrs_d,
            "bases": bases_d,
            "uncertainties": unc_d,
        }

    is_ro = bool(a.get("db_path") and str(a.get("db_path")) != ":memory:")

    def _trace_dec(db: ResearchStateDB) -> dict[str, Any]:
        with db._read_snapshot() as conn:
            dec = conn.execute("SELECT * FROM decisions WHERE decision_id = ?", (a["decision_id"],)).fetchone()
            evs = conn.execute(
                "SELECT * FROM decision_events WHERE decision_id = ? ORDER BY seq ASC", (a["decision_id"],)
            ).fetchall()
        if dec is None:
            raise ValueError(f"Unknown decision_id: {a['decision_id']!r}")
        return {"decision": dict(dec), "events": [dict(e) for e in evs]}

    return srv._with_db(a, _trace_dec, readonly=is_ro)


def _tool_research_object_resolve(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    ident = srv._mod("identity")
    if "records" in a and a["records"] is not None:
        recs = a["records"]
        if not isinstance(recs, list) or not recs:
            raise ValueError("records must be a non-empty list of work observation dicts")
        return {"resolved": thaw(ident.resolve(recs))}
    if "record" in a and isinstance(a["record"], Mapping):
        return {"resolved": thaw(ident.resolve([dict(a["record"])]))}
    raise ValueError("research_object_resolve requires 'records' (list) or 'record' (object)")


def _tool_academic_verify_source(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    vw = srv._mod("verify_work")
    norm = normalize_identifier(a["identifier"])
    if a.get("normalize_only") or norm["type"] != "doi":
        return norm
    doi = norm["value"]
    oa_in = a.get("openalex_record") if a.get("openalex_record") is not None else a.get("openalex")
    cr_in = a.get("crossref_record") if a.get("crossref_record") is not None else a.get("crossref")
    offline = bool(a.get("offline")) or (a.get("live") is False and oa_in is None and cr_in is None)
    sources_out: dict[str, Any] = {}
    parsed = []
    obs_ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    for s_name, pre_rec, live_fn, parse_fn in (
        ("openalex", oa_in, vw.fetch_openalex, vw.parse_openalex_work),
        ("crossref", cr_in, vw.fetch_crossref, vw.parse_crossref_work),
    ):
        q_ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        if pre_rec is not None:
            w = parse_fn(pre_rec)
            sources_out[s_name] = {"status": "ok", "mode": "offline-record", "queried_at": q_ts, "work": w}
            parsed.append(w)
        elif offline or not a.get("live", False):
            sources_out[s_name] = {"status": "skipped", "queried_at": q_ts, "reason": "offline mode; no record provided"}
        else:
            try:
                w = parse_fn(live_fn(doi))
                sources_out[s_name] = {"status": "ok", "mode": "live", "queried_at": q_ts, "work": w}
                parsed.append(w)
            except Exception as exc:
                sources_out[s_name] = {"status": "failed", "queried_at": q_ts, "error": f"{type(exc).__name__}: {exc}"}
    cmp = vw.compare_works(parsed, target_doi=doi) if parsed else None
    bound_srcs = list(cmp.get("positively_bound_sources") or []) if isinstance(cmp, dict) else []
    mismatches = list(cmp.get("identity_binding_mismatch") or []) if isinstance(cmp, dict) else []
    id_resolved = bool(len(bound_srcs) > 0 and len(mismatches) == 0)
    is_retracted = bool(cmp.get("is_retracted")) if isinstance(cmp, dict) else False
    has_cited = any(
        a.get(k) is not None for k in ("cited_title", "cited_authors", "cited_year", "cited_venue")
    )
    cit_chk = vw.compare_cited_metadata(a, parsed, target_doi=doi) if (has_cited and parsed) else None
    cit_match = cit_chk["citation_metadata_match"] if isinstance(cit_chk, dict) else None
    modes_used = {
        str(s_obj.get("mode"))
        for s_obj in sources_out.values()
        if isinstance(s_obj, Mapping) and s_obj.get("status") == "ok" and s_obj.get("mode")
    }
    if modes_used == {"live"}:
        mode_suffix = "live"
    elif modes_used == {"offline-record"}:
        mode_suffix = "caller_record"
    elif len(modes_used) > 1:
        mode_suffix = "mixed_sources"
    else:
        mode_suffix = "unobserved"
    v_scope = (
        f"bibliographic_citation_faithfulness_{mode_suffix}"
        if has_cited
        else f"bibliographic_registry_identity_{mode_suffix}"
    )
    if not parsed:
        cons_bib: Optional[bool] = None
    elif mismatches or not id_resolved or is_retracted:
        cons_bib = False
    elif has_cited:
        cons_bib = cit_match
    else:
        cons_bib = True
    vs_out = {
        "normalized": norm,
        "target_doi": doi,
        "identifier_resolved": id_resolved,
        "is_retracted": is_retracted,
        "citation_metadata_match": cit_match,
        "citation_check": cit_chk,
        "consistent": cons_bib,
        "sources": sources_out,
        "comparison": cmp,
    }
    return srv._register_kernel_execution(
        "academic_verify_source",
        a,
        vs_out,
        verification_scope=v_scope,
        consistent=cons_bib,
        executed_at=obs_ts,
    )


def _tool_academic_openreview_audit(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    ora = srv._mod("openreview_audit")
    if a.get("venue_records") is not None:
        return ora.summarize_venue_mirror(a["venue_records"], topic_regex=a.get("topic_regex"))
    if a.get("notes") is not None:
        notes_in = a["notes"]
        fid = a.get("forum_id")
        if isinstance(notes_in, list) and notes_in and isinstance(notes_in[0], dict):
            if not fid:
                fid = notes_in[0].get("forum") or notes_in[0].get("id") or notes_in[0].get("openreview_forum")
            if "content" not in notes_in[0] and (
                "rating" in notes_in[0] or "openreview_forum" in notes_in[0] or "status" in notes_in[0]
            ):
                return ora.parse_openreview_notes(notes_in, forum_id=fid)
        payload = notes_in if isinstance(notes_in, dict) else {"notes": notes_in}
        return ora.parse_openreview_notes(payload, forum_id=fid)
    if a.get("forum_id"):
        return ora.audit_forum(a["forum_id"])
    raise ValueError("Provide one of: venue_records, notes, or forum_id")


def _tool_academic_double_blind_sanitize(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    target = a.get("target_path") or a.get("target")
    if not target:
        raise ValueError("Provide target or target_path")
    ws_root = srv.authorized_workspace_root()
    try:
        target_p = safe_path(str(target), root=ws_root, must_exist=True)
    except Exception as exc:
        raise ValueError("Target path is outside authorized workspace root or inaccessible") from exc
    try:
        dbs = srv._mod("double_blind_sanitizer")
        forb = [str(t) for t in (a.get("forbidden_tokens") or []) if str(t)]
        rep = dbs.scan_target(target_p, forbidden_tokens=forb, root=ws_root)
        return _redact_blind_scan_report(rep)
    except Exception as exc:
        raise RuntimeError("Anonymity scan failed; source path and error details were withheld to prevent identifier leakage") from exc


def _tool_academic_pre_submission_lint(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    tex = a.get("tex_path") or a.get("tex")
    if not tex:
        raise ValueError("Provide tex or tex_path")
    ws_root = srv.authorized_workspace_root()
    tex_p = safe_path(str(tex), root=ws_root, must_exist=True)
    pdf_p = safe_path(str(a["pdf_path"]), root=ws_root, must_exist=True) if a.get("pdf_path") else None
    ceg_p = safe_path(str(a["ceg_path"]), root=ws_root, must_exist=True) if a.get("ceg_path") else None
    psl = srv._mod("pre_submission_linter")
    return thaw(
        psl.lint_manuscript(
            tex_p,
            venue=a.get("venue", "iclr"),
            double_blind=a.get("double_blind"),
            phase=a.get("phase", "submission"),
            contribution_type=a.get("contribution_type", "general_empirical"),
            pdf_path=pdf_p,
            ceg_path=ceg_p,
            require_ceg_binding=bool(a.get("require_ceg_binding", False)),
            check_academic_style=bool(a.get("check_academic_style", False)),
            workspace_root=ws_root,
        )
    )


def _tool_academic_retraction_watch(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    wmod = srv._mod("watch")
    raw_db = a.get("db_path")
    if raw_db is None or str(raw_db).strip() in ("", ":memory:"):
        # get_session_db() would otherwise open SQLite before the report's preflight.
        dois = wmod.validate_retraction_dois(a["dois"])
        rep = wmod.check_retraction_report(dois, live=bool(a.get("live")), db=srv.get_session_db())
    else:
        rep = wmod.check_retraction_report(
            a["dois"],
            db_path=str(raw_db),
            live=bool(a.get("live")),
            root=srv.authorized_workspace_root(),
        )
    return rep


def _tool_academic_scfabric_hardware_probe(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    cp = srv._mod("compute_probe")
    if a.get("emit_receipt"):
        return cp.build_compute_receipt(
            operation=str(a.get("operation") or "matmul_f64"),
            scale=str(a.get("scale") or "small"),
            dtype=str(a["dtype"]) if a.get("dtype") is not None else None,
            measure_candidates=bool(a.get("measure_candidates", False)),
        )
    return cp.probe()


def _tool_academic_cross_review(a: dict[str, Any], srv: Any) -> dict[str, Any]:
    cr = srv._mod("cross_review")
    bdir_raw = a.get("base_dir")
    bdir = safe_path(bdir_raw, root=srv.authorized_workspace_root(), must_exist=True) if bdir_raw else srv.authorized_workspace_root()
    return cr.deliberate_inline(
        a["findings_by_model"],
        mode=str(a.get("mode") or "standard"),
        challenge_replies=a.get("challenge_replies"),
        base_dir=bdir,
    )


CORE_TOOL_HANDLERS = {
    "research_state_ingest": _tool_research_state_ingest,
    "research_artifact_ingest": _tool_research_artifact_ingest,
    "research_artifact_validate": _tool_research_artifact_validate,
    "research_receipt_verify": _tool_research_receipt_verify,
    "research_lineage_trace": _tool_research_lineage_trace,
    "claim_evidence_add": _tool_claim_evidence_add,
    "claim_evidence_validate": _tool_claim_evidence_validate,
    "claim_evidence_trace": _tool_claim_evidence_trace,
    "decision_record": _tool_decision_record,
    "decision_transition": _tool_decision_transition,
    "decision_ledger_validate": _tool_decision_ledger_validate,
    "decision_trace": _tool_decision_trace,
    "research_object_resolve": _tool_research_object_resolve,
    "academic_verify_source": _tool_academic_verify_source,
    "academic_openreview_audit": _tool_academic_openreview_audit,
    "academic_double_blind_sanitize": _tool_academic_double_blind_sanitize,
    "academic_pre_submission_lint": _tool_academic_pre_submission_lint,
    "academic_retraction_watch": _tool_academic_retraction_watch,
    "academic_scfabric_hardware_probe": _tool_academic_scfabric_hardware_probe,
    "academic_cross_review": _tool_academic_cross_review,
}

ALL_TOOL_HANDLERS = {**CORE_TOOL_HANDLERS, **QUANT_TOOL_HANDLERS}


def dispatch_mcp_tool(name: str, args: Mapping[str, Any] | None, srv: Any) -> dict[str, Any]:
    if args is not None and not isinstance(args, Mapping):
        raise ValueError("Tool arguments must be a JSON object")
    a = dict(args) if args is not None else {}
    arg_errs = srv._validate_tool_arguments(name, a)
    if arg_errs:
        raise ValueError(f"Invalid tool arguments: {'; '.join(arg_errs[:5])}")
    canon = TOOL_ALIASES.get(name, name)
    handler = ALL_TOOL_HANDLERS.get(canon)
    if handler is None:
        raise ValueError(f"Unknown MCP tool: {canon!r}")
    return handler(a, srv)
