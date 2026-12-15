from collections import Counter
from pathlib import Path

import pytest

from academic_research_kernel._stdlib import canonical_json, sha256_hex
from academic_research_kernel.mcp_server import handle_tool_call
from academic_research_kernel.state_db import ResearchStateDB


def seal(doc):
    digest = sha256_hex(canonical_json({k: v for k, v in doc.items() if k not in ('graph_id', 'graph_digest')}))
    doc.update(graph_id=f'ceg-{digest[:16]}', graph_digest=digest)
    return doc


def add_native(db, claim):
    db.add_claim(claim, 'Original source' if claim == 'native' else f'Observation {claim}',
                 evidence=[('book', 'supports', 'p1')])


def graph(claim, alias=None):
    with ResearchStateDB(':memory:') as db:
        db.register_artifact('book', 'source', {'book': 'book'})
        add_native(db, claim)
        doc = db.export_ceg_dict()
    if alias is not None:
        doc['evidence_anchors'][0].update(id=alias, excerpt=f'Excerpt for {alias}')
        doc['support_edges'][0]['evidence_id'] = alias
    return seal(doc)


def preflight(path, doc):
    return handle_tool_call('claim_evidence_validate', {'db_path': str(path), 'ceg': doc})


def accept(path, doc):
    reply = preflight(path, doc)
    assert reply['valid'], reply['errors']


def assert_merge(path: Path, docs):
    expected = Counter(canonical_json(edge) for doc in docs for edge in doc['support_edges'])
    expected_anchors = {a['id']: a for doc in docs for a in doc['evidence_anchors']}
    with ResearchStateDB(path) as db:
        merged = db.export_ceg_dict()
        assert Counter(map(canonical_json, merged['support_edges'])) == expected
        assert len(merged['evidence_anchors']) == len(expected_anchors)
        assert {a['id']: a for a in merged['evidence_anchors']} == expected_anchors
        before = tuple(db._get_conn().iterdump())
        changes = db._get_conn().total_changes
        for doc in (*docs, merged):
            accept(path, doc)
            db.import_ceg_dict(doc)
        assert db._get_conn().total_changes == changes
        assert tuple(db._get_conn().iterdump()) == before
    third = path.with_name(f'{path.stem}-third.sqlite3')
    with ResearchStateDB(third) as db:
        accept(third, merged)
        db.import_ceg_dict(merged)
    with ResearchStateDB(third, readonly=True) as db:
        assert db.export_ceg_dict() == merged
    for doc in (*docs, merged):
        accept(third, doc)
    return merged


def test_native_edge_keeps_default_anchor_in_either_arrival_order(tmp_path, monkeypatch):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    native, foreign = graph('native'), graph('other', 'foreign-plate')
    assert native['support_edges'][0]['evidence_id'].startswith('ev-')
    outputs = []
    for foreign_first in (False, True):
        path = tmp_path / f'native-{foreign_first}.sqlite3'
        with ResearchStateDB(path) as db:
            db.register_artifact('book', 'source', {'book': 'book'})
            if not foreign_first:
                add_native(db, 'native')
                assert db.export_ceg_dict() == native
            accept(path, foreign)
            db.import_ceg_dict(foreign)
            if foreign_first:
                add_native(db, 'native')
        outputs.append(assert_merge(path, (native, foreign)))
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize('custom_ids', [False, True], ids=['native-and-custom', 'two-custom'])
def test_portable_aliases_merge_and_replay_in_either_arrival_order(tmp_path, monkeypatch, custom_ids):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    # Reverse the lexical order of claims relative to their evidence IDs in the two-custom case.
    if custom_ids:
        a, b = graph('z', 'anc-1'), graph('a', 'anc-2')
    else:
        a, b = graph('native'), graph('other', 'foreign-plate')
    expected_ids = sorted(doc['evidence_anchors'][0]['id'] for doc in (a, b))
    outputs = []
    for idx, (first, second) in enumerate(((a, b), (b, a))):
        path = tmp_path / f'portable-{idx}.sqlite3'
        with ResearchStateDB(path) as db:
            accept(path, first)
            db.import_ceg_dict(first)
            assert db.export_ceg_dict() == first
        with ResearchStateDB(path) as db:
            accept(path, second)
            db.import_ceg_dict(second)
        merged = assert_merge(path, (a, b))
        assert [row['id'] for row in merged['evidence_anchors']] == expected_ids
        outputs.append(merged)
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize('native_first', [False, True])
def test_same_anchor_id_still_rejects_conflicting_profile(tmp_path, monkeypatch, native_first):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    first = graph('native') if native_first else graph('native', 'plate')
    conflicting = graph('other', first['evidence_anchors'][0]['id'])
    conflicting['evidence_anchors'][0]['excerpt'] = 'A different observation'
    seal(conflicting)
    path = tmp_path / 'collision.sqlite3'
    with ResearchStateDB(path) as db:
        if native_first:
            db.register_artifact('book', 'source', {'book': 'book'})
            add_native(db, 'native')
        else:
            db.import_ceg_dict(first)
        result = preflight(path, conflicting)
        before = db._get_conn().total_changes
        assert not result['valid'] and any('collision' in error for error in result['errors'])
        with pytest.raises(ValueError, match='collision'):
            db.import_ceg_dict(conflicting)
        assert db._get_conn().total_changes == before
        assert db.export_ceg_dict() == first


def test_reordering_a_subset_preserves_other_aliases_in_same_bucket(tmp_path, monkeypatch):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    a, b = graph('shared', 'anc-1'), graph('other', 'anc-peer')
    a['evidence_anchors'].append({**a['evidence_anchors'][0], 'id': 'anc-2', 'excerpt': 'Second observation'})
    a['support_edges'].append({**a['support_edges'][0], 'evidence_id': 'anc-2'})
    seal(a)
    path = tmp_path / 'multi.sqlite3'
    with ResearchStateDB(path) as db:
        db.import_ceg_dict(a)
        accept(path, b)
        db.import_ceg_dict(b)
        for key in ('evidence_anchors', 'support_edges'):
            a[key].reverse()
        seal(a)
        accept(path, a)
        db.import_ceg_dict(a, adopt_order=True)
    merged = assert_merge(path, (a, b))
    assert [row['id'] for row in merged['evidence_anchors'] if row['id'] != 'anc-peer'] == ['anc-2', 'anc-1']
