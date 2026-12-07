"""Selectable BrownDust2 tasks, workflow validation and free-draw CLI arguments."""
STARTUP_SELECTION = 'start_game'
# These selection IDs also appear in saved launch receipts.
SELECTION_TASK_IDS = {
    STARTUP_SELECTION: 'start_game',
    'mail_reward': 'mail_reward',
    'daily_free_draw': 'autonomous_request',
}


def autonomous_bindings(task, skill, root):
    if not skill.workflow or skill.workflow.id != 'browndust2-free-draw-v1':
        return []
    from .autonomy import AutonomousRequest
    from tasks.skills import prepare_workflow_factories
    # Validate the registered workflow identity without creating its OCR observer.
    prepare_workflow_factories([(task, skill)], root)
    budgets = [item.maximum for item in skill.capability_limits if item.capability == 'free_gacha']
    if 'free_gacha' not in skill.allowed_capabilities or len(budgets) != 1:
        raise ValueError('Invalid free draw budget')
    bindings = []
    seen = set()
    for kind, parameter in (('batch', 'batch_goals'), ('single', 'goals')):
        goals = skill.workflow.parameters.get(parameter, [])
        if not isinstance(goals, list) or (kind == 'single' and not goals):
            raise ValueError('Invalid free draw goal list')
        for goal in goals:
            if not isinstance(goal, str) or goal != goal.strip() or goal in seen:
                raise ValueError('Invalid free draw goal alias')
            AutonomousRequest(goal=goal, allow_free_gacha=True, max_free_draws=budgets[0])
            seen.add(goal)
        if goals:
            binding = dict(task_id=task.id, kind=kind, goals=goals, max_draws=budgets[0])
            if kind == 'batch' and task.id == SELECTION_TASK_IDS['daily_free_draw']:
                binding['selection_id'] = 'daily_free_draw'
            bindings.append(binding)
    return bindings


def configure_task(task, skill, root):
    from tasks.skills import prepare_workflow_factories
    if task.id == SELECTION_TASK_IDS[STARTUP_SELECTION]:
        if skill.mode != 'startup' or not skill.workflow or skill.workflow.id != 'browndust2-start-game-v1':
            raise ValueError('Start game requires its matching local workflow')
        selection = STARTUP_SELECTION
    elif task.id == SELECTION_TASK_IDS['mail_reward']:
        if skill.mode != 'task':
            raise ValueError('Mail collection requires its bound task skill')
        selection = 'mail_reward'
    else:
        return None
    prepare_workflow_factories([(task, skill)], root)
    return selection


def validate_goal_options(payload):
    if payload.get('kind') not in ('single', 'batch'):
        raise ValueError('请选择已配置的任务')
    maximum = payload.get('max_draws')
    if type(maximum) is not int or maximum < 1:
        raise ValueError('免费抽取上限必须为正整数')
    return {'max_draws'}


def goal_arguments(binding, payload=None, *, followup=False):
    maximum = binding['max_draws'] if payload is None else payload['max_draws']
    if maximum > binding['max_draws']:
        raise ValueError(f"当前技能最多允许 {binding['max_draws']} 次免费抽取")
    return ['--then-goal' if followup else '--goal', binding['goals'][0],
            '--allow-free-gacha', '--max-free-draws', str(maximum)]
