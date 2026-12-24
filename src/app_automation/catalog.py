"""Read configured application tasks and validate their runtime bindings."""
from pathlib import Path

import yaml

from app_automation.apps import registered_app, registered_projection
from app_automation.config import TASK_GOALS, load_game
from core.paths import PROJECT_ROOT
from tasks.skills import prepare_tasks, resolve_task_skill


def requested_task_ids(request):
    """Return runtime task IDs in the original launch order for journal correlation."""
    if 'tasks' not in request:
        return [request['task_id']]
    app = registered_app(request['game_id'])
    mapping = app.SELECTION_TASK_IDS if app else {}
    return [mapping.get(key, key) for key in request['tasks']]


def _game_bindings(root: Path, game_id: str, *, selectable_only=False) -> list[dict]:
    if registered_projection(game_id) is not None:
        return []
    game = load_game(root / 'apps', game_id)
    if game.game.package == 'com.example.replace_me':
        return []
    app = registered_app(game_id)
    shared = {'game_id': game_id, 'game_name': game.game.name}
    result = []
    if task := game.autonomous:
        skill = resolve_task_skill(root, game_id, game.game.package, task)
        if skill.mode != 'autonomous':
            raise ValueError('Autonomous entry requires an autonomous task configuration')
        if app:
            result.extend({**shared, **binding} for binding in app.autonomous_bindings(task, skill, root))
    for task in game.tasks:
        # Explicit-only tasks are selectable even though the default CLI run omits them.
        (task, skill), = prepare_tasks(game, game_id, task.id, root)
        goal = task.goal or TASK_GOALS.get(task.id, '')
        binding = {**shared, 'task_id': task.id, 'kind': 'task', 'goals': [goal],
                   'title': next(iter(skill.aliases), task.id)}
        if app and (selection := app.configure_task(task, skill, root)):
            binding['selection_id'] = selection
        result.append(binding)
    if selectable_only and app:
        by_key = {item['selection_id']: item for item in result if 'selection_id' in item}
        return [by_key[key] for key in app.SELECTION_TASK_IDS if key in by_key]
    return result


def task_bindings(root: Path = PROJECT_ROOT, *, selectable_only=False) -> list[dict]:
    bindings = []
    for config in sorted((root / 'apps').glob('*/app.yaml')):
        game_id = config.parent.name
        try:
            bindings.extend(_game_bindings(root, game_id, selectable_only=selectable_only))
        except (ValueError, OSError, yaml.YAMLError):
            bindings.append({'game_id': game_id, 'game_name': game_id, 'task_id': '', 'kind': 'unavailable',
                             'goals': [], 'title': '任务配置待检查'})
    return bindings
