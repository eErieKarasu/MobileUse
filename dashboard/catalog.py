"""Compatibility import for app_automation.catalog."""
import sys
from app_automation import catalog
from app_automation.apps.browndust2.catalog import SELECTION_TASK_IDS

catalog.SELECTION_TASK_IDS = SELECTION_TASK_IDS
sys.modules[__name__] = catalog
