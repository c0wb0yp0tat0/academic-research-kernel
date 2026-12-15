"""A display edit cannot change the outcome of a later evidence attachment."""
from copy import deepcopy
from itertools import permutations
import json

import pytest

from academic_research_kernel._state_portable_io import _sort_display
from academic_research_kernel._stdlib import canonical_json, sha256_hex
from academic_research_kernel.mcp_server import handle_tool_call
from academic_research_kernel.state_db import ResearchStateDB, validate_ceg_semantics


def seal(doc):
    kind, prefix = ('graph', 'ceg') if 'claims' in doc else ('ledger', 'dl')
    digest, identity = kind + '_digest', kind + '_id'
    doc[digest] = sha256_hex(canonical_json({k: v for k, v in doc.items() if k not in (digest, identity)}))
    doc[identity] = prefix + '-' + doc[digest][:16]
    return doc


def note(n, subject=None, kind='generic_uncertainty'):
    return dict(item_id=f'unc-{n:016x}', subject_id=subject or f'ext{n}', kind=kind,
                reason=f'verify {n}', needs_human=True)


def snapshot(graph=True, ids='', *, notes=(), unlinked='', rich=False):
    with ResearchStateDB(':memory:') as db:
        for key in sorted(ids):
            if graph:
                if rich:
                    db.register_artifact('ref' + key, 'source', {'title': 'article ' + key})
                evidence = [('ref' + key, 'supports', 'p.2')] if rich else []
                db.add_claim(key, 'statement ' + key, evidence=evidence)
            else:
                basis = {'c': 'a', 'd': 'b'}.get(key) if rich else None
                db.record_decision(key, 'choose ' + key, basis_decision_id=basis)
        doc = db.export_ceg_dict() if graph else db.export_decision_ledger_dict()
    doc['claims' if graph else 'decisions'].sort(key=lambda r: ids.index(r['id']))
    for event in doc.get('state_events', []):
        key = event['decision_id']
        event.update(sequence=ord(key), event_id='evt-' + sha256_hex('gen' + key)[:32])
    for key in unlinked:
        doc['evidence_anchors'].append(dict(id='u' + key, anchor_type='direct_observation', locator='p' + key))
    if rich:
        for left, right in ('ac', 'bd'):
            if graph:
                doc['claim_relations'].append(dict(source_claim_id=right, target_claim_id=left, relation_type='cites'))
            else:
                doc['forks'].append(dict(decision_id=left, alternative_id=right, relation='considered'))
    doc['uncertainties'].extend(deepcopy(notes))
    return seal(doc)


def canonical(doc):
    result = deepcopy(doc)
    _sort_display(result)
    return seal(result)


def load(db, doc, *, adopt_order=False):
    method = db.import_ceg_dict if 'claims' in doc else db.import_decision_ledger_dict
    method(deepcopy(doc), adopt_order=adopt_order)


def reopened(path, graph=True):
    with ResearchStateDB(path, readonly=True) as db:
        result = db.validate_ceg() if graph else db.validate_decisions()
        assert result['valid'], result
        doc = db.export_ceg_dict() if graph else db.export_decision_ledger_dict()
        assert doc == seal(deepcopy(doc))
        if graph:
            assert not validate_ceg_semantics(doc)['semantic_errors']
        return doc


def stamp(db):
    conn = db._get_conn()
    return conn.total_changes, tuple(conn.iterdump())


def replay(path, expected, *peers, adopt_order=False):
    graph = 'claims' in expected
    with ResearchStateDB(path) as db:
        before = stamp(db)
        for doc in (*peers, expected):
            load(db, doc, adopt_order=adopt_order)
            assert stamp(db) == before
            assert (db.export_ceg_dict() if graph else db.export_decision_ledger_dict()) == expected
    assert reopened(path, graph) == expected


def attach(path, stance):
    with ResearchStateDB(path) as db:
        db.register_artifact('paper', 'source', {'title': 'report'})
        db.attach_claim_evidence('a', 'paper', stance, 'p.2')
    result = reopened(path)
    replay(path, result)
    return result


