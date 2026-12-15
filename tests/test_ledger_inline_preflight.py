"""The ledger CLI must reject bad requests before even a rolled-back write."""
from functools import partial
import json
import sqlite3

import pytest

from academic_research_kernel import cli
from academic_research_kernel._state_execution_auth import default_anchor_id
from academic_research_kernel._stdlib import canonical_json, sha256_hex
from academic_research_kernel.state_db import ResearchStateDB


CLAIM = ["add-claim", "--claim-id", "c", "--text", "Result"]
RECORD = ["record-decision", "--decision-id", "d", "--title", "Choice"]
CORRECT = ["correct-decision", "--decision-id", "prior", "--verdict", "negative", "--rationale", "Correction"]
PRUNE = ["transition-decision", "--decision-id", "prior", "--status", "pruned", "--reason", "duplicate"]
INLINE = ["--artifact-id", "new", "--payload-json", '{"x":1}']


def _run(path, args):
    return cli.main(["ledger", "--db", str(path), "--action", *args])


def _snapshot(path):
    if not path.exists():
        return None
    with ResearchStateDB(path, readonly=True) as db:
        return tuple(db._get_conn().iterdump()), path.read_bytes()


def _assert_unchanged(path, args, *, expected=1, no_open=False, readonly=False):
    before = _snapshot(path)
    opened, changes = [], []

    class Observed(sqlite3.Connection):
        def __init__(self, database, *args, **kwargs):
            super().__init__(database, *args, **kwargs)
            opened.append(str(database))

        def close(self):
            changes.append(self.total_changes)
            super().close()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", partial(sqlite3.connect, factory=Observed))
        assert _run(path, args) == expected
    assert changes == [0] * len(opened)
    if no_open:
        assert not opened
    if readonly:
        assert all(db.endswith("?mode=ro") for db in opened)
    assert _snapshot(path) == before


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "state.sqlite"
    with ResearchStateDB(path) as db:
        db.record_decision("prior", "Original", verdict="positive")
        db.record_decision("neg", "Negative", entry_kind="negative_result", basis_decision_id="prior")
        db.add_claim("existing", "Original claim")
        db.add_claim("other", "Other claim")
    return path


@pytest.mark.parametrize("action", [["register-artifact"], CLAIM, RECORD, CORRECT])
def test_explicit_empty_kind_is_not_the_default(ledger, action):
    _assert_unchanged(ledger, [*action, *INLINE, "--artifact-kind", ""], readonly=True)


@pytest.mark.parametrize("action", [CLAIM, RECORD, CORRECT])
@pytest.mark.parametrize("flags", [
    ["--artifact-id", ""], ["--artifact-kind", "source"], ["--payload-json", "{"],
    ["--payload-file", "missing.json"], ["--artifact-id", "", "--payload-json", '{"x":1}'],
])
def test_orphan_flags_are_rejected_before_open(ledger, action, flags):
    _assert_unchanged(ledger, [*action, *flags], no_open=True)


@pytest.mark.parametrize("args", [
    [*CLAIM, "--locator", ""], [*CLAIM, "--stance", "supports"], [*CLAIM, "--stance", "contradicts"],
    [*RECORD, "--locator", ""], [*CORRECT, "--is-negative-result"], [*PRUNE, "--title", ""],
    ["register-artifact", *INLINE, "--claim-type", "empirical_finding"],
    ["link-claims", "--claim-id", "existing", "--target-claim-id", "other", "--strict-provenance"],
    ["trace-claim", "--claim-id", "existing", "--relation", "depends_on"],
    ["trace-decision", "--decision-id", "prior", "--basis-decision-id", "neg"],
    ["export-ceg", "--target-claim-id", ""], ["export-decisions", "--reason", ""],
    ["import-ceg", "--payload-json", "{}", "--output", ""],
    ["import-decisions", "--payload-json", "{}", "--superseded-by", "prior"],
    ["validate-ceg", "--text", ""], ["validate-decisions", "--strict-provenance"],
])
def test_explicit_unused_options_never_open_sqlite(ledger, args):
    for path in (ledger, ledger.with_name("absent.sqlite")):
        _assert_unchanged(path, args, no_open=True)


def test_claim_and_relation_defaults_apply_only_to_their_actions(ledger):
    assert _run(ledger, [*CLAIM, *INLINE]) == 0
    _assert_unchanged(ledger, [*CLAIM, *INLINE, "--locator", "", "--stance", "supports"], expected=0)
    assert _run(ledger, ["link-claims", "--claim-id", "c", "--target-claim-id", "existing"]) == 0
    with ResearchStateDB(ledger, readonly=True) as db:
        conn = db._get_conn()
        assert tuple(conn.execute("SELECT stance, locator FROM claim_evidence").fetchone()) == ("supports", "")
        assert conn.execute("SELECT relation FROM claim_edges").fetchone()[0] == "depends_on"
        assert next(c for c in db.export_ceg_dict()["claims"] if c["id"] == "c")["claim_type"] == "empirical_finding"


