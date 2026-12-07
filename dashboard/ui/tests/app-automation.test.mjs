import assert from 'node:assert/strict';
import test from 'node:test';
import { buildCatalog } from '../src/automation/catalog.ts';
import { getProgress } from '../src/automation/progress.ts';

test('applications can reuse task identifiers without inheriting Brown Dust 2 presentation', () => {
  const binding = { task_id: 'start', kind: 'task', selection_id: 'start_game',
    goals: ['打开阅读首页'], title: '开始阅读' };
  const [game, reader] = buildCatalog([
    { ...binding, game_id: 'browndust2', game_name: 'Brown Dust 2' },
    { ...binding, game_id: 'reader', game_name: '阅读' },
  ]);
  assert.equal(game.tasks[0].title, '开始游戏');
  assert.equal(reader.name, '阅读');
  assert.equal(reader.tasks[0].title, '开始阅读');
  assert.equal(reader.tasks[0].description, '打开阅读首页');

  const stages = Object.fromEntries(['game', 'gacha', 'costume', 'equipment', 'summary']
    .map(id => [id, { verified: id === 'game', detail: '', step: null }]));
  const run = { game: 'browndust2', status: 'running', events: [], steps: [], subgoals: [],
    batch_progress: { stages, active: 'gacha' } };
  const batch = getProgress(run);
  assert.equal(batch.mode, 'stages');
  assert.equal(batch.current.title, '定位抽抽乐页面');
  assert.equal(getProgress({ ...run, game: 'reader' }).mode, 'steps');
});
