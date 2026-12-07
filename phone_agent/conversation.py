"""Own the dashboard conversation and one cancellable phone turn at a time."""
from __future__ import annotations

from collections import deque
from copy import deepcopy
from pathlib import Path
from threading import Lock, Thread
from time import time, time_ns

from core.request_ids import valid_request_id
from phone_agent.control import ChatControl
from phone_agent.service import run_configured_chat
from phone_agent.target import make_chat_target


_STEP_LABELS = {'reviewing': '审查中', 'executing': '派发中', 'executed': '已派发', 'verifying': '核验中', 'skipped': '已跳过',
                'blocked': '已拦截', 'verified': '已核验', 'unverified': '未获确认',
                'interrupted': '已中止', 'failed': '失败'}
_ACTIVE_STEPS = {'reviewing', 'executing', 'verifying'}
_FINAL_STEP = {'stopped': 'interrupted', 'failed': 'failed', 'completed': 'unverified'}
_MAX_STEP_NUMBER = 500  # Maximum number of rounds allowed by settings.Limits.


def _public_step(event):
    """Only retain display fields, never model payloads or device input arguments."""
    number = event.get('number')
    if type(number) is not int or not 1 <= number <= _MAX_STEP_NUMBER:
        return None
    if (event.get('status') not in _STEP_LABELS or not isinstance(event.get('action'), str)
            or not isinstance(event.get('title'), str)):
        return None
    step = dict(number=number, action=event['action'][:32], title=event['title'][:2000], status=event['status'])
    for field in ('observation', 'expected', 'review', 'evidence'):
        value = event.get(field)
        if isinstance(value, str) and value:
            step[field] = value[:2000]
    if event.get('effect') in {'matched', 'mismatch', 'unclear'}:
        step['effect'] = event['effect']
    if event.get('target_resolution') in ('unknown', 'confirmed'):
        step['target_resolution'] = event['target_resolution']
    if isinstance(event.get('receipts'), list):
        step['receipts'] = [label[:100] for label in event['receipts'] if isinstance(label, str)]
    if isinstance(event.get('attempts'), list):
        step['attempts'] = [
            dict(reason=a['reason'][:500], elapsed_ms=a['elapsed_ms']) for a in event['attempts']
            if isinstance(a, dict) and isinstance(a.get('reason'), str)
            and type(a.get('elapsed_ms')) is int and a['elapsed_ms'] >= 0
        ]
    return step


def _step_summary(step):
    label = _STEP_LABELS[step['status']]
    if step['action'] == 'observe' and step['status'] == 'reviewing':
        label = '观察中'
    elif step['action'] == 'wait':
        label = {'executing': '等待中', 'executed': '已等待'}.get(step['status'], label)
    return f"第 {step['number']} 步 · {step['title']}（{label}）"


def _public_execution(turn):
    steps = [deepcopy(step) for _, step in sorted(turn['steps'].items())]
    # Preserve the actual dispatch state for late receipts, even after Stop has returned.
    if turn['status'] in _FINAL_STEP:
        for step in steps:
            if step['status'] in _ACTIVE_STEPS:
                step['status'] = _FINAL_STEP[turn['status']]
    return dict(id=turn['id'], goal=turn['title'], status=turn['status'],
                started_at=turn['started_at'], updated_at=turn['updated_at'],
                result='' if turn['status'] in {'running', 'stopping'} else turn['detail'],
                steps=steps)


