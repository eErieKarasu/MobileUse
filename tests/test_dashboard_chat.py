import json
from threading import Event, Thread
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest

from phone_agent.conversation import ChatError, ChatManager
from app_automation.runs import RunRepository
from dashboard.server import MonitorServer


def message(text):
    return {'request_id': str(uuid4()), 'text': text}


def await_status(chat, status):
    end = monotonic() + 3
    while monotonic() < end:
        state = chat.snapshot()
        if state['status'] == status:
            return state
        sleep(.005)
    pytest.fail(f"Did not reach {status}: {chat.snapshot()}")


def test_stop_fences_pending_turn_and_retains_history_for_followup(tmp_path):
    entered, late_reply, late_emitted, second_reply = (Event() for _ in range(4))
    calls = []

    def run(config, goal, history, control, publish, **options):
        calls.append((goal, history, options['expected_serial']))
        if goal == '打开显示设置':
            publish('正在打开设置。')
            entered.set()
            assert late_reply.wait(3)
            assert control.stopped
            publish('已过期的模型回复')
            late_emitted.set()
        else:
            assert second_reply.wait(3)
        return {'status': 'completed', 'reason': '已到达显示设置页。'}

    chat = ChatManager(tmp_path / 'config.yaml', run=run)
    first = {**message('打开显示设置'), 'expected_serial': 'preview-device'}
    initial = chat.start(first)
    assert initial['status'] == 'running' and initial['turn_id'] == first['request_id']
    assert entered.wait(3)
    assert chat.start(first) == chat.snapshot()
    for another in [message('另一条指令'), {**first, 'text': '不同内容'}]:
        with pytest.raises(ChatError) as error:
            chat.start(another)
        assert error.value.status == 409
    stopped = chat.stop({'turn_id': first['request_id']})
    assert stopped['status'] == 'stopped' and stopped['target'] is None
    assert stopped['messages'][-1] == {'role': 'assistant', 'text': '已停止。'}
    assert chat.stop({'turn_id': first['request_id']}) == stopped

    second = message('这次只找到设置就停')
    chat.start(second)
    with pytest.raises(ChatError) as error:
        chat.stop({'turn_id': first['request_id']})
    assert error.value.status == 409
    with pytest.raises(ChatError):
        chat.start(first)
    late_reply.set()
    assert late_emitted.wait(3)
    second_reply.set()
    result = await_status(chat, 'completed')
    assert result['turn_id'] == second['request_id']
    assert calls == [
        (first['text'], [], 'preview-device'),
        (second['text'], [{'role': row['role'], 'content': row['text']} for row in stopped['messages']], None),
    ]
    assert [row['text'] for row in result['messages']] == [
        first['text'], '正在打开设置。', '已停止。', second['text'], '已到达显示设置页。',
    ]


def test_pending_stop_arrives_before_send_and_retries_never_start_the_worker(tmp_path):
    calls = []
    chat = ChatManager(tmp_path / 'config.yaml', run=lambda *args, **kw: calls.append(args))
    command = message('取消这条操作')
    turn_id = command['request_id']
    stop = {'turn_id': turn_id, 'pending': True}
    early = chat.stop(stop)
    assert early['status'] == 'stopped' and early['turn_id'] == turn_id
    assert chat.stop(stop)['revision'] == early['revision']
    delivered = chat.start(command)
    assert delivered['status'] == 'stopped' and delivered['cancelled_turn_id'] == turn_id
    assert [row['text'] for row in delivered['messages']] == [command['text'], '已停止。']
    assert chat.start(command)['revision'] == delivered['revision']
    assert not calls


def test_pending_stop_for_other_id_cannot_interrupt_or_replace_running_turn(tmp_path):
    entered, release = Event(), Event()
    calls = []

    def run(config, goal, history, control, publish, **options):
        calls.append(goal)
        entered.set()
        assert release.wait(3)
        assert not control.stopped
        return {'status': 'completed', 'reason': '完成'}

    chat = ChatManager(tmp_path / 'config.yaml', run=run)
    active, pending = message('查看当前画面'), message('另一条传输中的指令')
    chat.start(active)
    assert entered.wait(3)
    stop = {'turn_id': pending['request_id'], 'pending': True}
    before = chat.snapshot()
    for state in (chat.stop(stop), chat.start(pending), chat.stop(stop)):
        assert state == {**before, 'cancelled_turn_id': pending['request_id']}
    release.set()
    completed = await_status(chat, 'completed')
    assert chat.start(pending) == {**completed, 'cancelled_turn_id': pending['request_id']}
    assert calls == [active['text']]


