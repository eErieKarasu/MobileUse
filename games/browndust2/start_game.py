"""Compatibility import for app_automation.apps.browndust2.start_game."""
import sys
from app_automation.apps.browndust2 import start_game

sys.modules[__name__] = start_game
