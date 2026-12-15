"""An uncertainty can name another peer's subject only if its owner agrees."""
import json
from itertools import permutations
from pathlib import Path

import pytest

from academic_research_kernel._stdlib import canonical_json, sha256_hex
from academic_research_kernel.cli import main
from academic_research_kernel.mcp_server import handle_tool_call
from academic_research_kernel.state_db import ResearchStateDB


def _kinds(graph):
    name = 'claim-evidence-graph' if graph else 'decision-ledger-receipt'
    schema = json.loads((Path(__file__).parents[1] / 'schemas' / f'{name}.schema.json').read_bytes())
    item = schema['properties']['uncertainties']['items'] if graph else schema['$defs']['uncertaintyItem']
    return item['properties']['kind']['enum']


KINDS = [pytest.param(g, k, id=('ceg-' if g else 'ledger-') + k) for g in (True, False) for k in _kinds(g)]


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))


def _note(n, subject=None, kind='generic_uncertainty'):
    return dict(item_id=f'unc-{n:016x}', subject_id=subject or f'ext{n}', kind=kind,
                reason=f'verify {n}', needs_human=True)


def _export(db, graph):
    return db.export_ceg_dict() if graph else db.export_decision_ledger_dict()


def _load(db, doc):
    return (db.import_ceg_dict if 'claims' in doc else db.import_decision_ledger_dict)(doc)


def _doc(graph, ids, notes=(), *, canonical=False):
    with ResearchStateDB(':memory:') as db:
        for key in sorted(ids):
            if graph:
                db.add_claim(key, 'statement ' + key)
            else:
                db.record_decision(key, 'choose ' + key)
        doc = _export(db, graph)
    doc['claims' if graph else 'decisions'].sort(key=lambda row: ids.index(row['id']))
    for event in doc.get('state_events', ()):
        key = event['decision_id']
        event.update(sequence=ord(key), event_id='evt-' + sha256_hex('gen' + key)[:32])
    doc['uncertainties'].extend(notes)
    if canonical:
        doc['uncertainties'].sort(key=lambda row: row['item_id'])
    name, prefix = ('graph', 'ceg') if graph else ('ledger', 'dl')
    digest, identity = name + '_digest', name + '_id'
    doc[digest] = sha256_hex(canonical_json({k: v for k, v in doc.items() if k not in (digest, identity)}))
    doc[identity] = prefix + '-' + doc[digest][:16]
    return doc


def _stamp(db):
    conn = db._get_conn()
    return conn.total_changes, tuple(conn.iterdump())


def _bindings(db, graph):
    sql = ('SELECT item_id, subject_claim_id FROM _imported_ceg_uncertainties' if graph else
           'SELECT item_id, subject_decision_id FROM _imported_ledger_uncertainties')
    return dict(db._get_conn().execute(sql))


def _reopened(path, graph):
    with ResearchStateDB(path, readonly=True) as db:
        result = db.validate_ceg() if graph else db.validate_decisions()
        assert result['valid'], result
        return _export(db, graph)


def _preflight(path, doc):
    tool, field = ('claim_evidence_validate', 'ceg') if 'claims' in doc else ('decision_ledger_validate', 'ledger')
    return handle_tool_call(tool, {'db_path': str(path), field: doc})


def _cli(path, doc, capsys):
    action = 'import-ceg' if 'claims' in doc else 'import-decisions'
    code = main(['ledger', '--db', str(path), '--action', action, '--payload-json', canonical_json(doc)])
    return code, json.loads(capsys.readouterr().out)


def _assert_rejection(db, path, doc, capsys):
    before = _stamp(db)
    check = _preflight(path, doc)
    assert not check['valid'] and any('uncertainty collision' in e for e in check['errors']), check
    with pytest.raises(ValueError, match='uncertainty collision') as rejected:
        _load(db, doc)
    assert _stamp(db) == before
    # The CLI opens its own connection; the observer cannot count its DML.
    method = 'import_ceg_dict' if 'claims' in doc else 'import_decision_ledger_dict'
    original = getattr(ResearchStateDB, method)
    deltas = []

    def observe(target, *args, **kwargs):
        conn = target._get_conn()
        start = conn.total_changes
        try:
            return original(target, *args, **kwargs)
        finally:
            deltas.append(conn.total_changes - start)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ResearchStateDB, method, observe)
        code, result = _cli(path, doc, capsys)
    assert code == 1 and result['error'] == str(rejected.value)
    assert deltas == [0]
    assert _stamp(db) == before


def _replays(db, path, graph, order, merged):
    before = _stamp(db)
    for doc in (*order, merged):
        check = _preflight(path, doc)
        assert check['valid'], check
    # All six orders of A, B, M on each recipient. For triples, inserting M
    # in every slot across the six peer permutations covers all 24 orders.
    sequences = (permutations((*order, merged)) if len(order) == 2 else
                 (order[:i] + (merged,) + order[i:] for i in range(len(order) + 1)))
    for sequence in sequences:
        for doc in sequence:
            _load(db, doc)
            assert _stamp(db) == before
        assert _export(db, graph) == merged


