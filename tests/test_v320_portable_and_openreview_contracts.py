"""Portable exchange and OpenReview regressions from the two v3.2.0 audits.

Use real files and the public entry points. In particular, a stable public digest
alone does not prove that replay left the import side tables untouched.
"""
from contextlib import contextmanager
from copy import deepcopy
from itertools import permutations
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import unquote, urlsplit

import pytest

from academic_research_kernel._stdlib import canonical_json, sha256_hex
from academic_research_kernel.mcp_server import handle_tool_call
from academic_research_kernel.openreview_audit import parse_mirror_record, summarize_venue_mirror
from academic_research_kernel.state_db import ResearchStateDB, validate_ceg_semantics


ROOT = Path(__file__).resolve().parents[1]
FORMATS = ('ceg', 'ledger')
KEYS = {
    'claims': ('id',), 'decisions': ('id',), 'evidence_anchors': ('id',),
    'support_edges': ('claim_id', 'evidence_id'),
    'claim_relations': ('source_claim_id', 'target_claim_id', 'relation_type'),
    'bases': ('decision_id', 'basis_kind', 'basis_id'),
    'forks': ('decision_id', 'alternative_id', 'relation'),
    'state_events': ('sequence',), 'corrections': ('sequence',),
    'uncertainties': ('item_id',),
}


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv('ARK_WORKSPACE_ROOT', str(tmp_path))


def _seal(doc):
    name, prefix = ('graph', 'ceg') if 'claims' in doc else ('ledger', 'dl')
    identity, digest = name + '_id', name + '_digest'
    body = {k: v for k, v in doc.items() if k not in (identity, digest)}
    doc[digest] = sha256_hex(canonical_json(body))
    doc[identity] = prefix + '-' + doc[digest][:16]
    return doc


def _note(number, subject=None, kind='generic_uncertainty'):
    return dict(item_id=f'unc-{number:016x}', subject_id=subject or f'ext{number}',
                kind=kind, reason=f'verify {number}', needs_human=True)


def _export(db, fmt):
    return db.export_ceg_dict() if fmt == 'ceg' else db.export_decision_ledger_dict()


def _snapshot(fmt, parents='', notes=(), *, bases=False, anchors='', prior=False):
    with ResearchStateDB(':memory:') as db:
        for key in sorted(parents):
            if fmt == 'ceg':
                db.add_claim(key, ('claim ' if prior else 'statement ') + key)
            else:
                basis = {'c': 'a', 'd': 'b'}.get(key) if bases else None
                db.record_decision(key, key if prior else 'choose ' + key, basis_decision_id=basis)
        doc = _export(db, fmt)
    doc['claims' if fmt == 'ceg' else 'decisions'].sort(key=lambda r: parents.index(r['id']))
    if fmt == 'ledger' and not bases:
        # The same genesis must have the same sequence on every partial peer.
        for event in doc['state_events']:
            key = event['decision_id']
            token = key if prior else 'gen' + key
            event.update(sequence=ord(key), event_id='evt-' + sha256_hex(token)[:32])
    for key in anchors:
        doc['evidence_anchors'].append(dict(id='u' + key, anchor_type='direct_observation', locator='p' + key))
    doc['uncertainties'].extend(deepcopy(list(notes)))
    return _seal(doc)


def _reverse(doc, *fields):
    other = deepcopy(doc)
    for field in fields:
        other[field].reverse()
    _seal(other)
    assert other != doc
    return other


def _union(peers):
    """Independent oracle: conserve every distinct row, including optional fields."""
    expected = {'protocol': peers[0]['protocol']}
    if 'decisions' in peers[0]:
        # These fixtures have no external artifacts, hence an empty sealed manifest.
        expected.update(verification_manifest={}, verification_digest=sha256_hex(canonical_json({})))
    for field, columns in KEYS.items():
        if field in peers[0]:
            rows = {canonical_json(row): row for doc in peers for row in doc[field]}
            expected[field] = sorted(rows.values(), key=lambda r: (tuple(r[k] for k in columns), canonical_json(r)))
    return _seal(expected)


def _load(db, doc, *, adopt_order=False):
    load = db.import_ceg_dict if 'claims' in doc else db.import_decision_ledger_dict
    load(deepcopy(doc), adopt_order=adopt_order)


def _stamp(db):
    conn = db._get_conn()
    return conn.total_changes, tuple(conn.iterdump())


@contextmanager
def _watch_mcp_connections(monkeypatch):
    """Observe the handler's connections: our own counter cannot see their writes."""
    observed = []
    exit_db = ResearchStateDB.__exit__

    def observe_exit(db, *exc):
        try:
            observed.append((db.readonly, db._get_conn().total_changes))
        finally:
            exit_db(db, *exc)

    with monkeypatch.context() as mp:
        mp.setattr(ResearchStateDB, '__exit__', observe_exit)
        yield observed


def _reopen(path, fmt):
    with ResearchStateDB(path, readonly=True) as db:
        result = db.validate_ceg() if fmt == 'ceg' else db.validate_decisions()
        assert result['valid'], result
        doc = _export(db, fmt)
        assert doc == _seal(deepcopy(doc))
        assert db._get_conn().total_changes == 0
        return doc


def _preflight(path, fmt, doc):
    name = 'claim_evidence_validate' if fmt == 'ceg' else 'decision_ledger_validate'
    return handle_tool_call(name, {'db_path': str(path), fmt: deepcopy(doc)})


