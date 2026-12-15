"""Scholarly key admission and read-only ledger CLI preflight."""
from contextlib import contextmanager
from functools import partial
import json
import sqlite3

import pytest

from academic_research_kernel import cli
from academic_research_kernel.state_db import ResearchStateDB


DOI = "10.1234/a"
ALIAS = " HTTPS://doi.org/10.1234/A. "
BAD_DOIS = [
    "", "   ", "doi:", "not a doi", "doi:doi:10.1234/a", "https://doi.org/doi:10.1234/a",
    "10.123/a", "10.1234/", "10.1234/.", "10.1234/a b", "10.1234/a\x00b", "doi:\t10.1234/a",
    "10.1234/a\n", "10.1234/a\x85", "2401.01234", False,
]


@contextmanager
def _reject_before_sql(db):
    conn = db._get_conn()
    before = conn.total_changes, tuple(conn.iterdump())
    sql = []
    conn.set_trace_callback(sql.append)
    try:
        with pytest.raises(ValueError):
            yield
    finally:
        conn.set_trace_callback(None)
    assert conn.total_changes - before[0] == 0
    assert tuple(conn.iterdump()) == before[1]
    assert sql == []


@pytest.mark.parametrize("bad", BAD_DOIS)
def test_invalid_doi_cannot_register_reserve_commit_acknowledge_or_import(bad):
    with ResearchStateDB() as db:
        db.commit_watch_observation("retraction", ALIAS, seq=1, status="retracted")
        with _reject_before_sql(db):
            db.register_work("w", "Study", doi=bad, arxiv_id="2401.01234")
        with _reject_before_sql(db):
            db.reserve_watch_seq("retraction", bad)
        with _reject_before_sql(db):
            db.commit_watch_observation("retraction", bad, seq=2, status="not_retracted")
        with _reject_before_sql(db):
            db.drain_unacked_watch_deltas("retraction", iter([DOI, bad]))
        with _reject_before_sql(db):
            db.update_doi_watch("retraction", bad, True)
        batch = {"10.1234/first": {"is_retracted": True}, bad: {"is_retracted": False}}
        for payload in (batch, {"items": batch}, {"dois": batch}):
            with _reject_before_sql(db):
                db.import_legacy_watch_json("retraction", payload)
        assert [d["doi"] for d in db.drain_unacked_watch_deltas("retraction", [ALIAS])] == [DOI]


@pytest.mark.parametrize("bad", [
    "", "  ", "arxiv:", "not arXiv", "2401.012", "2401.01234v", "2401.01234\x00", "\t2401.01234",
    "arXiv:arXiv:2401.01234", DOI, "pmid:12345", "W1234", 0,
])
def test_invalid_arxiv_precedes_registration(bad):
    with ResearchStateDB() as db, _reject_before_sql(db):
        db.register_work("w", "Study", doi=ALIAS, arxiv_id=bad)


@pytest.mark.parametrize("raw,canonical", [
    ("2401.01234", "2401.01234"), ("2401.01234v2", "2401.01234v2"), (" 2401.01234V2 ", "2401.01234v2"),
    ("arXiv:2301.00001", "2301.00001"), ("https://arxiv.org/abs/2301.00001", "2301.00001"),
    ("https://arxiv.org/pdf/2301.00001v3.pdf", "2301.00001v3"), ("hep-th/9901001", "hep-th/9901001"),
    ("math.GT/0309136", "math.gt/0309136"),
])
def test_canonical_scholarly_keys_are_stored_and_replayable(raw, canonical):
    with ResearchStateDB() as db:
        original = db.register_work("w", "A  study", doi=ALIAS, arxiv_id=raw)
        assert original == db.register_work("w", "A study", doi=DOI, arxiv_id=canonical)
        assert tuple(db._get_conn().execute("SELECT doi, arxiv_id, title FROM works").fetchone()) == (
            DOI, canonical, "A study",
        )
        other = db.register_work("other", "Other study", doi=None, arxiv_id=None)
        assert other["doi"] is None and other["arxiv_id"] is None


@pytest.mark.parametrize("watcher", ["custom", "literature"])
def test_legacy_non_doi_watchers_skip_empty_keys(watcher):
    with ResearchStateDB() as db:
        result = db.import_legacy_watch_json(watcher, ["id:good", "", "   ", "id:   "])
        assert result == {"watcher": watcher, "imported_count": 1, "unchanged_count": 0}
        assert db._get_conn().execute("SELECT item_key FROM doi_watch_state").fetchone()[0] == "good"


