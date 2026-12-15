"""Atomic legacy watch migration and ledger CLI admission contracts."""
from contextlib import contextmanager
from copy import deepcopy
import json

import pytest

from academic_research_kernel import cli, mcp_server
from academic_research_kernel._stdlib import canonical_json, sha256_hex
from academic_research_kernel.state_db import ResearchStateDB


DOI = "10.1234/a"
ALIAS = "https://doi.org/10.1234/A"


def _stamp(db):
    conn = db._get_conn()
    return conn.total_changes, tuple(conn.iterdump())


@contextmanager
def _no_writes(db, *, before_sql=False):
    conn = db._get_conn()
    before = _stamp(db)
    trace = []
    conn.set_trace_callback(trace.append)
    try:
        yield
    finally:
        conn.set_trace_callback(None)
    assert _stamp(db) == before
    if before_sql:
        assert trace == []
    else:
        assert not any(sql.startswith(("BEGIN IMMEDIATE", "SAVEPOINT", "ROLLBACK")) for sql in trace)


def _assert_replay(db, watcher, payload, count):
    with _no_writes(db):
        assert db.import_legacy_watch_json(watcher, payload) == {
            "watcher": watcher, "imported_count": 0, "unchanged_count": count,
        }


@pytest.mark.parametrize("bad", [
    42, None, {"is_retracted": 1}, {"current_observation": 0},
    {"is_retracted": True, "current_observation": False},
    {"is_retracted": False, "current_observation": True},
    {"truncated": 0}, {"truncated": "false"}, {"signals": "flag"}, {"signals": b"flag"},
    {"signals": {}}, {"signals": False}, {"signals": 7}, {"signals": ["ok", 42]},
    {"signals": ["before\x00after"]}, {"signals": ["\ud800"]},
    {"verification_status": "retained_prior\x00suffix"},
])
def test_invalid_late_snapshot_is_rejected_before_sql(bad):
    items = {DOI: {"is_retracted": True}, "10.1234/b": bad}
    with ResearchStateDB() as db:
        for payload in (items, {"dois": items}, {"items": items}):
            with _no_writes(db, before_sql=True), pytest.raises(ValueError):
                db.import_legacy_watch_json("retraction", payload)


@pytest.mark.parametrize("bad", [None, [], {"dois": 7}, {"items": 7}, {DOI: {}, 7: {}},
                                 {DOI: {}, "doi:doi:": {}}, {DOI: {}, "10.1234/b\x00tail": {}}])
def test_invalid_snapshot_container_or_key_is_rejected_before_sql(bad):
    with ResearchStateDB() as db, _no_writes(db, before_sql=True), pytest.raises(ValueError):
        db.import_legacy_watch_json("retraction", bad)


@pytest.mark.parametrize("watcher", ["literature", "custom"])
@pytest.mark.parametrize("bad", [None, "id:a", {"missing": []}, {"seen_ids": 7}, {"seen": "id:a"},
                                 ["id:a", 7], {"seen_ids": ["id:a", "id:b\x00tail"]},
                                 {"seen": {"id:a": {}, "id:b\x85tail": {}}}])
def test_invalid_seen_ids_are_rejected_before_sql(watcher, bad):
    with ResearchStateDB() as db, _no_writes(db, before_sql=True), pytest.raises(ValueError):
        db.import_legacy_watch_json(watcher, bad)


@pytest.mark.parametrize("second", [
    {"is_retracted": False}, {"is_retracted": True, "current_observation": None},
    {"is_retracted": True, "signals": ["another"]}, {"is_retracted": True, "truncated": True},
])
def test_alias_conflict_is_independent_of_order(second):
    entries = [(DOI, {"is_retracted": True}), (ALIAS, second)]
    with ResearchStateDB() as db:
        for order in (entries, reversed(entries)):
            with _no_writes(db, before_sql=True), pytest.raises(ValueError, match="[Cc]onflict"):
                db.import_legacy_watch_json("retraction", dict(order))


@pytest.mark.parametrize("watchlist,legacy", [
    ({"dois": [DOI, "not a doi"]}, {"seen_ids": ["id:W0001"]}),
    (None, {"seen_ids": ["id:W0001"]}),  # Missing watchlist.
    ({"dois": [DOI]}, {"seen_ids": ["id:W0001", 7]}),
    ({"dois": [DOI]}, {"other": []}),
    ({"dois": [DOI]}, None),  # Missing migration file.
])
def test_literature_watch_validates_both_files_before_open(tmp_path, monkeypatch, watchlist, legacy):
    wl, src = tmp_path / "watch.json", tmp_path / "legacy.json"
    for path, data in ((wl, watchlist), (src, legacy)):
        if data is not None:
            path.write_text(json.dumps(data), encoding="utf-8")
    existing = tmp_path / "existing.sqlite"
    with ResearchStateDB(existing) as db:
        db.import_legacy_watch_json("literature", ["original"])
    before = existing.read_bytes()
    monkeypatch.setattr("sqlite3.connect", lambda *a, **kw: pytest.fail("premature SQLite connection"))
    missing = tmp_path / "missing.sqlite"
    for path in (missing, existing):
        assert cli.main(["literature-watch", "--state-db", str(path), "--import-legacy-json", str(src),
                         "--watchlist", str(wl)]) == 1
    assert not missing.exists()
    assert existing.read_bytes() == before


