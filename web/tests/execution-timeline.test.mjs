import assert from 'node:assert/strict';
import test from 'node:test';
import { showResult, timelineRows } from '../src/phone-agent/executionTimeline.ts';

const goal = '打开小红书，搜索 Dazz 拍雪';
const search = { number: 3, action: 'search', title: '搜索关键词', query_span: [9, 16], status: 'verifying' };
const typed = { ...search, receipts: ['全选并粘贴搜索词'] };
const submitted = { ...typed, search_input: 'typed', receipts: [...typed.receipts, '点击搜索按钮'] };
const completed = { ...submitted, status: 'verified', preview: { key: 'result', point: null } };
const rows = (step, status = 'running') => timelineRows({ goal, status, steps: [step] });

test('search renders actual operations and the verified frame after a tap', () => {
  const steps = [
    { number: 1, action: 'launch_app', title: '打开小红书', status: 'verified' },
    { number: 2, action: 'tap', title: '点击 · 顶部搜索栏', status: 'executed', effect: 'matched', preview: { key: 'tap' } },
    { ...completed, receipt_previews: { 1: { key: 'submit' } } },
  ];
  const execution = { goal, steps, status: 'completed', result: '已完成搜索并显示结果页。' };
  const items = timelineRows(execution);
  assert.deepEqual(items.map(item => item.title), ['打开小红书', '点击顶部搜索栏', '输入「Dazz 拍雪」', '点击搜索', '已确认搜索结果页']);
  assert.deepEqual(items.map(item => item.preview?.key), [undefined, 'tap', undefined, 'submit', 'result']);
  assert.equal(showResult(execution), true);
  assert.equal(showResult({ ...execution, result: '找到了三条笔记。' }), true);
  assert.equal(rows({ ...completed, evidence: '已在目标应用确认原词和空结果页。' }, 'completed').at(-1).title, '搜索结果为空');
});

test('a send receipt alone does not prove readback, submission or visible results', () => {
  assert.deepEqual(rows(typed).map(item => item.status), ['executed', 'verifying']);
  assert.equal(rows(typed).at(-1).title, '正在核对搜索词…');
  assert.equal(rows({ ...typed, search_input: 'typed' }).at(-1).title, '正在提交搜索…');
  assert.deepEqual(rows(submitted).map(item => item.status), ['verified', 'executed', 'verifying']);
  assert.equal(rows(submitted).at(-1).title, '正在等待搜索结果…');
  for (const step of [typed, submitted]) {
    const stopped = rows({ ...step, status: 'unverified' }, 'stopped');
    assert.equal(stopped.at(-1).status, 'unverified');
    assert.equal(stopped.some(item => item.title.includes('已确认搜索结果')), false);
    assert.equal(stopped.some(item => item.title === '点击搜索'), step === submitted);
  }
  assert.equal(rows({ ...submitted, status: 'interrupted' }, 'stopped').at(-1).status, 'interrupted');
});

test('an existing query is not reported as typed and keyboard submission is distinct', () => {
  const existing = { ...completed, receipts: ['聚焦搜索框', '使用键盘搜索'], search_input: 'existing' };
  assert.deepEqual(rows(existing).map(item => item.title), [
    '聚焦搜索框', '核对已有搜索词「Dazz 拍雪」', '用键盘提交搜索', '已确认搜索结果页',
  ]);
  const legacy = { ...completed, receipts: [], query_span: undefined, search_input: undefined };
  assert.deepEqual(rows(legacy).map(item => item.title), ['已确认搜索结果页']);
});

test('only user text supplies the displayed query, with Unicode offsets', () => {
  const [first] = timelineRows({ goal: '搜索🌨️ 雪，然后返回', status: 'running',
    steps: [{ ...typed, query_span: [2, 6], observation: '私密文字' }] });
  assert.equal(first.title, '输入「🌨️ 雪」');
  assert.equal(rows({ ...typed, query_span: undefined, observation: '私密文字' })[0].title, '输入搜索词');
});