@pytest.mark.parametrize("action", [
    ["export-ceg"], ["export-decisions"], ["trace-claim", "--claim-id", "existing"],
    ["trace-decision", "--decision-id", "prior"], ["link-claims", "--claim-id", "existing", "--target-claim-id", "other"],
    PRUNE,
])
def test_non_consumers_reject_artifact_flags(ledger, action):
    for flags in (["--payload-json", "{}"], ["--payload-file", "missing.json"],
                  ["--artifact-id", "new"], ["--artifact-kind", "source"]):
        _assert_unchanged(ledger, [*action, *flags], no_open=True)


@pytest.mark.parametrize("action", [
    ["add-claim", "--claim-id", "bad\x01id", "--text", "Result"],
    ["add-claim", "--claim-id", "c", "--text", "bad\0text"],
    [*CLAIM, "--claim-type", "unknown"], [*CLAIM, "--locator", "bad\0locator"],
    ["record-decision", "--decision-id", "bad id", "--title", "Choice"],
    ["record-decision", "--decision-id", "d", "--title", "bad\0title"],
    [*RECORD[:-1], "x" * 513], [*CORRECT, "--status", "invalid"],
    [*RECORD, "--basis-decision-id", "bad id"], [*RECORD, "--basis-decision-id", "d"],
    [*RECORD, "--is-negative-result"], [*RECORD, "--status", "reopened"],
    [*RECORD, "--rationale", "bad\0reason"], [*RECORD[:-1], "bad\ud800title"],
    [*RECORD, "--rationale", "bad\ud800"], [*CORRECT[:-1], "bad\udfff"], [*CLAIM, "--locator", "bad\ud800"],
    [*CORRECT[:-1], "bad\0reason"], [*CORRECT[:-1], " "], [*CORRECT[:-1], "x" * 4097],
])
def test_bad_target_cannot_initialize_or_mutate_storage(ledger, action):
    for path in (ledger, ledger.with_name("missing.sqlite")):
        _assert_unchanged(path, [*action, *INLINE], readonly=True)


@pytest.mark.parametrize("args", [
    ["--artifact-id", "bad\x81id", "--payload-json", '{"x":1}'],
    ["--artifact-id", "new", "--payload-json", "{"], ["--artifact-id", "new", "--payload-json", "null"],
    ["--artifact-id", "new", "--payload-json", '{"x":null}'],
    [*INLINE, "--artifact-kind", "unknown"], [*INLINE, "--artifact-kind", "claim_evidence_graph"],
])
def test_bad_artifact_cannot_create_db(tmp_path, args):
    for action in (["register-artifact"], CLAIM):
        _assert_unchanged(tmp_path / "missing.sqlite", [*action, *args], readonly=True)


def test_bad_graph_digest_cannot_create_db(tmp_path):
    with ResearchStateDB() as db:
        graph = db.export_ceg_dict()
    graph.update(graph_digest="0" * 64, graph_id="ceg-" + "0" * 16)
    args = [*RECORD, "--artifact-id", "new", "--artifact-kind", "claim_evidence_graph", "--payload-json", json.dumps(graph)]
    _assert_unchanged(tmp_path / "missing.sqlite", args, readonly=True)


@pytest.mark.parametrize("action", [
    ["add-claim", "--claim-id", "existing", "--text", "Changed"],
    ["record-decision", "--decision-id", "prior", "--title", "New"],
    [*RECORD, "--basis-decision-id", "missing"],
    [*RECORD, "--is-negative-result", "--basis-decision-id", "neg"],
    ["correct-decision", "--decision-id", "missing", "--verdict", "negative", "--rationale", "Correction"],
])
def test_preconditions_checked_before_registration(ledger, action):
    _assert_unchanged(ledger, [*action, *INLINE])


def test_inline_registration_checks_imported_anchor_identity(ledger):
    with ResearchStateDB() as source:
        source.register_artifact("book", "source", {"title": "Volume"})
        source.add_claim("peer", "Peer result", evidence=[("book", "supports", "p1")])
        graph = source.export_ceg_dict()
    alias = default_anchor_id("new", "")
    graph["evidence_anchors"][0]["id"] = graph["support_edges"][0]["evidence_id"] = alias
    digest = sha256_hex(canonical_json({k: v for k, v in graph.items() if k not in ("graph_id", "graph_digest")}))
    graph.update(graph_digest=digest, graph_id="ceg-" + digest[:16])
    with ResearchStateDB(ledger) as db:
        db.import_ceg_dict(graph)
    _assert_unchanged(ledger, [*CLAIM, *INLINE])


def test_inline_claim_replay_preserves_database_bytes(ledger):
    assert _run(ledger, [*CLAIM, *INLINE]) == 0
    _assert_unchanged(ledger, [*CLAIM, *INLINE], expected=0)


def test_stance_conflict_precedes_claim_status_update(ledger):
    assert _run(ledger, [*CLAIM, *INLINE]) == 0
    _assert_unchanged(ledger, [*CLAIM, *INLINE, "--stance", "contradicts"])


