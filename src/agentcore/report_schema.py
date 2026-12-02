"""JSON Schema of AgentReport, sent to the model as the required output format.

Hand-written (not generated from Pydantic) so it stays inside the subset that
structured outputs accept: every object closed, every field required.
Keep it in sync with models.AgentReport; tests check that.
"""

from __future__ import annotations

from typing import Any


def _obj(props: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


_STR = {"type": "string"}
_STR_LIST = {"type": "array", "items": _STR}
_LEVEL = {"type": "string", "enum": ["high", "medium", "low"]}

REPORT_SCHEMA: dict[str, Any] = _obj(
    {
        "summary": _STR,
        "trends": {
            "type": "array",
            "items": _obj(
                {
                    "name": _STR,
                    "direction": {
                        "type": "string",
                        "enum": ["rising", "stable", "declining", "emerging"],
                    },
                    "evidence": _STR,
                    "confidence": _LEVEL,
                }
            ),
        },
        "insights": {
            "type": "array",
            "items": _obj({"title": _STR, "detail": _STR}),
        },
        "recommendations": {
            "type": "array",
            "items": _obj(
                {
                    "title": _STR,
                    "rationale": _STR,
                    "actions": _STR_LIST,
                    "priority": _LEVEL,
                    "confidence": _LEVEL,
                    "kpis": _STR_LIST,
                    "timeframe": _STR,
                }
            ),
        },
        "risks": {
            "type": "array",
            "items": _obj({"risk": _STR, "mitigation": _STR}),
        },
        "sources": {
            "type": "array",
            "items": _obj({"title": _STR, "url": _STR}),
        },
        "assumptions": _STR_LIST,
    }
)
