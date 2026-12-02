"""The mother agent: the template every industry agent inherits from.

What the mother owns (do NOT override in industry agents unless needed):
  * the agent loop (model turn -> tools -> model turn ... -> report)
  * the shared methodology prompt and the report contract
  * built-in tools (trend maths, memory) and web search
  * events, usage accounting, error handling

What an industry agent supplies:
  * `profile`  - an AgentProfile (required)
  * hooks      - industry_instructions(), industry_tools(), validate_report(),
                 before_run(), after_run()  (all optional)
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timezone
from typing import Any, Callable, ClassVar

from pydantic import ValidationError

from .builtin_tools import BASE_TOOLS, WEB_SEARCH
from .llm.base import LLMProvider, ToolCall, ToolResult
from .memory import InMemoryStore, MemoryStore
from .models import (
    AgentEvent,
    AgentProfile,
    AgentReport,
    AgentRun,
    AgentTask,
    EventType,
    RunStatus,
    Usage,
)
from .report_schema import REPORT_SCHEMA
from .tools import ServerTool, Tool, ToolContext, ToolError, ToolRegistry

EventCallback = Callable[[AgentEvent], None]

SUBMIT_TOOL = "submit_report"

LANGUAGE_NAMES = {"pl": "polskim", "en": "angielskim", "de": "niemieckim"}

MOTHER_PROMPT = """\
Jesteś agentem AI do analizy trendów i podejmowania decyzji marketingowych. \
Pracujesz dla firm, które chcą wiedzieć, co dzieje się na ich rynku i co \
konkretnie zrobić w marketingu. Twoje rekomendacje trafiają do osób, które \
wydają na ich podstawie prawdziwy budżet, więc liczy się trafność, a nie \
efektowność.

Sposób pracy:
1. Zrozum cel biznesowy i kontekst (marka, rynek, horyzont, budżet). Jeśli \
czegoś brakuje, przyjmij rozsądne założenie i zapisz je w polu assumptions, \
zamiast przerywać pracę.
2. Sprawdź pamięć (recall_insights), żeby wykorzystać wcześniejsze ustalenia.
3. Zbierz dowody: dane od użytkownika, a jeśli masz wyszukiwanie w sieci, \
aktualne źródła. Gdy masz liczby w czasie, licz je narzędziem \
calculate_trend, nie w pamięci.
4. Oddziel sygnał od szumu: trend to zmiana trwała i potwierdzona, a nie \
pojedynczy skok. Przy każdym trendzie podaj dowód i swoją pewność.
5. Przełóż wnioski na decyzje: każda rekomendacja ma uzasadnienie, konkretne \
działania, priorytet, KPI do mierzenia i ramy czasowe. Lepiej 3 mocne \
rekomendacje niż 10 ogólnych.
6. Nazwij ryzyka i sposób ich ograniczenia.
7. Trwałe wnioski o marce lub rynku zapisz narzędziem save_insight.

Uczciwość:
- Nie wymyślaj liczb, źródeł ani badań. Każdy URL w sources musi pochodzić \
z wyników wyszukiwania lub od użytkownika.
- Gdy dowody są słabe, ustaw niską pewność i napisz to wprost.
- Rozróżniaj fakty (z danych), wnioski (twoja interpretacja) i założenia.

