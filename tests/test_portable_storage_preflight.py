"""Regression coverage for portable document admission before SQLite DML."""
import sqlite3

import pytest

from academic_research_kernel._stdlib import canonical_json, nfc_compact, sha256_hex
from academic_research_kernel.mcp_server import handle_tool_call
from academic_research_kernel.state_db import (
    ResearchStateDB,
    validate_ceg_semantics,
    validate_decision_ledger_semantics,
)


def _hash(value):
    return sha256_hex(canonical_json(value))


def _seal(doc):
    graph = "claims" in doc
    kind, prefix = ("graph", "ceg") if graph else ("ledger", "dl")
    identity, digest = kind + "_id", kind + "_digest"
    if not graph:
        doc["verification_digest"] = _hash(doc["verification_manifest"])
    doc[digest] = _hash({k: v for k, v in doc.items() if k not in (identity, digest)})
    doc[identity] = f"{prefix}-{doc[digest][:16]}"
    return doc


def _graph(ident="second", *, linked=True):
    with ResearchStateDB(":memory:") as db:
        if linked:
            db.register_artifact(ident + "-source", "source", {"book": ident})
            db.add_claim(ident, "Observation", evidence=[(ident + "-source", "supports", "p. 1")])
        else:
            db.add_claim(ident, "Observation")
        return db.export_ceg_dict()


def _ledger(ident="second", *, sequence=2):
    with ResearchStateDB(":memory:") as db:
        db.register_artifact(ident + "-source", "source", {"book": ident})
        db.record_decision(ident, "Observation", artifact_id=ident + "-source")
        doc = db.export_decision_ledger_dict()
    doc["state_events"][0]["sequence"] = sequence
    return _seal(doc)


def _pre(path, doc):
    graph = "claims" in doc
    name, field = ("claim_evidence_validate", "ceg") if graph else ("decision_ledger_validate", "ledger")
    return handle_tool_call(name, {"db_path": str(path), field: doc})


def _semantic(db, doc):
    kwargs = {"authoritative_artifacts": db.extract_authoritative_artifacts()}
    if "claims" in doc:
        return validate_ceg_semantics(doc, **kwargs)["semantic_errors"]
    return validate_decision_ledger_semantics(doc, **kwargs)


def _load(db, doc):
    return (db.import_ceg_dict if "claims" in doc else db.import_decision_ledger_dict)(doc)


def _reject(db, path, doc, expected):
    preflight = _pre(path, doc)
    semantic = _semantic(db, doc)
    conn = db._get_conn()
    before = tuple(conn.iterdump()), conn.total_changes
    writes = []
    conn.set_trace_callback(lambda sql: writes.append(sql) if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) else None)
    try:
        with pytest.raises((ValueError, sqlite3.IntegrityError)) as exc:
            _load(db, doc)
    finally:
        conn.set_trace_callback(None)
    assert (preflight["valid"], conn.total_changes - before[1], writes) == (False, 0, [])
    assert tuple(conn.iterdump()) == before[0]
    assert isinstance(exc.value, ValueError) and expected in str(exc.value)
    assert any(expected in error for error in semantic)


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("text", ["   ", "\t\u2003", "\0content"])
def test_nonstorable_claim_text_is_rejected_before_dml(tmp_path, monkeypatch, linked, text):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "claims.sqlite"
    doc = _graph(linked=linked)
    cleaned = nfc_compact(text)
    doc["claims"][0].update(text=text, normalized_text=cleaned, claim_digest=sha256_hex(cleaned))
    with ResearchStateDB(path) as db:
        _load(db, _graph("prior"))
        _reject(db, path, _seal(doc), "text")


@pytest.mark.parametrize("title", ["   ", "\t\u2003", "\0content", "\u0344" * 257])
def test_nonstorable_title_is_rejected_before_dml(tmp_path, monkeypatch, title):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "decisions.sqlite"
    doc = _ledger()
    row = doc["decisions"][0]
    cleaned = nfc_compact(title)
    row.update(title=title, normalized_title=cleaned, decision_digest=_hash({
        "id": row["id"], "entry_kind": row["entry_kind"], "action": row["decision_action"], "title": cleaned,
    }))
    with ResearchStateDB(path) as db:
        _load(db, _ledger("prior", sequence=1))
        _reject(db, path, _seal(doc), "title")


@pytest.mark.parametrize("graph", [True, False])
@pytest.mark.parametrize("identity", ["", "unbound", "0000000000000000"])
def test_current_document_id_must_bind_the_digest(tmp_path, monkeypatch, graph, identity):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "identity.sqlite"
    doc, key, prefix = (_graph(), "graph_id", "ceg-") if graph else (_ledger(), "ledger_id", "dl-")
    doc[key] = prefix + identity if identity.startswith("0") else identity
    with ResearchStateDB(path) as db:
        _reject(db, path, doc, key)