def trace(doc, stance):
    status, eligibility = ('supported', 'eligible') if stance == 'supports' else ('refuted', 'conflicted')
    anchor = next(r for r in validate_ceg_semantics(doc)['anchors'] if r['claim_id'] == 'a')
    assert (anchor['claim_status'], anchor['anchor_status']) == (status, eligibility)
    assert all(row['subject_id'] != 'a' for row in doc['uncertainties'])
    result = handle_tool_call('claim_evidence_trace', {'claim_id': 'a', 'graph': doc})
    assert result['anchor'] == anchor and result['status'] == eligibility
    return result


@pytest.mark.parametrize('stance', ['supports', 'contradicts'])
def test_derived_order_is_not_evidence_history(tmp_path, monkeypatch, stance):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    a = snapshot(ids='ab')
    b = deepcopy(a)
    b['uncertainties'].reverse()
    seal(b)
    merged = canonical(a)
    results = {}
    for label, documents in [('AB', (a, b)), ('BA', (b, a)), ('M', (merged,)),
                             ('local', (a, b)), ('A', (a,)), ('B', (b,))]:
        path = tmp_path / f'{label}.sqlite3'
        for i, doc in enumerate(documents):
            local = label == 'local' and i == 1
            with ResearchStateDB(path) as db:
                load(db, doc, adopt_order=local)
            current = reopened(path)
            assert current == (merged if i and not local else doc)
            assert handle_tool_call('claim_evidence_validate', {'db_path': str(path), 'ceg': current})['valid']
            replay(path, current, adopt_order=local)
        if label in ('AB', 'BA', 'M'):
            replay(path, merged, a, b)
        result = attach(path, stance)
        assert result['uncertainties'] == a['uncertainties'][1:]
        results[label] = result, trace(result, stance)
        copy = tmp_path / f'{label}-recipient.sqlite3'
        with ResearchStateDB(copy) as db:
            load(db, result)
        replay(copy, result)
    assert results['AB'] == results['BA'] == results['M']
    assert results['A'] == results['B'] == results['local'] == results['AB']


@pytest.mark.parametrize('ids', ['ab', 'ba'])
@pytest.mark.parametrize('reverse', [False, True])
def test_claim_and_derived_order_are_independent(tmp_path, ids, reverse):
    doc = snapshot(ids=ids)
    doc['uncertainties'].sort(key=lambda r: r['subject_id'], reverse=reverse)
    path = tmp_path / 'graph.db'
    with ResearchStateDB(path) as db:
        db.register_artifact('paper', 'source', {'title': 'report'})
        load(db, seal(doc))
        assert db.export_ceg_dict() == doc
        db.attach_claim_evidence('a', 'paper', 'supports', 'p.2')
    trace(reopened(path), 'supports')


@pytest.mark.parametrize('custom,suppress', [(False, False), (True, False), (False, True), (True, True)])
@pytest.mark.parametrize('local', [False, True])
@pytest.mark.parametrize('stance', ['supports', 'contradicts'])
def test_local_order_with_metadata_and_suppression(tmp_path, custom, suppress, local, stance):
    doc = snapshot(ids='ab')
    if custom:
        doc['claims'][0]['metadata'] = {'status': 'withdrawn', 'memo': 'archived'}
    if suppress:
        doc['uncertainties'] = doc['uncertainties'][1:]
    path = tmp_path / 'local.db'
    with ResearchStateDB(path) as db:
        load(db, seal(doc))
    replay(path, doc)
    if local:
        doc['uncertainties'].reverse()
        with ResearchStateDB(path) as db:
            load(db, seal(doc), adopt_order=True)
        replay(path, doc, adopt_order=True)
    result = attach(path, stance)
    output = trace(result, stance)
    if custom:
        assert output['claim']['metadata']['memo'] == 'archived'


