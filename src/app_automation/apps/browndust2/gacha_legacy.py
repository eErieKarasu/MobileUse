"""Read-only legacy journal audit with separate, locally verified migration receipts.

Historical appendices supply file locations only. Neither their claimed outcome
nor a newly empty state directory can settle an old resource input.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

from perception.observation import ObservationError, ScreenObservation
from perception.screenshot import Screenshot, ScreenshotError
from perception.text import normalized_text
from runtime.checkpoint import DurableState
from tasks.workflow import WorkflowViolation


class _VerifierChanged(ValueError):
    """The saved proof is intact but needs replay with the current observer."""


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json(path):
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError('Expected JSON object')
    return value


def _confined(root, path):
    path = Path(path).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError('Legacy evidence is missing or outside its log root')
    return path


def scan_legacy_batches(logs_root):
    """Inspect old category locks and original receipts; perform no writes or OCR."""
    root = Path(logs_root).resolve()
    records = []
    for lock in sorted(root.glob('????-??-??/browndust2/.free-batch-*.json')):
        try:
            data = _json(_confined(root, lock))
            category = lock.name.removeprefix('.free-batch-').removesuffix('.json')
            if (category not in {'costume', 'equipment'} or not isinstance(data['run'], str) or
                    Path(data['run']).name != data['run'] or type(data['count']) is not int or
                    not 1 <= data['count'] <= 10 or not re.fullmatch('[0-9a-f]{64}', data['frame'])):
                raise ValueError('Malformed legacy reservation')
            run = lock.parent / data['run']
            result_path = _confined(root, run / 'result.json')
            actions_path = _confined(root, run / 'actions.jsonl')
            result = _json(result_path)
            ledger = result['autonomy']
            matches = [record for record in ledger['journal'] if record.get('operation') == 'free_gacha'
                       and record.get('frame_fingerprint') == data['frame']]
            if len(matches) != 1:
                raise ValueError('Legacy reservation has no unique original input')
            action = matches[0]
            claim = action['claim']
            if (action.get('origin') != 'workflow' or claim['capability'] != 'free_gacha' or
                    claim['units'] != data['count'] or not claim['requires_receipt'] or
                    {item['resource'] for item in claim['resources']} != {'diamonds', 'draw_tickets', 'cash_minor'} or
                    any(item['amount'] != 0 for item in claim['resources'])):
                raise ValueError('Legacy input does not describe an authorized free batch')
            receipt = action.get('effect_observations', [])
            settled = (action['outcome'] == 'observed' and bool(receipt) and
                       receipt[-1]['assessment']['outcome'] == 'observed' and
                       receipt[-1]['assessment']['action_id'] == action['id'] and
                       receipt[-1]['basis'] in {'local_workflow_receipt', 'local_workflow_recovered_receipt', 'independent_review'})
            pending = ledger.get('pending_action')
            if not settled and (not pending or pending['id'] != action['id']):
                raise ValueError('Legacy unresolved input is missing its original pending record')
            records.append(dict(category=category, count=data['count'], action=action, run=run,
                lock=lock, result=result_path, actions=actions_path, settled=settled,
                inputs={name: dict(path=str(path), sha256=_sha(path)) for name, path in
                        [('lock', lock), ('result', result_path), ('actions', actions_path)]}))
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise WorkflowViolation('旧批量免费提交记录无法核验，禁止新提交：' + str(lock)) from exc
    return records


def _screen_ref(root, path, fingerprint=None):
    path = _confined(root, path)
    screen = Screenshot.from_png(path.read_bytes())
    if fingerprint is not None and screen.fingerprint != fingerprint:
        raise ValueError('Legacy screenshot fingerprint changed')
    return screen, dict(path=str(path), sha256=_sha(path), fingerprint=screen.fingerprint)


def _find_appendix(root, entry):
    candidates = []
    for path in sorted((root / 'y700-acceptance').glob('**/reconciliation*.json')):
        data = _json(_confined(root, path))
        if (Path(data.get('original_run', '')).resolve() == entry['run'].resolve() and
                data.get('original_result_sha256') == entry['inputs']['result']['sha256']):
            candidates.append((path, data))
    if len(candidates) != 1:
        raise ValueError('No unique hash-bound appendix supplies legacy screenshots')
    return candidates[0]


def _confirmation(root, entry):
    events = [json.loads(line) for line in entry['actions'].read_text().splitlines()]
    requested = [event for event in events if event.get('event') == 'action_requested'
                 and event.get('autonomous_action', {}).get('id') == entry['action']['id']
                 and event.get('frame_fingerprint') == entry['action']['frame_fingerprint']]
    if len(requested) != 1:
        raise ValueError('Missing original transport request for legacy input')
    event = requested[0]
    if event['action'] != entry['action']['move']:
        raise ValueError('Original transport and pending input disagree')
    return _screen_ref(root, entry['run'] / f"step_{event['step']:03d}_verified.png",
                       entry['action']['frame_fingerprint'])


def _verify(root, entry, observer):
    from .gacha_batch import BATCH_CONFIRM, BATCH_RESULT, CATEGORY_PAGE
    appendix_path, appendix = _find_appendix(root, entry)
    before, before_ref = _screen_ref(root, appendix['before']['path'], appendix['before']['fingerprint'])
    # The historic equipment appendix has a copied costume path. A candidate
    # with the correct category name is usable only when its pixels match the
    # appendix's independently recorded equipment fingerprint exactly.
    after_path = Path(appendix['after']['path'])
    try:
        after, after_ref = _screen_ref(root, after_path, appendix['after']['fingerprint'])
    except ValueError:
        after, after_ref = _screen_ref(root, appendix_path.parent / f"{entry['category']}-result-current.png",
                                       appendix['after']['fingerprint'])
    confirm, confirm_ref = _confirmation(root, entry)
    prior, confirmation, result = (observer.observe(screen) for screen in (before, confirm, after))
    page = prior.element('batch_category')
    contract = confirmation.element('batch_confirm')
    if (prior.classified_scene != CATEGORY_PAGE or prior.overlay_state != 'not_observed' or
            page.attributes.get('category') != entry['category'] or page.attributes.get('entry') != 'available' or
            confirmation.classified_scene != BATCH_CONFIRM or
            contract.attributes.get('category') != entry['category'] or
            int(contract.attributes['count']) != entry['count'] or
            result.classified_scene != BATCH_RESULT or result.overlay_state != 'not_observed'):
        raise ValueError('Legacy before/confirmation/result scenes do not form the same free batch')
    before_balance = dict(prior.element('batch_balance').attributes)
    after_balance = dict(result.element('batch_balance').attributes)
    if before_balance != after_balance or set(before_balance) != {'paid', 'free', 'tickets'}:
        raise ValueError('Legacy complete balances do not match')
    text = observer.text_backend.recognize(before, 5)
    text.validate_for(before)
    progress = [int(match[1]) for span in text.spans if span.score >= .8 and
                1800 <= span.bounds.top < 1920 and
                (match := re.fullmatch(r'(\d{1,3})/100(?:[?③3])?', normalized_text(span.text)))]
    after_progress = result.element('batch_result_back').attributes.get('progress')
    if len(progress) != 1 or after_progress is None or int(after_progress) - progress[0] != entry['count']:
        raise ValueError('Legacy result has no matching progress increment')
    return dict(version=1, kind='verified_legacy_batch_migration', original_status_unchanged=True,
        no_device_inputs=True, model_calls=0, category=entry['category'], action_id=entry['action']['id'],
        count=entry['count'], inputs=entry['inputs'], observer_fingerprint=observer.fingerprint,
        appendix=dict(path=str(appendix_path), sha256=_sha(appendix_path)),
        screenshots=dict(before=before_ref, confirmation=confirm_ref, after=after_ref),
        verification=dict(before=prior.model_dump(), confirmation=confirmation.model_dump(), after=result.model_dump(),
                          balance_before=before_balance, balance_after=after_balance,
                          progress_before=progress[0], progress_after=int(after_progress)),
        receipt=dict(action_id=entry['action']['id'], outcome='observed',
                     basis='separate_local_migration', evidence='本地重验原分类、零费用确认、结果、保底增量与全部余额一致'))


def _validate_migration(root, entry, report, observer):
    from .gacha_batch import BATCH_CONFIRM, BATCH_RESULT, CATEGORY_PAGE
    if (report.get('version') != 1 or report.get('kind') != 'verified_legacy_batch_migration' or
            report.get('inputs') != entry['inputs'] or report.get('category') != entry['category'] or
            report.get('action_id') != entry['action']['id'] or report.get('count') != entry['count'] or
            not isinstance(report.get('observer_fingerprint'), str) or not report['observer_fingerprint'] or
            report.get('model_calls') != 0 or report.get('no_device_inputs') is not True or
            report.get('original_status_unchanged') is not True):
        raise ValueError('Legacy migration does not match the original input or audit metadata')
    appendix = report['appendix']
    if _sha(_confined(root, appendix['path'])) != appendix['sha256']:
        raise ValueError('Legacy reconciliation appendix changed')
    if set(report['screenshots']) != {'before', 'confirmation', 'after'}:
        raise ValueError('Legacy migration is missing required screenshots')
    observations = {}
    for name, ref in report['screenshots'].items():
        _, current = _screen_ref(root, ref['path'], ref['fingerprint'])
        if current != ref:
            raise ValueError('Legacy migration image bytes changed')
        observation = ScreenObservation.model_validate(report['verification'][name])
        if observation.frame.fingerprint != ref['fingerprint'] or observation.observer_id != observer.id:
            raise ValueError('Legacy observation does not match its screenshot')
        observations[name] = observation
    verification = report['verification']
    if (verification['before']['scene_id'] != CATEGORY_PAGE or verification['confirmation']['scene_id'] != BATCH_CONFIRM or
            verification['after']['scene_id'] != BATCH_RESULT or
            set(verification['balance_before']) != {'paid', 'free', 'tickets'} or
            verification['balance_before'] != verification['balance_after'] or
            verification['progress_after'] - verification['progress_before'] != entry['count'] or
            report['receipt']['action_id'] != entry['action']['id'] or report['receipt']['outcome'] != 'observed'):
        raise ValueError('Legacy migration has no consistent visual receipt')
    if (observations['before'].element('batch_category').attributes.get('category') != entry['category'] or
            observations['confirmation'].element('batch_confirm').attributes !=
            {'category': entry['category'], 'count': str(entry['count'])} or
            report['screenshots']['confirmation']['fingerprint'] != entry['action']['frame_fingerprint'] or
            dict(observations['before'].element('batch_balance').attributes) != verification['balance_before'] or
            dict(observations['after'].element('batch_balance').attributes) != verification['balance_after']):
        raise ValueError('Legacy visual facts do not match the original category or balances')
    if report['observer_fingerprint'] != observer.fingerprint:
        raise _VerifierChanged('Legacy receipt requires replay with the current verifier')


def _reverify_migration(root, entry, observer, previous, previous_path):
    """Bind a fresh verification to the intact original receipt without replacing it."""
    revision = hashlib.sha256(observer.fingerprint.encode()).hexdigest()[:20]
    destination = previous_path.with_suffix('.' + revision + '.json')
    source = dict(path=str(previous_path), sha256=_sha(previous_path))
    with DurableState(destination) as state:
        cached = state.load()
        report = cached
        if cached is None:
            report = _verify(root, entry, observer)
            report['reverified_from'] = source
        _validate_migration(root, entry, report, observer)
        if (report.get('reverified_from') != source or report['screenshots'] != previous['screenshots']
                or report['appendix'] != previous['appendix']):
            raise ValueError('Legacy replay uses different source evidence')
        facts = ('balance_before', 'balance_after', 'progress_before', 'progress_after')
        if any(report['verification'][key] != previous['verification'][key] for key in facts):
            raise ValueError('Legacy replay disagrees with the historical balances or draw progress')
        if cached is None:
            state.save(report)
    return destination


def ensure_legacy_batches_settled(logs_root, observer):
    """Settle provable old inputs in new appendices, otherwise stop before launch.

    This never imports old attempts into today's budget and never changes an old
    result, lock or journal. The returned report explicitly distinguishes these
    historical migrations from this run's execution and completion evidence.
    """
    from .gacha_batch import BatchGachaObserver

    root = Path(logs_root).resolve()
    reports = []
    for entry in scan_legacy_batches(root):
        if entry['settled']:
            reports.append(dict(category=entry['category'], status='original_runtime_receipt', inputs=entry['inputs']))
            continue
        if isinstance(observer, BatchGachaObserver) and not observer.legacy_balances:
            # The migration attests to the three balances on the original
            # recorded frames. Keep its verifier separate from live gameplay.
            observer = BatchGachaObserver(observer.text_backend, legacy_balances=True)
        digest = hashlib.sha256(str(entry['lock'].relative_to(root)).encode()).hexdigest()[:20]
        destination = root / '.state' / 'browndust2' / 'legacy' / (digest + '.json')
        try:
            with DurableState(destination) as state:
                report = state.load()
                if report is None:
                    report = _verify(root, entry, observer)
                    _validate_migration(root, entry, report, observer)
                    state.save(report)
                else:
                    try:
                        _validate_migration(root, entry, report, observer)
                    except _VerifierChanged:
                        destination = _reverify_migration(root, entry, observer, report, destination)
            reports.append(dict(category=entry['category'], status='separate_verified_migration', path=str(destination),
                                original_status_unchanged=True, inputs=entry['inputs']))
        except (OSError, KeyError, TypeError, ValueError, ObservationError, ScreenshotError) as exc:
            raise WorkflowViolation('旧批量免费输入仍待核验，禁止新提交：' + str(entry['result']) +
                                    '；' + str(exc)) from exc
    return dict(legacy_batches=reports, no_device_inputs=True, model_calls=0)
