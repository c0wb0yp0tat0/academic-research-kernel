"""Portable peers agree on content, not necessarily on display order."""
from copy import deepcopy
from itertools import permutations

import pytest

from academic_research_kernel._stdlib import canonical_json, sha256_hex
from academic_research_kernel.mcp_server import handle_tool_call
from academic_research_kernel.state_db import ResearchStateDB


def seal(doc):
    key, prefix = ('graph', 'ceg') if 'claims' in doc else ('ledger', 'dl')
    digest, identity = key + '_digest', key + '_id'
    doc[digest] = sha256_hex(canonical_json({k: v for k, v in doc.items() if k not in (digest, identity)}))
    doc[identity] = prefix + '-' + doc[digest][:16]
    return doc


def snapshot(graph, parents, notes='', *, bases=False, linked=False):
    with ResearchStateDB(':memory:') as db:
        for key in sorted(parents):
            if graph:
                if linked:
                    db.register_artifact(key, 'source', {'title': key})
                db.add_claim(key, 'claim ' + key, evidence=[(key, 'supports', 'p')] if linked else [])
            else:
                basis = {'c': 'a', 'd': 'b'}.get(key) if bases else None
                db.record_decision(key, key, basis_decision_id=basis)
        doc = db.export_ceg_dict() if graph else db.export_decision_ledger_dict()
    if not graph and not bases:
        for event in doc['state_events']:
            key = event['decision_id']
            event.update(sequence=ord(key), event_id='evt-' + sha256_hex(key)[:32])
    doc['claims' if graph else 'decisions'].sort(key=lambda row: parents.index(row['id']))
    for key in notes:
        doc['uncertainties'].append({'item_id': f'unc-{ord(key):016x}', 'subject_id': key,
                                     'kind': 'generic_uncertainty', 'reason': 'Check ' + key, 'needs_human': True})
    return seal(doc)


def check_join(tmp_path, graph, peers):
    load = ResearchStateDB.import_ceg_dict if graph else ResearchStateDB.import_decision_ledger_dict
    export = ResearchStateDB.export_ceg_dict if graph else ResearchStateDB.export_decision_ledger_dict
    validate = ResearchStateDB.validate_ceg if graph else ResearchStateDB.validate_decisions
    tool, field = ('claim_evidence_validate', 'ceg') if graph else ('decision_ledger_validate', 'ledger')
    outputs = set()
    wanted = {r['item_id']: r for doc in peers for r in doc['uncertainties']}
    for n, order in enumerate(permutations(peers)):
        path = tmp_path / f'{n}.sqlite3'
        for i, doc in enumerate(order):
            with ResearchStateDB(path) as db:
                check = handle_tool_call(tool, {'db_path': str(path), field: doc})
                assert check['valid'], check
                load(db, deepcopy(doc))
            with ResearchStateDB(path, readonly=True) as db:
                assert validate(db)['valid']
                merged = export(db)
                if i == 0:
                    assert merged == doc
        assert {r['item_id']: r for r in merged['uncertainties']} == wanted
        assert len(merged['uncertainties']) == len(wanted)
        outputs.add(canonical_json(merged))
        with ResearchStateDB(':memory:') as recipient:
            load(recipient, merged)
            assert export(recipient) == merged and validate(recipient)['valid']
            before = recipient._get_conn().total_changes
            for peer in order:
                load(recipient, peer)
                assert recipient._get_conn().total_changes == before
                assert export(recipient) == merged
        with ResearchStateDB(path) as db:
            conn = db._get_conn()
            before = conn.total_changes, tuple(conn.iterdump())
            for doc in (*order, merged):
                check = handle_tool_call(tool, {'db_path': str(path), field: doc})
                assert check['valid'], check
                load(db, deepcopy(doc))
                assert conn.total_changes == before[0]
                assert tuple(conn.iterdump()) == before[1]
                assert export(db) == merged
    assert len(outputs) == 1


@pytest.mark.parametrize('group', ['uncertainties', 'bases', 'forks', 'evidence_anchors', 'support_edges', 'claim_relations'])
def test_same_parents_reversed_children(tmp_path, monkeypatch, group):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    graph = group not in ('bases', 'forks')
    doc = snapshot(graph, 'abcd', bases=not graph, linked=group in ('support_edges', 'evidence_anchors'))
    if group == 'forks':
        doc[group] = [{'decision_id': i, 'alternative_id': j, 'relation': 'considered'} for i, j in ('ac', 'bd')]
    if group == 'claim_relations':
        doc[group] = [{'source_claim_id': i, 'target_claim_id': j, 'relation_type': 'cites'} for i, j in ('ac', 'bd')]
    other = deepcopy(doc)
    other[group].reverse()
    assert seal(doc) != seal(other)
    check_join(tmp_path, graph, [doc, other])


