"""CEG anchor admission must preserve the same binding in both write paths."""
from __future__ import annotations

import json

import pytest

from academic_research_kernel import _state_execution_auth as anchor_helpers
from academic_research_kernel._stdlib import canonical_json, sha256_hex
from academic_research_kernel.mcp_server import handle_tool_call
from academic_research_kernel.state_db import ResearchStateDB


def register(db, artifact):
    db.register_artifact(artifact, 'source', {'book': artifact})


def seal(doc):
    digest = sha256_hex(canonical_json({k: v for k, v in doc.items() if k not in ('graph_id', 'graph_digest')}))
    doc.update(graph_id='ceg-' + digest[:16], graph_digest=digest)
    return doc


def validate(path=None, graph=None):
    args = {'db_path': str(path)} if path is not None else {}
    if graph is not None:
        args['ceg'] = graph
    return handle_tool_call('claim_evidence_validate', args)


def graph(claim, artifact='A', locator='folio 2', *, anchor_id=None, change=None):
    with ResearchStateDB(':memory:') as db:
        register(db, artifact)
        db.add_claim(claim, 'Observed decline', evidence=[(artifact, 'supports', locator)])
        doc = db.export_ceg_dict()
    row, = doc['evidence_anchors']
    if anchor_id:
        row['id'] = anchor_id
        doc['support_edges'][0]['evidence_id'] = anchor_id
    if change == 'kind':
        row['anchor_type'] = 'table_cell'
    elif change == 'receipt':
        row['receipt_ref'] = {'kind': 'lineage', 'schema_version': 'lineage-receipt-1.0',
                              'receipt_id': 'rec-reference', 'receipt_digest': 'a' * 64}
    elif change == 'unlinked':
        doc['claims'].clear()
        doc['support_edges'].clear()
    seal(doc)
    result = validate(graph=doc)
    assert result['valid'], result
    return doc


def fixtures(change):
    mine = graph('mine')
    key = mine['evidence_anchors'][0]['id']
    peer = graph('peer', 'B' if change in ('artifact', 'unlinked') else 'A',
                 'folio 9' if change in ('locator', 'unlinked') else 'folio 2', anchor_id=key, change=change)
    return mine, peer


def reject_without_writes(db, operation):
    conn = db._get_conn()
    before = conn.total_changes, tuple(conn.iterdump())
    with pytest.raises(ValueError, match='Anchor collision'):
        operation()
    assert (conn.total_changes, tuple(conn.iterdump())) == before


@pytest.mark.parametrize('change', ['artifact', 'locator', 'kind', 'receipt', 'unlinked'])
@pytest.mark.parametrize('via_link', [False, True])
def test_portable_to_native_rejects_before_any_write(tmp_path, monkeypatch, change, via_link):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    path = tmp_path / 'portable-first.sqlite3'
    _, peer = fixtures(change)
    with ResearchStateDB(path) as db:
        db.import_ceg_dict(peer)
        if change in ('artifact', 'unlinked'):
            register(db, 'A')
        if via_link:
            db.add_claim('mine', 'Observed decline')
            operation = lambda: db.attach_claim_evidence('mine', 'A', 'supports', 'folio 2')
        else:
            register(db, 'clean')
            operation = lambda: db.add_claim('mine', 'Observed decline', evidence=[
                ('clean', 'supports', 'folio 1'), ('A', 'supports', 'folio 2')])
        reject_without_writes(db, operation)
        assert db.validate_ceg()['valid']
        assert validate(path)['valid']
        current = db.export_ceg_dict()
        assert current['evidence_anchors'] == peer['evidence_anchors']
        with ResearchStateDB(':memory:') as third:
            third.import_ceg_dict(current)
            assert third.export_ceg_dict() == current


@pytest.mark.parametrize('change', ['artifact', 'locator', 'kind', 'receipt', 'unlinked'])
@pytest.mark.parametrize('portable_first', [False, True])
def test_portable_admission_preflight_matches_zero_write_import(tmp_path, monkeypatch, change, portable_first):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    path = tmp_path / 'mix.sqlite3'
    _, peer = fixtures(change)
    with ResearchStateDB(path) as db:
        register(db, 'A')
        if portable_first:
            db.import_ceg_dict(graph('mine'))
        else:
            db.add_claim('mine', 'Observed decline', evidence=[('A', 'supports', 'folio 2')])
        response = validate(path, peer)
        assert not response['valid'] and any('Anchor collision' in e for e in response['errors']), response
        reject_without_writes(db, lambda: db.import_ceg_dict(peer))
        assert db.validate_ceg()['valid']


def test_native_to_native_forced_id_collision_and_same_binding_control(monkeypatch):
    original = anchor_helpers.sha256_hex
    sides = {canonical_json(['A', 'folio 2']), canonical_json(['B', 'folio 9'])}
    monkeypatch.setattr(anchor_helpers, 'sha256_hex', lambda value: '0' * 64 if value in sides else original(value))
    with ResearchStateDB(':memory:') as db:
        register(db, 'A')
        register(db, 'B')
        db.add_claim('mine', 'Observed decline', evidence=[('A', 'supports', 'folio 2')])
        reject_without_writes(db, lambda: db.add_claim('peer', 'Another observation', evidence=[('B', 'supports', 'folio 9')]))
        db.add_claim('peer', 'Another observation')
        reject_without_writes(db, lambda: db.attach_claim_evidence('peer', 'B', 'supports', 'folio 9'))
        db.attach_claim_evidence('peer', 'A', 'supports', 'folio 2')
        assert db.validate_ceg()['valid']
        doc = db.export_ceg_dict()
        assert len(doc['evidence_anchors']) == 1 and len(doc['support_edges']) == 2
    with ResearchStateDB(':memory:') as db:
        register(db, 'A')
        register(db, 'B')
        reject_without_writes(db, lambda: db.add_claim('mine', 'Observed decline', evidence=[
            ('A', 'supports', 'folio 2'), ('B', 'supports', 'folio 9')]))


