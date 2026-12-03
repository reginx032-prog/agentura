"""GUS Bank Danych Lokalnych (BDL): official Polish statistics, mostly annual
and regional (Poland, voivodeships and lower levels).

API https://bdl.stat.gov.pl/api/v1 (format=json, lang=pl), docs at
https://api.stat.gov.pl/Home/BdlApi. Anonymous access works; an optional key
(env GUS_BDL_CLIENT_ID, sent as the X-ClientId header) raises the limits:

    window    anonymous   with key
    1 s            5          10
    15 min       100         500
    12 h       1 000       5 000
    7 days    10 000      50 000

Successful responses only expose the weekly window (X-Rate-Limit-Limit: 7d,
X-Rate-Limit-Remaining, X-Rate-Limit-Reset), and each endpoint has its own
counter. Seen live on 2026-12-02: /variables?subject-id= answered 429
"Maksymalna ilość żądań to 1000 na 12 godz." (Retry-After ~8 h; anonymous
quotas are counted per client IP, so other traffic can use them up) while
/subjects/search, /variables/search, /variables/{id}, /subjects/{id} and
/data/by-variable/{id} kept answering 200. So the limits are respected per
endpoint: one tool call makes at most 4 requests, requests are spaced
process-wide, HttpJson caches them for an hour, a 429 pauses only that
endpoint (for 15 min, which outlasts the 1 s and 15 min windows), and
optional lookups (subject details, a subject's variable list) are skipped
with a note instead of failing the whole tool call.

Facts observed live (2026-12) that shape this module:
  * searches match a case-insensitive substring of the whole phrase (no
    stemming, no word reordering) and come back unranked (subjects in
    alphabetical order), so we rank locally and retry once with a word stem;
    region names and years in a phrase break the match, so they are dropped;
  * /variables/search only looks at a variable's own n1..n5 fields, which
    are often just "ogółem" - the topic lives in the subject name, so we also
    search subjects and list the variables of the best matching one;
  * monthly/quarterly data is stored as one variable per period
    (n1 = "styczeń", ...) on a yearly time axis; such variants are collapsed
    in search results, and a one-month variable gets "YYYY-MM" periods;
  * values look like {"year": "2025", "val": 9371.11, "attrId": 1}; some
    attrIds mean "no data" and carry a placeholder 0, which we drop instead
    of passing a fake zero to the model;
  * regional retail sales are booked at the enterprise's seat: in 2025 retail
    sales per inhabitant were 90 691 zł in Wielkopolskie (home of several
    big chains' head offices) against 36 123 zł for Poland, so voivodeship
    retail data carries a caveat.
"""

from __future__ import annotations

import os
import re
import threading
import time
from datetime import date
from typing import Any, NamedTuple
from urllib.parse import urlencode

from ..tools import Tool, ToolContext, ToolError
from .base import DataSource, SourceKind, source_result
from .http import HttpJson

BASE_URL = "https://bdl.stat.gov.pl/api/v1"
CLIENT_ID_ENV = "GUS_BDL_CLIENT_ID"

_LABEL = "GUS BDL"
_COMMON = {"format": "json", "lang": "pl"}
_PAGE_SIZE = 100  # one page per search keeps every tool call cheap
_AREAS = {"polska": 0, "wojewodztwa": 2, "województwa": 2}
_VOIVODESHIPS = (
    "dolnośląskie", "kujawsko-pomorskie", "lubelskie", "lubuskie", "łódzkie", "małopolskie",
    "mazowieckie", "opolskie", "podkarpackie", "podlaskie", "pomorskie", "śląskie",
    "świętokrzyskie", "warmińsko-mazurskie", "wielkopolskie", "zachodniopomorskie",
)
_LEVEL_NAMES = {
    0: "Polska",
    1: "makroregiony",
    2: "województwa",
    3: "regiony",
    4: "podregiony",
    5: "powiaty",
    6: "gminy",
    7: "miejscowości statystyczne",
}
_MIN_YEAR = 1995  # BDL time series start in 1995
_MAX_YEARS = 15
_DEFAULT_YEARS = 6
_MAX_LIMIT = 15
_DEFAULT_LIMIT = 8
_MAX_UNITS = 16  # 16 voivodeships
_MAX_SUBJECTS_SHOWN = 5
_NOTE_CHARS = 400  # methodology text from /subjects/{id}, cut at a sentence end

# attrId -> flag shown next to a kept value (from /attributes, 2026-12).
_FLAGS = {
    3: "agregat może być niekompletny",
    7: "wartość bliska zeru (poniżej formatu prezentacji)",
    9: "szacunek wstępny",
    11: "zmiana metodologii",
    13: "zmiana metodologii; agregat może być niekompletny",
    17: "zmiana metodologii; wartość bliska zeru",
    20: "dane o niskiej precyzji",
    21: "dane o niskiej precyzji",
    97: "łącznie dla powiatu i miasta na prawach powiatu",
    98: "zmiana metodologii",
}
# attrId -> why a value is missing (the API sends a placeholder 0).
_NO_DATA = {
    4: "brak informacji lub tajemnica statystyczna",
    14: "zmiana metodologii; brak informacji lub tajemnica statystyczna",
    15: "brak informacji (zmiana poziomu prezentacji lub podziału terytorialnego)",
    50: "dana jeszcze niedostępna",
    91: "brak informacji lub tajemnica statystyczna",
}
# 0 = true zero, 1 = plain value, 94 = zero resulting from a balance.
_PLAIN = {0, 1, 94}
_PROVISIONAL = 9