def test_claim_rejects_unused_verdict(ledger):
    _assert_unchanged(ledger, [*CLAIM, "--verdict", "positive"], no_open=True)


def test_correction_requires_explicit_verdict(ledger, capsys):
    _assert_unchanged(ledger, ["correct-decision", "--decision-id", "prior", "--rationale", "Correction"], no_open=True)
    assert "requires --decision-id, --verdict, and --rationale" in json.loads(capsys.readouterr().out)["error"]


def test_explicit_correction_binds_artifact_and_preserves_reason(ledger):
    reason = "Earlier result\n\tcorrected"
    assert _run(ledger, [*CORRECT[:-1], reason, *INLINE]) == 0
    with ResearchStateDB(ledger, readonly=True) as db:
        assert db.validate_decisions()["valid"]
        row = db._get_conn().execute("SELECT decision_id, verdict, rationale, artifact_id FROM decision_corrections").fetchone()
        assert tuple(row) == ("prior", "negative", reason, "new")


@pytest.mark.parametrize("override", [None, "negative"])
def test_verdict_defaults_and_transition_override(ledger, override):
    assert _run(ledger, [*RECORD[:-1], "  " + "x" * 512, "--basis-decision-id", "prior", *INLINE]) == 0
    assert _run(ledger, PRUNE + (["--verdict", override] if override else [])) == 0
    with ResearchStateDB(ledger, readonly=True) as db:
        assert db.validate_decisions()["valid"]
        doc = db.export_decision_ledger_dict()
    assert next(d["title"] for d in doc["decisions"] if d["id"] == "d") == "x" * 512
    meta = {d["id"]: d["metadata"] for d in doc["decisions"]}
    assert meta["d"]["verdict"] == "inconclusive"
    assert meta["prior"]["initial_verdict"] == "positive"
    assert meta["prior"]["verdict"] == (override or "positive")
    assert doc["state_events"][-1].get("metadata", {}).get("verdict_override") == override
    assert [c["verdict"] for c in doc["corrections"]] == ([override] if override else [])


def test_conflicting_stances_within_one_call_precede_any_insert(ledger):
    with ResearchStateDB(ledger) as db:
        db.register_artifact("source", "source", {"title": "Study"})
        conn = db._get_conn()
        before = conn.total_changes, tuple(conn.iterdump())
        with pytest.raises(ValueError, match="Conflicting evidence stance"):
            db.add_claim("c", "Observation", evidence=[("source", "supports", ""), ("source", "contradicts", "")])
        assert (conn.total_changes, tuple(conn.iterdump())) == before


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("action", [CLAIM, RECORD])
def test_read_preflight_preserves_empty_and_partial_legacy_database_initialization(tmp_path, legacy, action):
    path = tmp_path / "prior.sqlite"
    conn = sqlite3.connect(path)
    try:
        if legacy:
            conn.executescript("""
                PRAGMA application_id = 0x41524B33;
                PRAGMA user_version = 3;
                CREATE TABLE claims (
                    claim_id TEXT PRIMARY KEY, claim_text TEXT NOT NULL, claim_digest TEXT NOT NULL,
                    status TEXT NOT NULL, metadata_json TEXT NOT NULL DEFAULT '{}'
                ) STRICT;
                INSERT INTO claims VALUES ('old', 'Original', 'prior', 'unresolved', '{}');
            """)
        else:
            conn.execute("VACUUM")
    finally:
        conn.close()
    before = path.read_bytes()
    assert _run(path, [*CORRECT, *INLINE]) == 1
    assert _run(path, [*RECORD, "--basis-decision-id", "absent", *INLINE]) == 1
    if legacy:
        assert _run(path, ["add-claim", "--claim-id", "old", "--text", "Changed", *INLINE]) == 1
    assert path.read_bytes() == before
    assert _run(path, [*action, *INLINE]) == 0
    with ResearchStateDB(path, readonly=True) as db:
        conn = db._get_conn()
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert conn.execute("SELECT artifact_id FROM artifacts").fetchone()[0] == "new"
        if legacy:
            assert conn.execute("SELECT claim_text FROM claims WHERE claim_id='old'").fetchone()[0] == "Original"


def test_concurrent_claim_conflict_rechecked_before_inline_registration(ledger, monkeypatch):
    enter = ResearchStateDB.__enter__
    original_register = ResearchStateDB.register_artifact
    calls = []

    def open_with_competing_claim(db):
        if not db.readonly:
            db.add_claim("c", "Concurrent claim")
        return enter(db)

    def observe_register(db, *args, **kwargs):
        calls.append(args)
        return original_register(db, *args, **kwargs)

    monkeypatch.setattr(ResearchStateDB, "__enter__", open_with_competing_claim)
    monkeypatch.setattr(ResearchStateDB, "register_artifact", observe_register)
    assert _run(ledger, [*CLAIM, *INLINE]) == 1
    assert not calls
    with ResearchStateDB(ledger, readonly=True) as db:
        assert db._get_conn().execute("SELECT claim_text FROM claims WHERE claim_id='c'").fetchone()[0] == "Concurrent claim"
