"""Build the home feed from recorded chat turns, game journals and launch receipts."""
from datetime import datetime, timezone
from urllib.parse import urlencode

from app_automation.catalog import requested_task_ids
from app_automation.runs import stamp


def _href(**query):
    return '#?' + urlencode(query)


def _review_outcome(run, launch):
    if run['status'] not in {'running', 'unconfirmed'}:
        return run
    if (not launch or launch['serial'] != run['serial'] or launch['payload']['game_id'] != run['game']
            or run['task_id'] not in requested_task_ids(launch['payload'])):
        return {**run, 'status': 'unconfirmed', 'phase': '运行状态未确认',
                'reason': '未记录最终结果，当前运行状态待确认'}
    if launch['alive']:
        return {**run, 'status': 'running',
                'phase': run['phase'] if run['status'] == 'running' else '任务正在执行'}
    updated = max(stamp(run['updated_at']), launch['updated_at'])
    return {**run, 'status': 'error', 'phase': '任务进程已退出',
            'reason': launch['message'] or '任务进程已退出，未记录完成结果',
            'updated_at': datetime.fromtimestamp(updated, timezone.utc).isoformat()}


def review_snapshot(repository, launcher, run_id):
    run = repository.snapshot(run_id)
    launch = None
    if run['status'] in {'running', 'unconfirmed'} and run['launch_id']:
        launch = next(iter(launcher.activity_launches(launch_id=run['launch_id'])), None)
    return _review_outcome(run, launch)


def _task_display(bindings, game, task, goal=None):
    game_name = next((entry['game_name'] for entry in bindings if entry['game_id'] == game and entry.get('game_name')), game)
    binding = next((entry for entry in bindings if entry['game_id'] == game and entry['task_id'] == task
                    and (not goal or entry['kind'] == 'task' or goal in entry['goals'])), {})
    title = binding.get('title') or goal or next(iter(binding.get('goals', ())), '') or task or '游戏任务'
    return dict(game=game, game_name=game_name, task_id=task, title=title)


def _queue_position(request, task):
    if 'tasks' not in request:
        return {}
    ordered = requested_task_ids(request)
    return dict(task_index=ordered.index(task) + 1, task_total=len(ordered))


def _game_row(run, bindings, launch):
    active = run['status'] == 'running' and launch
    return dict(id=run['id'], kind='game', status=run['status'],
                **_task_display(bindings, run['game'], run['task_id'], run['goal']),
                **(_queue_position(launch['payload'], run['task_id']) if active else {}),
                detail=run['reason'] or run['phase'], started_at=stamp(run['started_at']),
                updated_at=stamp(run['updated_at']), serial=run['serial'],
                href=_href(app=run['game'], run=run['id']))


def _launch_row(launch, linked, bindings):
    request = launch['payload']
    game = request['game_id']
    expected = requested_task_ids(request)
    runs = [row for row in linked if row['serial'] == launch['serial']
            and row['game'] == game and row['task_id'] in expected]

    # A completed or failed journal already has its own review link. Only add an admission
    # when the next requested task has not yet created one (e.g. connection failure).
    recorded = {row['task_id'] for row in runs}
    task = next((task for task in expected if task not in recorded), None)
    if task is None or any(row['status'] not in {'completed', 'dry_run'} for row in runs):
        return None
    alive = launch['alive']
    return dict(id=launch['id'], kind='game', **_task_display(bindings, game, task),
                **(_queue_position(request, task) if alive else {}),
                status='starting' if alive else 'failed',
                detail='正在等待任务建立运行记录' if alive else launch['message'] or '进程已退出，未生成任务记录',
                started_at=launch['started_at'], updated_at=launch['updated_at'], serial=launch['serial'],
                href=_href(app=game, launch=launch['id']) if alive else None)


def home_activity(repository, chat, serial=None, launcher=None, bindings=(), *, mirror_history=(), limit=None):
    """Device-scoped when a serial is provided. Legacy, unscoped logs appear in the all-device feed."""
    rows = [visit for visit in mirror_history if serial is None or visit['serial'] == serial]
    for turn in chat.activities():
        if serial is not None and turn['serial'] != serial:
            continue
        query = dict(view='chat', turn=turn['id'])
        if turn['serial']:
            query['serial'] = turn['serial']
        rows.append({**turn, 'kind': 'chat', 'href': _href(**query)})
    launches = {item['id']: item for item in launcher.activity_launches(serial)} if launcher else {}
    by_launch = {}
    for run in repository.summaries(with_result=True):
        if not run['started_at'] or (serial is not None and run['serial'] != serial):
            continue
        launch = launches.get(run['launch_id'])
        row = _game_row(_review_outcome(run, launch), bindings, launch)
        rows.append(row)
        if run['launch_id']:
            by_launch.setdefault(run['launch_id'], []).append(row)
    for launch in launches.values():
        row = _launch_row(launch, by_launch.get(launch['id'], []), bindings)
        if row:
            rows.append(row)
    rows.sort(key=lambda row: (row['updated_at'], row['id']), reverse=True)
    active = next((row for row in rows if row['status'] in {'starting', 'running', 'stopping'}), None)
    recent = [row for row in rows if row is not active]
    if limit is None:
        return {'active': active, 'recent': recent[:12]}
    return {'active': active, 'recent': recent[:limit], 'has_more': len(recent) > limit}