def test_followup_context_keeps_last_goal_and_recent_messages_within_budget(tmp_path):
    histories = []
    first = message('查找存储空间')

    def run(config, goal, history, control, publish, **options):
        histories.append(history)
        if goal == first['text']:
            for n in range(20):
                publish(f'正在查看第 {n} 页。' + '详情' * 450)
        return {'status': 'completed', 'reason': '已找到可用容量。'}

    chat = ChatManager(tmp_path / 'config.yaml', run=run)
    chat.start(first)
    assert len(await_status(chat, 'completed')['messages']) == 22
    chat.start(message('刚才看到的容量是多少？'))
    await_status(chat, 'completed')
    followup = histories[1]
    assert followup[0] == {'role': 'user', 'content': first['text']}
    assert followup[-2]['content'].startswith('正在查看第 19 页')
    assert followup[-1]['content'] == '已找到可用容量。'
    assert len(followup) <= 12 and sum(len(row['content']) for row in followup) <= 8000


def test_chat_http_requires_loopback_origin_valid_json_and_sanitizes_failure(tmp_path):
    calls = []

    def fail(config, goal, history, control, publish, **options):
        calls.append(goal)
        options['on_step'](dict(number=1, action='observe', title='观察画面', status='reviewing'))
        raise OSError('provider-private-error')

    server = MonitorServer(('127.0.0.1', 0), RunRepository(tmp_path / 'logs'), tmp_path)
    server.chat = ChatManager(tmp_path / 'config.yaml', run=fail)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'

    def post(route, body, *, origin=base):
        req = Request(base + '/api/chat/' + route, data=json.dumps(body).encode(),
                      headers={'Content-Type': 'application/json', 'Origin': origin})
        with urlopen(req, timeout=2) as response:
            return response.status, json.load(response)

    try:
        invalid = message('测试')
        for route, body, origin, expected in [
            ('messages', invalid, 'null', 403),
            ('stop', {'turn_id': invalid['request_id']}, 'http://outside.invalid', 403),
            ('messages', {**invalid, 'text': ' '}, base, 400),
            ('messages', {**invalid, 'text': 'a' * 2001}, base, 400),
            ('messages', {**invalid, 'text': chr(0xd800)}, base, 400),
            ('messages', {**invalid, 'expected_serial': None}, base, 400),
            ('messages', {**invalid, 'actions': ['tap']}, base, 400),
            ('stop', {'turn_id': 'all'}, base, 400),
            ('stop', {'turn_id': invalid['request_id'], 'pending': 'true'}, base, 400),
        ]:
            with pytest.raises(HTTPError) as error:
                post(route, body, origin=origin)
            assert error.value.code == expected
        assert not calls
        code, sent = post('messages', message('查下版本'))
        assert code == 202
        failed = await_status(server.chat, 'failed')
        with urlopen(base + '/api/chat', timeout=2) as response:
            assert failed == json.load(response)
        assert 'provider-private-error' not in str(failed)
        assert post('stop', {'turn_id': sent['turn_id']}) == (200, failed)
        scoped = {**message('检查选中设备'), 'expected_serial': 'one'}
        assert post('messages', scoped)[1]['message_turn_ids'] == [scoped['request_id']]
        await_status(server.chat, 'failed')
        with urlopen(base + '/api/chat?serial=one&turn=' + scoped['request_id'], timeout=2) as response:
            review = json.load(response)['execution']
            assert review['id'] == scoped['request_id'] and review['result']
            assert review['steps'] == [dict(number=1, action='observe', title='观察画面', status='failed')]
        with urlopen(base + '/api/chat?serial=two', timeout=2) as response:
            other = json.load(response)
            assert other['messages'] == [] and other['status'] == 'idle' and other['target'] is None
        with urlopen(base + '/api/chat?serial=two&turn=' + scoped['request_id'], timeout=2) as response:
            assert json.load(response)['execution'] is None
        with urlopen(base + '/api/chat?serial=one', timeout=2) as response:
            assert json.load(response)['message_turn_ids'] == [scoped['request_id']] * 2
        with urlopen(base + '/api/chat?history=1', timeout=2) as response:
            assert [old['id'] for old in json.load(response)['executions']] == [sent['turn_id']]
        with urlopen(base + '/api/chat?history=1&serial=one', timeout=2) as response:
            assert json.load(response)['executions'] == []
        with pytest.raises(HTTPError) as error:
            urlopen(base + '/api/chat?history=1&since=-1', timeout=2)
        assert error.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_preview_only_serves_retained_frames_without_caching_or_polling_pixels(tmp_path, monkeypatch):
    from test_phone_chat_runtime import frame

    screen = frame('blue')
    monkeypatch.setattr('phone_agent.conversation._PREVIEW_BUDGET', len(screen.png))

    def run(*args, on_step, on_search_result, **options):
        on_search_result(screen)
        on_step(dict(number=1, action='search', status='verified', title='搜索关键词'))
        return dict(status='completed', reason='已完成搜索并显示结果页。')

    server = MonitorServer(('127.0.0.1', 0), RunRepository(tmp_path / 'logs'), tmp_path)
    server.chat = ChatManager(tmp_path / 'config.yaml', run=run)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}/api/chat/previews/'
    try:
        def search():
            server.chat.start({**message('搜索天气'), 'expected_serial': 'device'})
            state = await_status(server.chat, 'completed')
            preview = state['execution']['steps'][0]['preview']
            assert set(preview) == {'key', 'point'} and preview['point'] is None
            assert preview['key'] not in json.dumps(server.chat.snapshot('other'))
            return preview['key']

        first, second = search(), search()
        assert first != second
        with urlopen(base + second, timeout=2) as response:
            assert response.headers['Content-Type'] == 'image/png'
            assert response.headers['Cache-Control'] == 'no-store'
            assert response.read() == screen.png
        for key in [first, 'missing']:
            with pytest.raises(HTTPError) as error:
                urlopen(base + key, timeout=2)
            assert error.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_step_receipts_replace_by_number_and_history_keeps_its_device_header(tmp_path):
    active_details = []

    def run(config, goal, history, control, publish, *, on_step, **options):
        tap = dict(number=1, action='tap', title='打开显示设置', status='executed')
        on_step(tap)
        active_details.append(chat.activities()[-1]['detail'])
        on_step(dict(number=2, action='observe', title='观察画面', status='reviewing'))
        active_details.append(chat.activities()[-1]['detail'])
        on_step({**tap, 'effect': 'matched', 'evidence': '已进入显示设置', 'args': {'private': 'test'}})
        active_details.append(chat.activities()[-1]['detail'])
        on_step(dict(number=2, action='finish', title='确认显示设置', status='verified'))
        return dict(status='completed', reason='已进入显示设置。')

    chat = ChatManager(tmp_path / 'config', run=run)
    first, second = [dict(message(goal), expected_serial='one') for goal in ('查找设置', '再次查看')]
    for body in (first, second, dict(message('另一台设备'), expected_serial='two')):
        sent = chat.start(body)
        assert sent['execution']['id'] == body['request_id'] and sent['execution']['result'] == ''
        await_status(chat, 'completed')
    reviewed = chat.snapshot('one', first['request_id'])
    assert reviewed['turn_id'] == second['request_id'] and reviewed['status'] == 'completed'
    assert reviewed['message_turn_ids'] == [first['request_id']] * 2 + [second['request_id']] * 2
    result = reviewed['execution']
    assert result['goal'] == first['text'] and result['result'] == '已进入显示设置。'
    assert 0 < result['started_at'] <= result['updated_at']
    assert result['steps'] == [
        dict(number=1, action='tap', title='打开显示设置', status='executed', effect='matched', evidence='已进入显示设置'),
        dict(number=2, action='finish', title='确认显示设置', status='verified'),
    ]
    result['steps'][0]['title'] = '客户端本地修改'
    assert chat.snapshot('one', first['request_id'])['execution']['steps'][0]['title'] == '打开显示设置'
    assert chat.snapshot('two', first['request_id'])['execution'] is None
    assert chat.snapshot(None, first['request_id'])['execution'] is None
    log = chat.snapshot('one', history_since=0)
    assert log['execution']['id'] == second['request_id']
    assert log['executions'] == [chat.snapshot('one', first['request_id'])['execution']]
    assert chat.snapshot('one', history_since=log['revision'])['executions'] == []
    assert chat.snapshot('one', first['request_id'], history_since=0)['executions'] == []
    assert active_details[:3] == ['第 1 步 · 打开显示设置（已派发）', '第 2 步 · 观察画面（观察中）',
                                 '第 2 步 · 观察画面（观察中）']
    assert all('steps' not in row for row in chat.activities())


