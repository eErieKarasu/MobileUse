"""Legacy pending inputs cannot be bypassed by a fresh run or state directory."""
from copy import deepcopy
import hashlib
from io import BytesIO
import json
from pathlib import Path

from PIL import Image
import pytest

from app_automation.apps.browndust2.gacha_batch import BATCH_CONFIRM, BATCH_RESULT, CATEGORY_PAGE, BatchGachaObserver
from app_automation.apps.browndust2.gacha_legacy import ensure_legacy_batches_settled, scan_legacy_batches
from perception.observation import Evidence, FrameInfo, ScreenObservation, VisualElement
from perception.screenshot import Screenshot
from perception.text import TextResult, TextSpan
from perception.types import Box
from tasks.workflow import WorkflowViolation


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def legacy_fixture(tmp_path, *, category='costume', fault=None):
    root = tmp_path / 'logs'
    day = root / '2026-11-12/browndust2'
    run = day / '120000_autonomous_request_original'
    run.mkdir(parents=True)
    evidence_dir = root / 'y700-acceptance/2026-11-12/recorded'
    evidence_dir.mkdir(parents=True)
    screens = {}
    for name, color, path in (
        ('before', 'red', run / 'step_001.png'),
        ('confirmation', 'green', run / 'step_002_verified.png'),
        ('after', 'blue', evidence_dir / f'{category}-result-current.png'),
    ):
        output = BytesIO()
        Image.new('RGB', (1904, 3040), color).save(output, format='PNG')
        path.write_bytes(output.getvalue())
        screens[name] = (path, Screenshot.from_png(output.getvalue()))
    before, confirm, after = (screens[name][1] for name in ('before', 'confirmation', 'after'))
    claim = dict(capability='free_gacha', units=2, requires_receipt=True, evidence='Free 2',
                 resources=[{'resource': key, 'amount': 0} for key in ('diamonds', 'draw_tickets', 'cash_minor')])
    action = dict(id='action-2', operation='free_gacha', origin='workflow', claim=claim,
        frame_fingerprint=confirm.fingerprint, move=dict(action='tap', args={'x': 1110, 'y': 1721}),
        dispatch_status='runtime_returned', outcome='runtime_returned')
    result = dict(status='stopped', autonomy=dict(journal=[action], pending_action=deepcopy(action)))
    write_json(run / 'result.json', result)
    request = dict(event='action_requested', step=2, action=action['move'], autonomous_action=action,
                   frame_fingerprint=confirm.fingerprint)
    (run / 'actions.jsonl').write_text(json.dumps(request) + '\n')
    lock = day / f'.free-batch-{category}.json'
    write_json(lock, dict(run=run.name, count=2, frame=confirm.fingerprint))
    appendix = dict(original_run=str(run),
        original_result_sha256=hashlib.sha256((run / 'result.json').read_bytes()).hexdigest(),
        before=dict(path=str(screens['before'][0]), fingerprint=before.fingerprint),
        after=dict(path=str(screens['after'][0]), fingerprint=after.fingerprint))
    if category == 'equipment':
        # Reproduce the copied path in the real historical equipment appendix.
        appendix['after']['path'] = str(screens['before'][0])
    write_json(evidence_dir / 'reconciliation.json', appendix)
    balances = {'paid': '0', 'free': '61627', 'tickets': '186'}
    bounds = Box(left=1, top=1, right=10, bottom=10)
    def observation(screen, scene, facts):
        evidence = Evidence(source='image', producer='fixture-local', frame_fingerprint=screen.fingerprint,
                            region=bounds, detail='Synthetic local UI fixture')
        return ScreenObservation(frame=FrameInfo.from_screen(screen), observer_id='fixture-local',
            scene_id=scene, scene_status='known', overlay_state='present' if scene == BATCH_CONFIRM else 'not_observed',
            elements=[VisualElement(id=key, key=key, bounds=bounds, attributes=attrs, evidence=[evidence])
                      for key, attrs in facts.items()])
    observations = {
        before.fingerprint: observation(before, CATEGORY_PAGE,
            {'batch_category': {'category': category, 'entry': 'available'}, 'batch_balance': balances}),
        confirm.fingerprint: observation(confirm, BATCH_CONFIRM,
            {'batch_confirm': {'category': category, 'count': '1' if fault == 'count' else '2'}}),
        after.fingerprint: observation(after, BATCH_RESULT,
            {'batch_result_back': {'progress': '3' if fault == 'progress' else '4'},
             'batch_balance': {**balances, 'tickets': '185'} if fault == 'balance' else balances}),
    }
    if fault == 'paid':
        observations[confirm.fingerprint] = observation(confirm, 'unverified', {})
    class Observer:
        id = fingerprint = 'fixture-local'
        calls = 0
        def __init__(self):
            self.text_backend = self
        def observe(self, screen):
            self.calls += 1
            return observations[screen.fingerprint].model_copy(update={'frame': FrameInfo.from_screen(screen)})
        def recognize(self, screen, timeout):
            return TextResult(frame=FrameInfo.from_screen(screen), producer=self.fingerprint, elapsed_ms=0,
                spans=[TextSpan(text='2/100', score=1.0, bounds=Box(left=500, top=1850, right=700, bottom=1890))])
    return root, run, lock, screens, Observer()