def test_cli_alias_conflict_does_not_persist_either_version(tmp_path):
    path = tmp_path / "watch.sqlite"
    src = tmp_path / "legacy.json"
    with ResearchStateDB(path) as db:
        before = _stamp(db)[1]
    entries = [(DOI, {"is_retracted": True}), (ALIAS, {"is_retracted": False})]
    for order in (entries, reversed(entries)):
        src.write_text(json.dumps(dict(order)), encoding="utf-8")
        assert cli.main(["retraction-watch", "--state-db", str(path), "--import-legacy-json", str(src)]) == 1
        with ResearchStateDB(path, readonly=True) as db:
            assert _stamp(db)[1] == before


def test_equivalent_aliases_commit_once_and_replay_readonly(tmp_path):
    payload = {"items": {
        "schema_version": "legacy", "watcher": "retraction", "updated_at": "yesterday",
        ALIAS: {"is_retracted": True, "signals": [" b ", "a", "a", ""], "truncated": None},
        DOI: {"current_observation": True, "signals": {"a", "b"}, "truncated": False},
        "doi: 10.1234/B": {"signals": None, "verification_status": None},
    }}
    path = tmp_path / "state.sqlite"
    with ResearchStateDB(path) as db:
        conn = db._get_conn()
        trace = []
        conn.set_trace_callback(trace.append)
        result = db.import_legacy_watch_json("retraction", payload)
        conn.set_trace_callback(None)
        assert result == {"watcher": "retraction", "imported_count": 2, "unchanged_count": 1}
        assert [sql for sql in trace if sql.startswith("BEGIN")] == ["BEGIN DEFERRED", "BEGIN IMMEDIATE"]
        assert [tuple(r) for r in conn.execute("SELECT item_key, seq FROM doi_watch_commits ORDER BY item_key")] == [
            (DOI, 1), ("10.1234/b", 1),
        ]
        assert conn.execute("SELECT signals_json FROM doi_watch_state WHERE item_key=?", (DOI,)).fetchone()[0] == '["a","b"]'
        _assert_replay(db, "retraction", payload, 3)
    with ResearchStateDB(path, readonly=True) as db:
        _assert_replay(db, "retraction", payload, 3)
        _assert_replay(db, "retraction", {}, 0)


@pytest.mark.parametrize("confirmed", [True, False, None])
def test_unknown_projects_prior_confirmation_and_merged_signals(confirmed):
    with ResearchStateDB() as db:
        first = {DOI: {"is_retracted": confirmed, "signals": ["prior"]}}
        assert db.import_legacy_watch_json("retraction", first)["imported_count"] == 1
        _assert_replay(db, "retraction", first, 1)
        unknown = {ALIAS: {"signals": ("new",), "truncated": True}}
        assert db.import_legacy_watch_json("retraction", unknown)["imported_count"] == 1
        _assert_replay(db, "retraction", unknown, 1)
        row = db._get_conn().execute("SELECT * FROM doi_watch_state").fetchone()
        assert row["current_status"] == "unknown" and row["confirmed_retracted"] == confirmed
        assert json.loads(row["signals_json"]) == ["new", "prior"] and row["truncated"] == 1
        assert db.import_legacy_watch_json("retraction", {DOI: {}})["imported_count"] == 1
        _assert_replay(db, "retraction", {DOI: {}}, 1)


def test_retained_unknown_replaces_instead_of_merging_history():
    with ResearchStateDB() as db:
        db.update_doi_watch("retraction", DOI, True, ["old"])
        payload = {"dois": {
            DOI: {"is_retracted": False, "current_observation": None, "signals": ["replacement"]},
            ALIAS: {"is_retracted": False, "verification_status": " Retained_Prior ", "signals": ["replacement"]},
        }}
        assert db.import_legacy_watch_json("retraction", payload) == {
            "watcher": "retraction", "imported_count": 1, "unchanged_count": 1,
        }
        row = db._get_conn().execute("SELECT * FROM doi_watch_state").fetchone()
        assert row["current_status"] == "unknown" and row["confirmed_retracted"] == 0
        assert json.loads(row["signals_json"]) == ["replacement"] and row["unacked_delta_json"] is None
        _assert_replay(db, "retraction", payload, 2)


