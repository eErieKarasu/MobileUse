import { appPresentations } from './apps/index.ts';
import type { RunSummary } from './types';

export type TaskBinding = {
  game_id: string;
  game_name: string;
  task_id: string;
  selection_id?: string;
  kind: 'batch' | 'single' | 'task' | 'unavailable';
  goals: string[];
  max_draws?: number;
  title?: string;
};

export type CatalogTask = {
  key: string;
  taskId: string;
  title: string;
  description: string;
  binding: TaskBinding;
};

export type CatalogGame = { id: string; name: string; tasks: CatalogTask[] };

export function gameDisplayName(gameId: string, name = gameId) {
  return appPresentations.get(gameId)?.name ?? name;
}

// Keep unselected and newly discovered tasks in their slots when restoring a partial launch order.
export function inTaskOrder(tasks: CatalogTask[], order?: string[]) {
  if (!order) return tasks;
  const byKey = new Map(tasks.map(task => [task.key, task]));
  const ordered = order.flatMap(key => byKey.get(key) ?? []);
  const included = new Set(ordered);
  let index = 0;
  return tasks.map(task => included.has(task) ? ordered[index++] : task);
}

export function taskKeyForRun(run: RunSummary, bindings: TaskBinding[] = []) {
  const goal = (run.goal || '').trim();
  const match = bindings.find(binding => binding.game_id === run.game && binding.task_id === run.task_id
    && (binding.kind === 'task' || binding.goals.some(alias => alias.trim() === goal)));
  return match?.selection_id;
}

export function buildCatalog(bindings: TaskBinding[]): CatalogGame[] {
  const games = new Map<string, CatalogGame>();
  for (const binding of bindings) {
    if (!binding.selection_id && binding.kind !== 'unavailable') continue;
    const taskCopy = binding.selection_id ? appPresentations.get(binding.game_id)?.tasks?.get(binding.selection_id) : null;
    const title = taskCopy?.title || binding.title || binding.task_id;
    const description = taskCopy?.description || (binding.kind === 'unavailable'
      ? '无法读取或验证此游戏的任务绑定。请检查游戏配置和对应的运行时技能。' : binding.goals[0] || '');
    let game = games.get(binding.game_id);
    if (!game) {
      const name = gameDisplayName(binding.game_id, binding.game_name);
      game = { id: binding.game_id, name, tasks: [] };
      games.set(game.id, game);
    }
    game.tasks.push({ key: binding.selection_id ?? '', taskId: binding.task_id, title, description, binding });
  }
  return [...games.values()];
}

