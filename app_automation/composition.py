"""Compose application automation with the registered app for the requested game."""
from app_automation.apps import registered_app


def application_adapter(game_id, request=None, *, allow_natural_stamina=False):
    app = registered_app(game_id)
    if app:
        return app.create_adapter(request, allow_natural_stamina=allow_natural_stamina)
    from runtime.application import generic_adapter
    return generic_adapter(request)


def request_for_goal(game_id, goal, *, allow_free_gacha=False, max_free_draws=1):
    """Legacy CLI switches are decoded at the application boundary."""
    app = registered_app(game_id)
    if app:
        return app.request_for_goal(goal, allow_free_gacha=allow_free_gacha, max_free_draws=max_free_draws)
    if allow_free_gacha or max_free_draws != 1:
        raise ValueError('The selected application does not provide this capability')
    from core.contracts import TaskContract
    return TaskContract(goal=goal)


def runtime_registry(vision_model=None, *, model_factory=None):
    from runtime.providers import register_observers
    from tasks.registry import RuntimeRegistry

    def workflows_for(game_id):
        app = registered_app(game_id)
        return app.register_workflows if app else None

    return register_observers(RuntimeRegistry(workflows_for=workflows_for), vision_model, model_factory=model_factory)
