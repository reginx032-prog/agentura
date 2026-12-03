"""JSON Schema of AgentReport, sent to the model as the submit_report input.

Hand-written (not generated from Pydantic) so it stays inside the subset that
strict tool use accepts: every object closed, every field required. Dates
are plain strings here; the platform parses and checks them after submit.
Keep in sync with models.AgentReport (a test checks the field names).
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


def _str(description: str | None = None) -> dict[str, Any]:
    return {"type": "string", **({"description": description} if description else {})}


_STR_LIST = {"type": "array", "items": {"type": "string"}}
_LEVEL = {"type": "string", "enum": ["high", "medium", "low"]}
_DATE = _str("Data w formacie RRRR-MM-DD")

REPORT_SCHEMA: dict[str, Any] = _obj(
    {
        "summary": _str("Najwyżej 5 zdań"),
        "horizon_start": _DATE,
        "horizon_end": _DATE,
        "trends": {
            "type": "array",
            "items": _obj(
                {
                    "name": _str(),
                    "direction": {
                        "type": "string",
                        "enum": ["rising", "stable", "declining", "emerging"],
                    },
                    "evidence": _str(),
                    "evidence_type": {
                        "type": "string",
                        "enum": ["client_data", "market_data", "interest_data", "media", "vendor"],
                    },
                    "confidence": _LEVEL,
                }
            ),
        },
        "insights": {
            "type": "array",
            "items": _obj({"title": _str(), "detail": _str()}),
        },
        "recommendations": {
            "type": "array",
            "items": _obj(
                {
                    "title": _str(),
                    "rationale": _str(),
                    "actions": _STR_LIST,
                    "priority": _LEVEL,
                    "confidence": _LEVEL,
                    "kpis": _STR_LIST,
                    "timeframe": _str(),
                    "start_date": _DATE,
                    "end_date": _DATE,
                }
            ),
        },
        "risks": {
            "type": "array",
            "items": _obj({"risk": _str(), "mitigation": _str()}),
        },
        "sources": {
            "type": "array",
            "items": _obj(
                {
                    "title": _str(),
                    "url": _str("Dokładny adres z wyników; pusty dla user_data, account i memory"),
                    "kind": {
                        "type": "string",
                        "enum": ["web", "statistics", "interest", "account", "user_data", "memory"],
                    },
                }
            ),
        },
        "assumptions": _STR_LIST,
        "data_gaps": _STR_LIST,
    }
)
