from io import BytesIO
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app_automation.launcher import LaunchManager
from app_automation.runs import RunRepository
from dashboard.home_activity import home_activity, review_snapshot
from phone_agent.conversation import ChatError, ChatManager
from runtime.runlog import LAUNCH_ID_ENV, RunLog


def test_chat_activity_tracks_real_turns_and_filters_devices(tmp_path):
    entered, release = Event(), Event()
    histories = []

    def run(config, text, history, control, publish, **options):
        histories.append(history)
        publish('正在读取页面')
        entered.set()
        assert release.wait(2)
        return {'status': 'completed', 'reason': '已找到设置页'}

    repo = RunRepository(tmp_path / 'records')
    chat = ChatManager(tmp_path / 'config.yaml', run=run)
    first, second = str(uuid4()), str(uuid4())
    chat.start({'request_id': first, 'text': '找设置', 'expected_serial': 'one'})
    try:
        assert entered.wait(2)
        active = home_activity(repo, chat, 'one')['active']
        assert (active['title'], active['status'], active['detail']) == ('找设置', 'running', '正在读取页面')
        assert home_activity(repo, chat, 'two') == {'active': None, 'recent': []}
        other = chat.snapshot('two')
        assert other['status'] == 'idle' and other['turn_id'] is None
        assert not other['messages'] and other['target'] is None
        with pytest.raises(ChatError, match='设备'):
            chat.stop({'turn_id': first, 'expected_serial': 'two'})
    finally:
        release.set()
    for turn_id, device in [(first, 'one'), (second, 'two')]:
        if turn_id == second:
            receipt = chat.start({'request_id': second, 'text': '看存储', 'expected_serial': device})
            assert receipt['message_turn_ids'] == [second]
        deadline = monotonic() + 2
        while chat.snapshot()['status'] == 'running' and monotonic() < deadline:
            sleep(.005)
        feed = home_activity(repo, chat, device)
        assert feed['active'] is None
        result, = feed['recent']
        assert (result['status'], result['detail']) == ('completed', '已找到设置页')
        assert result['href'] == f'#?view=chat&turn={turn_id}&serial={device}'
        assert chat.snapshot(device)['message_turn_ids'] == [turn_id] * 3
    assert histories == [[], []]
    assert chat.snapshot()['message_turn_ids'] == [first] * 3 + [second] * 3


def test_game_feed_uses_real_outcomes_and_keeps_legacy_records_unscoped(tmp_path):
    chat = ChatManager(tmp_path / 'config.yaml')
    repo = RunRepository(tmp_path / 'logs')
    for serial in ['A', 'B', None]:
        log = RunLog(repo.root, 'example', 'mail', serial=serial)
        log.event('task_start', task_id='mail', goal='查看邮箱')
        if serial != 'A':
            log.event('task_end', status='stopped', reason='没有邮件')
    selected = home_activity(repo, chat, 'A')
    assert selected['active'] is None
    assert selected['recent'][0]['status'] == 'unconfirmed'
    ended, = home_activity(repo, chat, 'B')['recent']
    assert ended['detail'] == '没有邮件'
    assert ended['href'] == f"#?app=example&run={ended['id']}"
    assert repo.snapshot(ended['id'])['serial'] == 'B'
    assert {row['serial'] for row in home_activity(repo, chat)['recent']} == {'A', 'B', None}


def test_home_queue_position_follows_selected_order_before_and_after_journal_start(tmp_path, monkeypatch):
    repo = RunRepository(tmp_path / 'records')
    chat = ChatManager(tmp_path / 'config')
    launch_id = str(uuid4())
    launch = dict(id=launch_id, alive=True, serial='A', started_at=1., updated_at=1.,
                  payload={'game_id': 'browndust2', 'tasks': ['mail_reward', 'start_game']})
    launcher = SimpleNamespace(activity_launches=lambda serial: [launch])
    bindings = [dict(game_id='browndust2', game_name='BrownDust2', task_id=task, kind='task', goals=[name], title=name)
                for task, name in [('start_game', '开始游戏'), ('mail_reward', '邮箱物品领取')]]

    def active_position():
        row = home_activity(repo, chat, 'A', launcher, bindings)['active']
        return row['task_index'], row['task_total'], row['title'], row['game_name'], row['status']

    monkeypatch.setenv(LAUNCH_ID_ENV, launch_id)
    assert active_position() == (1, 2, '邮箱物品领取', 'BrownDust2', 'starting')
    mail = RunLog(repo.root, 'browndust2', 'mail_reward', serial='A')
    mail.event('task_start', task_id='mail_reward', goal='取邮件')
    assert active_position() == (1, 2, '邮箱物品领取', 'BrownDust2', 'running')
    mail.event('task_end', status='completed', reason='已领取')
    assert active_position() == (2, 2, '开始游戏', 'BrownDust2', 'starting')
    start = RunLog(repo.root, 'browndust2', 'start_game', serial='A')
    start.event('task_start', task_id='start_game', goal='启动应用')
    assert active_position() == (2, 2, '开始游戏', 'BrownDust2', 'running')


