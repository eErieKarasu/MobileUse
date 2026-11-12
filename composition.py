"""The sole application composition point. Generic layers never import games."""
def application_adapter(game_id, request=None, *, allow_natural_stamina=False):
    if game_id == 'browndust2':
        from games.browndust2.profile import create_adapter
        return create_adapter(request, allow_natural_stamina=allow_natural_stamina)
    from runtime.application import generic_adapter
    return generic_adapter(request)


def request_for_goal(game_id, goal, *, allow_free_gacha=False, max_free_draws=1):
    """Legacy CLI switches are decoded at the application boundary."""
    if game_id == 'browndust2':
        from games.browndust2.autonomy import AutonomousRequest
        return AutonomousRequest(goal=goal, allow_free_gacha=allow_free_gacha, max_free_draws=max_free_draws)
    if allow_free_gacha or max_free_draws != 1:
        raise ValueError('This capability switch belongs to the BrownDust2 adapter')
    from core.contracts import TaskContract
    return TaskContract(goal=goal)


def runtime_registry(vision_model=None, *, model_factory=None):
    from tasks.registry import RuntimeRegistry
    from runtime.providers import register_observers
    registered = register_observers(RuntimeRegistry(), vision_model, model_factory=model_factory)
    from games.browndust2.mail import build_mail_workflow
    from games.browndust2.mail_facts import build_semantic_mail_workflow
    from games.browndust2.gacha import build_free_draw_workflow, build_gacha_observer
    identity = {('browndust2', 'com.neowizgames.game.browndust2', 'mail_reward')}
    registered.register_workflow('browndust2-mail-v1', identity, build_mail_workflow)
    registered.register_workflow('browndust2-mail-facts-v1', identity, build_semantic_mail_workflow)
    registered.register_observer('browndust2-gacha-ocr-v1', build_gacha_observer)
    registered.register_workflow('browndust2-free-draw-v1',
        {('browndust2', 'com.neowizgames.game.browndust2', 'autonomous_request')}, build_free_draw_workflow)
    return registered