@pytest.mark.parametrize('first', ['native', 'portable'])
def test_identical_binding_shares_anchor_in_both_orders(tmp_path, monkeypatch, first):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    path = tmp_path / 'shared.sqlite3'
    portable = graph('peer')
    with ResearchStateDB(path) as db:
        register(db, 'A')
        add = lambda: db.add_claim('mine', 'Observed decline', evidence=[('A', 'supports', 'folio 2')])
        load = lambda: db.import_ceg_dict(portable)
        for op in ((add, load) if first == 'native' else (load, add)):
            op()
        doc = db.export_ceg_dict()
        assert {e['claim_id'] for e in doc['support_edges']} == {'mine', 'peer'}
        assert doc['evidence_anchors'] == portable['evidence_anchors']
        assert db.validate_ceg()['valid']
        assert validate(path, doc)['valid']
        with ResearchStateDB(':memory:') as third:
            third.import_ceg_dict(doc)
            assert third.export_ceg_dict() == doc


@pytest.mark.parametrize('first', ['native', 'portable'])
def test_different_ids_at_same_location_keep_native_receipt_binding(tmp_path, monkeypatch, first):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    path = tmp_path / 'separate-ids.sqlite3'
    portable = graph('peer', anchor_id='typed-alias', change='receipt')
    native_id = graph('mine')['evidence_anchors'][0]['id']
    with ResearchStateDB(path) as db:
        register(db, 'A')
        add = lambda: db.add_claim('mine', 'Observed decline', evidence=[('A', 'supports', 'folio 2')])
        load = lambda: db.import_ceg_dict(portable)
        for op in ((add, load) if first == 'native' else (load, add)):
            op()
        doc = db.export_ceg_dict()
        by_claim = {edge['claim_id']: edge['evidence_id'] for edge in doc['support_edges']}
        assert by_claim == {'mine': native_id, 'peer': 'typed-alias'}
        anchors = {row['id']: row for row in doc['evidence_anchors']}
        assert 'receipt_ref' not in anchors[native_id]
        assert anchors['typed-alias']['receipt_ref'] == portable['evidence_anchors'][0]['receipt_ref']
        assert db.validate_ceg()['valid']
        assert validate(path, portable)['valid'] and validate(path, doc)['valid']
        before = db._get_conn().total_changes
        db.import_ceg_dict(portable)
        db.import_ceg_dict(doc)
        assert db._get_conn().total_changes == before
        assert db.export_ceg_dict() == doc
        with ResearchStateDB(':memory:') as third:
            third.import_ceg_dict(doc)
            assert third.export_ceg_dict() == doc


def test_portable_storage_rows_do_not_create_phantom_native_ids(tmp_path, monkeypatch):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    path = tmp_path / 'no-phantom.sqlite3'
    _, occupying = fixtures('artifact')
    alias = graph('alternate', anchor_id='independent-alias')
    with ResearchStateDB(path) as db:
        register(db, 'A')
        db.import_ceg_dict(occupying)
        assert validate(path, alias)['valid']
        db.import_ceg_dict(alias)
        assert db.validate_ceg()['valid']
        assert {row['id'] for row in db.export_ceg_dict()['evidence_anchors']} == {
            occupying['evidence_anchors'][0]['id'], alias['evidence_anchors'][0]['id']}
        reject_without_writes(db, lambda: db.add_claim('mine', 'Observed decline', evidence=[('A', 'supports', 'folio 2')]))


@pytest.mark.parametrize('change', ['artifact', 'kind', 'receipt', 'unlinked', 'edge'])
def test_raw_corruption_is_reported_and_cannot_be_exported(tmp_path, monkeypatch, change):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    path = tmp_path / 'corrupt.sqlite3'
    with ResearchStateDB(path) as db:
        if change == 'edge':
            left, right = graph('mine', anchor_id='left'), graph('peer', 'B', 'folio 9', anchor_id='right')
            db.import_ceg_dict(left)
            db.import_ceg_dict(right)
            conn = db._get_conn()
            row = conn.execute("SELECT edge_extra_json FROM _imported_ceg_edge_meta WHERE claim_id='mine'").fetchone()
            profile = json.loads(row['edge_extra_json'])
            profile['edges'][0]['evidence_id'] = 'right'
            with db.transaction():
                conn.execute("UPDATE _imported_ceg_edge_meta SET edge_extra_json=? WHERE claim_id='mine'", (canonical_json(profile),))
        else:
            _, peer = fixtures(change)
            db.import_ceg_dict(peer)
            if change in ('artifact', 'unlinked'):
                register(db, 'A')
            db.add_claim('mine', 'Observed decline')
            conn = db._get_conn()
            with db.transaction():
                conn.execute("INSERT INTO claim_evidence VALUES ('mine', 'A', 'supports', 'folio 2')")
        before = conn.total_changes, tuple(conn.iterdump())
        expected = 'anchor binding mismatch' if change == 'edge' else 'Anchor collision'
        verdict = db.validate_ceg()
        assert not verdict['valid'] and any(expected in e for e in verdict['errors']), verdict
        mcp = validate(path)
        assert not mcp['valid'] and any(expected in e for e in mcp['errors']), mcp
        with pytest.raises(ValueError, match=expected):
            db.export_ceg_dict()
        assert (conn.total_changes, tuple(conn.iterdump())) == before