@pytest.mark.parametrize('variant', ['extra', 'custom_reason', 'custom_metadata', 'other_status'])
def test_do_not_delete_curated_or_inapplicable_defaults(tmp_path, variant):
    doc = snapshot(ids='ab')
    default = doc['uncertainties'][0]
    if variant == 'custom_reason':
        default['reason'] = 'Independent recheck'
    elif variant == 'custom_metadata':
        default['metadata'] = {'memo': 'archived'}
    elif variant == 'other_status':
        # This exact unverifiable body was NOT derived for the imported claim.
        doc['claims'][0]['metadata']['status'] = 'refuted'
    extras = [note(8, 'a'), note(7, 'a', 'missing_receipt')]
    doc['uncertainties'] = [extras[0], *reversed(doc['uncertainties']), extras[1]]
    path = tmp_path / 'custom.db'
    with ResearchStateDB(path) as db:
        load(db, seal(doc))
    replay(path, doc)
    result = attach(path, 'contradicts' if variant != 'other_status' else 'supports')
    wanted = [r for r in doc['uncertainties'] if variant != 'extra' or r != default]
    assert result['uncertainties'] == wanted


def test_contested_default_is_retired_but_relation_conflict_remains(tmp_path):
    with ResearchStateDB(':memory:') as db:
        db.add_claim('a', 'statement a', status='contested')
        db.add_claim('b', 'statement b')
        doc = db.export_ceg_dict()
    old = doc['uncertainties'][0]
    assert old['kind'] == 'unresolved_contradiction'
    doc['uncertainties'].insert(0, note(2, 'a'))
    for related in (True, False):
        path = tmp_path / f'contested-{related}.db'
        with ResearchStateDB(path) as db:
            load(db, seal(doc))
            if related:
                db.add_claim_relation('a', 'b', 'contradicts')
                assert {u['kind'] for u in db.export_ceg_dict()['uncertainties']} == {
                    'unresolved_contradiction', 'generic_uncertainty'}
        result = attach(path, 'contradicts')
        assert (old in result['uncertainties']) == related
        assert note(2, 'a') in result['uncertainties']


def test_default_body_is_custom_when_imported_with_support(tmp_path):
    with ResearchStateDB(':memory:') as source:
        source.register_artifact('source', 'source', {'title': 'article'})
        source.add_claim('a', 'statement a', evidence=[('source', 'supports', 'p.1')])
        source.add_claim('b', 'statement b')
        doc = source.export_ceg_dict()
    custom = snapshot(ids='a')['uncertainties'][0]
    doc['uncertainties'].insert(0, custom)
    path = tmp_path / 'supported.db'
    with ResearchStateDB(path) as db:
        load(db, seal(doc))
    replay(path, doc)
    result = attach(path, 'contradicts')
    assert result['claims'][0]['metadata']['status'] == 'contested'
    assert custom in result['uncertainties']
    assert any(u['subject_id'] == 'a' and u['kind'] == 'unresolved_contradiction' for u in result['uncertainties'])


def assert_zero_ordinals(db, graph):
    conn = db._get_conn()
    if graph:
        tables = ('_imported_ceg_unlinked_anchors', '_imported_ceg_uncertainties')
        profiles = [('_imported_ceg_claim_meta', 'claim_extra_json', None),
                    ('_imported_ceg_anchor_meta', 'profile_json', 'anchors'),
                    ('_imported_ceg_edge_meta', 'edge_extra_json', 'edges'),
                    ('_imported_ceg_relation_meta', 'rel_extra_json', None)]
    else:
        tables = ('_decision_bases', '_imported_ledger_uncertainties')
        profiles = [('_imported_decision_meta', 'decision_extra_json', None),
                    ('_decision_forks', 'fork_extra_json', None)]
    for table in tables:
        assert not conn.execute(f'SELECT 1 FROM {table} WHERE ord_idx != 0').fetchone(), table
    for table, column, group in profiles:
        for row, in conn.execute(f'SELECT {column} FROM {table}'):
            profile = json.loads(row)
            for item in profile.get(group, [profile]):
                assert item['ord_idx'] == 0, (table, item)