test('the interruption reason appears once, even if the last evidence is a receipt', () => {
  const stopped = { goal, status: 'stopped', result: '只看到搜索建议。', steps: [
    { ...submitted, status: 'unverified', evidence: '设备已接收操作。' },
  ] };
  assert.equal(timelineRows(stopped).at(-1).evidence, undefined);
  const before = rows({ ...typed, search_input: 'typed', status: 'unverified', evidence: '设备已接收操作。' }, 'stopped');
  assert.equal(before.at(-1).title, '提交搜索');
  assert.equal(before.at(-1).evidence, undefined);
  assert.equal(showResult(stopped), true);
  assert.equal(showResult({ ...stopped, steps: [] }), true);
});

test('a pending tap stays distinct from its effect until a real update arrives', () => {
  const tap = { action: 'tap', title: '点击 · 设置', status: 'executed' };
  assert.deepEqual(rows(tap).map(row => row.status), ['executed', 'verifying']);
  assert.equal(rows(tap, 'stopped').length, 1);
  assert.equal(rows({ ...tap, effect: 'matched' }).length, 1);
});

test('four search operations own their evidence, diagnostics and non-overlapping elapsed times', () => {
  const steps = [
    { number: 1, action: 'tap', title: '点击 · 顶部右侧搜索栏', status: 'executed', effect: 'matched', evidence: '已进入搜索编辑页。' },
    { ...completed, number: 2, query_span: [2, 6], operation: '点击搜索按钮',
      attempts: [{ reason: '焦点已确认', elapsed_ms: 6870, slot: 'input' }],
      evidence: '搜索词「…」的结果列表已出现。其他信息「…」。' },
  ];
  const phases = [
    [1, 'main', '任务准备', 0], [1, 'main', '观察与定位', 500],
    [2, 'input', '定位与确认搜索框', 30000], [2, 'input', '读回核对', 37000],
    [2, 'submit', '提交搜索', 40000], [2, 'result', '等待结果与系统核验', 42000],
    [2, 'result', '视觉核验结果页', 45000],
  ].map(([number, slot, label, at_ms]) => ({ number, slot, label, at_ms }));
  const execution = { steps, goal: '搜索皮衣穿搭', status: 'completed', phases, elapsed_ms: 76000 };
  const items = timelineRows(execution);
  assert.deepEqual(items.map(row => row.title), ['点击顶部右侧搜索栏', '输入「皮衣穿搭」', '点击搜索', '已确认搜索结果页']);
  assert.deepEqual(items.map(row => row.elapsedMs), [30000, 10000, 2000, 34000]);
  assert.equal(items.reduce((total, row) => total + row.elapsedMs, 0), 76000);
  assert.equal(items[3].breakdown['视觉核验结果页'], 31000);
  assert.equal(items[0].evidence, '已进入搜索编辑页。');
  assert.match(items[1].evidence, /读回「皮衣穿搭」/);
  assert.equal(items[1].attempts.length, 1);
  assert.equal(items[2].observation, undefined);
  assert.equal(items[3].attempts, undefined);
  assert.equal(items[3].evidence, '搜索词「皮衣穿搭」的结果列表已出现。其他信息「…」。');
  assert.equal(timelineRows({ ...execution, phases: undefined })[0].elapsedMs, undefined);
  const running = { ...execution, status: 'running', started_at: 100, elapsed_ms: null,
    steps: [steps[0], { ...steps[1], status: 'verifying', result_source: 'visual' }] };
  const live = timelineRows(running, 155000);
  assert.equal(live.at(-1).elapsedMs, 13000);
  assert.equal(live.at(-1).title, '正在核对结果页画面…');
});

test('every terminal reply is visible after the steps and never appears during dispatch', () => {
  for (const status of ['completed', 'failed', 'stopped', 'running', 'stopping']) {
    const execution = { status, result: '你想打开哪一个？', steps: [{ action: 'ask', status: 'interrupted' }] };
    assert.equal(showResult(execution), !['running', 'stopping'].includes(status));
    assert.equal(showResult({ ...execution, result: '' }), false);
  }
});
