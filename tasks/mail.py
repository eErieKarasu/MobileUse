"""Compatibility import. BrownDust2 behavior lives in its game adapter."""
from games.browndust2.mail import MailWorkflow
from tasks.workflow import ActionEffect, WorkflowViolation

__all__ = ["MailWorkflow", "ActionEffect", "WorkflowViolation"]