def test_early_failed_admission_and_incomplete_journal_are_not_live(tmp_path, monkeypatch):
    chat = ChatManager(tmp_path / 'config.yaml')
    manager = LaunchManager(tmp_path / 'config.yaml', tmp_path / 'logs')
    manager.state.mkdir(parents=True)
    # An old launcher database may have admissions but no timestamps or device mapping.
    with manager._connect() as db:
        db.execute("INSERT INTO launches (id, payload) VALUES ('legacy', '{}')")
    assert manager.activity_launches() == []

    def fail(*args, **kwargs):
        raise OSError('synthetic private diagnostic')

    monkeypatch.setattr('app_automation.launcher.subprocess.Popen', fail)
    launch_id = str(uuid4())
    manager._spawn({'request_id': launch_id, 'game_id': 'example', 'task_id': 'mail'}, [], 'A')
    feed = home_activity(manager.repository, chat, 'A', manager)
    row, = feed['recent']
    assert feed['active'] is None and row['status'] == 'failed' and row['href'] is None
    assert '无法创建任务进程' in row['detail']
    assert home_activity(manager.repository, chat, 'B', manager)['recent'] == []

    monkeypatch.setenv(LAUNCH_ID_ENV, launch_id)
    journal = RunLog(manager.repository.root, 'example', 'mail', serial='A')
    journal.event('task_start', task_id='mail', goal='查看邮件')
    assert manager.repository.list()[0]['status'] == 'running'
    # A dead launcher cannot be shown as active just because its last entry is recent.
    merged = home_activity(manager.repository, chat, 'A', manager)
    assert merged['active'] is None
    recorded, = merged['recent']
    assert recorded['status'] == 'error' and recorded['href'].endswith(recorded['id'])
    reviewed = review_snapshot(manager.repository, manager, recorded['id'])
    assert (reviewed['status'], reviewed['reason']) == (recorded['status'], recorded['detail'])


def test_live_admission_becomes_one_reviewable_game_run(tmp_path, monkeypatch):
    release, reaped = Event(), Event()
    manager = LaunchManager(tmp_path / 'config.yaml', tmp_path / 'logs')
    chat = ChatManager(tmp_path / 'config.yaml')
    manager.state.mkdir(parents=True)
    launch_id = str(uuid4())

    class LocalProcess:
        stderr = BytesIO()

        def wait(self):
            assert release.wait(3)
            return 0

    monkeypatch.setattr('app_automation.launcher.subprocess.Popen', lambda *args, **kw: LocalProcess())
    reap = manager._reap

    def mark_reaped(*args):
        try:
            reap(*args)
        finally:
            reaped.set()

    monkeypatch.setattr(manager, '_reap', mark_reaped)
    manager._spawn({'request_id': launch_id, 'game_id': 'example', 'task_id': 'mail'}, [], 'A')
    try:
        admission = home_activity(manager.repository, chat, 'A', manager)
        assert admission['active']['status'] == 'starting' and not admission['recent']
        assert admission['active']['href'] == f'#?app=example&launch={launch_id}'
        monkeypatch.setenv(LAUNCH_ID_ENV, launch_id)
        log = RunLog(manager.repository.root, 'example', 'mail', serial='A')
        log.event('task_start', task_id='mail', goal='查看邮件')
        activity = home_activity(manager.repository, chat, 'A', manager)
        assert activity['active']['status'] == 'running' and not activity['recent']
        assert activity['active']['href'] == f"#?app=example&run={activity['active']['id']}"
        assert review_snapshot(manager.repository, manager, activity['active']['id'])['status'] == 'running'
        log.event('task_end', status='completed', reason='领取了两封邮件')
    finally:
        release.set()
        assert reaped.wait(3)
    finished = home_activity(manager.repository, chat, 'A', manager)
    assert finished['active'] is None
    result, = finished['recent']
    assert (result['status'], result['detail']) == ('completed', '领取了两封邮件')
    reviewed = review_snapshot(manager.repository, manager, result['id'])
    assert (reviewed['status'], reviewed['reason']) == (result['status'], result['detail'])