def test_home_dispatch_and_verification_share_one_live_and_historical_step(tmp_path):
    home = dict(number=1, action='home', title='返回桌面')
    live = []

    def run(config, goal, history, control, publish, *, on_step, **options):
        if goal == '返回桌面':
            for status in ('executed', 'verifying'):
                on_step({**home, 'status': status})
                live.append((chat.snapshot()['execution']['steps'], chat.activities()[-1]['detail']))
            on_step({**home, 'status': 'verified', 'evidence': '可见桌面图标和底部 Dock。'})
            return dict(status='completed', reason='已返回桌面。')
        return dict(status='stopped', reason='已停止。')

    chat = ChatManager(tmp_path / 'config', run=run)
    chat.start(message('返回桌面'))
    completed = await_status(chat, 'completed')['execution']
    assert live == [
        ([{**home, 'status': 'executed'}], '第 1 步 · 返回桌面（已派发）'),
        ([{**home, 'status': 'verifying'}], '第 1 步 · 返回桌面（核验中）'),
    ]
    assert completed['status'] == 'completed' and completed['result'] == '已返回桌面。'
    assert completed['steps'] == [{**home, 'status': 'verified', 'evidence': '可见桌面图标和底部 Dock。'}]
    chat.start(message('停止'))
    await_status(chat, 'stopped')
    assert chat.snapshot(history_since=0)['executions'] == [completed]