def _import(path, fmt, doc, *, adopt_order=False):
    first = not path.exists()
    with ResearchStateDB(path) as db:
        check = _preflight(path, fmt, doc)
        assert check['valid'], check
        _load(db, doc, adopt_order=adopt_order)
        if first or adopt_order:
            assert _export(db, fmt) == doc
            before = _stamp(db)
            _load(db, doc, adopt_order=adopt_order)
            assert _stamp(db) == before
    stored = _reopen(path, fmt)
    if first or adopt_order:
        assert stored == doc
    return stored


def _replay(path, fmt, merged, peers):
    with ResearchStateDB(path) as db:
        changes, dump = _stamp(db)
        assert changes == 0
        for doc in (merged, *peers, merged):
            check = _preflight(path, fmt, doc)
            assert check['valid'], check
            _load(db, doc)
            assert db._get_conn().total_changes - changes == 0
            assert tuple(db._get_conn().iterdump()) == dump
            assert _export(db, fmt) == merged
    assert _reopen(path, fmt) == merged


def _join(tmp_path, fmt, peers):
    expected = _union(peers)
    for n, order in enumerate(permutations(peers)):
        original = tmp_path / f'{n}.db'
        for doc in order:
            merged = _import(original, fmt, doc)
        assert merged == expected, (n, merged, expected)
        fresh = tmp_path / f'{n}-fresh.db'
        _import(fresh, fmt, merged)
        for path in (original, fresh):
            _replay(path, fmt, merged, order)


def _reject(path, fmt, doc, *, adopt_order=False):
    previous = _reopen(path, fmt)
    with ResearchStateDB(path) as db:
        before = _stamp(db)
        check = _preflight(path, fmt, doc)
        assert _stamp(db) == before
        with pytest.raises(ValueError, match='uncertainty collision') as error:
            _load(db, doc, adopt_order=adopt_order)
        assert _stamp(db) == before
        assert not check['valid'] and 'uncertainty collision' in str(check['errors']), check
        if not doc['uncertainties'] or not doc.get('claims', doc.get('decisions')):
            assert 'history' in str(error.value) and 'history' in str(check['errors'])
    assert _reopen(path, fmt) == previous


