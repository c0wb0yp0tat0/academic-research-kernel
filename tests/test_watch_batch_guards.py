"""Identifier controls and all-or-nothing admission of retraction watch keys."""
import json
import sqlite3

import pytest

from academic_research_kernel import cli, mcp_server, watch
from academic_research_kernel._stdlib import canonical_json, identifier_error, sha256_hex
from academic_research_kernel.state_db import ResearchStateDB


DOI = "10.1234/a"
BAD_DOIS = [
    "", "  ", "doi:", "not a doi", "doi:doi:10.1234/a", "https://doi.org/doi:10.1234/a",
    DOI + "\r", DOI + "\n", DOI + "\t", DOI + "\0b", DOI + "\x7fb", DOI + "\x85", DOI + "\x9fb", DOI + "\ud800", None, 7,
]


def _state(db):
    conn = db._get_conn()
    return conn.total_changes, tuple(conn.iterdump())


def test_identifier_control_boundaries():
    for code in (*range(32), *range(127, 160)):
        assert identifier_error(f"a{chr(code)}b", "id")
    assert identifier_error("a ~\u00a0文", "id") is None


@pytest.mark.parametrize("bad", ["a\x80b", "a\x85b", "a\x9fb", "a\ud800b"])
def test_native_and_batch_identifiers_rejected_without_writes(bad):
    first = {"artifact_id": "ok", "kind": "source", "payload": {}}
    with ResearchStateDB() as db:
        before = _state(db)
        for operation in (
            lambda: db.register_artifact(bad, "source", {}),
            lambda: db.register_work(bad, "Title"),
            lambda: db.add_claim(bad, "Observation"),
            lambda: db.record_decision(bad, "Decision"),
            lambda: db.reserve_watch_seq("literature", bad),
            lambda: db.reserve_watch_seq(bad, "item"),
            lambda: db.batch_ingest([first, {**first, "artifact_id": bad}]),
            lambda: db.batch_ingest([first, {**first, "artifact_id": "ok2", "parents": [bad]}]),
        ):
            with pytest.raises(ValueError):
                operation()
            assert _state(db) == before


@pytest.mark.parametrize("tail", [{"id": "bad\x80id"}, {"id": "bad\x85"}, {"id": "bad\udfff"}, {"doi": DOI + "\n"}, {"title": "a\x9fb"}])
def test_literature_batch_preflights_selected_keys_before_reduction(tail):
    with ResearchStateDB() as db:
        before = _state(db)
        with pytest.raises(ValueError, match="control"):
            watch.filter_new_literature([{"id": "good"}, tail], db=db)
        assert _state(db) == before
        work = {"doi": DOI, "title": "A\nstudy"}
        title = {"title": "A\nstudy"}
        assert watch.filter_new_literature([{"id": "  "}, work, title, {"title": "a study"}], db=db) == [work, title]


@pytest.mark.parametrize("tail", [
    {"doi": "not a doi"}, {"doi": "doi:"}, {"doi": "doi:doi:10.1234/a", "id": "fallback"},
    {"doi": "https://doi.org/doi:10.1234/a"}, {"doi": False}, {"doi": "\t"}, {"doi": DOI + "\ud800"},
    {"doi": None, "id": 0}, {"doi": " ", "id": "fallback", "title": "bad\0title"},
    {"doi": "", "id": "fallback", "title": "bad\udfff"},
])
def test_literature_invalid_tail_precedes_sqlite(tmp_path, monkeypatch, tail):
    path = tmp_path / "literature.sqlite"
    first = {"doi": "10.1234/good"}
    batch = [first, tail]
    with ResearchStateDB() as db:
        before = _state(db)
        with pytest.raises(ValueError):
            watch.filter_new_literature(batch, db=db)
        assert _state(db) == before
        assert watch.filter_new_literature([first], db=db) == [first]
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("premature SQLite open"))
    with pytest.raises(ValueError):
        watch.run_literature_watch({}, db_path=path, fixture_works=batch)
    assert not path.exists()


def test_literature_aliases_and_missing_doi_fallback_share_legacy_keys():
    works = [{"doi": "https://doi.org/10.2345/A"}, {"doi": "  ", "id": "W1"}, {"doi": None, "title": "A\nStudy"}]
    with ResearchStateDB() as db:
        assert watch.filter_new_literature([*works, {"doi": "10.2345/a"}], db=db) == works
        result = db.import_legacy_watch_json("literature", ["doi:10.2345/a", "id:w1", "title:a study"])
        assert result["unchanged_count"] == 3