def check_peers(tmp_path, peers, expected):
    graph = 'claims' in expected
    for i, (first, second) in enumerate(permutations(peers)):
        path = tmp_path / f'order-{i}.db'
        with ResearchStateDB(path) as db:
            load(db, first)
        replay(path, first)
        check, field = ('claim_evidence_validate', 'ceg') if graph else ('decision_ledger_validate', 'ledger')
        assert handle_tool_call(check, {'db_path': str(path), field: second})['valid']
        with ResearchStateDB(path) as db:
            load(db, second)
            assert (db.export_ceg_dict() if graph else db.export_decision_ledger_dict()) == expected
            assert_zero_ordinals(db, graph)
        replay(path, expected, *peers)
    recipient = tmp_path / 'recipient.db'
    with ResearchStateDB(recipient) as db:
        load(db, expected)
    replay(recipient, expected, *peers)


@pytest.mark.parametrize('one', [False, True])
@pytest.mark.parametrize('reverse', [False, True])
def test_parentless_merge_orders_notes_when_anchors_change(tmp_path, monkeypatch, one, reverse):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    notes = [note(4), note(1)] if reverse else [note(1), note(4)]
    peers = [snapshot(notes=notes, unlinked='ba'), snapshot(notes=[] if one else notes, unlinked='ac')]
    expected = snapshot(notes=[note(1), note(4)], unlinked='abc')
    assert canonical(expected) == expected
    check_peers(tmp_path, peers, expected)


def test_parentless_ledger_manifest_is_also_a_peer(tmp_path, monkeypatch):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    first = snapshot(False, notes=[note(4), note(1)])
    second = snapshot(False)
    second['verification_manifest'] = {'record': sha256_hex('article')}
    second['verification_digest'] = sha256_hex(canonical_json(second['verification_manifest']))
    expected = seal({**second, 'uncertainties': [note(1), note(4)]})
    check_peers(tmp_path, [first, seal(second)], expected)


def test_parentless_order_edit_and_reset(tmp_path, monkeypatch):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    a = snapshot(notes=[note(1), note(4)], unlinked='ba')
    b = snapshot(notes=[note(4), note(1)], unlinked='ba')
    check_peers(tmp_path, [a, b], canonical(a))
    path = tmp_path / 'local.db'
    with ResearchStateDB(path) as db:
        load(db, canonical(a))
        load(db, b, adopt_order=True)
    replay(path, b, adopt_order=True)
    replay(path, b)
    with ResearchStateDB(path) as db:
        load(db, a)
        assert_zero_ordinals(db, True)
    replay(path, canonical(a), a, b)


@pytest.mark.parametrize('graph', [True, False])
@pytest.mark.parametrize('extra', [False, True])
def test_one_changed_collection_normalizes_all_others(tmp_path, monkeypatch, graph, extra):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))
    first = snapshot(graph, 'dbac', rich=True, notes=[note(4), note(1)], unlinked='ba' if graph else '')
    for key in (('claim_relations', 'support_edges') if graph else ('bases', 'forks')):
        first[key].reverse()
    second = deepcopy(seal(first))
    if extra:
        second['uncertainties'].append(note(2))
    else:
        second['uncertainties'].reverse()
    check_peers(tmp_path, [first, seal(second)], canonical(second))


@pytest.mark.parametrize('graph', [True, False])
def test_explicit_order_replay_and_collision(tmp_path, graph):
    a = snapshot(graph, 'ab', notes=[note(7), note(3)])
    b = snapshot(graph, 'ba', notes=[note(3), note(7)])
    path = tmp_path / 'adopt.db'
    with ResearchStateDB(path) as db:
        load(db, a)
        load(db, b, adopt_order=True)
        assert (db.export_ceg_dict() if graph else db.export_decision_ledger_dict()) == b
        before = stamp(db)
        bad = deepcopy(a)
        bad['uncertainties'][-1]['reason'] = 'a different body'
        with pytest.raises(ValueError, match='collision'):
            load(db, seal(bad), adopt_order=True)
        assert stamp(db) == before
    replay(path, b, adopt_order=True)
    replay(path, b)
    with ResearchStateDB(path) as db:
        load(db, a)
    replay(path, canonical(a), a, b)
