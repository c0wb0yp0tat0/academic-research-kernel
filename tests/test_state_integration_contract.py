"""Integration gates for exact portable identifiers and the state package topology."""
import ast
from copy import deepcopy
from pathlib import Path

import pytest

from academic_research_kernel._stdlib import canonical_json, sha256_hex
from academic_research_kernel.interop import normalize_historical_export
from academic_research_kernel.state_db import ResearchStateDB, validate_lineage_receipt_semantics


ROOT = Path(__file__).resolve().parents[1] / 'src' / 'academic_research_kernel'


def test_state_module_inventory_and_lower_triangular_imports():
    assert len(list(ROOT.rglob('*.py'))) == 41
    layers = ('_state_execution_auth', '_state_validators', '_state_portable_io', '_state_ceg_decisions', 'state_db')
    assert {p.stem for p in ROOT.glob('_state_*.py')} == set(layers[:-1])
    for idx, name in enumerate(layers):
        source = (ROOT / f'{name}.py').read_text(encoding='utf-8')
        assert len(source.splitlines()) < 1800, name
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                targets = (node.module,) if node.module else tuple(a.name for a in node.names)
            elif isinstance(node, ast.Import):
                targets = tuple(a.name for a in node.names)
            else:
                continue
            assert not {x.rsplit('.', 1)[-1] for x in targets} & set(layers[idx:]), (name, targets)
    assert len((ROOT / 'mcp_server.py').read_text(encoding='utf-8').splitlines()) < 700


def _snapshot(db):
    conn = db._get_conn()
    return conn.total_changes, tuple(conn.iterdump())


def _lineage(entity):
    body = dict(protocol='lineage-receipt-1.0', target_id=entity, root_ancestors=[entity],
                entities=[dict(id=entity, type='data_snapshot', sha256=sha256_hex(b'fixture'))],
                activities=[], edges=[], trace_steps=[])
    status = dict(verification_status='intact', topology_status='valid_dag', content_verification='fully_verified')
    lineage_digest = sha256_hex(canonical_json(body))
    receipt_digest = sha256_hex(canonical_json(dict(status, lineage_digest=lineage_digest, target_id=entity,
                                                   error_detail='', check_on_disk_hashes=True)))
    return dict(body, **status, lineage_digest=lineage_digest, receipt_digest=receipt_digest,
                receipt_id=f'rec-{receipt_digest[:32]}', timestamp='2026-01-01T00:00:00Z')


def test_lineage_receipt_exact_ids_precede_atomic_writes():
    good = _lineage('sample')
    assert not validate_lineage_receipt_semantics(good)
    bad = _lineage(' sample ')
    assert any('unpadded' in err for err in validate_lineage_receipt_semantics(bad))
    with ResearchStateDB(':memory:') as db:
        before = _snapshot(db)
        with pytest.raises(ValueError, match='unpadded'):
            db.batch_ingest([dict(artifact_id='prior', kind='source', payload={'value': 1}),
                             dict(artifact_id=bad['receipt_id'], kind='lineage_receipt', payload=bad)], atomic=True)
        assert _snapshot(db) == before
        assert db.register_artifact(good['receipt_id'], 'lineage_receipt', good)['status'] == 'accepted'


@pytest.mark.parametrize('graph', [True, False])
def test_uncertainty_item_id_rejected_before_write(graph):
    with ResearchStateDB(':memory:') as source:
        if graph:
            source.add_claim('prior', 'Observation pending', status='unresolved')
        else:
            source.record_decision('basis', 'Initial observation')
            source.record_decision('prior', 'Observation pending', entry_kind='negative_result', basis_decision_id='basis')
        doc = (source.export_ceg_dict if graph else source.export_decision_ledger_dict)()
    prefix, identifier, digest = ('ceg', 'graph_id', 'graph_digest') if graph else ('dl', 'ledger_id', 'ledger_digest')
    malformed = deepcopy(doc)
    malformed['uncertainties'][0]['item_id'] += '\u2003'
    malformed[digest] = sha256_hex(canonical_json({k: v for k, v in malformed.items() if k not in (identifier, digest)}))
    malformed[identifier] = f'{prefix}-{malformed[digest][:16]}'
    with ResearchStateDB(':memory:') as target:
        load = target.import_ceg_dict if graph else target.import_decision_ledger_dict
        before = _snapshot(target)
        with pytest.raises(ValueError, match=r'uncertainties\[0\]\.item_id.*unpadded'):
            load(malformed)
        assert _snapshot(target) == before
        load(doc)
        assert (target.export_ceg_dict if graph else target.export_decision_ledger_dict)() == doc


def test_modern_graph_id_is_bound_while_historical_id_is_hash_covered():
    with ResearchStateDB(':memory:') as source:
        source.add_claim('prior', 'Observation pending')
        doc = source.export_ceg_dict()
    wrong_id = {**doc, 'graph_id': 'archive-catalogue'}
    assert normalize_historical_export(wrong_id)['document'] == wrong_id
    legacy = {**wrong_id, 'graph_digest': sha256_hex(canonical_json({k: v for k, v in wrong_id.items() if k != 'graph_digest'}))}
    with ResearchStateDB(':memory:') as target:
        before = _snapshot(target)
        with pytest.raises(ValueError, match='graph_id.*graph_digest prefix'):
            target.import_ceg_dict(wrong_id)
        assert _snapshot(target) == before
        target.import_ceg_dict(legacy)
        assert target.export_ceg_dict() == doc
