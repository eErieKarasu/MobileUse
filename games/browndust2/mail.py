"""Compatibility import for app_automation.apps.browndust2.mail."""
import sys
from app_automation.apps.browndust2 import mail

sys.modules[__name__] = mail
