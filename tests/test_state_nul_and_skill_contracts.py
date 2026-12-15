"""SQLite dump fidelity, write preflight and bundled review guidance."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3

import pytest

from academic_research_kernel.state_db import ResearchStateDB


ROOT = Path(__file__).parents[1]
PACKAGE = ROOT / "src" / "academic_research_kernel"


@contextmanager
def _reject_before_write(db):
    conn = db._get_conn()
    before = conn.total_changes, tuple(conn.iterdump())
    trace = []
    conn.set_trace_callback(trace.append)
    try:
        with pytest.raises((TypeError, ValueError)):
            yield
    finally:
        conn.set_trace_callback(None)
    assert not any(sql.lstrip().upper().startswith(("BEGIN", "SAVEPOINT")) for sql in trace)
    assert (conn.total_changes, tuple(conn.iterdump())) == before


@pytest.mark.parametrize("field", ["work_id", "title", "doi", "arxiv_id"])
def test_work_rejects_nul_before_begin(field):
    fields = {"work_id": "w", "title": "Title", field: "2401.01234\x00suffix"}
    with ResearchStateDB(":memory:") as db, _reject_before_write(db):
        db.register_work(**fields)


@pytest.mark.parametrize("field", ["doi", "arxiv_id"])
@pytest.mark.parametrize("value", [0, False, b"id", "doi:\t10.1234/a", "id\n", "a\x1fb", "a\x7fb", "a\x85b"])
def test_work_checks_raw_identifiers_before_normalization(field, value):
    with ResearchStateDB(":memory:") as db, _reject_before_write(db):
        db.register_work("w", "Title", **{field: value})


@pytest.mark.parametrize("watcher", ["retraction", "literature", "custom"])
@pytest.mark.parametrize("key", ["10.1234/a\x00tail", "doi:\t10.1234/a", "10.1234/a\r", "a\x7fb", "a\x85b"])
def test_watch_rejects_invalid_keys_without_reserving_or_acknowledging(watcher, key):
    with ResearchStateDB(":memory:") as db:
        with _reject_before_write(db):
            db.reserve_watch_seq(watcher, key)
        with _reject_before_write(db):
            db.commit_watch_observation(watcher, key, seq=1, status="unknown")
        with _reject_before_write(db):
            db.update_doi_watch(watcher, key, True)
        good = "10.1234/a"
        db.commit_watch_observation(watcher, good, seq=1, status="retracted")
        with _reject_before_write(db):
            db.drain_unacked_watch_deltas(watcher, iter([good, key]))
        assert [d["doi"] for d in db.drain_unacked_watch_deltas(watcher)] == [good]


@pytest.mark.parametrize("error", ["first\x00second", False, 0, b"message"])
def test_watch_error_rejected_before_state_or_commit_write(error):
    with ResearchStateDB(":memory:") as db:
        key = "10.1234/a"
        seq = db.reserve_watch_seq("retraction", key)
        with _reject_before_write(db):
            db.commit_watch_observation("retraction", key, seq=seq, status="unknown", error=error)


@pytest.mark.parametrize("bad", ["a\x00tail", "a\tb", "a\n", "a\x7fb", "a\x85b"])
def test_legacy_import_checks_all_keys_before_writing_the_first(bad):
    entries = {"10.1234/good": {"is_retracted": True}, "10.1234/" + bad: {}}
    seen = ["id:good", "title:" + bad]
    with ResearchStateDB(":memory:") as db:
        for payload in (entries, {"dois": entries}, {"items": entries}):
            with _reject_before_write(db):
                db.import_legacy_watch_json("retraction", payload)
        for payload in (seen, {"seen_ids": seen}, {"seen": dict.fromkeys(seen)}):
            with _reject_before_write(db):
                db.import_legacy_watch_json("literature", payload)


def test_dump_preserves_work_watch_multiline_errors_and_escaped_json():
    error = "line one\nline two: 'retry'\r\n"
    embedded = "before\x00after"
    with ResearchStateDB(":memory:") as db:
        work = db.register_work("w", "A study", doi=" HTTPS://doi.org/10.1234/A. ",
                                arxiv_id=" 2401.01234V2 ", metadata={"note": embedded})
        assert (work["doi"], work["arxiv_id"]) == ("10.1234/a", "2401.01234v2")
        db.commit_watch_observation("retraction", "doi: 10.1234/A", seq=1, status="unknown",
                                    signals=[embedded], error=error)
        conn = db._get_conn()
        dump = "\n".join(conn.iterdump())
        with closing(sqlite3.connect(":memory:")) as clone:
            clone.executescript(dump)
            for table in ("works", "doi_watch_state", "doi_watch_commits"):
                query = f"SELECT * FROM {table}"
                assert clone.execute(query).fetchall() == [tuple(row) for row in conn.execute(query)]
            assert json.loads(clone.execute("SELECT metadata_json FROM works").fetchone()[0])["note"] == embedded
            key, message, signals = clone.execute("SELECT item_key, last_error, signals_json FROM doi_watch_state").fetchone()
            assert (key, message, json.loads(signals)) == (work["doi"], error, [embedded])
            snapshot = clone.execute("SELECT snapshot_json FROM doi_watch_commits").fetchone()[0]
            assert json.loads(snapshot)["error"] == error


def test_state_module_size():
    assert len((PACKAGE / "state_db.py").read_text(encoding="utf-8").splitlines()) < 1800


def test_review_skill_parity_and_input_boundaries():
    skill = Path("audit-peer-review") / "SKILL.md"
    source = (ROOT / "skills" / skill).read_bytes()
    assert source == (PACKAGE / "portable_skills" / skill).read_bytes()
    guide = source.decode("utf-8")
    assert "tools/benchmarks/run_peer_review_and_incidence_benchmarks.py" in guide
    assert "sys.get_int_max_str_digits()" in guide and "4300" in guide
    tracks = [line for line in guide.splitlines() if line.startswith("- **NeurIPS ")]
    assert any("2024" in line and "1–10" in line for line in tracks)
    assert not any("2025–2026+" in line for line in tracks)
    year_2025, = [line for line in tracks if line.startswith("- **NeurIPS 2025**:")]
    year_2026, = [line for line in tracks if line.startswith("- **NeurIPS 2026+**:")]
    assert "main and `Datasets & Benchmarks` tracks use `rating` (`1–6`)" in year_2025
    assert "Evaluations & Datasets" not in year_2025 and "1–5" not in year_2025
    assert "`Position` track has 125 ratings outside the main scale across 74 papers" in year_2025
    assert "`allow_agreement=False`" in year_2025 and "did not treat `agreement` as the primary score" in year_2025
    assert "main and renamed `Evaluations & Datasets` tracks use `rating` (`1–6`)" in year_2026
    assert "`Position` track uses `agreement` (`1–5`)" in year_2026
    assert "Datasets & Benchmarks" not in year_2026
    shared, = [line for line in guide.splitlines() if line.startswith("NeurIPS 2025 and 2026+ share")]
    for field in ("confidence", "clarity", "quality", "significance", "originality",
                  "wc_strengths_and_weaknesses", "wc_limitations"):
        assert f"`{field}`" in shared
    assert "Separate tracks and opted-in public `Reject` records" in shared


def test_getting_started_install_environments():
    english = (ROOT / "docs/getting-started.md").read_text(encoding="utf-8")
    assert "`uv tool install` automatically creates an isolated tool environment" in english
    assert "`pip install` uses the active or selected Python environment and does not create one" in english
    assert "create and activate a virtual environment first" in english

    chinese = (ROOT / "docs/getting-started.zh-CN.md").read_text(encoding="utf-8")
    assert "`uv tool install` 会自动创建隔离的工具环境" in chinese
    assert "`pip install` 使用当前激活的 Python 环境或您指定的环境，不会自动创建虚拟环境" in chinese
    assert "先创建并激活虚拟环境" in chinese