def test_no_legacy_records_never_invokes_an_observer_or_creates_state(tmp_path):
    report = ensure_legacy_batches_settled(tmp_path, object())
    assert report['legacy_batches'] == [] and not list(tmp_path.iterdir())


def test_production_observer_replays_historical_receipts_in_three_balance_mode(tmp_path, monkeypatch):
    root, _, _, _, fixture = legacy_fixture(tmp_path)
    live = BatchGachaObserver(fixture)

    def observe_recorded(self, screen):
        assert self.legacy_balances and self.text_backend is fixture
        return fixture.observe(screen).model_copy(update={'observer_id': self.id})

    monkeypatch.setattr(BatchGachaObserver, 'observe', observe_recorded)
    report = ensure_legacy_batches_settled(root, live)
    migration = json.loads(Path(report['legacy_batches'][0]['path']).read_text())
    assert not live.legacy_balances and migration['observer_fingerprint'] != live.fingerprint
    assert migration['verification']['balance_before'] == {'paid': '0', 'free': '61627', 'tickets': '186'}
    ensure_legacy_batches_settled(root, live)
    assert fixture.calls == 3


@pytest.mark.parametrize('category', ['costume', 'equipment'])
def test_original_pending_is_preserved_and_new_migration_is_hash_bound(tmp_path, category):
    root, run, lock, screens, observer = legacy_fixture(tmp_path, category=category)
    originals = {path: path.read_bytes() for path in (lock, run / 'result.json', run / 'actions.jsonl')}
    assert not scan_legacy_batches(root)[0]['settled']
    report = ensure_legacy_batches_settled(root, observer)
    migration = Path(report['legacy_batches'][0]['path'])
    data = json.loads(migration.read_text())
    assert data['category'] == category and data['verification']['progress_after'] == 4
    assert data['screenshots']['after']['path'] == str(screens['after'][0])
    assert data['inputs']['result']['sha256'] == hashlib.sha256(originals[run / 'result.json']).hexdigest()
    assert observer.calls == 3
    ensure_legacy_batches_settled(root, observer)
    assert observer.calls == 3  # cache still verifies source and screenshot hashes
    assert all(path.read_bytes() == value for path, value in originals.items())
    assert json.loads((run / 'result.json').read_text())['autonomy']['pending_action']['id'] == 'action-2'


def test_verifier_change_replays_three_frames_once_and_preserves_original_receipt(tmp_path):
    root, run, lock, _, observer = legacy_fixture(tmp_path)
    original = Path(ensure_legacy_batches_settled(root, observer)['legacy_batches'][0]['path'])
    preserved = {path: path.read_bytes() for path in (lock, original, run / 'result.json', run / 'actions.jsonl')}
    current = type(observer)()
    current.fingerprint = 'fixture-local:startup-v2'

    report = ensure_legacy_batches_settled(root, current)
    updated = Path(report['legacy_batches'][0]['path'])
    assert current.calls == 3 and updated != original
    old, new = json.loads(preserved[original]), json.loads(updated.read_text())
    assert new['observer_fingerprint'] == current.fingerprint
    assert new['reverified_from'] == dict(path=str(original), sha256=hashlib.sha256(preserved[original]).hexdigest())
    for key in ('inputs', 'screenshots', 'appendix', 'category', 'action_id', 'count', 'receipt'):
        assert new[key] == old[key]
    for key in ('balance_before', 'balance_after', 'progress_before', 'progress_after'):
        assert new['verification'][key] == old['verification'][key]

    cached = ensure_legacy_batches_settled(root, current)
    assert Path(cached['legacy_batches'][0]['path']) == updated and current.calls == 3
    assert all(path.read_bytes() == contents for path, contents in preserved.items())


