"""Trusted application registrations. Configuration only selects an application ID."""


def registered_projection(game_id):
    if game_id == 'sichuan_mahjong':
        from .sichuan_mahjong import registration
        return registration
    return None


def registered_app(game_id):
    if game_id == 'browndust2':
        from .browndust2 import registration
        return registration
    return None
