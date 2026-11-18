"""Public interface for context-aware MCP handlers."""
from dataclasses import dataclass

from ..ledger import RuleError as ToolError


@dataclass(frozen=True)
class ToolContext:
    patient: str
    request_id: str | None = None
    reason: str | None = None


def register(name, handler):
    from . import HANDLERS
    HANDLERS[name] = handler
