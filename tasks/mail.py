"""Compatibility import. BrownDust2 behavior lives in its game adapter."""
from app_automation.apps.browndust2.mail import MailWorkflow
from tasks.workflow import ActionEffect, WorkflowViolation

__all__ = ["MailWorkflow", "ActionEffect", "WorkflowViolation"]