@pytest.mark.parametrize('graph', [True, False])
@pytest.mark.parametrize('pieces', [
    (('a', 'zy'), ('b', 'yx')),
    (('a', 'zy'), ('', 'yx')),
    (('a', 'zy'), ('b', 'yx'), ('', 'xz')),
    (('ab', 'xy'), ('bc', 'yx')),
    (('ab', 'yx'), ('bc', 'yx'), ('', 'xz')),
    (('ab', 'xy'), ('ab', 'yx')),
])
def test_standalone_items_are_merged_by_identity(tmp_path, monkeypatch, graph, pieces):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    check_join(tmp_path, graph, [snapshot(graph, *part) for part in pieces])


def test_ledger_basis_order_with_third_subset(tmp_path, monkeypatch):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    doc = snapshot(False, 'abcd', bases=True)
    other = deepcopy(doc)
    other['bases'].reverse()
    check_join(tmp_path, False, [doc, seal(other), snapshot(False, 'ab', bases=True)])


@pytest.mark.parametrize('graph', [True, False])
def test_standalone_item_content_conflict_still_rejects_before_write(graph):
    doc = snapshot(graph, 'a', 'xy')
    other = snapshot(graph, 'ab', 'yz')
    next(r for r in other['uncertainties'] if r['subject_id'] == 'y')['reason'] = 'Different note'
    load = ResearchStateDB.import_ceg_dict if graph else ResearchStateDB.import_decision_ledger_dict
    with ResearchStateDB(':memory:') as db:
        load(db, doc)
        conn = db._get_conn()
        before = conn.total_changes, tuple(conn.iterdump())
        with pytest.raises(ValueError, match='uncertainty collision'):
            load(db, seal(other))
        assert (conn.total_changes, tuple(conn.iterdump())) == before


@pytest.mark.parametrize('via_mcp', [False, True])
def test_native_status_roundtrip(tmp_path, monkeypatch, via_mcp):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    path = tmp_path / 'native.sqlite3'
    args = dict(claim_id='x', claim_text='Q', metadata={'status': 'unresolved', 'note': 'keep'})
    if via_mcp:
        handle_tool_call('claim_evidence_add', {**args, 'db_path': str(path)})
    else:
        with ResearchStateDB(path) as db:
            db.add_claim(**args)
    with ResearchStateDB(path) as db:
        assert db.validate_ceg()['valid']
        doc = db.export_ceg_dict()
        assert doc['claims'][0]['metadata'] == args['metadata']
        changes = db._get_conn().total_changes
        db.import_ceg_dict(doc)
        assert db._get_conn().total_changes == changes
        assert db.export_ceg_dict() == doc


@pytest.mark.parametrize('bad_status', ['withdrawn', 'supported', False, ['unresolved']])
def test_conflicting_native_status_rejects_without_write(tmp_path, monkeypatch, bad_status):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    path = tmp_path / 'bad.sqlite3'
    args = dict(claim_id='x', claim_text='Q', metadata={'status': bad_status})
    with ResearchStateDB(path) as db:
        before = db._get_conn().total_changes
        with pytest.raises(ValueError, match='metadata.status'):
            db.add_claim(**args)
        assert db._get_conn().total_changes == before
    with pytest.raises(ValueError, match='metadata.status'):
        handle_tool_call('claim_evidence_add', {**args, 'db_path': str(path)})
    with ResearchStateDB(path, readonly=True) as db:
        assert db.export_ceg_dict()['claims'] == []
        assert db.validate_ceg()['valid']


def test_old_native_shadow_status_does_not_block_own_export():
    with ResearchStateDB(':memory:') as db:
        db.add_claim('x', 'Q')
        conn = db._get_conn()
        # Reproduce a row already persisted by the previous native writer.
        conn.execute('UPDATE claims SET metadata_json = ?', (canonical_json({'status': 'withdrawn', 'note': 'keep'}),))
        original = tuple(conn.iterdump()), conn.total_changes
        doc = db.export_ceg_dict()
        assert doc['claims'][0]['metadata'] == {'status': 'unresolved', 'note': 'keep'}
        assert db.validate_ceg()['valid']
        db.import_ceg_dict(doc)
        assert (tuple(conn.iterdump()), conn.total_changes) == original