@pytest.mark.parametrize('fault', ['paid', 'count', 'balance', 'progress'])
def test_ambiguous_visual_receipt_cannot_settle_an_old_input(tmp_path, fault):
    root, run, lock, screens, observer = legacy_fixture(tmp_path, fault=fault)
    original = (run / 'result.json').read_bytes()
    with pytest.raises(WorkflowViolation, match='旧批量免费输入仍待核验'):
        ensure_legacy_batches_settled(root, observer)
    assert not list((root / '.state').glob('**/[!.]*.json'))
    assert (run / 'result.json').read_bytes() == original


def test_fresh_state_cannot_bypass_missing_evidence_or_changed_source(tmp_path):
    root, run, lock, screens, observer = legacy_fixture(tmp_path)
    appendix = next((root / 'y700-acceptance').glob('**/reconciliation.json'))
    appendix.unlink()
    with pytest.raises(WorkflowViolation):
        ensure_legacy_batches_settled(root, observer)
    assert lock.exists() and not observer.calls
    result = json.loads((run / 'result.json').read_text())
    result['autonomy']['pending_action'] = None
    write_json(run / 'result.json', result)
    with pytest.raises(WorkflowViolation, match='旧批量免费提交记录无法核验'):
        scan_legacy_batches(root)


@pytest.mark.parametrize('change', ['result', 'image', 'migration'])
def test_existing_migration_rejects_changed_originals_and_incomplete_receipts(tmp_path, change):
    root, run, lock, screens, observer = legacy_fixture(tmp_path)
    report = ensure_legacy_batches_settled(root, observer)
    migration = Path(report['legacy_batches'][0]['path'])
    if change == 'result':
        with (run / 'result.json').open('a') as stream:
            stream.write(' ')
    elif change == 'image':
        screens['after'][0].write_bytes(screens['before'][0].read_bytes())
    else:
        altered = json.loads(migration.read_text())
        altered['screenshots'] = {}
        write_json(migration, altered)
    before = migration.read_bytes()
    with pytest.raises(WorkflowViolation):
        ensure_legacy_batches_settled(root, observer)
    assert migration.read_bytes() == before


@pytest.mark.parametrize('fault', ['actions', 'appendix', 'screenshot', 'previous_receipt', 'progress', 'ocr'])
def test_verifier_change_cannot_settle_changed_or_unreadable_evidence(tmp_path, fault, monkeypatch):
    root, run, _, screens, observer = legacy_fixture(tmp_path)
    migration = Path(ensure_legacy_batches_settled(root, observer)['legacy_batches'][0]['path'])
    if fault in {'actions', 'appendix'}:
        # Both files still parse and describe identical gameplay.
        source = run / 'actions.jsonl' if fault == 'actions' else Path(json.loads(migration.read_text())['appendix']['path'])
        source.write_bytes(b' ' + source.read_bytes())
    elif fault == 'screenshot':
        screens['after'][0].write_bytes(screens['before'][0].read_bytes())
    elif fault in {'previous_receipt', 'progress'}:
        prior = json.loads(migration.read_text())
        if fault == 'previous_receipt':
            prior['receipt']['action_id'] = 'action-17'
        else:
            # Each reading still describes two draws, but the endpoints disagree.
            prior['verification']['progress_before'] += 10
            prior['verification']['progress_after'] += 10
        write_json(migration, prior)
    else:
        recognize = observer.recognize
        monkeypatch.setattr(observer, 'recognize',
                            lambda screen, timeout: recognize(screen, timeout).model_copy(update={'spans': []}))
    observer.fingerprint = 'fixture-local:startup-v2'
    previous = {f: f.read_bytes() for f in (root / '.state').rglob('*.json')}
    with pytest.raises(WorkflowViolation):
        ensure_legacy_batches_settled(root, observer)
    assert {f: f.read_bytes() for f in (root / '.state').rglob('*.json')} == previous
