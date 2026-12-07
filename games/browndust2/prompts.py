"""Compatibility import for app_automation.apps.browndust2.prompts."""
import sys
from app_automation.apps.browndust2 import prompts

sys.modules[__name__] = prompts