MUTATIONS = [
    ("add-claim", ["--claim-id", "c", "--text", "Observation"]),
    ("record-decision", ["--decision-id", "d", "--title", "Decision"]),
    ("correct-decision", ["--decision-id", "prior", "--verdict", "negative", "--rationale", "Correction"]),
]
VALIDATIONS = ["validate-ceg", "validate-decisions"]


def _dump(path):
    with ResearchStateDB(path, readonly=True) as db:
        return tuple(db._get_conn().iterdump())


def _guarded_cli(capsys, argv, expected, *, path=None, opens=False):
    """Observe the CLI's own connections from creation, including rolled-back writes."""
    before = _dump(path) if path else None
    opened, changes, sql = [], [], []

    class ObservedConnection(sqlite3.Connection):
        def __init__(self, database, *args, **kwargs):
            super().__init__(database, *args, **kwargs)
            opened.append(str(database))
            self.start = self.total_changes
            self.set_trace_callback(sql.append)

        def close(self):
            changes.append(self.total_changes - self.start)
            super().close()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", partial(sqlite3.connect, factory=ObservedConnection))
        rc = cli.main(["ledger", *argv])
    result = json.loads(capsys.readouterr().out)
    assert rc == expected, result
    assert opened == ([path.resolve().as_uri() + "?mode=ro"] if opens else [])
    assert changes == [0] * len(opened)
    assert not any(s.lstrip().upper().startswith((
        "CREATE", "INSERT", "UPDATE", "DELETE", "REPLACE", "ALTER", "DROP", "BEGIN IMMEDIATE", "ROLLBACK",
    )) for s in sql)
    if path:
        assert _dump(path) == before
    return result


@pytest.fixture
def ledger_path(tmp_path):
    path = tmp_path / "ledger.sqlite"
    with ResearchStateDB(path) as db:
        db.register_artifact("a", "source", {"x": 1})
        db.record_decision("prior", "Earlier decision")
    return path


@pytest.mark.parametrize("action,fields", MUTATIONS)
@pytest.mark.parametrize("kind", [None, "source"])
def test_artifact_reference_checks_only_explicit_kind(ledger_path, capsys, action, fields, kind):
    args = ["--db", str(ledger_path), "--action", action, *fields, "--artifact-id"]
    for wrong in ("data_snapshot", "computed_evidence"):
        result = _guarded_cli(capsys, [*args, "a", "--artifact-kind", wrong], 1, path=ledger_path, opens=True)
        assert result["error"] == f"Artifact 'a' has kind 'source', expected {wrong!r}"
    result = _guarded_cli(capsys, [*args, "missing"], 1, path=ledger_path, opens=True)
    assert "Unknown artifact_id 'missing'" in result["error"]
    flags = ["--artifact-kind", kind] if kind else []
    assert cli.main(["ledger", *args, "a", *flags]) == 0
    with ResearchStateDB(ledger_path, readonly=True) as db:
        assert db.validate_ceg()["valid"] and db.validate_decisions()["valid"]


@pytest.mark.parametrize("action,fields", [("register-artifact", []), *MUTATIONS])
def test_registration_defaults_to_computed_evidence(ledger_path, action, fields):
    assert cli.main(["ledger", "--db", str(ledger_path), "--action", action, *fields,
                     "--artifact-id", "new", "--payload-json", '{"x":1}']) == 0
    with ResearchStateDB(ledger_path, readonly=True) as db:
        row = db._get_conn().execute("SELECT kind FROM artifacts WHERE artifact_id='new'").fetchone()
        assert row[0] == "computed_evidence"


@pytest.mark.parametrize("action", [
    "register-artifact", *(name for name, _ in MUTATIONS), "transition-decision", "link-claims",
    "export-ceg", "export-decisions", "import-ceg", "import-decisions", "trace-claim", "trace-decision", *VALIDATIONS,
])
def test_dual_payload_flags_rejected_before_parsing_or_opening(ledger_path, tmp_path, capsys, action):
    src = tmp_path / "payload.json"
    base = ["--db", str(ledger_path), "--action", action, *dict(MUTATIONS).get(action, []),
            "--artifact-id", "a", "--artifact-kind", "source"]
    one, two = '{"x":1}', '{"x":2}'
    for inline, file_text in ((one, two), (two, one), ("{", one), (one, "{"), ("", one)):
        src.write_text(file_text, encoding="utf-8")
        file_args, json_args = ["--payload-file", str(src)], ["--payload-json", inline]
        for flags in (file_args + json_args, json_args + file_args):
            result = _guarded_cli(capsys, base + flags, 1, path=ledger_path)
            assert result["error"] == "ledger accepts either --payload-file or --payload-json, not both"