@pytest.mark.parametrize("diagnostic", ["error", "delta"])
def test_matching_observation_still_clears_diagnostics(diagnostic):
    with ResearchStateDB() as db:
        if diagnostic == "error":
            message = "line one\nline\ttwo\r\n"
            db.commit_watch_observation("retraction", DOI, seq=1, status="unknown", error=message)
            assert db._get_conn().execute("SELECT last_error FROM doi_watch_state").fetchone()[0] == message
            payload = {DOI: {}}
        else:
            db.commit_watch_observation("retraction", DOI, seq=1, status="retracted")
            payload = {DOI: {"is_retracted": True}}
        assert db.import_legacy_watch_json("retraction", payload)["imported_count"] == 1
        row = db._get_conn().execute("SELECT last_error, unacked_delta_json FROM doi_watch_state").fetchone()
        assert tuple(row) == (None, None)
        _assert_replay(db, "retraction", payload, 1)


@pytest.mark.parametrize("watcher", ["literature", "custom"])
def test_seen_ids_are_folded_and_pending_deltas_are_acknowledged(watcher):
    with ResearchStateDB() as db:
        db.update_doi_watch(watcher, "known", True, ["live"])
        db.commit_watch_observation(watcher, "pending", seq=1, status="retracted")
        payload = {"seen_ids": ["id:Known", "id:PENDING", ALIAS, DOI, "", "id:pending", "doi:" + DOI]}
        assert db.import_legacy_watch_json(watcher, payload) == {
            "watcher": watcher, "imported_count": 2, "unchanged_count": 4,
        }
        rows = db._get_conn().execute("SELECT item_key, applied_seq, signals_json, unacked_delta_json FROM doi_watch_state")
        assert {r[0]: tuple(r)[1:] for r in rows} == {
            "known": (1, '["live"]', None), "pending": (2, '["legacy_import"]', None),
            DOI: (1, '["legacy_import"]', None),
        }
        _assert_replay(db, watcher, payload, 6)
        _assert_replay(db, watcher, {"seen": {DOI: {}, ALIAS: {}}}, 2)
        _assert_replay(db, watcher, [" ", "id:"], 0)


def _payload_args(tmp_path, mode, text):
    if mode == "json":
        return ["--payload-json", text]
    src = tmp_path / "input.json"
    src.write_text(text, encoding="utf-8")
    return ["--payload-file", str(src)]


ACTIONS = [
    ("add-claim", ["--claim-id", "c", "--text", "Study result"]),
    ("record-decision", ["--decision-id", "d", "--title", "Study choice"]),
    ("correct-decision", ["--decision-id", "prior", "--verdict", "negative", "--rationale", "Correction"]),
]


@pytest.mark.parametrize("action,fields", ACTIONS)
@pytest.mark.parametrize("mode", ["file", "json"])
def test_inline_artifact_checks_payload_and_kind_before_mutation(tmp_path, capsys, action, fields, mode):
    path = tmp_path / "state.sqlite"
    original = {"title": "Source A"}
    with ResearchStateDB(path) as db:
        db.register_artifact("paper", "source", original)
        db.record_decision("prior", "Earlier choice")
        before = _stamp(db)[1]
    argv = ["ledger", "--db", str(path), "--action", action, *fields, "--artifact-id", "paper"]
    for kind, text, error in [
        ("source", '{"title":"Source B"}', "Artifact collision"),
        ("computed_evidence", json.dumps(original), "Artifact collision"),
        ("source", "{", "Expecting"), ("source", "", "Expecting"),
    ]:
        assert cli.main([*argv, "--artifact-kind", kind, *_payload_args(tmp_path, mode, text)]) == 1
        assert error in json.loads(capsys.readouterr().out)["error"]
        with ResearchStateDB(path, readonly=True) as db:
            assert _stamp(db)[1] == before
    assert cli.main([*argv, "--artifact-kind", "source", *_payload_args(tmp_path, mode, json.dumps(original))]) == 0
    with ResearchStateDB(path, readonly=True) as db:
        assert db._get_conn().execute("SELECT count(*) FROM artifacts").fetchone()[0] == 1
        assert db.validate_ceg()["valid"] and db.validate_decisions()["valid"]