@pytest.mark.parametrize('receipt_status', ['executed', 'failed'])
def test_stop_keeps_only_inflight_dispatch_receipt_bound_to_the_old_turn(tmp_path, receipt_status):
    started, release, settled = Event(), Event(), Event()
    tap = dict(number=2, action='tap', title='打开设置', status='executing')

    def run(config, goal, history, control, publish, *, on_step, **options):
        if goal == '第一轮':
            on_step(dict(number=1, action='observe', title='观察', status='reviewing'))
            on_step(tap)
            started.set()
            assert release.wait(3)
            on_step({**tap, 'status': receipt_status})
            on_step({**tap, 'status': 'verified'})
            on_step(dict(number=3, action='finish', title='过期的完成回执', status='verified'))
            publish('过期的结果')
            settled.set()
        return dict(status='completed', reason=goal)

    chat = ChatManager(tmp_path / 'config', run=run)
    first = dict(message('第一轮'), expected_serial='one')
    chat.start(first)
    try:
        assert started.wait(3)
        stopped = chat.stop(dict(turn_id=first['request_id'], expected_serial='one'))
        assert [row['status'] for row in stopped['execution']['steps']] == ['interrupted', 'interrupted']
        second = dict(message('第二轮'), expected_serial='one')
        chat.start(second)
        revision_before_receipt = await_status(chat, 'completed')['revision']
    finally:
        release.set()
    assert settled.wait(3)
    old = chat.snapshot('one', first['request_id'])['execution']
    assert [row['status'] for row in old['steps']] == ['interrupted', receipt_status]
    assert old['status'] == 'stopped' and old['result'] == '已停止。'
    latest = chat.snapshot('one')
    assert latest['execution']['id'] == second['request_id'] and not latest['execution']['steps']
    assert '过期的结果' not in str(latest['messages'])
    assert chat.snapshot('one', history_since=revision_before_receipt)['executions'] == [old]


def test_consecutive_phases_ignore_late_entry_updates_and_freeze_on_stop(monkeypatch):
    from phone_agent.timing import TurnTiming

    now = 0
    monkeypatch.setattr('phone_agent.timing.monotonic_ns', lambda: now * 1_000_000)
    timing = TurnTiming()
    tap = dict(number=1, action='tap', status='reviewing')
    search = dict(number=2, action='search', status='reviewing')
    timing.record(tap)
    now = 30_000
    timing.record(search)
    now = 34_000
    timing.record(dict(search, status='executing', operation='输入搜索词'))
    now = 35_000
    search.update(receipts=['输入搜索词'], status='verifying')
    timing.record(search)
    now = 36_000
    timing.record(dict(tap, status='executed', effect='matched'))
    now = 40_000
    search.update(search_input='typed')
    timing.record(search)
    now = 42_000
    search.update(receipts=['输入搜索词', '点击搜索按钮'])
    timing.record(search)
    now = 45_000
    timing.record(dict(search, result_source='visual'))
    now = 76_000
    timing.finish()
    now += 500
    timing.record(dict(search, status='executed'))
    assert timing.elapsed == 76_000
    assert [(phase['slot'], phase['at_ms']) for phase in timing.phases] == [
        ('main', 0), ('main', 0), ('input', 30_000), ('input', 34_000),
        ('input', 35_000), ('submit', 40_000), ('result', 42_000), ('result', 45_000),
    ]


@pytest.mark.parametrize('question', [True, False])
def test_terminal_message_preserves_question_or_summarizes_last_receipt(tmp_path, question):
    reply = '看到两个同名文件夹，你想打开哪一个？' if question else '等待模型回复超时。'
    def run(config, goal, history, control, publish, **options):
        step = options['on_step']
        step(dict(number=1, action='back', title='返回', status='executed', effect='matched'))
        step(dict(number=2, action='tap', title='点击', status='executed', evidence='设备已接收操作。'))
        step(dict(number=3, action='ask' if question else 'observe', title='观察',
                  status='interrupted' if question else 'failed', observation='不要复制屏幕正文'))
        return dict(status='stopped' if question else 'failed', reason=reply)
    chat = ChatManager(tmp_path / 'config.yaml', run=run)
    chat.start(message('返回并查看文件夹'))
    state = await_status(chat, 'stopped' if question else 'failed')
    expected = reply if question else '我已确认 1 步。最后一次点击已发出，结果还没确认。' + reply
    assert state['execution']['result'] == expected
    assert state['messages'][1:] == [dict(role='assistant', text=expected)]
    assert chat._model_history(None)[-1] == dict(role='assistant', content=expected)