@pytest.mark.parametrize('value, count, share', [
    (False, 1, 0.0), (True, 1, 0.0), (None, 1, 0.0), ('0', 1, 0.0), (-1, 1, 0.0),
    (0, 2, 0.5), (1.0, 2, 0.5), (3, 2, 0.0),
])
def test_reply_counts_require_json_numbers(tmp_path, monkeypatch, capsys, value, count, share):
    import json
    from academic_research_kernel.cli import main
    from academic_research_kernel.openreview_audit import summarize_venue_mirror

    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    rows = [{'id': 'control', 'rating': '3;5', 'replies_avg': [3]},
            {'id': 'case', 'rating': '3;5', 'replies_avg': [value]}]
    path = tmp_path / 'sample.json'
    path.write_text(json.dumps(rows), encoding='utf-8')
    assert main(['openreview-audit', '--venue-summary', str(path)]) == 0
    cli_summary = json.loads(capsys.readouterr().out)
    for result in (cli_summary, summarize_venue_mirror(rows)):
        facts = result['review_forensics']
        assert facts['discussion_tracked_submissions'] == count
        assert facts['zero_discussion_beyond_reviews_share'] == share
    for non_finite in (float('nan'), float('inf'), float('-inf')):
        nf_facts = summarize_venue_mirror([rows[0], {'id': 'nf', 'rating': '3;5', 'replies_avg': [non_finite]}])['review_forensics']
        assert nf_facts['discussion_tracked_submissions'] == 1
        assert nf_facts['zero_discussion_beyond_reviews_share'] == 0.0


@pytest.mark.parametrize('graph', [True, False])
def test_non_generic_external_uncertainties_merge_and_replay(tmp_path, monkeypatch, graph):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    second_kind = 'ambiguous_locator' if graph else 'missing_receipt'
    p1 = snapshot(graph, 'ab')
    p1['uncertainties'].append({
        'item_id': 'unc-00000000000000a1', 'subject_id': 'ext-art-1',
        'kind': 'missing_receipt', 'reason': 'External receipt 1', 'needs_human': True,
    })
    p2 = snapshot(graph, 'bc')
    p2['uncertainties'].append({
        'item_id': 'unc-00000000000000a2', 'subject_id': 'ext-art-2',
        'kind': second_kind, 'reason': 'External receipt 2', 'needs_human': True,
    })
    check_join(tmp_path, graph, [seal(p1), seal(p2)])


@pytest.mark.parametrize('graph', [True, False])
def test_cross_peer_claimed_subject_uncertainty_converges_in_all_orders(tmp_path, monkeypatch, graph):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    shared_unc = {
        'item_id': 'unc-00000000000000c0', 'subject_id': 'c',
        'kind': 'generic_uncertainty', 'reason': 'Check c across peers', 'needs_human': True,
    }
    p0 = snapshot(graph, 'ab')
    p0['uncertainties'].append(deepcopy(shared_unc))
    p1 = snapshot(graph, 'ab')
    p2 = snapshot(graph, 'c')
    p2['uncertainties'].append(deepcopy(shared_unc))
    check_join(tmp_path, graph, [seal(p0), seal(p1), seal(p2)])

    # Unclaimed cross-peer subject uncertainty must consistently reject across all 6 permutations.
    load = ResearchStateDB.import_ceg_dict if graph else ResearchStateDB.import_decision_ledger_dict
    p2_unclaimed = seal(snapshot(graph, 'c'))
    inconsistent_peers = [seal(p0), seal(p1), p2_unclaimed]
    for order in permutations(inconsistent_peers):
        with ResearchStateDB(':memory:') as db:
            rejected = False
            for doc in order:
                conn = db._get_conn()
                before = conn.total_changes, tuple(conn.iterdump())
                try:
                    load(db, deepcopy(doc))
                except ValueError as exc:
                    assert 'uncertainty collision' in str(exc)
                    assert (conn.total_changes, tuple(conn.iterdump())) == before
                    rejected = True
                    break
            assert rejected


@pytest.mark.parametrize('stance', ['supports', 'contradicts'])
@pytest.mark.parametrize('mode', ['custom_meta_status', 'suppressed_auto_unc'])
def test_portable_claim_remains_valid_after_native_evidence_status_update(mode, stance):
    doc = snapshot(True, 'x')
    if mode == 'custom_meta_status':
        doc['claims'][0]['metadata'] = {'status': 'withdrawn', 'note': 'archived'}
    else:
        doc['uncertainties'] = []
    seal(doc)
    with ResearchStateDB(':memory:') as db:
        db.register_artifact('art1', 'source', {'title': 'Paper 1'})
        db.import_ceg_dict(doc)
        assert db.validate_ceg()['valid']
        db.attach_claim_evidence('x', 'art1', stance, 'p. 1')
        assert db.validate_ceg()['valid']
        exported = db.export_ceg_dict()
        expected = 'supported' if stance == 'supports' else 'refuted'
        assert exported['claims'][0]['metadata']['status'] == expected
    with ResearchStateDB(':memory:') as fresh:
        fresh.import_ceg_dict(exported)
        assert fresh.validate_ceg()['valid']
        assert fresh.export_ceg_dict() == exported