# Core indicators verified live (2026-12). They are offered first when every
# word of the query fits them (the keys also cover synonyms), so the most
# common questions need no extra lookups.
_FEATURED: tuple[tuple[tuple[str, ...], dict[str, Any]], ...] = (
    (
        ("ludno", "populac", "demograf", "mieszkańc"),
        {"id": 72305, "name": "wiek: ogółem; płeć: ogółem", "subject_id": "P2137",
         "subject": "Ludność wg grup wieku i płci", "unit": "osoba", "level": 6},
    ),
    (
        ("wynagrodz", "płac", "pensj", "zarobk"),
        {"id": 64428, "name": "ogółem", "subject_id": "P2497",
         "subject": "Przeciętne miesięczne wynagrodzenia brutto", "unit": "zł", "level": 5},
    ),
    (
        ("wynagrodz", "płac", "pensj", "zarobk"),
        {"id": 64429,
         "name": "przeciętne miesięczne wynagrodzenia brutto w relacji do średniej krajowej (Polska=100)",
         "subject_id": "P2497", "subject": "Przeciętne miesięczne wynagrodzenia brutto",
         "unit": "%", "level": 5},
    ),
    (
        ("detalicz", "handel", "handl"),
        {"id": 454139, "name": "ogółem", "subject_id": "P2329",
         "subject": "Sprzedaż detaliczna towarów", "unit": "mln zł", "level": 3},
    ),
    (
        ("detalicz", "handel", "handl"),
        {"id": 454140, "name": "na 1 mieszkańca", "subject_id": "P2329",
         "subject": "Sprzedaż detaliczna towarów", "unit": "zł", "level": 3},
    ),
)
_FEATURED_BONUS = 3.0
# Subject names known without a request (used when /subjects/{id} is unavailable).
_KNOWN_SUBJECTS = {entry["subject_id"]: entry["subject"] for _, entry in _FEATURED}

_MONTH_NAMES = (
    "styczeń", "luty", "marzec", "kwiecień", "maj", "czerwiec", "lipiec", "sierpień", "wrzesień",
    "październik", "listopad", "grudzień",
)
_MONTHS = frozenset(_MONTH_NAMES)
_WORD = re.compile(r"[0-9a-ząćęłńóśźż]+")
_STOP = frozenset("a i w we z ze o od do na po dla oraz lub wg według przez za".split())
# Words that say nothing about the topic (regions and years are chosen in
# gus_bdl_variable_data, "ogółem" is the generic total).
_GENERIC = frozenset(
    "liczba dane gus bdl polska polsce kraj kraju ogółem rok roku lata latach roczne wskaźnik "
    "województwa wojewodztwa województwo wojewodztwo".split()
)
# Name fragments of subjects that are a poor default for annual trend work.
_DEMOTED = ("dane miesięczne", "dane kwartalne", "dane krótkookresowe")
_SPLIT_NOTE = (
    "Dane miesięczne/kwartalne GUS są rozbite na osobne zmienne (jedna na okres) – do trendów "
    "miesięcznych lepszy jest Eurostat."
)
_SEAT_NOTE = (
    "Sprzedaż detaliczna w przekroju województw jest przypisana do siedziby przedsiębiorstwa (np. "
    "centrali sieci handlowej), a nie do miejsca zakupu – województwa z centralami dużych sieci (np. "
    "wielkopolskie, mazowieckie) wychodzą zawyżone. Do porównań siły nabywczej regionów użyj raczej "
    "wynagrodzeń lub dochodów; trend dla całej Polski nie ma tego problemu."
)

_FOLD = str.maketrans("ąćęłńóśźż", "acelnoszz")
# Folded beginnings of region and city names that a model may put into a
# search phrase although regions are chosen in gus_bdl_variable_data.
_REGION_PREFIXES = (
    "dolnoslas", "kujaw", "lubelsk", "lubelszczyzn", "lubusk", "lodzk", "malopols", "mazowi", "mazowsz",
    "opolsk", "podkarpac", "podlas", "pomorsk", "pomorz", "slask", "swietokrzysk", "warmi", "mazur",
    "wielkopols", "zachodniopomor", "wojewodz", "krakow", "warszaw", "wroclaw", "poznan", "gdansk",
    "gdyn", "szczecin", "katowic", "lublin", "bydgoszcz", "rzeszow", "bialystok", "kielc", "olsztyn",
    "torun",
)
_REGION_WORDS = frozenset({"lodz", "lodzi", "opole", "opolu", "polska", "polsce", "polske"})
_YEARISH = re.compile(r"(?:(?:19|20)\d\d(?:[-–](?:19|20)\d\d)?)?r?")
_PUNCT = ".,;:()[]\"'"
_ID_SEGMENT = re.compile(r"/[A-Z]?\d+(?=/|$)")
_SENTENCE_END = re.compile(r"\.\s+(?=[A-ZĄĆĘŁŃÓŚŹŻ])")