@pytest.mark.parametrize("field", ["dois", "topics", "authors"])
def test_watchlist_requires_arrays_of_text(tmp_path, field):
    path = tmp_path / "watch.json"
    for bad in ({DOI: True}, DOI, None, [DOI, 0], ["bad\0text"], ["bad\udfff"]):
        path.write_text(json.dumps({field: bad}), encoding="utf-8")
        with pytest.raises(ValueError):
            watch.load_watchlist(path)
    data = {"dois": ["doi:10.1234/A"], "topics": ["  ", " Topic "], "authors": [" Name "]}
    path.write_text(json.dumps(data), encoding="utf-8")
    assert watch.load_watchlist(path) == {"dois": [DOI], "topics": ["Topic"], "authors": ["Name"]}


@pytest.mark.parametrize("graph", [True, False])
def test_portable_work_id_rejected_even_with_matching_digest(graph):
    with ResearchStateDB() as src, ResearchStateDB() as db:
        if graph:
            src.add_claim("c", "Observation")
            doc = src.export_ceg_dict()
            doc["claims"][0]["target_work_id"] = "work\x80id"
            kind, prefix, load = "graph", "ceg", db.import_ceg_dict
        else:
            src.record_decision("d", "Decision")
            doc = src.export_decision_ledger_dict()
            doc["decisions"][0]["context_work_id"] = "work\x9fid"
            kind, prefix, load = "ledger", "dl", db.import_decision_ledger_dict
        ident, digest = kind + "_id", kind + "_digest"
        doc[digest] = sha256_hex(canonical_json({k: v for k, v in doc.items() if k not in (ident, digest)}))
        doc[ident] = f"{prefix}-{doc[digest][:16]}"
        before = _state(db)
        with pytest.raises(ValueError, match="control"):
            load(doc)
        assert _state(db) == before


@pytest.mark.parametrize("bad", BAD_DOIS)
def test_bad_tail_precedes_reservation_network_and_acknowledgement(bad, monkeypatch):
    monkeypatch.setattr(watch, "_fetch_json", lambda url: pytest.fail("premature provider lookup"))
    with ResearchStateDB() as db:
        monkeypatch.setattr(mcp_server, "_SESSION_DB", db)
        db.commit_watch_observation("retraction", DOI, seq=1, status="retracted")
        before = _state(db)
        with pytest.raises(ValueError):
            watch.check_retraction_report(iter([DOI, bad]), db=db, live=True)
        with pytest.raises(ValueError):
            mcp_server.handle_tool_call("academic_retraction_watch", {"dois": [DOI, bad]})
        assert _state(db) == before
        assert [d["doi"] for d in db.drain_unacked_watch_deltas("retraction")] == [DOI]


def test_invalid_batches_never_open_sqlite(tmp_path, monkeypatch):
    path = tmp_path / "watch.sqlite"
    watchlist = tmp_path / "watch.json"
    legacy = tmp_path / "legacy.json"
    legacy.write_text(json.dumps({DOI: {"is_retracted": True}}), encoding="utf-8")
    monkeypatch.setenv("ARK_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(mcp_server, "_SESSION_DB", None)
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("premature SQLite open"))
    base = ["retraction-watch", "--state-db", str(path)]
    for bad in BAD_DOIS:
        batch = [DOI, bad]
        with pytest.raises(ValueError):
            watch.check_retraction_signals(batch, db_path=path)
        for opts in ({}, {"db_path": str(path)}):
            with pytest.raises(ValueError):
                mcp_server.handle_tool_call("academic_retraction_watch", {"dois": batch, **opts})
        watchlist.write_text(json.dumps({"dois": batch}), encoding="utf-8")
        assert cli.main([*base, "--watchlist", str(watchlist)]) == 1
        if isinstance(bad, str):
            assert cli.main([*base, "--dois", ",".join(batch)]) == 1
    for csv in ("", "," + DOI, DOI + ",," + DOI, DOI + ","):
        assert cli.main([*base, "--import-legacy-json", str(legacy), "--dois", csv]) == 1
    assert not path.exists()


def test_empty_iterable_and_valid_aliases_across_interfaces(monkeypatch, capsys):
    aliases = [" HTTPS://DOI.ORG/10.1234/A. ", " doi:10.1234/B"]
    with ResearchStateDB() as db:
        monkeypatch.setattr(mcp_server, "_SESSION_DB", db)
        before = _state(db)
        empty = watch.check_retraction_report([], db=db)
        assert empty["checked_count"] == 0 and empty["results"] == empty["deltas"] == []
        assert _state(db) == before
        report = watch.check_retraction_report(iter(aliases), db=db)
        remote = mcp_server.handle_tool_call("academic_retraction_watch", {"dois": aliases})
        assert cli.main(["retraction-watch", "--dois", ",".join(aliases)]) == 0
        for result in (report, remote, json.loads(capsys.readouterr().out)):
            assert result["checked_count"] == 2
            assert [row["doi"] for row in result["results"]] == [DOI, "10.1234/b"]