class ChatError(ValueError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class ChatManager:
    def __init__(self, config_path: Path, *, run=run_configured_chat, text_input=None, prepare_search_replacement=None):
        self._config = config_path
        self._run = run
        self._text_input = text_input
        self._prepare_search_replacement = prepare_search_replacement
        self._lock = Lock()
        self._closed = False
        self._control: ChatControl | None = None
        self._current = dict(id=None, status='idle', serial=None)
        self._seen_ids: set[str] = set()
        self._cancelled_before_start: dict[str, str | None] = {}
        self._messages: deque[dict] = deque(maxlen=256)
        self._turns: deque[dict] = deque(maxlen=self._messages.maxlen)
        self._target = None
        self._revision = time_ns() // 1000

    def _snapshot(self, serial=None, turn=None, history_since=None):
        if self._target and self._target['expires_at'] <= time_ns() // 1_000_000:
            self._target = None
            self._revision += 1
        messages = self._messages
        status, turn_id, target = self._current['status'], self._current['id'], self._target
        scoped = serial is not None or turn is not None
        turns = {row['id']: row for row in self._turns if not scoped or row['serial'] == serial}
        if scoped:
            messages = [row for row in messages if row['turn_id'] in turns]
            if self._current['serial'] != serial:
                turn_id = next(reversed(turns), None)
                status = turns[turn_id]['status'] if turn_id else 'idle'
                target = None
        selected = turns.get(turn if turn is not None else turn_id)
        if turn is not None and turn != turn_id:
            target = None
        snapshot = dict(revision=self._revision, status=status, turn_id=turn_id, target=target,
                        execution=_public_execution(selected) if selected else None,
                        messages=[{'role': row['role'], 'text': row['text']} for row in messages],
                        message_turn_ids=[row['turn_id'] for row in messages])
        if history_since is not None:
            visible = set(snapshot['message_turn_ids'])
            snapshot['executions'] = [
                _public_execution(row) for row in turns.values()
                if turn is None and row is not selected and row['id'] in visible and row['revision'] > history_since
            ]
        return snapshot

    def snapshot(self, serial=None, turn=None, *, history_since=None):
        with self._lock:
            return self._snapshot(serial, turn, history_since)

    def activities(self):
        with self._lock:
            visible = {row['turn_id'] for row in self._messages}
            return [{key: value for key, value in turn.items() if key not in {'steps', 'revision'}}
                    for turn in self._turns if turn['id'] in visible]

    def _touch_turn(self, turn):
        # Late dispatch receipts can update a stopped turn after a new one starts.
        self._revision += 1
        turn['revision'] = self._revision

    def _begin_turn(self, turn_id, text, serial):
        now = time()
        turn = dict(id=turn_id, title=text, serial=serial, started_at=now,
                    updated_at=now, status='running', detail='', steps={})
        self._current = turn
        self._seen_ids.add(turn_id)
        self._target = None
        self._turns.append(turn)
        self._messages.append(dict(role='user', text=text, turn_id=turn_id))
        self._touch_turn(turn)
        return turn

    def _reply(self, text):
        self._messages.append(dict(role='assistant', text=text, turn_id=self._current['id']))
        self._current.update(detail=text, updated_at=time())
        self._touch_turn(self._current)

    def _model_history(self, serial):
        # A long turn can produce many progress messages. Reserve space for
        # its original instruction even when the visible recent tail lacks it.
        turns = [turn for turn in self._turns if serial is None or turn['serial'] == serial]
        visible = {turn['id'] for turn in turns}
        previous_goal = turns[-1]['title'] if turns else ''
        budget = 8000 - len(previous_goal)
        recent = []
        for row in reversed(self._messages):
            if row['turn_id'] not in visible:
                continue
            if len(recent) == 11 or len(row['text']) > budget:
                break
            recent.append({'role': row['role'], 'content': row['text']})
            budget -= len(row['text'])
        if previous_goal and all(row['role'] != 'user' for row in recent):
            recent.append({'role': 'user', 'content': previous_goal})
        recent.reverse()
        return recent

    def start(self, body):
        if (set(body) - {'request_id', 'text', 'expected_serial'}
                or not valid_request_id(body.get('request_id'))):
            raise ChatError(400, '发送消息需要有效的请求标识')
        text = body.get('text')
        if not isinstance(text, str) or not text.strip() or len(text) > 2000:
            raise ChatError(400, '请输入 1 到 2000 个字的消息')
        serial = body.get('expected_serial')
        if 'expected_serial' in body and (not isinstance(serial, str) or not 0 < len(serial.strip()) <= 256):
            raise ChatError(400, '无效的镜像设备标识')
        try:
            text.encode('utf-8')
            if serial:
                serial.encode('utf-8')
        except UnicodeEncodeError:
            raise ChatError(400, '消息或设备标识包含无效字符') from None
        turn_id, text = body['request_id'], text.strip()
        with self._lock:
            if self._closed:
                raise ChatError(503, '面板正在关闭')
            current = self._current
            if turn_id == current['id'] and text == current.get('title') and serial == current['serial']:
                return self._snapshot(serial)
            if turn_id in self._cancelled_before_start:
                owner = self._cancelled_before_start[turn_id]
                if owner is not None and owner != serial:
                    raise ChatError(409, '指令所属设备已变更，请刷新对话')
                if turn_id == current['id']:
                    del self._cancelled_before_start[turn_id]
                    self._begin_turn(turn_id, text, serial)
                    self._finish('stopped', '已停止。')
                return {**self._snapshot(serial), 'cancelled_turn_id': turn_id}
            if turn_id in self._seen_ids:
                raise ChatError(409, '此消息标识已被使用，请刷新对话')
            if self._control is not None:
                raise ChatError(409, '请等当前指令完成或停止后再发送')
            history = self._model_history(serial)
            self._control = ChatControl()
            turn = self._begin_turn(turn_id, text, serial)
            try:
                Thread(target=self._execute, args=(self._control, turn, history), daemon=True).start()
            except RuntimeError:
                self._finish('failed', '无法启动操作，请稍后再试。')
            return self._snapshot(serial)

    def _finish(self, status, reason):
        self._control = None
        self._target = None
        self._current['status'] = status
        self._reply(reason)

    def _execute(self, control, turn, history):
        def on_step(event):
            step = _public_step(event)
            if step is None:
                return
            number = step['number']
            with self._lock:
                if turn['status'] != 'running':
                    # Stop fences fresh work. An input which had already entered
                    # dispatch may still report its receipt to this same turn.
                    previous = turn['steps'].get(number)
                    if (turn['status'] not in {'stopping', 'stopped'}
                            or step['status'] not in {'executed', 'failed'} or previous is None
                            or previous['status'] != 'executing' or previous['action'] != step['action']):
                        return
                turn['steps'][number] = step
                if turn['status'] in {'running', 'stopping'}:
                    turn['updated_at'] = time()
                    if number == max(turn['steps']):
                        turn['detail'] = _step_summary(step)
                self._touch_turn(turn)

        def on_message(message):
            with self._lock:
                if turn['status'] == 'running':
                    self._reply(message)

        def on_target(screen, x, y, bounds=None, *, serial=None):
            if turn['serial'] is not None and serial != turn['serial']:
                return
            target = make_chat_target(screen, x, y, bounds, serial=serial)
            with self._lock:
                if turn['status'] == 'running':
                    self._target = target
                    self._revision += 1

        try:
            options = {'prepare_search_replacement': self._prepare_search_replacement} if self._prepare_search_replacement else {}
            result = self._run(self._config, turn['title'], history, control, on_message,
                               expected_serial=turn['serial'], on_target=on_target, on_step=on_step,
                               text_input=self._text_input, **options)
            status, reason = result['status'], result['reason']
            if status not in _FINAL_STEP or not isinstance(reason, str):
                raise ValueError('Invalid chat result')
        except Exception:
            # Configuration, transport, provider and device exceptions may include private data.
            status, reason = 'failed', '操作未能完成，请检查设备连接和模型配置。'
        with self._lock:
            if turn['status'] == 'running':
                self._finish(status, reason)

    def stop(self, body):
        turn_id = body.get('turn_id')
        pending = body.get('pending', False)
        serial = body.get('expected_serial')
        if (set(body) - {'turn_id', 'pending', 'expected_serial'} or not valid_request_id(turn_id)
                or type(pending) is not bool or ('expected_serial' in body and
                (not isinstance(serial, str) or not 0 < len(serial.strip()) <= 256))):
            raise ChatError(400, '停止操作需要有效的指令标识')
        with self._lock:
            current = self._current
            if turn_id == current['id'] and 'title' in current:
                if serial is not None and serial != current['serial']:
                    raise ChatError(409, '指令所属设备已变更，请刷新对话')
                serial = current['serial']
            if current['id'] != turn_id:
                if not pending:
                    raise ChatError(409, '当前指令已变更，请刷新对话')
                # Browser requests can arrive out of order. Remember this ID
                # before acknowledging Stop, including while another turn runs.
                if turn_id not in self._seen_ids and turn_id not in self._cancelled_before_start:
                    self._cancelled_before_start[turn_id] = serial
                    if self._control is None:
                        self._current = dict(id=turn_id, status='stopped', serial=serial)
                        self._target = None
                        self._revision += 1
                return {**self._snapshot(serial), 'cancelled_turn_id': turn_id}
            control = self._control
            if control is None:
                return self._snapshot(serial)
            if current['status'] != 'stopping':
                control.request_stop()
                current.update(status='stopping', updated_at=time())
                self._target = None
                self._touch_turn(current)
        # The input gate can wait for an already dispatched action. Keep the
        # dashboard lock free so snapshots and worker callbacks still make progress.
        control.stop()
        with self._lock:
            if self._control is control:
                self._finish('stopped', '已停止。')
            return self._snapshot(serial)

    def shutdown(self):
        with self._lock:
            self._closed = True
            turn_id = self._current['id'] if self._control is not None else None
        if turn_id:
            self.stop({'turn_id': turn_id})
