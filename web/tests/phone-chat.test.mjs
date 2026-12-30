import assert from 'node:assert/strict';
import test from 'node:test';
import { acceptChatSnapshot, chatStopRequest, chatTurns, goalVerification } from '../src/phone-agent/phoneChatState.ts';

const idle = { revision: 1, turn_id: null, status: 'idle', messages: [] };
const pending = { pendingId: 'new-turn', snapshot: idle };

test('System navigation verification stays in its action row and only a verified goal counts as completed', () => {
  function verification(status, action, stepStatus) {
    return goalVerification({ status, steps: [{ action, status: stepStatus }] });
  }
  for (const status of ['reviewing', 'executing', 'executed', 'verifying', 'verified']) {
    assert.equal(verification('running', 'home', status), null);
    assert.equal(verification('running', 'recents', status), null);
    assert.equal(verification('running', 'search', status), null);
  }
  assert.equal(verification('completed', 'home', 'verified'), 'verified');
  assert.equal(verification('completed', 'home', 'executed'), null);
  assert.equal(verification('stopped', 'home', 'unverified'), null);
  assert.equal(verification('completed', 'finish', 'verified'), 'verified');
  assert.equal(verification('running', 'finish', 'skipped'), 'pending');
  assert.equal(verification('running', 'tap', 'executed'), 'pending');
  assert.equal(verification('completed', 'tap', 'executed'), null);
});

test('launch shows loading and verification on one row and compound tasks track the latest step', () => {
  const launch = { action: 'launch_app', status: 'verifying' };
  const verified = { ...launch, status: 'verified' };
  for (const status of ['executing', 'executed', 'verifying', 'verified']) {
    assert.equal(goalVerification({ status: 'running', steps: [{ ...launch, status }] }), null);
  }
  assert.equal(goalVerification({ status: 'completed', steps: [verified] }), 'verified');
  assert.equal(goalVerification({ status: 'completed', steps: [launch] }), null);
  assert.equal(goalVerification({ status: 'stopped', steps: [{ ...launch, status: 'unverified' }] }), null);

  const tap = { action: 'tap', status: 'executed' };
  assert.equal(goalVerification({ status: 'running', steps: [verified, tap] }), 'pending');
  assert.equal(goalVerification({ status: 'completed', steps: [verified, tap] }), null);
  const finish = { action: 'finish', status: 'verified' };
  assert.equal(goalVerification({ status: 'completed', steps: [tap, finish] }), 'verified');
  const verifyingIcon = { action: 'tap', status: 'verifying' };
  assert.equal(goalVerification({ status: 'running', steps: [verifyingIcon] }), null);
  const verifiedIcon = { action: 'tap', status: 'verified', effect: 'matched' };
  assert.equal(goalVerification({ status: 'completed', steps: [verifiedIcon] }), 'verified');
  assert.equal(goalVerification({ status: 'completed', steps: [{ ...tap, effect: 'matched' }] }), null);
});

test('screen verification can finish an input on its original row without completing a running turn', () => {
  for (const action of ['text', 'swipe', 'back']) {
    const receipt = { action, status: 'executed', effect: 'matched' };
    assert.equal(goalVerification({ status: 'running', steps: [receipt] }), 'pending');
    assert.equal(goalVerification({ status: 'completed', steps: [receipt] }), null);
    assert.equal(goalVerification({ status: 'running', steps: [{ action, status: 'verifying' }] }), null);
    const verified = { ...receipt, status: 'verified' };
    assert.equal(goalVerification({ status: 'running', steps: [verified] }), null);
    assert.equal(goalVerification({ status: 'stopped', steps: [verified] }), null);
    assert.equal(goalVerification({ status: 'completed', steps: [verified] }), 'verified');
  }
});

test('a pending send can stop before its receipt or after reloading the tab', () => {
  const cancel = { turn_id: 'new-turn', pending: true };
  assert.deepEqual(chatStopRequest(pending), cancel);
  assert.deepEqual(chatStopRequest({ ...pending, snapshot: null }), cancel);
  const running = { ...idle, revision: 2, turn_id: 'new-turn', status: 'running' };
  const observed = acceptChatSnapshot(pending, running);
  assert.equal(observed.pendingId, null);
  assert.deepEqual(chatStopRequest(observed), { turn_id: 'new-turn' });
  const stopped = { ...running, revision: 3, status: 'stopped' };
  const cancelled = acceptChatSnapshot(pending, stopped);
  assert.equal(chatStopRequest(cancelled), null);
  assert.equal(acceptChatSnapshot(cancelled, running), cancelled);
});

test('stopping an unacknowledged message uses its id even if another turn is active', () => {
  const other = { ...idle, revision: 2, turn_id: 'other', status: 'running' };
  const waiting = acceptChatSnapshot(pending, other);
  assert.deepEqual(chatStopRequest(waiting), { turn_id: 'new-turn', pending: true });
  const cancelled = acceptChatSnapshot(waiting, { ...other, cancelled_turn_id: 'new-turn' });
  assert.equal(cancelled.pendingId, null);
  assert.equal(cancelled.snapshot, other);
  const next = { ...cancelled, pendingId: 'subsequent' };
  assert.equal(acceptChatSnapshot(next, { ...other, cancelled_turn_id: 'new-turn' }), next);
});