def _cli(folder, *args, code=0):
    proc = subprocess.run(
        [sys.executable, '-B', '-m', 'academic_research_kernel.cli', *map(str, args)],
        cwd=folder, env={**os.environ, 'PYTHONPATH': str(ROOT / 'src'), 'PYTHONUTF8': '1'},
        capture_output=True, timeout=30,
    )
    assert proc.returncode == code, (args, proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


def _cli_import(path, fmt, doc, *, reject=False, replay=False):
    payload = path.with_suffix('.json')
    payload.write_text(canonical_json(doc), encoding='utf-8')
    action = 'import-ceg' if fmt == 'ceg' else 'import-decisions'
    if reject or replay:
        with ResearchStateDB(path, readonly=True) as db:
            before = _stamp(db)[1]
    result = _cli(path.parent, 'ledger', '--action', action, '--state-db', path,
                  '--payload-file', payload, code=1 if reject else 0)
    if reject:
        assert 'uncertainty collision' in result['error'], result
    if reject or replay:
        with ResearchStateDB(path, readonly=True) as db:
            assert _stamp(db)[1] == before
    return _reopen(path, fmt)


def _cli_pair(tmp_path, fmt, peers, *, reject=False):
    for n, (first, other) in enumerate(permutations(peers)):
        path = tmp_path / f'cli-{n}.db'
        assert _cli_import(path, fmt, first) == first
        check = _preflight(path, fmt, other)
        merged = _cli_import(path, fmt, other, reject=reject)
        assert check['valid'] is not reject, check
        assert merged == (first if reject else _union(peers))
        assert _cli_import(path, fmt, merged, replay=True) == merged
        _replay(path, fmt, merged, [first] if reject else peers)


def _prior_pair(fmt):
    doc = _snapshot(fmt, 'ab' if fmt == 'ceg' else 'abcd', bases=fmt == 'ledger', prior=True)
    return doc, _reverse(doc, 'uncertainties' if fmt == 'ceg' else 'bases')


def test_l1_reversed_derived_uncertainties(tmp_path):
    peers = _prior_pair('ceg')
    assert _union(peers)['graph_id'] == 'ceg-8410b3ea0ded1eeb'
    _join(tmp_path, 'ceg', peers)
    _cli_pair(tmp_path, 'ceg', peers)


def test_l2_reversed_bases_and_two_parent_subset(tmp_path):
    peers = _prior_pair('ledger')
    assert _union(peers)['ledger_id'] == 'dl-b675dd98144d7cac'
    assert [(b['decision_id'], b['basis_id']) for b in peers[0]['bases']] == [('c', 'a'), ('d', 'b')]
    _join(tmp_path / 'pair', 'ledger', peers)
    _join(tmp_path / 'triple', 'ledger', (*peers, _snapshot('ledger', 'ab', bases=True, prior=True)))
    _cli_pair(tmp_path, 'ledger', peers)


@pytest.mark.parametrize('fmt', FORMATS)
@pytest.mark.parametrize('pieces', [
    (('a', 'zy'), ('b', 'yx')),
    (('a', 'zy'), ('', 'yx')),
    (('a', 'zy'), ('b', 'yx'), ('', 'xz')),
    (('ab', 'xy'), ('bc', 'yx')),
    (('ab', 'yx'), ('bc', 'yx'), ('', 'xz')),
    (('ab', 'xy'), ('ab', 'yx')),
])
def test_l3_external_item_families(tmp_path, fmt, pieces):
    peers = []
    for parents, subjects in pieces:
        notes = [dict(_note(ord(s), s), reason='Check ' + s) for s in subjects]
        peers.append(_snapshot(fmt, parents, notes, prior=True))
    _join(tmp_path, fmt, peers)
    if pieces == (('a', 'zy'), ('b', 'yx')):
        _cli_pair(tmp_path, fmt, peers)


@pytest.mark.parametrize('fmt', FORMATS)
def test_l3_local_order_is_idempotent_but_cannot_change_a_body(tmp_path, fmt):
    first = _snapshot(fmt, 'ab', [_note(7), _note(3)])
    other = _reverse(first, 'claims' if fmt == 'ceg' else 'decisions', 'uncertainties')
    path = tmp_path / 'local.db'
    _import(path, fmt, first)
    _import(path, fmt, other, adopt_order=True)
    conflict = deepcopy(first)
    conflict['uncertainties'][-1]['reason'] = 'different content'
    for edit in (False, True):
        _reject(path, fmt, _seal(conflict), adopt_order=edit)


@pytest.mark.parametrize('fmt', FORMATS)
def test_d1_all_display_arrays_and_public_sequences(tmp_path, fmt):
    with ResearchStateDB(':memory:') as db:
        for key in 'abcd':
            if fmt == 'ceg':
                db.register_artifact(key, 'source', {'title': key})
                db.add_claim(key, 'statement ' + key, evidence=[(key, 'supports', 'p.2')])
            else:
                db.record_decision(key, key, basis_decision_id={'c': 'a', 'd': 'b'}.get(key))
        if fmt == 'ledger':
            for key in 'ba':
                db.correct_decision_outcome(key, 'positive', '  revised\r\n' + key)
        base = _export(db, fmt)
    for left, right in ('ac', 'bd'):
        if fmt == 'ceg':
            base['claim_relations'].append(dict(source_claim_id=left, target_claim_id=right, relation_type='cites'))
        else:
            base['forks'].append(dict(decision_id=left, alternative_id=right, relation='considered'))
    base['uncertainties'].extend([_note(9), _note(6)])
    display = [k for k in KEYS if k in base and k not in ('state_events', 'corrections')]
    other = _reverse(_seal(base), *display)
    _join(tmp_path, fmt, (base, other))
    path = tmp_path / 'edit.db'
    _import(path, fmt, base)
    _import(path, fmt, other, adopt_order=True)


KINDS = {
    'ceg': ('unverifiable_claim', 'unresolved_contradiction', 'missing_receipt',
            'ambiguous_locator', 'generic_uncertainty'),
    'ledger': ('decision_without_basis', 'unsupported_negative_result', 'missing_receipt',
               'unsupported_pruning', 'unevidenced_claim_basis', 'generic_uncertainty'),
}


@pytest.mark.parametrize('fmt', FORMATS)
def test_l3_unowned_items_of_every_kind_merge_without_parents(tmp_path, fmt):
    notes = [_note(i, kind=kind) for i, kind in enumerate(KINDS[fmt], 10)]
    peers = [_snapshot(fmt, notes=group) for group in
             (notes[::-1], notes[1:] + [_note(1)], [_note(2), notes[0]])]
    _join(tmp_path, fmt, peers)


@pytest.mark.parametrize('fmt,kind', [(fmt, k) for fmt in FORMATS for k in KINDS[fmt]])
@pytest.mark.parametrize('owner_first', [False, True], ids=['item-first', 'owner-first'])
def test_f1_standalone_item_requires_matching_owner_history(tmp_path, fmt, kind, owner_first):
    item = _snapshot(fmt, notes=[_note(100, 'c', kind)])
    owner = _snapshot(fmt, 'c')
    first, second = (owner, item) if owner_first else (item, owner)
    path = tmp_path / 'subject.db'
    _import(path, fmt, first)
    _reject(path, fmt, second)


@pytest.mark.parametrize('fmt', FORMATS)
@pytest.mark.parametrize('owner_first', [False, True], ids=['item-first', 'owner-first'])
def test_f1_mcp_history_preflight_uses_readonly_snapshot(tmp_path, monkeypatch, fmt, owner_first):
    item = _snapshot(fmt, notes=[_note(100, 'c')])
    owner = _snapshot(fmt, 'c')
    first, second = (owner, item) if owner_first else (item, owner)
    path = tmp_path / 'preflight.db'
    _import(path, fmt, first)
    with ResearchStateDB(path, readonly=True) as db:
        before = _stamp(db)
        with _watch_mcp_connections(monkeypatch) as observed:
            check = _preflight(path, fmt, second)
        assert observed and all(readonly and count == 0 for readonly, count in observed)
        assert _stamp(db) == before
        assert not check['valid'] and 'history' in str(check['errors']), check
    _reject(path, fmt, second, adopt_order=True)


@pytest.mark.parametrize('fmt', FORMATS)
@pytest.mark.parametrize('order', list(permutations('ABC')), ids=''.join)
def test_f1_unrelated_third_peer_does_not_hide_collision(tmp_path, fmt, order):
    docs = {'A': _snapshot(fmt, notes=[_note(100, 'c')]), 'B': _snapshot(fmt, 'c'), 'C': _snapshot(fmt, 'b')}
    path = tmp_path / 'three.db'
    seen = set()
    for name in order:
        seen.add(name)
        if {'A', 'B'} <= seen:
            _reject(path, fmt, docs[name])
            return
        _import(path, fmt, docs[name])
    pytest.fail('the owner and item never met')


@pytest.mark.parametrize('fmt', FORMATS)
@pytest.mark.parametrize('matching', [False, True], ids=['missing', 'matching'])
def test_f1_cli_both_arrival_orders(tmp_path, fmt, matching):
    notes = [_note(100, 'c')]
    peers = (_snapshot(fmt, notes=notes), _snapshot(fmt, 'c', notes if matching else []))
    _cli_pair(tmp_path, fmt, peers, reject=not matching)


@pytest.mark.parametrize('fmt', FORMATS)
def test_f2_replay_after_attempted_standalone_attachment(tmp_path, fmt):
    """Replay owner B both before and after the first replay of the export M.

    Delay the admission assertion so that the old writer also exposes its hidden
    NULL-to-subject update and its subsequent rejection of the original parent.
    """
    path = tmp_path / 'original.db'
    owner = _snapshot(fmt, 'c')
    item = _snapshot(fmt, notes=[_note(100, 'c')])
    _import(path, fmt, owner)
    admission = _preflight(path, fmt, item)
    with ResearchStateDB(path) as db:
        before = _stamp(db)
        try:
            _load(db, item)
        except ValueError as exc:
            assert 'uncertainty collision' in str(exc)
            assert _stamp(db) == before
            rejected = True
        else:
            rejected = False
    assert admission['valid'] is not rejected
    merged = _reopen(path, fmt)
    fresh = tmp_path / 'fresh.db'
    _import(fresh, fmt, merged)
    failures = []
    for target in (path, fresh):
        for name, doc in [('B', owner), ('M', merged), ('B', owner), ('M', merged)]:
            check = _preflight(target, fmt, doc)
            with ResearchStateDB(target) as db:
                changes, dump = _stamp(db)
                try:
                    _load(db, doc)
                except ValueError as exc:
                    failures.append((target.name, name, str(exc)))
                delta = db._get_conn().total_changes - changes
                same_dump = tuple(db._get_conn().iterdump()) == dump
                if delta or not same_dump or not check['valid']:
                    failures.append((target.name, name, delta, same_dump, check['errors']))
            assert _reopen(target, fmt) == merged
    assert not failures, '\n'.join(map(str, failures))
    assert rejected and merged == owner
    for target in (path, fresh):
        _reject(target, fmt, item)


@pytest.mark.parametrize('fmt', FORMATS)
def test_f2_matching_owner_replays_every_contributor_on_both_recipients(tmp_path, fmt):
    notes = [_note(100, 'c')]
    item, owner = _snapshot(fmt, notes=notes), _snapshot(fmt, 'c', notes)
    expected = _union((item, owner))
    if fmt == 'ceg':
        assert expected['graph_id'] == 'ceg-7ecdcc83ec84a43d'
    else:
        assert expected['ledger_id'] == 'dl-bcd5175a065d4cdf'
    _join(tmp_path / 'pair', fmt, (item, owner))
    _join(tmp_path / 'three', fmt, (item, owner, _snapshot(fmt, 'd')))
    _join(tmp_path / 'shared', fmt, (_snapshot(fmt, 'ab', notes), _snapshot(fmt, 'ba'), owner))


@pytest.mark.parametrize('fmt', FORMATS)
def test_f2_cli_contributors_replay_on_original_and_fresh_store(tmp_path, fmt):
    notes = [_note(100, 'c')]
    item, owner = _snapshot(fmt, notes=notes), _snapshot(fmt, 'c', notes)
    original, fresh = tmp_path / 'original.db', tmp_path / 'fresh.db'
    assert _cli_import(original, fmt, item) == item
    merged = _cli_import(original, fmt, owner)
    assert merged == _union((item, owner))
    assert _cli_import(fresh, fmt, merged) == merged
    for target in (original, fresh):
        for contributor in (owner, item, merged):
            assert _cli_import(target, fmt, contributor, replay=True) == merged
        _replay(target, fmt, merged, [owner, item])


def _derived_owner(fmt, parents):
    with ResearchStateDB(':memory:') as db:
        for key in parents:
            if fmt == 'ceg':
                db.add_claim(key, 'statement ' + key)
            else:
                db.record_decision(key, 'choose ' + key, action='commit')
        return _export(db, fmt)


@pytest.mark.parametrize('fmt', FORMATS)
def test_matching_generated_items_replay_without_materializing_rows(tmp_path, fmt):
    owner = _derived_owner(fmt, 'z')
    item, = owner['uncertainties']
    copy = _snapshot(fmt, notes=[item])
    _join(tmp_path / 'pair', fmt, (owner, copy))
    _join(tmp_path / 'triple', fmt, (owner, copy, _snapshot(fmt, notes=[_note(7)])))

    many = _derived_owner(fmt, 'abc')
    copies = _snapshot(fmt, notes=reversed(many['uncertainties']))
    _join(tmp_path / 'many', fmt, (many, copies))
    fresh = tmp_path / 'recipient.db'
    merged = _union((many, copies))
    _import(fresh, fmt, merged)
    with ResearchStateDB(fresh, readonly=True) as db:
        assert not db._get_conn().execute(f'SELECT 1 FROM _imported_{fmt}_uncertainties').fetchone()
    assert _cli_import(fresh, fmt, copies, replay=True) == merged


@pytest.mark.parametrize('fmt', FORMATS)
def test_subset_replays_defaults_of_omitted_parents(tmp_path, fmt):
    with ResearchStateDB(':memory:') as db:
        if fmt == 'ceg':
            for key in 'abc':
                db.add_claim(key, 'statement ' + key)
            db.add_claim_relation('b', 'c', 'contradicts')
        else:
            db.record_decision('a', 'First')
            db.record_decision('b', 'Second', action='revise')
            db.record_decision('c', 'Third', entry_kind='negative_result', basis_decision_id='b')
        owner = _export(db, fmt)
    # The subset shares a, but carries the generated items for b and c without their parents.
    subset = _reverse(owner, 'uncertainties')
    if fmt == 'ceg':
        subset['claims'] = subset['claims'][:1]
        subset['claim_relations'] = []
    else:
        subset['decisions'] = subset['decisions'][:1]
        subset['state_events'] = subset['state_events'][:1]
        subset['bases'] = []
    _join(tmp_path, fmt, (owner, _seal(subset)))
    fresh = tmp_path / '0-fresh.db'
    assert _cli_import(fresh, fmt, subset, replay=True) == _union((owner, subset))
    changed = deepcopy(subset)
    next(u for u in changed['uncertainties'] if u['subject_id'] == 'b')['reason'] = 'Independent review'
    _reject(fresh, fmt, _seal(changed))


@pytest.mark.parametrize('fmt', FORMATS)
def test_suppressed_default_is_not_an_active_owner_item(tmp_path, fmt):
    owner = _derived_owner(fmt, 'z')
    copy = _snapshot(fmt, notes=owner['uncertainties'])
    owner['uncertainties'] = []
    for n, (first, second) in enumerate(permutations((_seal(owner), copy))):
        path = tmp_path / f'{n}.db'
        _import(path, fmt, first)
        for adopt in (False, True):
            _reject(path, fmt, second, adopt_order=adopt)


@pytest.mark.parametrize('fmt', FORMATS)
@pytest.mark.parametrize('partial', [True, False])
def test_explicit_generated_item_order_is_repeatable(tmp_path, fmt, partial):
    path = tmp_path / 'edit.db'
    owner = _derived_owner(fmt, 'abc')
    _import(path, fmt, owner, adopt_order=True)
    edit = _reverse(owner, 'uncertainties')
    if partial:
        edit = _snapshot(fmt, notes=edit['uncertainties'][:2])
    with ResearchStateDB(path) as db:
        _load(db, edit, adopt_order=True)
        after = _export(db, fmt)
        assert after['uncertainties'] == ([owner['uncertainties'][0]] if partial else []) + edit['uncertainties']
        before = _stamp(db)
        _load(db, edit, adopt_order=True)
        assert _stamp(db) == before
    assert _reopen(path, fmt) == after
    _import(tmp_path / 'copy.db', fmt, after)


def _check_native_edit(path):
    after = _reopen(path, 'ceg')
    _replay(path, 'ceg', after, [])
    fresh = path.with_name('copy.db')
    _import(fresh, 'ceg', after)
    _replay(fresh, 'ceg', after, [])
    with ResearchStateDB(path, readonly=True) as original, ResearchStateDB(fresh, readonly=True) as recipient:
        query = 'SELECT claim_id, status FROM claims'
        assert dict(original._get_conn().execute(query)) == dict(recipient._get_conn().execute(query))
    return after


@pytest.mark.parametrize('relation', ['depends_on', 'refines', 'contradicts', 'corroborates', 'cites'])
@pytest.mark.parametrize('metadata', [None, {}, {'memo': 'keep'}, {'memo': 'keep', 'status': 'withdrawn'}])
def test_native_relation_after_import_preserves_claim_status(tmp_path, relation, metadata):
    doc = _reverse(_snapshot('ceg', 'xy'), 'uncertainties')
    for claim in doc['claims']:
        if metadata is None:
            claim.pop('metadata')
        else:
            claim['metadata'] = dict(metadata)
    path = tmp_path / 'relation.db'
    _import(path, 'ceg', _seal(doc))
    with ResearchStateDB(path) as db:
        db.add_claim_relation('x', 'y', relation)
        assert dict(db._get_conn().execute('SELECT claim_id, status FROM claims')) == dict.fromkeys('xy', 'unresolved')
    after = _check_native_edit(path)
    if relation == 'contradicts':
        expected = {**(metadata or {}), 'status': 'unresolved'}
        assert [c['metadata'] for c in after['claims']] == [expected, expected]
        assert sorted((u['subject_id'], u['kind']) for u in after['uncertainties']) == [
            ('x', 'unresolved_contradiction'), ('y', 'unresolved_contradiction')]
    else:
        assert after['claims'] == doc['claims']
        assert after['uncertainties'] == doc['uncertainties']


@pytest.mark.parametrize('stance,expected', [('supports', 'supported'), ('contradicts', 'refuted'),
                                             ('qualifies', None), ('explicit', 'unresolved'), ('conflict', 'refuted')])
def test_native_evidence_on_claim_without_metadata(tmp_path, stance, expected):
    doc = _snapshot('ceg', 'xy')
    if stance == 'conflict':
        with ResearchStateDB(':memory:') as db:
            _load(db, doc)
            db.add_claim_relation('x', 'y', 'contradicts')
            doc = db.export_ceg_dict()
    for claim in doc['claims']:
        claim.pop('metadata')
    path = tmp_path / 'evidence.db'
    _import(path, 'ceg', _seal(doc))
    with ResearchStateDB(path) as db:
        db.register_artifact('paper', 'source', {'title': 'report'})
        if stance == 'explicit':
            db.add_claim('x', 'statement x', status='unresolved', evidence=[('paper', 'supports', 'p.2')])
        else:
            db.attach_claim_evidence('x', 'paper', 'contradicts' if stance == 'conflict' else stance, 'p.2')
    after = _check_native_edit(path)
    assert after['claims'][0].get('metadata') == ({'status': expected} if expected else None)
    assert after['claims'][1] == doc['claims'][1]


def _attach(path, stance):
    with ResearchStateDB(path) as db:
        db.register_artifact('paper', 'source', {'title': 'report'})
        db.attach_claim_evidence('a', 'paper', stance, 'p.2')
    return _reopen(path, 'ceg')


def _check_evidence(path, doc, stance):
    status, eligibility = ('supported', 'eligible') if stance == 'supports' else ('refuted', 'conflicted')
    check = _preflight(path, 'ceg', doc)
    assert check['valid'], check
    sem = validate_ceg_semantics(doc)
    assert not sem['semantic_errors']
    anchor = next(row for row in sem['anchors'] if row['claim_id'] == 'a')
    trace = handle_tool_call('claim_evidence_trace', {'graph': doc, 'claim_id': 'a'})
    stored = handle_tool_call('claim_evidence_trace', {'db_path': str(path), 'claim_id': 'a'})
    assert stored['claim'] == trace['claim']
    assert stored['support_edges'] == trace['support_edges']
    assert trace['anchor'] == anchor
    assert trace['status'] == anchor['anchor_status'] == eligibility
    assert anchor['claim_status'] == trace['claim']['metadata']['status'] == status
    assert not [row for row in doc['uncertainties'] if row['subject_id'] == 'a']
    _replay(path, 'ceg', doc, [])


@pytest.mark.parametrize('stance', ['supports', 'contradicts'])
def test_f3_equal_exports_keep_equal_verdicts_after_native_evidence(tmp_path, stance):
    a = _snapshot('ceg', 'ab')
    b = _reverse(a, 'uncertainties')
    merged = _union((a, b))
    assert merged['graph_id'] == 'ceg-558c5503be4dc951'
    results = []
    for name, order in [('AB', (a, b)), ('BA', (b, a)), ('fresh', (merged,))]:
        path = tmp_path / f'{name}.db'
        for doc in order:
            stored = _import(path, 'ceg', doc)
        assert stored == merged
        _replay(path, 'ceg', merged, (a, b))
        results.append((path, _attach(path, stance)))
    assert results[0][1] == results[1][1] == results[2][1]
    if stance == 'supports':
        assert results[0][1]['graph_id'] == 'ceg-505266d9cbe5f45b'
    for path, doc in results:
        _check_evidence(path, doc, stance)
        assert doc['uncertainties'] == [r for r in a['uncertainties'] if r['subject_id'] == 'b']
        _import(tmp_path / (path.stem + '-after.db'), 'ceg', doc)


@pytest.mark.parametrize('stance', ['supports', 'contradicts'])
@pytest.mark.parametrize('mode', ['default', 'custom', 'suppressed', 'custom-suppressed'])
def test_f3_local_display_edit_preserves_evidence_eligibility(tmp_path, stance, mode):
    doc = _snapshot('ceg', 'ab')
    if 'custom' in mode:
        doc['claims'][0]['metadata'] = {'status': 'withdrawn', 'memo': 'archived'}
    if 'suppressed' in mode:
        doc['uncertainties'] = [doc['uncertainties'][1], _note(7)]
    edited = _reverse(_seal(doc), 'uncertainties')
    for label in ('control', 'edit', 'transfer'):
        path = tmp_path / f'{label}.db'
        _import(path, 'ceg', edited if label == 'transfer' else doc)
        if label == 'edit':
            _import(path, 'ceg', edited, adopt_order=True)
        after = _attach(path, stance)
        _check_evidence(path, after, stance)
        if 'custom' in mode:
            assert after['claims'][0]['metadata']['memo'] == 'archived'
        assert sorted(after['uncertainties'], key=canonical_json) == sorted(
            (row for row in doc['uncertainties'] if row['subject_id'] != 'a'), key=canonical_json)


def test_f3_obsolete_contested_item_is_not_a_curated_note(tmp_path):
    with ResearchStateDB(':memory:') as db:
        db.add_claim('a', 'statement a', status='contested')
        db.add_claim('b', 'statement b')
        doc = db.export_ceg_dict()
    assert doc['uncertainties'][0]['kind'] == 'unresolved_contradiction'
    path = tmp_path / 'contested.db'
    _import(path, 'ceg', doc)
    _import(path, 'ceg', _reverse(doc, 'uncertainties'), adopt_order=True)
    after = _attach(path, 'contradicts')
    _check_evidence(path, after, 'contradicts')
    assert after['uncertainties'] == doc['uncertainties'][1:]


def test_f3_curated_item_on_same_subject_still_requires_review(tmp_path):
    note = _note(7, 'a')
    doc = _snapshot('ceg', 'a', [note])
    assert doc['uncertainties'][0]['kind'] == 'unverifiable_claim'
    for label in ('control', 'edit'):
        path = tmp_path / f'{label}.db'
        _import(path, 'ceg', doc)
        if label == 'edit':
            _import(path, 'ceg', _reverse(doc, 'uncertainties'), adopt_order=True)
        after = _attach(path, 'supports')
        assert after['uncertainties'] == [note]
        trace = handle_tool_call('claim_evidence_trace', {'graph': after, 'claim_id': 'a'})
        assert trace['claim']['metadata']['status'] == 'supported'
        assert trace['status'] == 'unsupported'
        _replay(path, 'ceg', after, [])


@pytest.mark.parametrize('via', ['cli', 'mcp'])
def test_f3_native_evidence_after_reordered_cli_import(tmp_path, via):
    path = tmp_path / f'{via}.db'
    snapshot = _reverse(_snapshot('ceg', 'ab'), 'uncertainties')
    assert _cli_import(path, 'ceg', snapshot) == snapshot
    if via == 'cli':
        result = _cli(tmp_path, 'ledger', '--action', 'add-claim', '--state-db', path,
                      '--claim-id', 'a', '--text', 'statement a', '--artifact-id', 'paper',
                      '--artifact-kind', 'source', '--payload-json', '{"title":"report"}',
                      '--stance', 'supports', '--locator', 'p.2')
    else:
        with ResearchStateDB(path) as db:
            db.register_artifact('paper', 'source', {'title': 'report'})
        result = handle_tool_call('claim_evidence_add', {
            'db_path': str(path), 'claim_id': 'a', 'claim_text': 'statement a',
            'evidence': [{'artifact_id': 'paper', 'stance': 'supports', 'locator': 'p.2'}],
        })
    assert result['status'] == 'supported'
    doc = _cli(tmp_path, 'ledger', '--action', 'export-ceg', '--state-db', path)
    assert doc == _reopen(path, 'ceg')
    _check_evidence(path, doc, 'supports')


@pytest.mark.parametrize('both', [False, True], ids=['one-list', 'same-lists'])
@pytest.mark.parametrize('reverse', [False, True], ids=['ordered', 'reversed'])
def test_f4_parentless_anchor_and_uncertainty_order(tmp_path, both, reverse):
    notes = [_note(4), _note(1)] if reverse else [_note(1), _note(4)]
    peers = (_snapshot('ceg', notes=notes, anchors='ba'),
             _snapshot('ceg', notes=notes if both else [], anchors='ac'))
    expected = _union(peers)
    assert expected['graph_id'] == 'ceg-f5e041d600d3a808'
    assert [r['id'] for r in expected['evidence_anchors']] == ['ua', 'ub', 'uc']
    assert expected['uncertainties'] == [_note(1), _note(4)]
    _join(tmp_path, 'ceg', peers)


def test_f4_cli_parentless_order(tmp_path):
    notes = [_note(4), _note(1)]
    _cli_pair(tmp_path, 'ceg', [_snapshot('ceg', notes=notes, anchors=s) for s in ('ba', 'ac')])


@pytest.mark.parametrize('via', ['python', 'mcp'])
@pytest.mark.parametrize('explicit', [False, True])
def test_l4_native_status_rejects_before_write_and_matching_states_replay(tmp_path, monkeypatch, via, explicit):
    path = tmp_path / 'native.db'
    with ResearchStateDB(path) as db:
        for paper in ('paper', 'study'):
            db.register_artifact(paper, 'source', {'title': paper})

        def add(key, status, evidence=()):
            args = dict(claim_id=key, claim_text='claim ' + key, metadata={'status': status, 'memo': 'kept'})
            if explicit and key == 'a':
                args['status'] = 'unresolved'
            if via == 'python':
                return db.add_claim(**args, evidence=evidence)
            edges = [dict(artifact_id=p, stance=s, locator=l) for p, s, l in evidence]
            return handle_tool_call('claim_evidence_add', dict(args, db_path=str(path), evidence=edges))

        before = _stamp(db)
        with _watch_mcp_connections(monkeypatch) as observed:
            with pytest.raises(ValueError, match=r'metadata\.status'):
                add('a', 'withdrawn')
        assert _stamp(db) == before
        if via == 'mcp':
            assert observed == [(False, 0)]
        support = ('paper', 'supports', 'p.2')
        oppose = ('study', 'contradicts', 'p.2')
        cases = [('a', 'unresolved', []), ('b', 'supported', [support]),
                 ('c', 'refuted', [oppose]), ('d', 'contested', [support, oppose])]
        for key, status, evidence in cases:
            assert add(key, status, evidence)['status'] == status
    doc = _reopen(path, 'ceg')
    assert [r['metadata'] for r in doc['claims']] == [{'status': s, 'memo': 'kept'} for _, s, _ in cases]
    _replay(path, 'ceg', doc, [])
    fresh = tmp_path / 'fresh.db'
    _import(fresh, 'ceg', doc)
    assert _cli_import(fresh, 'ceg', doc, replay=True) == doc


def _discussion(tmp_path, via, value):
    control = {'id': 'control', 'rating': '3;5', 'replies_avg': [3]}
    case = {'id': 'study', 'rating': '3;5', 'replies_avg': [value]}
    rows = [control, case]
    if via == 'cli':
        payload = tmp_path / 'reviews.json'
        payload.write_text(json.dumps(rows, allow_nan=False), encoding='utf-8')
        summary = _cli(tmp_path, 'openreview-audit', '--venue-summary', payload)
    elif via == 'mcp':
        summary = handle_tool_call('academic_openreview_audit', {'venue_records': rows})
    else:
        assert parse_mirror_record(case) == parse_mirror_record(dict(case, replies_avg=[5], excitement='7;8'))
        summary = summarize_venue_mirror(rows)
    assert summary['scored_submissions'] == 2
    stats = summary['review_forensics']
    return stats['discussion_tracked_submissions'], stats['zero_discussion_beyond_reviews_share']


@pytest.mark.parametrize('via', ['python', 'mcp', 'cli'])
@pytest.mark.parametrize('value,expected', [
    (True, (1, 0.0)), (False, (1, 0.0)), (None, (1, 0.0)), ('0', (1, 0.0)),
    (-1, (1, 0.0)), (0, (2, 0.5)), (1.0, (2, 0.5)), (3, (2, 0.0)),
])
def test_l5_only_finite_nonnegative_numbers_count(tmp_path, via, value, expected):
    assert _discussion(tmp_path, via, value) == expected


@pytest.mark.parametrize('value', [float('inf'), -float('inf'), float('nan')])
def test_l5_nonfinite_python_values_are_not_json_numbers(tmp_path, value):
    assert _discussion(tmp_path, 'python', value) == (1, 0.0)


def test_l5_discussion_requires_raw_scores_and_a_nonempty_list(tmp_path):
    rows = [{'id': 'no scores', 'replies_avg': [0]}, {'id': 'empty', 'rating': '4', 'replies_avg': []},
            {'id': 'scalar', 'rating': '4', 'replies_avg': 0}, {'id': 'later', 'rating': '4', 'replies_avg': [None, 0]}]
    payload = tmp_path / 'reviews.json'
    payload.write_text(canonical_json(rows), encoding='utf-8')
    stats = summarize_venue_mirror(rows)['review_forensics']
    assert stats['discussion_tracked_submissions'] == 0
    assert stats['zero_discussion_beyond_reviews_share'] is None
    assert handle_tool_call('academic_openreview_audit', {'venue_records': rows})['review_forensics'] == stats
    assert _cli(tmp_path, 'openreview-audit', '--venue-summary', payload)['review_forensics'] == stats


@pytest.mark.parametrize('via', ['python', 'mcp', 'cli'])
@pytest.mark.parametrize('value,count', [(10**308, 2), (10**309, 2), (-(10**309), 1)],
                         ids=['finite-float-control', 'large-positive', 'large-negative'])
def test_f5_integer_reply_counts_do_not_require_float_conversion(tmp_path, via, value, count):
    assert _discussion(tmp_path, via, value) == (count, 0.0)


def test_d1_bilingual_contract_and_schema_names():
    docs = [ROOT / 'CHANGELOG.md', ROOT / 'docs/kernel-architecture.md', ROOT / 'docs/kernel-architecture.zh-CN.md']
    for path in docs:
        text = path.read_text(encoding='utf-8').split('\n## 3.1.0', 1)[0]
        for field in ('adopt_order=True', 'adopt_order=False', 'total_changes', 'iterdump()',
                      'item_id', 'subject_id', 'unverifiable_claim', 'unresolved_contradiction', 'replies_avg[0]'):
            assert f'`{field}`' in text, (path, field)
    for fmt, name in zip(FORMATS, ('claim-evidence-graph', 'decision-ledger-receipt')):
        schema = json.loads((ROOT / 'schemas' / f'{name}.schema.json').read_bytes())
        item = schema['properties']['uncertainties']['items'] if fmt == 'ceg' else schema['$defs']['uncertaintyItem']
        assert set(KINDS[fmt]) == set(item['properties']['kind']['enum'])


def test_d1_local_document_links_and_fragments():
    guides = ('kernel-architecture', 'getting-started', 'distribution-release', 'case-studies')
    paths = [ROOT / 'docs/index.html', ROOT / 'CHANGELOG.md']
    for suffix in ('.md', '.zh-CN.md'):
        paths.append(ROOT / ('README' + suffix))
        paths.extend(ROOT / 'docs' / (name + suffix) for name in guides)
    for path in paths:
        text = path.read_text(encoding='utf-8')
        links = re.findall(r'\]\(([^)\s]+)\)', text) if path.suffix == '.md' else []
        links += re.findall(r'<(?:a|img|link|script)\b[^>]*?\b(?:href|src)="([^"]+)"', text, re.I)
        if path.name.startswith('kernel-architecture'):
            language = '.zh-CN' if '.zh-CN' in path.name else ''
            alternate = '' if language else '.zh-CN'
            expected = {f'../README{language}.md', f'kernel-architecture{alternate}.md',
                        'index.html', f'assets/architecture{language}.svg'}
            expected.update(name + language + '.md' for name in guides[1:])
            assert expected <= set(links)
        for link in links:
            url = urlsplit(link)
            if url.scheme or url.netloc:
                continue
            target = (path.parent / unquote(url.path)).resolve() if url.path else path
            assert target.is_relative_to(ROOT) and target.is_file(), (path, link)
            if url.fragment:
                content = target.read_text(encoding='utf-8')
                headings = re.findall(r'^#+\s+(.+)$', content, re.M)
                slugs = {re.sub(r'[^\w -]', '', h.lower()).replace(' ', '-') for h in headings}
                assert unquote(url.fragment) in slugs.union(re.findall(r'\bid="([^"]+)"', content)), (path, link)
