# Agent Platform

Agenci AI do analizy trendów i decyzji marketingowych. Jeden **agent matka**
(`BaseAgent`) to wspólny szablon; każda branża dostaje własnego agenta,
który po nim dziedziczy.

## Uruchomienie

```powershell
cd agent-platform
.venv\Scripts\python -m uvicorn webapi.app:app --app-dir src --reload
```

Otwórz http://localhost:8000.

- Bez klucza API aplikacja działa w **trybie demo**: cała pętla agenta i
  narzędzia działają naprawdę, ale odpowiedzi „modelu” są zaskryptowane.
- Z prawdziwym modelem: ustaw `ANTHROPIC_API_KEY` (albo zaloguj się przez
  `ant auth login` i ustaw `LLM_PROVIDER=claude`).

Testy: `.venv\Scripts\python -m pytest`

Pierwsza instalacja (jeśli nie ma `.venv`):

```powershell
py -3.14 -m venv .venv
.venv\Scripts\python -m pip install anthropic fastapi "uvicorn[standard]" pydantic pytest httpx
```

## Architektura (warstwy)

```
frontend/            GUI (statyczny HTML/JS; api.js to jedyne miejsce z URL-ami)
   │  HTTP /api
src/webapi/          FastAPI: endpointy, auth (szew), historia uruchomień
   │  wywołuje
src/industry_agents/ agenci branżowi = profil + opcjonalne haki
   │  dziedziczą po
src/agentcore/       agent matka: pętla, prompt bazowy, narzędzia, pamięć,
                     kontrakt raportu, providerzy LLM (Claude / demo)
```

`agentcore` nie zależy od FastAPI, bazy ani GUI, więc można go użyć z CLI,
kolejki zadań czy innego backendu.

### Co daje agent matka

| Element | Gdzie |
|---|---|
| Pętla agenta (model → narzędzia → model → raport), limity, ponawianie | `base_agent.py` |
| Wspólna metodologia i zasady uczciwości (prompt bazowy) | `MOTHER_PROMPT` |
| Ustrukturyzowany raport: trendy, wnioski, rekomendacje z KPI, ryzyka, źródła | `models.AgentReport` + narzędzie `submit_report` |
| Narzędzia: `calculate_trend`, `save_insight`, `recall_insights`, wyszukiwanie w sieci | `builtin_tools.py` |
| Pamięć długoterminowa per agent i użytkownik | `memory.py` |
| Zdarzenia (oś czasu w GUI), zużycie tokenów | `models.AgentEvent`, `Usage` |
| Wymienny dostawca modelu | `llm/` (`ClaudeProvider`, `FakeProvider`) |

### Nowy agent branżowy

```python
@registry.register
class BakeryAgent(BaseAgent):
    profile = AgentProfile(
        id="bakery",
        name="Strateg: piekarnie",
        industry="Gastronomia",
        description="...",
        key_kpis=["paragon średni", "ruch w lokalu"],
        channels=["Google Maps", "Instagram"],
    )

    # Opcjonalnie:
    def industry_tools(self): return [moje_narzedzie]
    def industry_instructions(self): return "..."
    def validate_report(self, report): return super().validate_report(report) + [...]
```

Wzorcowy przykład: `src/industry_agents/ecommerce_fashion.py`. Na koniec
dopisz import w `src/industry_agents/__init__.py`.

## Miejsca przygotowane na rozbudowę

- **Logowanie**: `webapi/auth.py`. Wszystkie endpointy zależą od
  `current_user()`; wystarczy podmienić tę funkcję (JWT, OAuth itd.).
- **Płatności i limity**: `User.plan` oraz komentarz w `run_agent`
  (`webapi/app.py`) wskazują, gdzie sprawdzać plan i kredyty.
- **Baza danych**: `RunStore` i `MemoryStore` to interfejsy; obecne
  implementacje trzymają dane w pamięci (znikają po restarcie).
- **Długie analizy**: endpoint jest teraz synchroniczny. Następny krok to
  zadania w tle + strumień zdarzeń (SSE); `on_event` w `BaseAgent.run` już je
  emituje.
