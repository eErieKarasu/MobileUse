"""Present the local BrownDust2 batch workflow using only recorded observations."""

_STAGES = ('game', 'gacha', 'costume', 'equipment', 'summary')
_CATEGORIES = ('costume', 'equipment')
_GACHA_SCENES = {'gacha_batch_category', 'gacha_batch_confirmation', 'gacha_batch_result'}


def _batch_context(row):
    if row['event'] == 'task_end':
        context = row.get('workflow')
    elif row['event'] == 'workflow_observation':
        context = row
    else:
        return None
    # The single-draw workflow shares this id but never tracks batch categories.
    if (isinstance(context, dict) and context.get('id') == 'browndust2-free-draw-v1'
            and isinstance(context.get('cleared_categories'), dict)):
        return context
    return None


def batch_stages(rows):
    if not any(_batch_context(row) or row['event'] == 'batch_state_restored' for row in rows):
        return None
    stages = {key: dict(verified=False, detail='', step=None) for key in _STAGES}
    active = None
    last_category = None
    category_step = None
    requested_here = set()
    pending = {}
    for row in rows:
        kind, number = row['event'], row.get('step')
        step = number if isinstance(number, int) and number > 0 else None
        if kind == 'launch_foreground' and row.get('phase') == 'ready':
            stages['game'].update(verified=True, detail='目标游戏已进入前台', step=step)
            active = 'gacha'
        elif kind in {'launch_requested', 'launch_foreground'} and active is None:
            active = 'game'
        elif kind == 'launch_preserved_receipt':
            active = 'game'
            stages['game']['detail'] = '保留当前画面，恢复原抽取回执'
        elif kind == 'action_requested' and row.get('workflow_node') == 'commit_batch':
            # Older runs lack durable per-category submissions. Track the exact
            # action id until it gets its own effect or independently recorded receipt.
            action_id = (row.get('autonomous_action') or {}).get('id')
            if action_id:
                requested_here.add(action_id)
            category = last_category if category_step == step else None
            pending[category] = action_id
            if category:
                stages[category].update(verified=False, detail='已请求抽取，等待回执', step=step)
                active = category
        elif kind == 'effect_observed':
            effect = row.get('assessment') or {}
            if effect.get('action_id') and effect.get('outcome') == 'observed':
                pending = {key: value for key, value in pending.items() if value != effect['action_id']}
        context = _batch_context(row)
        if context is None:
            continue
        observation = context.get('observation') or {}
        scene = observation.get('scene_id')
        if scene and scene != 'unknown' and observation.get('scene_status', 'known') == 'known':
            if not stages['game']['verified']:
                stages['game'].update(verified=True, detail='已识别游戏画面', step=step)
            if scene in _GACHA_SCENES and not stages['gacha']['verified']:
                stages['gacha'].update(verified=True, detail='已识别抽抽乐页面', step=step)
        if not stages['game']['verified'] and kind == 'workflow_observation':
            active = 'game'
        elif stages['game']['verified'] and not stages['gacha']['verified']:
            active = 'gacha'
        category = next((element.get('attributes', {}).get('category')
                         for element in observation.get('elements', [])
                         if element.get('key') in {'batch_category', 'batch_confirm'}), None)
        if category in _CATEGORIES and scene in _GACHA_SCENES:
            last_category = active = category
            category_step = step
            if step:
                stages[category]['step'] = step
        cleared = context['cleared_categories']
        submissions = context.get('submissions') or {}
        for key in _CATEGORIES:
            submission = submissions.get(key) or {}
            receipt_record = submission.get('receipt')
            assessment = receipt_record.get('assessment') if isinstance(receipt_record, dict) else None
            receipt = bool(isinstance(assessment, dict) and assessment.get('action_id')
                           and assessment['action_id'] == submission.get('action_id')
                           and assessment.get('outcome') == 'observed')
            if receipt:
                pending.pop(key, None)
                if pending.get(None) == submission['action_id']:
                    pending.pop(None, None)
            elif submission:
                pending[key] = submission.get('action_id')
            stage = stages[key]
            verified = bool(cleared.get(key)) and key not in pending and None not in pending
            if verified and not stage['verified'] and step:
                stage['step'] = step
            stage['verified'] = verified
            if key in pending:
                active = key
                stage['detail'] = '已请求抽取，等待回执'
            elif verified:
                stage['detail'] = '已复核免费入口消失'
            elif receipt:
                stage['detail'] = '已取得回执，等待复核入口'
            else:
                stage['detail'] = ''
            if receipt and type(submission.get('count')) is int and submission['count'] > 0:
                inherited = context.get('resumed') and submission.get('action_id') not in requested_here
                prefix = '已有回执' if inherited else '已核验'
                stage['detail'] = f"{prefix} {submission['count']} 抽" + ('，入口已清空' if verified else '，待复核入口')
        if all(stages[key]['verified'] for key in _CATEGORIES):
            active = 'summary'
        if (kind == 'task_end' and row.get('status') == 'completed'
                and context.get('coverage_complete') is True and not pending):
            stages['summary'].update(verified=True, detail='两类免费机会已完成核验')
        elif context.get('node') == 'finish' and step:
            stages['summary']['step'] = step
    return dict(stages=stages, active=active)