def _document(action, text):
    with ResearchStateDB() as db:
        if action == "validate-ceg":
            db.add_claim("item", text)
            return db.export_ceg_dict()
        db.record_decision("item", text)
        return db.export_decision_ledger_dict()


def _payload(tmp_path, mode, raw):
    if mode == "json":
        return ["--payload-json", raw]
    path = tmp_path / "input.json"
    path.write_text(raw, encoding="utf-8")
    return ["--payload-file", str(path)]


@pytest.mark.parametrize("action", VALIDATIONS)
@pytest.mark.parametrize("mode", ["json", "file"])
def test_validation_cannot_create_missing_db(tmp_path, capsys, action, mode):
    missing_db = tmp_path / "absent" / "state.sqlite"
    base = ["--action", action, "--db", str(missing_db)]
    for raw in (None, "{}", json.dumps(_document(action, "Original")), "null", "{", ""):
        flags = [] if raw is None else _payload(tmp_path, mode, raw)
        before = set(tmp_path.iterdir())
        result = _guarded_cli(capsys, base + flags, 1)
        assert not missing_db.exists() and set(tmp_path.iterdir()) == before
        if raw in ("null", "{", ""):
            assert "not null" in result["error"] if raw == "null" else "Expecting" in result["error"]
            continue
        assert result["valid"] is False
        assert result["errors"] == [f"Database file does not exist: {missing_db.resolve()}"]
        if action == "validate-ceg":
            assert result["provenance_summary"] == {
                "kernel_executed_support_edges": 0, "external_unverified_support_edges": 0,
                "unverified_support_claim_ids": [],
            }
        else:
            assert result["verification_scope"] == "validation_failed"
    result = _guarded_cli(capsys, ["--action", action, "--db", str(tmp_path)], 1)
    assert result["valid"] is False


@pytest.mark.parametrize("action", VALIDATIONS)
@pytest.mark.parametrize("mode", ["json", "file"])
@pytest.mark.parametrize("set_root", [False, True])
def test_explicit_db_outside_workspace_is_authoritative_and_readonly(tmp_path, monkeypatch, capsys, action, mode, set_root):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    if set_root:
        monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(workspace))
    else:
        monkeypatch.delenv("ARK_WORKSPACE_ROOT", raising=False)
    path = tmp_path / "outside.sqlite"
    original = _document(action, "Original")
    with ResearchStateDB(path) as db:
        (db.import_ceg_dict if action == "validate-ceg" else db.import_decision_ledger_dict)(original)
    base = ["--action", action, "--db", str(path)]
    assert _guarded_cli(capsys, base, 0, path=path, opens=True)["valid"]
    for raw in ("null", "", "{"):
        _guarded_cli(capsys, base + _payload(tmp_path, mode, raw), 1, path=path)
    for doc, valid in ((original, True), (_document(action, "Different"), False)):
        flags = _payload(tmp_path, mode, json.dumps(doc))
        assert _guarded_cli(capsys, ["--action", action, *flags], 0)["valid"]
        result = _guarded_cli(capsys, base + flags, 0 if valid else 1, path=path, opens=True)
        assert result["valid"] is valid
        if not valid:
            assert any("collision" in error.lower() for error in result["errors"])
    assert not list(workspace.iterdir())


@pytest.mark.parametrize("action", VALIDATIONS)
def test_validation_accepts_memory_and_rejects_non_object_payloads(tmp_path, monkeypatch, capsys, action):
    monkeypatch.chdir(tmp_path)
    base = ["--action", action]
    memory = ["--state-db", ":memory:"]
    for flags in ([], ["--payload-json", json.dumps(_document(action, "Study"))]):
        assert cli.main(["ledger", *base, *memory, *flags]) == 0
        assert json.loads(capsys.readouterr().out)["valid"]
    for raw in ("[]", "false", "{}"):
        result = _guarded_cli(capsys, [*base, "--payload-json", raw], 1)
        assert not result["valid"] and result["errors"]
    assert not list(tmp_path.iterdir())
