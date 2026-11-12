"""Generic goal contracts. Game request adapters live under games/<app>/."""
from core.contracts import TaskContract, GoalDecision, GoalGuard
from core.planning import Subgoal, PlanProposal, EffectAssessment
from runtime.session import GoalSession, SessionViolation