@pytest.mark.parametrize("action,fields", ACTIONS)
def test_inline_registration_rolls_back_if_following_mutation_fails(tmp_path, capsys, action, fields):
    path = tmp_path / "state.sqlite"
    with ResearchStateDB(path) as db:
        db.add_claim("c", "Other claim")
        db.record_decision("d", "Other decision")
        before = _stamp(db)[1]
    argv = ["ledger", "--db", str(path), "--action", action, *fields, "--artifact-id", "new"]
    assert cli.main(argv) == 1
    assert "Unknown artifact_id" in json.loads(capsys.readouterr().out)["error"]
    assert cli.main([*argv, "--artifact-kind", "source", "--payload-json", '{"title":"New"}']) == 1
    with ResearchStateDB(path, readonly=True) as db:
        assert _stamp(db)[1] == before


def _reseal(doc, graph):
    key, prefix = ("graph", "ceg") if graph else ("ledger", "dl")
    body = {k: v for k, v in doc.items() if k not in (key + "_id", key + "_digest")}
    digest = sha256_hex(canonical_json(body))
    doc[key + "_digest"] = digest
    doc[key + "_id"] = prefix + "-" + digest[:16]


@pytest.mark.parametrize("graph", [True, False])
@pytest.mark.parametrize("mode", ["file", "json"])
@pytest.mark.parametrize("partial", [False, True])
def test_cli_preflight_matches_mcp_and_rejects_conflicting_peer(tmp_path, monkeypatch, capsys, graph, mode, partial):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "state.sqlite"
    with ResearchStateDB() as source:
        for key in ("a", "b"):
            if graph:
                source.add_claim(key, "Study " + key)
            else:
                source.record_decision(key, "Study " + key, action="commit")
        doc = source.export_ceg_dict() if graph else source.export_decision_ledger_dict()
    with ResearchStateDB(path) as db:
        (db.import_ceg_dict if graph else db.import_decision_ledger_dict)(doc)
        before = _stamp(db)[1]

    if partial:
        # Keep the second uncertainty but omit its owner from the incoming peer.
        doc["claims" if graph else "decisions"].pop()
        if not graph:
            doc["state_events"].pop()
        _reseal(doc, graph)
    incoming = deepcopy(doc)
    incoming["uncertainties"][1 if partial else 0]["reason"] = "Different account"
    _reseal(incoming, graph)
    tool, field, suffix = ("claim_evidence_validate", "ceg", "ceg") if graph else (
        "decision_ledger_validate", "ledger", "decisions",
    )
    assert mcp_server.handle_tool_call(tool, {field: incoming})["valid"]
    argv = ["ledger", "--db", str(path), "--action"]
    for payload, expected in ((doc, True), (incoming, False)):
        result = mcp_server.handle_tool_call(tool, {"db_path": str(path), field: payload})
        assert result["valid"] is expected
        if not expected:
            assert any("uncertainty collision" in error for error in result["errors"])
        args = _payload_args(tmp_path, mode, json.dumps(payload))
        assert cli.main([*argv, "validate-" + suffix, *args]) == (0 if expected else 1)
        assert json.loads(capsys.readouterr().out) == result
    assert cli.main([*argv, "import-" + suffix, *_payload_args(tmp_path, mode, json.dumps(incoming))]) == 1
    with ResearchStateDB(path, readonly=True) as db:
        assert _stamp(db)[1] == before


@pytest.mark.parametrize("action", ["validate-ceg", "validate-decisions"])
def test_validation_uses_readonly_existing_db_and_never_ignores_supplied_json(tmp_path, monkeypatch, capsys, action):
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    path = tmp_path / "state.sqlite"
    argv = ["ledger", "--action", action, "--db"]
    assert cli.main([*argv, ":memory:"]) == 0
    assert cli.main([*argv, str(path)]) == 1
    assert not path.exists()
    with ResearchStateDB(path):
        pass
    capsys.readouterr()
    with ResearchStateDB(path, readonly=True) as db:
        before = _stamp(db)[1]
        doc = db.export_ceg_dict() if action == "validate-ceg" else db.export_decision_ledger_dict()
    opened = []
    original = ResearchStateDB.__enter__

    def track_open(db):
        opened.append(db.readonly)
        return original(db)

    monkeypatch.setattr(ResearchStateDB, "__enter__", track_open)
    for flags in ([], ["--payload-json", json.dumps(doc)]):
        opened.clear()
        assert cli.main([*argv, str(path), *flags]) == 0
        assert json.loads(capsys.readouterr().out)["valid"]
        assert opened == [True]
    for mode in ("json", "file"):
        for malformed in ("{", "", "null"):
            assert cli.main([*argv, str(path), *_payload_args(tmp_path, mode, malformed)]) == 1
        assert cli.main(["ledger", "--action", action, *_payload_args(tmp_path, mode, json.dumps(doc))]) == 0
    with ResearchStateDB(path, readonly=True) as db:
        assert _stamp(db)[1] == before
