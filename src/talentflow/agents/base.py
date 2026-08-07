"""Common base for every specialised agent in the system."""

from __future__ import annotations

from typing import Any, Dict

from ..llm import LLMRouter, get_llm
from ..observability import log_event
from ..tools import call_tool


class BaseAgent:
    """An agent is a named role with its own responsibility, tools and prompt.

    Agents never call each other directly. They communicate exclusively through
    the shared graph **state** and through structured messages appended to
    ``state['events']`` - which is what makes this a multi-agent system rather
    than one prompt wearing several hats.
    """

    name: str = "BaseAgent"
    role: str = "unspecified"
    allowed_tools: tuple[str, ...] = ()

    def __init__(self, llm: LLMRouter | None = None) -> None:
        self.llm = llm or get_llm()

    # -- messaging ---------------------------------------------------------
    def message(self, to: str, intent: str, payload: Dict[str, Any],
                request_id: str = "-") -> Dict[str, Any]:
        """Emit a structured inter-agent message (recorded in state + logs)."""
        return log_event(
            "agent.message",
            **{
                "from_agent": self.name,
                "to_agent": to,
                "intent": intent,
                "payload": payload,
                "request_id": request_id,
            },
        )

    # -- tool access -------------------------------------------------------
    def use_tool(self, name: str, arguments: Dict[str, Any], request_id: str = "-") -> Dict[str, Any]:
        """Least-privilege tool access: an agent may only call its own tools."""
        if self.allowed_tools and name not in self.allowed_tools:
            log_event("tool.denied", level="warning", agent=self.name, tool=name,
                      request_id=request_id, allowed=list(self.allowed_tools))
            return {"error": f"agent '{self.name}' is not authorised to call '{name}'"}
        return call_tool(name, arguments, request_id=request_id)

    def run(self, state) -> Dict[str, Any]:  # pragma: no cover - interface
        raise NotImplementedError