test('a turn review can only stop its own live task', () => {
  const state = { pendingId: null, snapshot: { ...idle, turn_id: 'live', status: 'running' } };
  assert.equal(chatStopRequest(state, 'old'), null);
  assert.deepEqual(chatStopRequest(state, 'live'), { turn_id: 'live' });
  assert.equal(chatStopRequest({ ...state, pendingId: 'pending' }, 'old'), null);
  assert.equal(chatStopRequest({ ...state, pendingId: 'pending' }, 'live'), null);
  assert.deepEqual(chatStopRequest({ ...state, pendingId: 'pending' }), { turn_id: 'pending', pending: true });
});

test('each instruction keeps its own card through a POST, history poll and delayed step receipt', () => {
  const first = { id: 'first', goal: '打开设置', status: 'stopped', started_at: 20, updated_at: 22,
    steps: [{ number: 1, action: 'tap', title: '打开设置', status: 'interrupted' }], result: '已停止。' };
  const second = { id: 'second', goal: first.goal, status: 'running', started_at: 23, updated_at: 23,
    steps: [], result: '' };
  const previous = { revision: 2, turn_id: first.id, execution: first, status: first.status, executions: [],
    message_turn_ids: [first.id, first.id, first.id], messages: [
      { role: 'user', text: first.goal }, { role: 'assistant', text: '正在打开设置。' },
      { role: 'assistant', text: first.result }] };
  const running = { revision: 3, turn_id: second.id, execution: second, status: second.status,
    message_turn_ids: [...previous.message_turn_ids, second.id],
    messages: [...previous.messages, { role: 'user', text: second.goal }] };
  let state = acceptChatSnapshot({ snapshot: previous, pendingId: second.id }, running);
  assert.equal(state.pendingId, null);
  const firstTurn = { id: first.id, goal: first.goal, replies: ['正在打开设置。'], execution: first };
  const secondTurn = { id: second.id, goal: second.goal, replies: [], execution: second };
  assert.deepEqual(chatTurns(state.snapshot, null), [firstTurn, secondTurn]);

  const reloaded = acceptChatSnapshot({ snapshot: null, pendingId: null }, { ...running, executions: [first] });
  assert.deepEqual(chatTurns(reloaded.snapshot, first.id), [firstTurn]);

  const updated = { ...first, steps: [{ ...first.steps[0], status: 'executed' }] };
  state = acceptChatSnapshot(state, { ...running, executions: [updated] });
  assert.deepEqual(chatTurns(state.snapshot, null), [{ ...firstTurn, execution: updated }, secondTurn]);
  assert.equal(acceptChatSnapshot(state, previous), state);
  const pruned = acceptChatSnapshot(state, { ...running, revision: 4, executions: [],
    messages: running.messages.slice(-1), message_turn_ids: [second.id] });
  assert.deepEqual(pruned.snapshot.executions, []);
  assert.deepEqual(chatTurns(pruned.snapshot, null), [secondTurn]);
});

test('message-only history keeps original replies without inferring execution steps', () => {
  const snapshot = { ...idle, message_turn_ids: ['a', 'a', 'b', 'b'], messages: [
    { role: 'user', text: '打开小红书' }, { role: 'assistant', text: '看到图标。' },
    { role: 'user', text: '返回桌面' }, { role: 'assistant', text: '无法确认。' }] };
  assert.deepEqual(chatTurns(snapshot, 'b'), [
    { id: 'b', goal: '返回桌面', replies: ['无法确认。'], execution: null }]);
  assert.deepEqual(chatTurns(snapshot, null).map(row => row.id), ['a', 'b']);
});

test('Live counters follow the correct turn across polling, stop, and a new standard task', () => {
  const active = {
    revision: 2, status: 'running', turn_id: 'live',
    messages: [{ role: 'user', text: '向下浏览' }], message_turn_ids: ['live'],
    execution: { id: 'live', goal: '向下浏览', steps: [], status: 'running', live: { frames: 2, transport: 'realtime', decisions: 1 } },
  };
  let state = acceptChatSnapshot({ pendingId: 'live', snapshot: null }, active);
  assert.equal(state.pendingId, null);
  assert.deepEqual(chatStopRequest(state), { turn_id: 'live' });
  state = acceptChatSnapshot(state, {
    ...active, revision: 4, status: 'stopped',
    execution: { ...active.execution, status: 'stopped', live: { frames: 4, transport: 'realtime', decisions: 3 } },
  });
  state = acceptChatSnapshot(state, active);
  assert.equal(chatStopRequest(state), null);
  state = acceptChatSnapshot(state, {
    revision: 5, status: 'running', turn_id: 'plain',
    messages: [...active.messages, { role: 'user', text: '返回' }], message_turn_ids: ['live', 'plain'],
    execution: { id: 'plain', goal: '返回', steps: [], status: 'running' },
  });
  const [first, second] = chatTurns(state.snapshot, null);
  assert.deepEqual(first.execution.live, { frames: 4, transport: 'realtime', decisions: 3 });
  assert.equal(second.execution.live, undefined);
  assert.equal(chatStopRequest(state, 'live'), null);
});