def _orders(tmp_path, capsys, graph, parts, *, conflict=False):
    peers = [_doc(graph, ids, notes) for ids, notes in parts]
    subjects = ''.join(sorted({key for ids, _ in parts for key in ids}))
    items = {item['item_id']: item for _, notes in parts for item in notes}
    expected = _doc(graph, subjects, items.values(), canonical=True) if not conflict else None
    for index, indices in enumerate(permutations(range(len(parts)))):
        path = tmp_path / f'original-{index}.sqlite'
        order = tuple(peers[i] for i in indices)
        # In conflict fixtures, only peers 0 and 1 disagree. The independent
        # third peer must never be the reason for rejecting a prefix.
        stop = max(indices.index(0), indices.index(1)) if conflict else None
        parents, seen = set(), {}
        with ResearchStateDB(path) as db:
            for position, i in enumerate(indices):
                doc = peers[i]
                if position == stop:
                    _assert_rejection(db, path, doc, capsys)
                    break
                check = _preflight(path, doc)
                assert check['valid'], (indices, check)
                code, result = _cli(path, doc, capsys)
                assert code == 0 and result['status'] == 'imported', (indices, result)
                ids, notes = parts[i]
                parents.update(ids)
                seen.update((row['item_id'], row['subject_id']) for row in notes)
                bindings = _bindings(db, graph)
                for uid, subject in seen.items():
                    assert bindings[uid] == (subject if subject in parents else None)
                merged = _export(db, graph)
                if position == 0:
                    assert merged == doc
        assert _reopened(path, graph) == merged
        if conflict:
            continue
        assert merged == expected, indices
        for recipient in (path, tmp_path / f'fresh-{index}.sqlite'):
            with ResearchStateDB(recipient) as db:
                if recipient != path:
                    _load(db, merged)
                    assert _export(db, graph) == merged
                bindings = _bindings(db, graph)
                for uid, subject in seen.items():
                    assert bindings[uid] == (subject if subject in parents else None)
                _replays(db, recipient, graph, order, merged)
            assert _reopened(recipient, graph) == expected


@pytest.mark.parametrize('graph,kind', KINDS)
@pytest.mark.parametrize('case', ['noOwner', 'noOwnerExtra', 'unclaimed', 'onlynoteclaimed',
                                  'orphan_claimed_extra', 'sharedSubject', 'subsetsWithExternal'])
def test_cross_peer_ownership(tmp_path, capsys, graph, kind, case):
    t = _note(100, 'c', kind)
    orphan, owner, missing = ('', [t]), ('c', [t]), ('c', [])
    parts = {
        'noOwner': [orphan, missing],
        'noOwnerExtra': [orphan, missing, ('b', [])],
        'unclaimed': [('ba', [t]), missing, ('ab', [])],
        'onlynoteclaimed': [orphan, owner],
        'orphan_claimed_extra': [orphan, owner, ('d', [])],
        'sharedSubject': [('ba', [t]), ('ab', []), owner],
        'subsetsWithExternal': [('ab', [t]), ('ba', []), owner],
    }[case]
    _orders(tmp_path, capsys, graph, parts, conflict=case in ('noOwner', 'noOwnerExtra', 'unclaimed'))


@pytest.mark.parametrize('graph,kind', KINDS)
def test_disagreeing_item_bodies_reject_in_both_orders(tmp_path, capsys, graph, kind):
    t = _note(100, 'c', kind)
    changed = dict(t, reason='contrary')
    _orders(tmp_path, capsys, graph, [('', [t]), ('c', [changed])], conflict=True)


@pytest.mark.parametrize('graph', [True, False])
@pytest.mark.parametrize('case', ['allkinds', 'parentless', 'mixed'])
def test_external_subjects_remain_unbound(tmp_path, capsys, graph, case):
    notes = [_note(i, kind=k) for i, k in enumerate(_kinds(graph), 10)]
    parts = {
        'allkinds': [('cb', notes[::-1]), ('bd', notes[1:] + [_note(3)]), ('dc', [_note(3)] + notes[:-1])],
        'parentless': [('', notes[::-1]), ('', notes[1:] + [_note(1)]), ('', [_note(2), notes[0]])],
        'mixed': [('cb', notes[::-1]), ('db', notes[1:]), ('', [_note(1), notes[0]])],
    }[case]
    _orders(tmp_path, capsys, graph, parts)


def test_legacy_ceg_unbound_row_still_protects_history(tmp_path, capsys):
    path = tmp_path / 'legacy.sqlite'
    t = dict(_note(100, 'c'), item_id='standalone')
    with ResearchStateDB(path) as db:
        _load(db, _doc(True, 'a'))
        _load(db, _doc(True, 'c'))
        _assert_rejection(db, path, _doc(True, '', [t]), capsys)
        # An older importer admitted this appendix after c without binding
        # its FK. Recreate that state without permitting a new invalid import.
        db._get_conn().execute(
            'INSERT INTO _imported_ceg_uncertainties (item_id, ord_idx, subject_claim_id, unc_json) '
            'VALUES (?, 0, NULL, ?)', (t['item_id'], canonical_json(t)))
        _assert_rejection(db, path, _doc(True, 'ab'), capsys)


@pytest.mark.parametrize('graph', [True, False])
def test_partial_import_binds_previously_external_item_to_native_subject(graph):
    t = _note(100, 'c')
    with ResearchStateDB(':memory:') as db:
        _load(db, _doc(graph, '', [t]))
        assert _bindings(db, graph)[t['item_id']] is None
        if graph:
            db.add_claim('c', 'statement c')
        else:
            db.record_decision('c', 'choose c')
        partial = _doc(graph, 'd', [t])
        _load(db, partial)
        assert _bindings(db, graph)[t['item_id']] == 'c'
        before = _stamp(db)
        _load(db, partial)
        assert _stamp(db) == before
