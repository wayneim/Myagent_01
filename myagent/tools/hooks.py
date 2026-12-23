"""Observation callbacks for the execution of an authorized tool call."""

from dataclasses import dataclass
from typing import Callable, Literal


ToolOutcome = Literal["success", "error", "cancelled"]


@dataclass(frozen=True)
class ToolExecutionEvent:
    phase: Literal["before_tool", "after_tool"]
    name: str
    call_id: str
    duration_seconds: float | None = None
    outcome: ToolOutcome | None = None


ToolHook = Callable[[ToolExecutionEvent], None]
