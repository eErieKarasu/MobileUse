import test from 'node:test';
import assert from 'node:assert/strict';
import { resumeGame, taskScope, workspaceView } from '../src/workspace/workspaceRoute.ts';

test('the initial visit opens home while explicit game links remain game routes', () => {
  assert.equal(workspaceView(''), 'home');
  assert.equal(workspaceView('?'), 'home');
  for (const key of ['app', 'run', 'task', 'launch']) assert.equal(workspaceView('?' + key + '=a'), null);
  assert.equal(workspaceView('legacy-id'), null);
});

test('activity review links survive reload and take precedence over underlying game state', () => {
  assert.equal(workspaceView('?view=chat&turn=abc'), 'chat');
  assert.equal(workspaceView('?app=game&launch=id&view=mirror'), 'mirror');
  assert.equal(workspaceView('?app=game&run=recorded-id'), null);
  assert.equal(taskScope('?app=game&run=recorded-id&view=home'), '?app=game&run=recorded-id');
});

test('returning to the game from home or a chat review keeps an explicit game route', () => {
  assert.equal(resumeGame('', 'game'), '?app=game');
  assert.equal(resumeGame('?view=chat&turn=id', 'game'), '?app=game');
  assert.equal(resumeGame('?app=game&launch=id&view=home', 'game'), '?app=game&launch=id');
});