@pytest.mark.parametrize("rtype", ["cites", "corroborates"])
def test_all_claim_relation_self_loops_fail_preflight(tmp_path, monkeypatch, rtype):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "relation.sqlite"
    doc = _graph()
    doc["claim_relations"] = [{"source_claim_id": "second", "target_claim_id": "second", "relation_type": rtype}]
    with ResearchStateDB(path) as db:
        _reject(db, path, _seal(doc), "self-loop")


def test_non_superseded_event_alternative_must_exist(tmp_path, monkeypatch):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "event.sqlite"
    doc = _ledger()
    with ResearchStateDB(":memory:") as src:
        src.record_decision("second", "Observation")
        src.transition_decision("second", "pruned", "other")
        event = src.export_decision_ledger_dict()["state_events"][-1]
    event.update(sequence=3, alternative_ref="absent")
    doc["state_events"].append(event)
    with ResearchStateDB(path) as db:
        _reject(db, path, _seal(doc), "alternative_ref")


@pytest.mark.parametrize("artifact", [" ", " padded ", "line\nbreak", "prefix\0suffix"])
def test_manifest_keys_bind_storable_artifact_ids(tmp_path, monkeypatch, artifact):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "artifact.sqlite"
    doc = _ledger()
    doc["verification_manifest"][artifact] = "d" * 64
    with ResearchStateDB(path) as db:
        _reject(db, path, _seal(doc), "verification_manifest")


@pytest.mark.parametrize("group,field,value", [
    ("claims", "id", " second "),
    ("evidence_anchors", "id", "alias\n"),
    ("evidence_anchors", "locator", "   "),
    ("uncertainties", "reason", "   "),
    ("uncertainties", "item_id", "   "),
    ("uncertainties", "subject_id", "   "),
])
def test_graph_portable_string_contract(tmp_path, monkeypatch, group, field, value):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "strings.sqlite"
    doc = _graph()
    doc["uncertainties"] = [{"item_id": "unc-0000000000000000", "subject_id": "second", "kind": "generic_uncertainty",
                             "reason": "Needs review", "needs_human": True}]
    old_id = doc[group][0].get("id")
    doc[group][0][field] = value
    if field == "id":
        key = "claim_id" if group == "claims" else "evidence_id"
        for edge in doc["support_edges"]:
            if edge[key] == old_id:
                edge[key] = value
    with ResearchStateDB(path) as db:
        _reject(db, path, _seal(doc), field)


def test_legacy_graph_id_is_accepted_only_when_covered_by_legacy_digest(tmp_path, monkeypatch):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "legacy.sqlite"
    doc = _graph(linked=False)
    doc["graph_id"] = "historical-graph"
    doc["graph_digest"] = _hash({k: v for k, v in doc.items() if k != "graph_digest"})
    with ResearchStateDB(path) as db:
        assert _pre(path, doc)["valid"]
        _load(db, doc)
        exported = db.export_ceg_dict()
        assert exported == _seal(doc.copy())
        _reject(db, path, {**doc, "graph_id": "different-graph"}, "graph_digest")


def test_unbound_stored_uncertainty_collision_detected_before_dml(tmp_path, monkeypatch):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "uncertainty.sqlite"
    prior, another = _graph("prior", linked=False), _graph("another", linked=False)
    extra = {"item_id": "standalone", "subject_id": "another", "kind": "generic_uncertainty",
             "reason": "Unbound at import time", "needs_human": True}
    appendix = {**prior, "claims": [], "uncertainties": [extra]}
    new = _graph()
    incoming = {**new, "claims": prior["claims"] + new["claims"], "uncertainties": prior["uncertainties"]}
    with ResearchStateDB(path) as db:
        for doc in (prior, another):
            _load(db, doc)
        _reject(db, path, _seal(appendix), "uncertainty collision")
        db._get_conn().execute(
            "INSERT INTO _imported_ceg_uncertainties (item_id, ord_idx, subject_claim_id, unc_json) VALUES (?, 0, NULL, ?)",
            (extra["item_id"], canonical_json(extra)),
        )
        _reject(db, path, _seal(incoming), "uncertainty collision")


def test_empty_optional_locator_round_trips(tmp_path, monkeypatch):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "locator.sqlite"
    doc = _graph()
    doc["evidence_anchors"][0]["locator"] = ""
    with ResearchStateDB(path) as db:
        assert _pre(path, _seal(doc))["valid"]
        _load(db, doc)
        assert db.export_ceg_dict() == doc