class _RateGuard:
    """Process-wide request spacing plus a per-endpoint pause after HTTP 429.

    BDL counts requests per client (IP or key) and per endpoint, not per
    source instance, and a 429 may mean the 12 h or 7 day window is used up
    (seen live: "Maksymalna ilość żądań to 1000 na 12 godz.", Retry-After of
    hours), so after a 429 we stop calling that endpoint for a while instead
    of burning more quota; other endpoints keep working.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next = 0.0
        self._blocked: dict[str, float] = {}

    def wait(self, interval: float) -> None:
        if interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + interval
        if start > now:
            time.sleep(start - now)

    def block(self, endpoint: str, seconds: float) -> None:
        with self._lock:
            until = time.monotonic() + seconds
            self._blocked[endpoint] = max(self._blocked.get(endpoint, 0.0), until)

    def blocked_for(self, endpoint: str) -> float:
        with self._lock:
            return max(0.0, self._blocked.get(endpoint, 0.0) - time.monotonic())


_GUARD = _RateGuard()
_PAUSE_AFTER_429 = 900.0  # seconds; HttpJson hides Retry-After, 15 min outlasts the 1 s and 15 min windows


def _limit_error(seconds: float) -> ToolError:
    minutes = max(1, round(seconds / 60))
    return ToolError(
        "GUS BDL: przekroczony limit zapytań API (bez klucza m.in. 100 na 15 min i 1000 na 12 h z jednego "
        f"adresu IP). To zapytanie jest wstrzymane na ok. {minutes} min – nie ponawiaj go teraz; użyj "
        "innego źródła (np. Eurostat) albo wróć do GUS później."
    )


def _skipped_note(failed: list[tuple[str, ToolError]]) -> str:
    what = ", ".join(name for name, _ in failed)
    why = "limit zapytań API" if any("limit" in str(e) for _, e in failed) else "błąd API"
    return f"Pominięto niedostępne zapytania GUS ({what}; {why}) – wyniki mogą być niepełne, spróbuj później."


def _endpoint(path: str) -> str:
    """Rate-limit bucket of a request path: ids replaced, since BDL counts per endpoint."""
    return _ID_SEGMENT.sub("/{id}", path)


class _Split(NamedTuple):
    """A variable that holds one period (month/quarter) of a split series."""

    key: tuple[int, tuple[str, ...]]
    kind: str
    label: str


# ---------------------------------------------------------------- text helpers


def _words(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def _fold(text: str) -> str:
    return text.lower().translate(_FOLD)


def _stem(word: str) -> str:
    """Crude Polish stem, so 'wynagrodzenie' also matches 'wynagrodzenia'."""
    n = len(word)
    if n <= 4 or word.isdigit():
        return word
    if n <= 6:
        return word[:-1]
    return word[: max(5, n - 3)]


def _topic_words(text: str) -> list[str]:
    return [w for w in _words(text) if w not in _STOP and w not in _GENERIC]


def _query_stems(query: str) -> list[str]:
    stems: list[str] = []
    for word in _topic_words(query):
        stem = _stem(word)
        if stem not in stems:
            stems.append(stem)
    return stems


def _clean_query(query: str) -> tuple[str, list[str]]:
    """Drop region/city names and years from a search phrase.

    BDL matches the literal phrase and names never contain them ("ludność
    małopolska 2024" finds nothing); regions and years are chosen later in
    gus_bdl_variable_data. Returns the cleaned phrase and the dropped words.
    """
    kept: list[str] = []
    dropped: list[str] = []
    for token in query.split():
        core = token.strip(_PUNCT)
        folded = _fold(core)
        if _YEARISH.fullmatch(folded) or folded in _REGION_WORDS or folded.startswith(_REGION_PREFIXES):
            if len(core) > 1:
                dropped.append(core)
            continue
        if kept and token.lower() in _STOP and kept[-1].lower() in _STOP:
            continue  # "turystów w Krakowie w 2024" -> no "w w" left behind
        kept.append(token)
    while kept and kept[-1].lower() in _STOP:
        kept.pop()
    while kept and kept[0].lower() in _STOP:
        kept.pop(0)
    return " ".join(kept), dropped


def _fallback_stem(query: str) -> str | None:
    """Stem of the most specific (longest) word, for a broader second search."""
    words = [w for w in _topic_words(query) if not w.isdigit()]
    if not words:
        return None
    stem = _stem(max(words, key=len))
    return stem if len(stem) >= 4 else None


def _hit_ratio(text: str, stems: list[str]) -> float:
    if not stems:
        return 0.0
    words = _topic_words(text)
    return sum(1 for s in stems if any(w.startswith(s) for w in words)) / len(stems)


def _score(text: str, stems: list[str], phrase: str) -> float:
    """Relevance of a subject/variable name to the query (higher is better)."""
    words = _topic_words(text)
    score = 0.0
    if stems:
        score = 10.0 * _hit_ratio(text, stems)
        extra = sum(1 for w in words if not any(w.startswith(s) for s in stems))
        score -= min(3.0, 0.15 * extra)  # prefer general names over narrow ones
        if words and words[0].startswith(stems[0]):
            score += 1.0
    low = text.lower()
    for marker in _DEMOTED:
        if marker in low and marker not in phrase:
            score -= 1.5
    if "nsp" in words and "nsp" not in phrase:  # one-off census data
        score -= 1.5
    return score


def _featured(stems: list[str], phrase: str) -> list[dict[str, Any]]:
    """Verified core variables for the query, only when they cover every query word.

    'ceny detaliczne' mentions 'detalicz' but asks about prices, so it must not
    get retail sales pushed to the top.
    """
    out = []
    for keys, entry in _FEATURED:
        if not any(k in phrase for k in keys):
            continue
        words = _topic_words(f"{entry['subject']} {entry['name']}")
        if all(
            any(w.startswith(s) for w in words) or any(k.startswith(s) or s.startswith(k) for k in keys)
            for s in stems
        ):
            out.append(dict(entry))
    return out


def _period_kind(part: str) -> str | None:
    text = part.strip().lower()
    pieces = [p.strip() for p in text.split("-")]
    if all(p in _MONTHS for p in pieces):
        return "miesiące" if len(pieces) == 1 else "okresy narastające"
    if "kwartał" in text or "półrocz" in text:
        return "kwartały/półrocza"
    return None


def _month_number(part: str) -> int | None:
    name = part.strip().lower()
    return _MONTH_NAMES.index(name) + 1 if name in _MONTHS else None


def _parts(variable: dict[str, Any]) -> list[str]:
    return [str(variable[k]).strip() for k in ("n1", "n2", "n3", "n4", "n5") if variable.get(k)]


def _join(parts: list[str], dims: list[str] | None = None) -> str:
    """Join n1..n5; label them with the subject's dimensions when that helps."""
    if dims and len(dims) == len(parts) and len(parts) > 1:
        parts = [
            p if d.strip().lower() in ("", "wyszczególnienie") else f"{d.strip().lower()}: {p}"
            for d, p in zip(dims, parts)
        ]
    return "; ".join(parts) or "(bez nazwy)"


def _unit(name: Any) -> str:
    text = str(name or "").strip()
    return "bez jednostki" if text in ("", "-") else text


def _num(value: Any) -> float | int:
    x = round(float(value), 2)
    return int(x) if x.is_integer() else x


def _clip(text: str, limit: int) -> str:
    """Shorten text at a sentence end (not inside 'r. -'), else at a word end."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    ends = [m.start() + 1 for m in _SENTENCE_END.finditer(text) if m.start() < limit]
    if ends and ends[-1] >= limit // 3:
        return text[: ends[-1]]
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:–-") + "…"


_AFTER = chr(0xFFFF)  # sorts after every letter
_PL_ORDER = str.maketrans(
    {c: b + _AFTER for c, b in zip("ąćęłńóśź", "acelnosz")} | {"ż": "z" + _AFTER * 2}
)


def _pl_key(name: str) -> str:
    """Sort key following the Polish alphabet (ą after a, ł after l, ż last)."""
    return name.lower().translate(_PL_ORDER)


def _results(raw: Any) -> list[dict[str, Any]]:
    results = raw.get("results") if isinstance(raw, dict) else None
    return [r for r in results or [] if isinstance(r, dict)]


def _total(raw: Any) -> int:
    total = raw.get("totalRecords") if isinstance(raw, dict) else None
    return total if isinstance(total, int) else 0


def _api_url(path: str, params: dict[str, Any] | None = None) -> str:
    items = [(k, v) for k, v in {**_COMMON, **(params or {})}.items() if v is not None]
    return f"{BASE_URL}{path}?{urlencode(items, doseq=True)}"


def _variable_entry(
    variable: dict[str, Any], subject: str | None, dims: list[str] | None = None
) -> tuple[dict[str, Any], _Split | None]:
    parts = _parts(variable)
    split = None
    for i, part in enumerate(parts):
        kind = _period_kind(part)
        if kind:
            rest = parts[:i] + parts[i + 1 :]
            split = _Split((i, tuple(rest)), kind, part)
            if dims and len(dims) == len(parts):
                dims = dims[:i] + dims[i + 1 :]
            parts = rest
            break
    entry: dict[str, Any] = {"id": variable.get("id"), "name": _join(parts, dims)}
    entry["subject_id"] = variable.get("subjectId")
    if subject:
        entry["subject"] = subject
    entry["unit"] = _unit(variable.get("measureUnitName"))
    entry["level"] = variable.get("level")
    return entry, split


# ---------------------------------------------------------------- input checks


def _int_arg(payload: dict[str, Any], key: str, default: int | None = None) -> int | None:
    value = payload.get(key, default)
    if value is None:
        return default
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value:
        raise ToolError(f"Parametr {key} musi być liczbą całkowitą (podano {value!r}).")
    return int(value)


def _count_arg(payload: dict[str, Any], key: str, default: int, maximum: int, notes: list[str]) -> int:
    value = _int_arg(payload, key, default)
    assert value is not None
    if value < 1:
        raise ToolError(f"Parametr {key} musi być co najmniej 1 (domyślnie {default}, maks. {maximum}).")
    if value > maximum:
        notes.append(f"{key} ograniczono do {maximum}.")
        return maximum
    return value


def _years_arg(payload: dict[str, Any]) -> list[int] | None:
    raw = payload.get("years")
    if raw is None or raw == []:
        return None
    if not isinstance(raw, list):
        raise ToolError("Parametr years musi być listą lat, np. [2015, 2020, 2025].")
    if len(raw) > _MAX_YEARS:
        raise ToolError(
            f"Podaj najwyżej {_MAX_YEARS} lat w years albo użyj last_years (ostatnie N lat, maks. {_MAX_YEARS})."
        )
    this_year = date.today().year
    years: set[int] = set()
    for item in raw:
        year = _int_arg({"years": item}, "years")
        assert year is not None
        if not _MIN_YEAR <= year <= this_year:
            raise ToolError(f"Rok {year} jest poza zakresem BDL ({_MIN_YEAR}–{this_year}). Popraw listę years.")
        years.add(year)
    return sorted(years)


def _query_arg(payload: dict[str, Any]) -> str:
    query = payload.get("query", "")
    if not isinstance(query, str):
        raise ToolError("Parametr query musi być tekstem, np. 'wynagrodzenia brutto'.")
    return " ".join(query.split())[:100]


def _subject_arg(payload: dict[str, Any]) -> str | None:
    raw = payload.get("subject_id")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    sid = str(raw).strip().upper()
    if not re.fullmatch(r"P\d{1,6}", sid):
        raise ToolError(
            "subject_id musi być identyfikatorem tematu ze zmiennymi, np. 'P2497' (z pola subjects lub "
            "subject_id wyniku gus_bdl_find_variables). Tematy grupujące (K…, G…) nie mają zmiennych."
        )
    return sid


def _voivodeship_arg(payload: dict[str, Any]) -> str | None:
    raw = payload.get("wojewodztwo")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if isinstance(raw, str):
        key = re.sub(r"^(wojewodztwo|woj\.?)\s*", "", _fold(raw.strip()))
        for name in _VOIVODESHIPS:
            folded = _fold(name)
            # exact name, or a noun form such as "małopolska" / "slaska"
            if key == folded or (len(key) >= len(folded) - 2 and key.startswith(folded[:-2])):
                return name
    raise ToolError(
        f"Nieznane województwo {raw!r}. Podaj jedną z nazw: {', '.join(_VOIVODESHIPS)}. Dla miasta podaj "
        "jego województwo (np. Kraków → małopolskie); powiatów i gmin to narzędzie nie pobiera."
    )


# ---------------------------------------------------------------- the source


class GusBdlSource(DataSource):
    id = "gus_bdl"
    name = "GUS – Bank Danych Lokalnych"
    kind = SourceKind.statistics
    description = (
        "Oficjalna statystyka publiczna GUS (Bank Danych Lokalnych): głównie ROCZNE dane dla Polski i 16 "
        "województw – ludność i demografia, wynagrodzenia i dochody, rynek pracy, liczba podmiotów "
        "gospodarczych (REGON), turystyka i noclegi, infrastruktura handlowa (sklepy, targowiska), roczna "
        "sprzedaż detaliczna. Używaj do twardych, cytowalnych liczb o wielkości rynku, sile nabywczej i "
        "różnicach regionalnych: najpierw gus_bdl_find_variables (id zmiennej), potem gus_bdl_variable_data "
        "(szereg gotowy do calculate_trend); powiatów i gmin te narzędzia nie pobierają, więc dla miasta "
        "użyj jego województwa (np. Kraków → małopolskie). Ograniczenia: dane z opóźnieniem (zwykle do "
        "ostatniego pełnego roku), a dane miesięczne i kwartalne są rozbite na osobne zmienne – do "
        "MIESIĘCZNYCH trendów sprzedaży detalicznej lepszy jest Eurostat."
    )
    capabilities = [
        "Wyszukiwanie wskaźników GUS po frazie (tematy i zmienne BDL), z gotowymi id kluczowych "
        "wskaźników: ludność, wynagrodzenia, sprzedaż detaliczna",
        "Roczne szeregi do 15 lat dla Polski, 16 województw albo jednego województwa w formacie "
        "{period, value} dla calculate_trend",
        "Flagi jakości GUS: szacunki wstępne, zmiany metodologii, braki danych (bez sztucznych zer)",
        "Działa bez klucza; GUS_BDL_CLIENT_ID (nagłówek X-ClientId) podnosi limity zapytań",
    ]
    homepage = "https://bdl.stat.gov.pl/bdl/start"

    def __init__(self, http: HttpJson | None = None, *, min_interval: float | None = None) -> None:
        client_id = (os.getenv(CLIENT_ID_ENV) or "").strip()
        if http is None:
            http = HttpJson(headers={"X-ClientId": client_id} if client_id else None)
        self._http = http
        # Documented limits: 5 req/s anonymous, 10 req/s with a key (kept with a margin).
        self._min_interval = (0.12 if client_id else 0.25) if min_interval is None else min_interval
        self._subject_names: dict[str, str] = dict(_KNOWN_SUBJECTS)

    # ------------------------------------------------------------ tools

    def tools(self) -> list[Tool]:
        return [
            Tool(
                name="gus_bdl_find_variables",
                description=(
                    "Szuka wskaźników w GUS BDL po polskiej frazie – fragmencie nazwy tematu lub zmiennej, "
                    "np. 'ludność', 'wynagrodzenia brutto', 'sprzedaż detaliczna', 'podmioty gospodarki "
                    "narodowej', 'turystyczne obiekty noclegowe', 'sklepy'. Nie wpisuj regionu ani roku "
                    "(wybierasz je w gus_bdl_variable_data; z frazy są usuwane). Zwraca variables: lista {id, "
                    "name, subject_id, subject, unit, level} – id przekaż do gus_bdl_variable_data; level to "
                    "najniższy dostępny poziom terytorialny (0 Polska, 2 województwa, 3 regiony, 5 powiaty, "
                    "6 gminy), więc level ≥ 2 oznacza dane dla województw; pole split oznacza zmienną "
                    "rozbitą na miesiące/kwartały (osobne id na każdy okres). Zwraca też subjects: inne "
                    "pasujące tematy – wywołaj ponownie z subject_id, żeby zobaczyć ich zmienne. "
                    "Wyszukiwarka GUS dopasowuje dosłowny fragment tekstu: gdy brak wyników, użyj krótszej "
                    "frazy lub rdzenia słowa (np. 'wynagrodz', 'turyst')."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": (
                                "Fraza po polsku (fragment nazwy wskaźnika). Przy podanym subject_id może "
                                "być pusta – wtedy zwraca wszystkie zmienne tematu."
                            ),
                        },
                        "subject_id": {
                            "type": "string",
                            "pattern": "^[Pp][0-9]{1,6}$",
                            "description": (
                                "Opcjonalnie id tematu (np. 'P2497') z pola subjects lub subject_id "
                                "poprzedniego wyniku – zwraca zmienne tylko tego tematu, zawężone frazą "
                                "(gdy fraza nic nie znajdzie – wszystkie zmienne tematu)."
                            ),
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _MAX_LIMIT,
                            "description": (
                                f"Ile zmiennych zwrócić; domyślnie {_DEFAULT_LIMIT}, maks. {_MAX_LIMIT}."
                            ),
                        },
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
                handler=self._find_variables,
                tags=["statistics"],
            ),
            Tool(
                name="gus_bdl_variable_data",
                description=(
                    "Pobiera ROCZNE wartości jednej zmiennej GUS BDL dla Polski, 16 województw albo jednego "
                    "województwa. Wejście: variable_id (z gus_bdl_find_variables); area 'polska' (domyślnie) "
                    "lub 'wojewodztwa' (tylko gdy level zmiennej ≥ 2); wojewodztwo – jedno województwo "
                    "zamiast 16 (np. 'małopolskie' dla Krakowa; powiatów i gmin brak); last_years – liczba "
                    "ostatnich dostępnych lat (domyślnie 6, maks. 15) albo years – konkretne lata, które "
                    "mają pierwszeństwo. Zwraca: variable (nazwa), measure_unit, last_update oraz units – "
                    "dla każdej jednostki unit_name i series [{period: 'RRRR', value}] (dla zmiennej "
                    "jednego miesiąca period to 'RRRR-MM') gotowe do calculate_trend; flagi jakości GUS "
                    "(np. 'szacunek wstępny') są w flags, a lata bez danych w missing (nie ma ich w series, "
                    "to nie są zera)."
                ),
                input_schema={
                    "type": "object",
                    "properties": {
                        "variable_id": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Id zmiennej z gus_bdl_find_variables, np. 64428.",
                        },
                        "area": {
                            "type": "string",
                            "enum": ["polska", "wojewodztwa"],
                            "description": (
                                "Zasięg: 'polska' (domyślnie, jeden szereg) albo 'wojewodztwa' (16 szeregów)."
                            ),
                        },
                        "wojewodztwo": {
                            "type": "string",
                            "enum": list(_VOIVODESHIPS),
                            "description": (
                                "Opcjonalnie jedno województwo – zwraca tylko jego szereg (area jest wtedy "
                                "pomijane). Dla miasta podaj jego województwo, np. Kraków → 'małopolskie'."
                            ),
                        },
                        "last_years": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _MAX_YEARS,
                            "description": (
                                f"Ile ostatnich dostępnych lat; domyślnie {_DEFAULT_YEARS}, maks. {_MAX_YEARS}. "
                                "Ignorowane, gdy podano years."
                            ),
                        },
                        "years": {
                            "type": "array",
                            "items": {"type": "integer", "minimum": _MIN_YEAR, "maximum": date.today().year},
                            "minItems": 1,
                            "maxItems": _MAX_YEARS,
                            "description": (
                                "Opcjonalnie konkretne lata, np. [2015, 2020, 2025]; mają pierwszeństwo."
                            ),
                        },
                    },
                    "required": ["variable_id"],
                    "additionalProperties": False,
                },
                handler=self._variable_data,
                tags=["statistics"],
            ),
        ]

    # ------------------------------------------------------------ HTTP

    def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        endpoint = _endpoint(path)
        paused = _GUARD.blocked_for(endpoint)
        if paused > 0:
            raise _limit_error(paused)
        _GUARD.wait(self._min_interval)
        try:
            return self._http.get(BASE_URL + path, {**_COMMON, **(params or {})}, label=_LABEL)
        except ToolError as e:
            message = str(e)
            if "HTTP 429" in message:
                _GUARD.block(endpoint, _PAUSE_AFTER_429)
                raise _limit_error(_PAUSE_AFTER_429) from None
            if "HTTP 400" in message:
                raise ToolError(
                    "GUS BDL odrzucił zapytanie (HTTP 400) – popraw parametry: id zmiennej lub tematu z "
                    "gus_bdl_find_variables, lata z dostępnego zakresu, fraza bez znaków specjalnych."
                ) from None
            raise

    def _optional(
        self, path: str, params: dict[str, Any] | None, failed: list[tuple[str, ToolError]], what: str
    ) -> Any:
        """A request the tool can do without: on failure record why and return None."""
        try:
            return self._get(path, params)
        except ToolError as e:
            failed.append((what, e))
            return None

    def _remember(self, subject_id: str, name: str) -> None:
        if len(self._subject_names) > 5000:  # tiny cache, never grows unbounded
            self._subject_names = dict(_KNOWN_SUBJECTS)
        self._subject_names[subject_id] = name

    def _subjects_from(self, raw: Any) -> list[dict[str, str]]:
        """Subjects with variables from a /subjects/search page (and remember all names)."""
        out = []
        for s in _results(raw):
            sid, name = s.get("id"), s.get("name")
            if not sid or not name:
                continue
            self._remember(sid, name)
            if s.get("hasVariables"):
                out.append({"id": sid, "name": name})
        return out

    def _subject_details(
        self, subject_id: str, failed: list[tuple[str, ToolError]], *, check_exists: bool = False
    ) -> dict[str, Any] | None:
        """Name, dimensions and methodology of a subject; context only, so failures are tolerated."""
        try:
            raw = self._get(f"/subjects/{subject_id}")
        except ToolError as e:
            if check_exists and "HTTP 404" in str(e):
                raise ToolError(
                    f"GUS BDL: nie ma tematu {subject_id}. Podaj id tematu z pola subjects wyniku "
                    "gus_bdl_find_variables (np. 'P2497')."
                ) from None
            failed.append((f"opis tematu {subject_id}", e))
            return None
        if isinstance(raw, dict) and raw.get("name"):
            self._remember(subject_id, raw["name"])
            return raw
        return None

    # ------------------------------------------------------------ gus_bdl_find_variables

    def _find_variables(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        notes: list[str] = []
        failed: list[tuple[str, ToolError]] = []
        raw_query = _query_arg(payload)
        subject_id = _subject_arg(payload)
        limit = _count_arg(payload, "limit", _DEFAULT_LIMIT, _MAX_LIMIT, notes)
        query, dropped = _clean_query(raw_query)
        if dropped:
            notes.append(
                f"Pominięto w frazie: {', '.join(dropped)} – region i lata wybierasz w gus_bdl_variable_data "
                "(wojewodztwo, years)."
            )
        if subject_id:
            return self._subject_variables(subject_id, query, limit, notes)
        if len(query) < 2:
            if dropped:
                raise ToolError(
                    "Fraza zawiera tylko region lub lata – wpisz temat, np. 'ludność', 'wynagrodzenia brutto', "
                    "'turystyczne obiekty noclegowe'; region i lata wybierasz w gus_bdl_variable_data."
                )
            raise ToolError(
                "Podaj frazę (min. 2 znaki), np. 'wynagrodzenia brutto', 'ludność' albo 'sprzedaż "
                "detaliczna', lub subject_id tematu, którego zmienne chcesz zobaczyć."
            )

        phrase = query.lower()
        stems = _query_stems(query)
        page = {"page-size": _PAGE_SIZE}
        subj_raw = self._optional("/subjects/search", {"name": query, **page}, failed, "wyszukiwanie tematów")
        var_raw = self._optional("/variables/search", {"name": query, **page}, failed, "wyszukiwanie zmiennych")
        if subj_raw is None and var_raw is None:
            raise failed[-1][1]
        subjects = self._subjects_from(subj_raw)
        found = _results(var_raw)
        totals = [_total(subj_raw), _total(var_raw)]

        # Literal phrase matching misses other inflections ("wynagrodzenie" vs
        # "wynagrodzenia", "noclegi" vs "noclegów"): retry the subjects once with
        # a stem of the key word - also when variables were found, since subject
        # names are the only context for names like "ogółem".
        if subj_raw is not None and len(subjects) < 3:
            stem = _fallback_stem(query)
            if stem and stem != phrase:
                more_raw = self._optional(
                    "/subjects/search", {"name": stem, **page}, failed, f"wyszukiwanie tematów '{stem}'"
                )
                more = self._subjects_from(more_raw)
                known = {s["id"] for s in subjects}
                subjects += [s for s in more if s["id"] not in known]
                totals[0] = max(totals[0], _total(more_raw))
                if more:
                    notes.append(
                        f"Tematy szukano też po rdzeniu '{stem}' (wyszukiwarka GUS nie odmienia słów)."
                    )

        subjects.sort(key=lambda s: -_score(s["name"], stems, phrase))
        expanded: dict[str, Any] | None = None
        candidates: list[dict[str, Any]] = []
        if subjects and _hit_ratio(subjects[0]["name"], stems) >= 0.5:
            best = subjects[0]
            listing = self._optional(
                "/variables", {"subject-id": best["id"], **page}, failed, f"lista zmiennych tematu {best['id']}"
            )
            if listing is not None:
                expanded = best
                candidates += _results(listing)
        candidates += found

        ranked = self._rank(candidates, stems, phrase, _featured(stems, phrase))
        variables = ranked[:limit]
        others = [s for s in subjects if s is not expanded][:_MAX_SUBJECTS_SHOWN]

        if any("split" in v for v in variables):
            notes.append(_SPLIT_NOTE)
        if not variables and not others:
            notes.append(
                "Brak wyników. Użyj krótszej frazy lub rdzenia słowa (np. 'wynagrodz', 'turyst', 'sklep') "
                "albo sformułowania jak w nazwach GUS (np. 'podmioty gospodarki narodowej')."
            )
        elif not variables:
            notes.append(
                "Brak pasujących zmiennych – wywołaj gus_bdl_find_variables z subject_id jednego z tematów "
                "z pola subjects, żeby zobaczyć jego zmienne."
            )
        elif len(ranked) > limit or totals[1] > len(found) or totals[0] > _PAGE_SIZE:
            notes.append(
                f"Wyników jest więcej (tematy: {totals[0]}, zmienne: {totals[1]}) – pokazano najlepiej "
                "dopasowane; doprecyzuj frazę albo przejrzyj temat przez subject_id."
            )
        if failed:
            notes.append(_skipped_note(failed))
        return source_result(
            self,
            url=_api_url("/variables/search", {"name": query, **page}),
            data={"variables": variables, "subjects": others},
            notes=notes,
        )

    def _subject_variables(self, subject_id: str, query: str, limit: int, notes: list[str]) -> dict[str, Any]:
        failed: list[tuple[str, ToolError]] = []
        details = self._subject_details(subject_id, failed, check_exists=True)
        subject = (details or {}).get("name") or self._subject_names.get(subject_id)
        dims = (details or {}).get("dimensions") or None
        listing: dict[str, Any] = {"subject-id": subject_id, "page-size": _PAGE_SIZE}
        if query:
            path, params = "/variables/search", {**listing, "name": query}
        else:
            path, params = "/variables", listing
        raw = self._get(path, params)
        results = _results(raw)
        stems, phrase = _query_stems(query), query.lower()
        if query and not results:
            # The phrase often repeats the subject's own topic, which variable
            # names do not contain: show the whole subject instead of nothing.
            everything = self._optional("/variables", listing, failed, f"lista zmiennych tematu {subject_id}")
            if _results(everything):
                notes.append(
                    f"Fraza '{query}' nie pasuje do nazw zmiennych tematu – pokazano wszystkie jego zmienne."
                )
                path, params, raw, results = "/variables", listing, everything, _results(everything)
                stems, phrase = [], ""
        ranked = self._rank(results, stems, phrase, [], dims=dims, with_subject=False)
        variables = ranked[:limit]
        if not variables:
            notes.append(
                "Brak zmiennych dla tej frazy w temacie – wywołaj z pustą frazą, żeby zobaczyć wszystkie."
            )
        elif len(ranked) > limit or _total(raw) > len(results):
            notes.append(
                f"Temat ma {max(_total(raw), len(results))} pasujących zmiennych – pokazano "
                f"{len(variables)}; zawęź frazą lub zwiększ limit."
            )
        if any("split" in v for v in variables):
            notes.append(_SPLIT_NOTE)
        if failed:
            notes.append(_skipped_note(failed))
        data: dict[str, Any] = {"subject_id": subject_id, "subject": subject, "variables": variables}
        return source_result(self, url=_api_url(path, params), data=data, notes=notes)

    def _rank(
        self,
        raw_variables: list[dict[str, Any]],
        stems: list[str],
        phrase: str,
        featured: list[dict[str, Any]],
        *,
        dims: list[str] | None = None,
        with_subject: bool = True,
    ) -> list[dict[str, Any]]:
        """Score, de-duplicate and collapse split variables; best first, uncapped."""
        scored: list[tuple[float, dict[str, Any], _Split | None]] = []
        seen: set[Any] = set()
        for entry in featured:
            seen.add(entry["id"])
            text = f"{entry['subject']} {entry['name']}"
            score = _score(text, stems, phrase) + _FEATURED_BONUS + 0.3 * text.count("ogółem")
            scored.append((score, entry, None))
        for variable in raw_variables:
            if variable.get("id") in seen:
                continue
            seen.add(variable.get("id"))
            subject = self._subject_names.get(variable.get("subjectId") or "") if with_subject else None
            entry, split = _variable_entry(variable, subject, dims)
            if not with_subject:
                entry.pop("subject_id", None)
            text = f"{subject or ''} {entry['name']}"
            score = _score(text, stems, phrase) + 0.3 * entry["name"].count("ogółem")
            if split is not None:
                score -= 1.5
            scored.append((score, entry, split))

        scored.sort(key=lambda item: -item[0])  # stable: API order breaks ties
        out: list[dict[str, Any]] = []
        groups: set[tuple[Any, ...]] = set()
        for _, entry, split in scored:
            if split is not None:
                key = (entry.get("subject_id"), entry["unit"], split.key)
                if key in groups:
                    continue
                groups.add(key)
                entry["split"] = f"osobna zmienna na każdy okres ({split.kind}); to id dotyczy: {split.label}"
            out.append(entry)
        return out

    # ------------------------------------------------------------ gus_bdl_variable_data

    def _variable_data(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        notes: list[str] = []
        failed: list[tuple[str, ToolError]] = []
        variable_id = _int_arg(payload, "variable_id")
        if variable_id is None or variable_id < 1:
            raise ToolError("Podaj variable_id – liczbowe id zmiennej z gus_bdl_find_variables (np. 64428).")
        area = str(payload.get("area") or "polska").strip().lower()
        if area not in _AREAS:
            raise ToolError(
                "Parametr area musi mieć wartość 'polska' albo 'wojewodztwa'; jedno województwo wybierz "
                "parametrem wojewodztwo (np. 'małopolskie'). Powiatów i gmin to narzędzie nie pobiera – dla "
                "miasta użyj jego województwa (np. Kraków → małopolskie)."
            )
        area = "wojewodztwa" if _AREAS[area] == 2 else "polska"
        voivodeship = _voivodeship_arg(payload)
        if voivodeship:
            if payload.get("area") and area == "polska":
                notes.append(
                    f"Podano wojewodztwo, więc zwrócono tylko {voivodeship}; dla całej Polski wywołaj bez "
                    "wojewodztwo (area='polska')."
                )
            area = "wojewodztwa"
        unit_level = _AREAS[area]
        years = _years_arg(payload)
        last_years = 0  # ignored when explicit years are given
        if years is None:
            last_years = _count_arg(payload, "last_years", _DEFAULT_YEARS, _MAX_YEARS, notes)

        try:
            details = self._get(f"/variables/{variable_id}")
        except ToolError as e:
            if "HTTP 404" in str(e):
                raise ToolError(
                    f"GUS BDL: nie ma zmiennej o id {variable_id}. Znajdź poprawne id narzędziem "
                    "gus_bdl_find_variables."
                ) from None
            raise
        details = details if isinstance(details, dict) else {}
        level = details.get("level")
        if unit_level == 2 and isinstance(level, int) and level < 2:
            raise ToolError(
                f"Zmienna {variable_id} jest dostępna tylko na poziomie: {_LEVEL_NAMES.get(level, level)}. "
                "Użyj area='polska' bez wojewodztwo."
            )

        subject_id = details.get("subjectId") or ""
        subject = self._subject_details(subject_id, failed) if subject_id else None
        subject_name = (subject or {}).get("name") or self._subject_names.get(subject_id)
        parts = _parts(details)
        var_name = _join(parts, (subject or {}).get("dimensions") or None)
        full_name = f"{subject_name} – {var_name}" if subject_name else var_name
        split = next((p for p in parts if _period_kind(p)), None)
        month = _month_number(split) if split else None

        available = sorted({int(y) for y in details.get("years") or [] if str(y).isdigit()})
        wanted: list[int] | None
        if years:
            wanted = years
            if available:
                absent = [y for y in years if y not in available]
                wanted = [y for y in years if y in available]
                if not wanted:
                    raise ToolError(
                        f"Zmienna {variable_id} ma dane za lata {available[0]}–{available[-1]}; "
                        "podaj lata z tego zakresu albo użyj last_years."
                    )
                if absent:
                    notes.append(
                        f"Pominięto lata bez danych w BDL: {', '.join(map(str, absent))} "
                        f"(dostępne {available[0]}–{available[-1]})."
                    )
        else:
            wanted = available[-last_years:] if available else None

        params: dict[str, Any] = {"unit-level": unit_level, "year": wanted}
        if unit_level == 2:
            params["page-size"] = 20
        raw = self._get(f"/data/by-variable/{variable_id}", params)
        units, empty = self._parse_units(raw, wanted, last_years, month)
        if unit_level == 2:
            units.sort(key=lambda u: _pl_key(u["unit_name"]))
        if voivodeship:
            units = [u for u in units if _fold(u["unit_name"]) == _fold(voivodeship)]
        units = units[:_MAX_UNITS]
        if not any(u["series"] for u in units):
            # Seen live: a monthly variable answers only placeholder zeros with
            # attrId 4/91 for Poland. Say why, and suggest what was not tried.
            reasons = sorted({why for u in units for why in u.get("missing", {}).values()} | set(empty.values()))
            where = f"województwa {voivodeship}" if voivodeship else f"area='{area}'"
            tries = ["bez years (ostatnie dostępne lata)"] if years else []
            if area == "polska" and isinstance(level, int) and level >= 2:
                tries.append("area='wojewodztwa'")
            elif area == "wojewodztwa":
                tries.append("area='polska'")
            tries.append("innej zmiennej z gus_bdl_find_variables")
            raise ToolError(
                f"Brak danych zmiennej {variable_id} dla {where} w wybranych latach"
                + (f" (GUS: {'; '.join(reasons)})" if reasons else "")
                + f". Spróbuj: {', '.join(tries)}."
                + (" Do miesięcznych trendów sprzedaży lepszy jest Eurostat." if split else "")
            )

        if empty:
            gaps = ", ".join(f"{p} ({why})" for p, why in empty.items())
            notes.append(f"Brak danych GUS dla wszystkich jednostek za: {gaps} – te okresy pominięto.")
        flags = {f for u in units for f in u.get("flags", {}).values()}
        if _FLAGS[_PROVISIONAL] in flags:
            notes.append(
                "Pole flags zawiera oznaczenia jakości GUS – 'szacunek wstępny' to wartość, którą GUS "
                "może jeszcze zrewidować."
            )
        elif flags:
            notes.append("Pole flags zawiera oznaczenia jakości GUS (np. zmiana metodologii) – uwzględnij je.")
        if any(u.get("missing") for u in units):
            notes.append(
                "Lata z pola missing pominięto w series (brak danych w GUS) – nie traktuj ich jako zera."
            )
        if month:
            notes.append(
                f"Ta zmienna to wartości za miesiąc '{split}' w kolejnych latach (okresy RRRR-MM); BDL trzyma "
                "każdy miesiąc jako osobną zmienną – do trendów miesięcznych lepszy jest Eurostat."
            )
        elif split:
            notes.append(
                f"Ta zmienna dotyczy tylko okresu '{split}' w kolejnych latach (period RRRR = ten fragment "
                "roku); BDL trzyma każdy okres jako osobną zmienną – do trendów miesięcznych lepszy jest "
                "Eurostat."
            )
        if area == "wojewodztwa" and "sprzedaż detaliczna" in (subject_name or "").lower():
            notes.append(_SEAT_NOTE)
        description = _clip(str((subject or {}).get("description") or ""), _NOTE_CHARS)
        if description:
            notes.append(f"Uwaga metodologiczna GUS: {description}")
        if failed:
            notes.append(_skipped_note(failed))

        data: dict[str, Any] = {
            "variable_id": variable_id,
            "variable": full_name,
            "subject_id": subject_id or None,
            "measure_unit": _unit(details.get("measureUnitName")),
            "area": area,
        }
        last_update = str((subject or {}).get("lastUpdate") or "")[:10]
        if last_update:
            data["last_update"] = last_update
        data["units"] = units
        return source_result(
            self, url=_api_url(f"/data/by-variable/{variable_id}", params), data=data, notes=notes
        )

    @staticmethod
    def _parse_units(
        raw: Any, wanted: list[int] | None, last_years: int, month: int | None = None
    ) -> tuple[list[dict[str, Any]], dict[str, str]]:
        """Units with aligned series, plus periods that no unit has data for (period -> reason)."""
        parsed = []
        for unit in _results(raw):
            values: dict[str, tuple[float | int, str | None]] = {}
            missing: dict[str, str] = {}
            for v in unit.get("values") or []:
                if not isinstance(v, dict):
                    continue
                period = str(v.get("year") or "").strip()
                if not period:
                    continue
                attr = v.get("attrId")
                if attr in _NO_DATA:
                    missing[period] = _NO_DATA[attr]
                    continue
                try:
                    value = _num(v.get("val"))
                except (TypeError, ValueError):
                    missing[period] = "brak wartości liczbowej"
                    continue
                flag = None if attr in _PLAIN or attr is None else _FLAGS.get(attr, f"atrybut BDL {attr}")
                values[period] = (value, flag)
            name = str(unit.get("name") or unit.get("id") or "?").strip()
            parsed.append((name.capitalize() if name.isupper() else name, values, missing))

        # Same periods for every unit: the requested years, or the last N with data.
        if wanted is not None:
            periods = [str(y) for y in wanted]
        else:
            periods = sorted({p for _, values, _ in parsed for p in values})[-last_years:]

        def label(period: str) -> str:
            # A one-month variable sits on a yearly axis: 2025 means that month of 2025.
            return f"{period}-{month:02d}" if month else period

        # With many units, a period nobody has data for is reported once, not 16 times.
        empty: dict[str, str] = {}
        if len(parsed) > 1:
            for p in periods:
                if not any(p in values for _, values, _ in parsed):
                    reasons = {missing.get(p, "brak danych") for _, _, missing in parsed}
                    empty[label(p)] = reasons.pop() if len(reasons) == 1 else "brak danych"
            periods = [p for p in periods if label(p) not in empty]

        out = []
        for name, values, missing in parsed:
            unit_out: dict[str, Any] = {
                "unit_name": name,
                "series": [{"period": label(p), "value": values[p][0]} for p in periods if p in values],
            }
            flags = {label(p): values[p][1] for p in periods if p in values and values[p][1]}
            gaps = {label(p): missing.get(p, "brak danych") for p in periods if p not in values}
            if flags:
                unit_out["flags"] = flags
            if gaps:
                unit_out["missing"] = gaps
            out.append(unit_out)
        return out, empty
