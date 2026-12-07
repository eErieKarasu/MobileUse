"""Compatibility import for app_automation.apps.browndust2.start_game_lobby."""
import sys
from app_automation.apps.browndust2 import start_game_lobby

sys.modules[__name__] = start_game_lobby
