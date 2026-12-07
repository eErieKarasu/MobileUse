"""Compatibility import for app_automation.apps.browndust2.mail_lobby."""
import sys
from app_automation.apps.browndust2 import mail_lobby

sys.modules[__name__] = mail_lobby
