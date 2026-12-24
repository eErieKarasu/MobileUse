"""Trusted workflows, observers, task choices and capabilities for BrownDust 2."""
from .batch_stages import batch_stages
from .catalog import (SELECTION_TASK_IDS, STARTUP_SELECTION, autonomous_bindings, configure_task,
                      goal_arguments, validate_goal_options)


def create_adapter(request=None, *, allow_natural_stamina=False):
    from .profile import create_adapter as create_browndust_adapter
    return create_browndust_adapter(request, allow_natural_stamina=allow_natural_stamina)


def request_for_goal(goal, *, allow_free_gacha=False, max_free_draws=1):
    from .autonomy import AutonomousRequest
    return AutonomousRequest(goal=goal, allow_free_gacha=allow_free_gacha, max_free_draws=max_free_draws)


def register_workflows(registry):
    from .gacha import build_free_draw_workflow, build_gacha_observer
    from .mail import build_mail_workflow
    from .mail_facts import build_semantic_mail_workflow
    from .mail_lobby import build_mail_observer
    from .start_game import build_start_game, build_startup_observer

    game, package = 'browndust2', 'com.neowizgames.game.browndust2'
    mail = {(game, package, 'mail_reward')}
    registry.register_workflow('browndust2-mail-v1', mail, build_mail_workflow)
    registry.register_workflow('browndust2-mail-facts-v1', mail, build_semantic_mail_workflow)
    registry.register_workflow('browndust2-start-game-v1', {(game, package, 'start_game')}, build_start_game)
    registry.register_workflow('browndust2-free-draw-v1', {(game, package, 'autonomous_request')}, build_free_draw_workflow)
    registry.register_observer('browndust2-mail-pages-v1', build_mail_observer)
    registry.register_observer('browndust2-gacha-ocr-v1', build_gacha_observer)
    registry.register_observer('browndust2-startup-ocr-v1', build_startup_observer)