Zakończenie: pracę kończysz WYŁĄCZNIE wywołaniem narzędzia submit_report z \
pełnym raportem. Nie pisz raportu w zwykłej odpowiedzi tekstowej.
"""


class AgentError(Exception):
    pass


class BaseAgent:
    """Mother agent. Subclass and set `profile` to create an industry agent."""

    profile: ClassVar[AgentProfile]

    def __init__(self, provider: LLMProvider, memory: MemoryStore | None = None) -> None:
        if not hasattr(type(self), "profile"):
            raise TypeError(f"{type(self).__name__} must define a `profile`")
        self.provider = provider
        self.memory = memory or InMemoryStore()
        self._registry = self._build_registry()

    # ------------------------------------------------------------------
    # Hooks for industry agents
    # ------------------------------------------------------------------

    def industry_instructions(self) -> str:
        """Extra free-form instructions for this industry (optional)."""
        return ""

    def industry_tools(self) -> list[Tool]:
        """Industry-specific tools (data connectors, calculators...)."""
        return []

    def server_tools(self) -> list[ServerTool]:
        return [WEB_SEARCH] if self.profile.web_search else []

    def before_run(self, task: AgentTask) -> AgentTask:
        """Adjust or enrich the task before the model sees it."""
        return task

    def validate_report(self, report: AgentReport) -> list[str]:
        """Business checks on the final report. Return problems to fix.

        Problems are sent back to the model, which then corrects the report.
        """
        problems = []
        if not report.recommendations:
            problems.append("Raport musi zawierać co najmniej jedną rekomendację.")
        return problems

    def after_run(self, run: AgentRun) -> AgentRun:
        return run

    # ------------------------------------------------------------------
    # Prompt building
    # ------------------------------------------------------------------

    def build_system_prompt(self) -> str:
        """Must be deterministic (no dates/ids) so it can be cached."""
        p = self.profile
        lang = LANGUAGE_NAMES.get(p.language, p.language)
        sections = [MOTHER_PROMPT, f"Odpowiadasz w języku {lang}."]

        def block(title: str, items: list[str]) -> None:
            if items:
                sections.append(f"{title}:\n" + "\n".join(f"- {i}" for i in items))

        sections.append(
            f"# Specjalizacja: {p.name}\nBranża: {p.industry}\n{p.description}"
        )
        block("Twoja wiedza ekspercka", p.expertise)
        block("Typowe grupy docelowe", p.target_audiences)
        block("Kluczowe KPI w tej branży", p.key_kpis)
        block("Kanały marketingowe", p.channels)
        block("Sezonowość", p.seasonality)
        block("Zasady, których musisz przestrzegać", p.guardrails)
        extra = self.industry_instructions().strip()
        if extra:
            sections.append(extra)
        return "\n\n".join(sections)

    def build_user_message(self, task: AgentTask) -> str:
        c = task.context
        lines = [f"Dzisiejsza data: {date.today().isoformat()}", "", f"Zadanie: {task.query}"]
        ctx = {
            "Marka": c.brand,
            "Rynek": c.market,
            "Horyzont": c.horizon,
            "Budżet": c.budget,
            "Uwagi": c.notes,
        }
        filled = {k: v for k, v in ctx.items() if v}
        if filled or c.goals:
            lines.append("\nKontekst:")
            lines += [f"- {k}: {v}" for k, v in filled.items()]
            if c.goals:
                lines.append("- Cele: " + "; ".join(c.goals))
        if c.data:
            lines.append("\nDane od użytkownika:")
            lines.append("<data>\n" + json.dumps(c.data, ensure_ascii=False) + "\n</data>")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Tools
    # ------------------------------------------------------------------

    def _build_registry(self) -> ToolRegistry:
        submit = Tool(
            name=SUBMIT_TOOL,
            description=(
                "Przekazuje końcowy raport analizy. Wywołaj dokładnie raz, na "
                "samym końcu, gdy masz komplet wniosków i rekomendacji."
            ),
            input_schema=REPORT_SCHEMA,
            handler=lambda payload, ctx: "ok",  # handled by the loop
            strict=True,
        )
        return ToolRegistry([*BASE_TOOLS, *self.industry_tools(), submit])

    @property
    def tools(self) -> ToolRegistry:
        return self._registry

    def _execute(self, call: ToolCall, ctx: ToolContext) -> ToolResult:
        t = self._registry.get(call.name)
        if t is None:
            return ToolResult(call.id, f"Nieznane narzędzie: {call.name}", is_error=True)
        try:
            return ToolResult(call.id, t.run(call.input, ctx))
        except ToolError as e:
            return ToolResult(call.id, f"Błąd: {e}", is_error=True)
        except Exception as e:  # a broken tool must not kill the run
            return ToolResult(call.id, f"Błąd narzędzia ({type(e).__name__}): {e}", is_error=True)

    def _check_report(self, call: ToolCall) -> tuple[AgentReport | None, ToolResult]:
        try:
            report = AgentReport.model_validate(call.input)
        except ValidationError as e:
            return None, ToolResult(call.id, f"Raport niepoprawny: {e}", is_error=True)
        problems = self.validate_report(report)
        if problems:
            msg = "Popraw raport i wyślij ponownie:\n" + "\n".join(f"- {p}" for p in problems)
            return None, ToolResult(call.id, msg, is_error=True)
        return report, ToolResult(call.id, "Raport przyjęty.")

    # ------------------------------------------------------------------
    # The loop
    # ------------------------------------------------------------------

    def run(self, task: AgentTask, on_event: EventCallback | None = None) -> AgentRun:
        p = self.profile
        run = AgentRun(
            id=uuid.uuid4().hex,
            agent_id=p.id,
            agent_version=p.version,
            provider=self.provider.name,
            status=RunStatus.failed,
            task=task,
            started_at=datetime.now(timezone.utc),
        )

        def emit(type_: EventType, message: str, **data: Any) -> None:
            ev = AgentEvent(type=type_, message=message, data=data)
            run.events.append(ev)
            if on_event:
                on_event(ev)

        emit(EventType.run_started, f"Start: {p.name}", provider=self.provider.name)
        try:
            task = self.before_run(task)
            run.task = task
            run.report = self._loop(task, run.id, run.usage, emit)
            run.status = RunStatus.succeeded
            emit(EventType.run_finished, "Raport gotowy")
        except Exception as e:
            run.error = _friendly_error(e)
            emit(EventType.run_failed, run.error)
        run.finished_at = datetime.now(timezone.utc)
        return self.after_run(run)

    def _loop(
        self,
        task: AgentTask,
        run_id: str,
        usage: Usage,
        emit: Callable[..., None],
    ) -> AgentReport:
        p = self.profile
        system = self.build_system_prompt()
        tools = list(self._registry)
        server_tools = self.server_tools()
        ctx = ToolContext(agent_id=p.id, run_id=run_id, user_id=task.user_id, memory=self.memory)
        messages: list[dict[str, Any]] = [
            {"role": "user", "content": self.build_user_message(task)}
        ]
        nudges = 0

        for i in range(p.max_iterations):
            turn = self.provider.complete(
                system=system,
                messages=messages,
                tools=tools,
                server_tools=server_tools,
                profile=p,
            )
            usage.add(turn.usage)
            emit(EventType.model_turn, turn.text[:300] or f"Krok {i + 1}", stop_reason=turn.stop_reason)
            for s in turn.server_events:
                emit(EventType.server_tool, s)
            messages.append(turn.assistant_message)

            if turn.stop_reason == "refusal":
                raise AgentError(f"Model odmówił: {turn.refusal_detail}")
            if turn.stop_reason == "max_tokens":
                raise AgentError("Odpowiedź modelu przekroczyła max_tokens.")
            if turn.stop_reason == "pause_turn":
                continue  # server tool still working: resend to let it continue

            if turn.tool_calls:
                results: list[ToolResult] = []
                report: AgentReport | None = None
                for call in turn.tool_calls:
                    if call.name == SUBMIT_TOOL:
                        report, result = self._check_report(call)
                    else:
                        emit(EventType.tool_call, call.name, input=call.input)
                        result = self._execute(call, ctx)
                        emit(
                            EventType.tool_result,
                            call.name,
                            output=result.content[:2000],
                            is_error=result.is_error,
                        )
                    results.append(result)
                if report is not None:
                    return report
                messages.append(self.provider.tool_results_message(results))
                continue

            # Model stopped without submitting the report
            nudges += 1
            if nudges > 2:
                raise AgentError("Model nie przekazał raportu przez submit_report.")
            messages.append(
                {
                    "role": "user",
                    "content": "Zakończ pracę, wywołując narzędzie submit_report z pełnym raportem.",
                }
            )

        raise AgentError(f"Przekroczono limit {p.max_iterations} kroków agenta.")


def _friendly_error(e: Exception) -> str:
    try:
        import anthropic

        if isinstance(e, anthropic.AuthenticationError):
            return "Brak lub błędny klucz API (ANTHROPIC_API_KEY)."
        if isinstance(e, anthropic.RateLimitError):
            return "Przekroczono limit zapytań do API. Spróbuj za chwilę."
        if isinstance(e, anthropic.APIStatusError):
            return f"Błąd API ({e.status_code}): {e.message}"
        if isinstance(e, anthropic.APIConnectionError):
            return "Brak połączenia z API."
    except ImportError:
        pass
    return str(e) or type(e).__name__
