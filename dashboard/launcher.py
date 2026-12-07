"""Compatibility import for app_automation.launcher."""
import sys
from app_automation import launcher
from app_automation.apps.browndust2.catalog import SELECTION_TASK_IDS

# Older launcher clients read this mapping from the dashboard module.
launcher.SELECTION_TASK_IDS = SELECTION_TASK_IDS
sys.modules[__name__] = launcher
