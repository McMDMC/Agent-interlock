"""agent-interlock: a safety interlock for AI agent tool calls."""

from ._version import __version__
from .audit import AuditLog, verify
from .decision import Approval, Decision, ToolCall, Verdict
from .engine import Interlock
from .guard import InterlockBlocked, guarded
from .policy import Policy, PolicyError
from .signals import Reading

__all__ = [
    "Approval",
    "AuditLog",
    "Decision",
    "Interlock",
    "InterlockBlocked",
    "Policy",
    "PolicyError",
    "Reading",
    "ToolCall",
    "Verdict",
    "guarded",
    "__version__",
    "verify",
]
