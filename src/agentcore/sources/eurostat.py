"""Eurostat: official EU statistics that put a brand's trends in market context.

The model gets ONE curated tool, `eurostat_indicator`, instead of raw dataset
codes: it picks an indicator and a category from INDICATORS below, we build
the query, parse the JSON-stat answer and return a series that can go straight
into calculate_trend, with labels, observation flags and a citable URL.

API facts this module relies on (checked against the live API, Dec 2026):
  * GET {API_URL}/{dataset}?{dimension}={code}&...&lastTimePeriod=N&format=JSON&lang=EN
    returns JSON-stat 2.0: "value" and "status" are dicts keyed by the flat
    row-major index over the "id"/"size" dimensions; missing cells are absent.
  * lastTimePeriod=N selects the N newest periods of the whole dataset, not of
    the selected series. Series published later (detailed retail categories,
    some countries) therefore end with empty cells, so we fetch a few extra
    periods and cut the window at the newest observed value. A series that
    stopped long ago (e.g. BA retail ends 17 months before the dataset) gets
    one more request sized to its actual lag.
  * "status" strings hold observation flags as letters ("p", "e", "bp") and,
    after a bar, a confidentiality status ("|C", labelled "|confidential");
    confidential cells have no value (e.g. IE online retail is all "|C").
  * Many countries flag every recent period (BE, DE, ES, AT: all "p"), so flag
    and gap lists are compacted into "first..last" runs.
  * Unknown codes are not HTTP errors: e.g. geo=XX returns an empty dataset
    (0 in "size" for that dimension, no values).
  * HICP moved to ECOICOP ver. 2 in 2026: prc_hicp_manr stops at 2025-12; the
    live dataset is prc_hicp_minr (dimension coicop18, all items = TOTAL).
  * Online purchases: isoc_ec_ibuy ended in 2019; isoc_ec_ib20 covers 2020+.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..tools import Tool, ToolContext, ToolError
from .base import DataSource, SourceKind, source_result
from .http import HttpJson

API_URL = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data"
DATASET_PAGE = "https://ec.europa.eu/eurostat/databrowser/view/{dataset}/default/table"


@dataclass(frozen=True)
class Category:
    code: str  # Eurostat code in the indicator's category dimension
    label: str  # Polish; listed in the tool description and returned with data
    note: str = ""  # Polish caveat added to the result notes


@dataclass(frozen=True)
class Indicator:
    dataset: str
    label: str  # Polish name
    unit: str  # Polish one-liner on the unit, for the tool description
    frequency: str  # "monthly" | "annual"
    filters: dict[str, str]  # fixed codes of all dimensions except category, geo, time
    category_dim: str  # dimension that holds Category.code
    categories: dict[str, Category]  # the first entry is the default
    reading: str  # Polish hint on how to read the values (first note)


def _categories(*rows: tuple[str, ...]) -> dict[str, Category]:
    return {key: Category(*rest) for key, *rest in rows}


# ---------------------------------------------------------------------------
# Curated mapping: indicator -> dataset and fixed filters; category -> code.
# Every category below was checked live to have recent data for PL and
# EU27_2020. Retail breakdowns that Eurostat does not publish for PL
# (G47_NF_CLTH clothing, G47_NF_HLTH pharmacy/cosmetics, G47_NFOOD) are left out.
# ---------------------------------------------------------------------------
INDICATORS: dict[str, Indicator] = {
    "retail_sales": Indicator(
        dataset="sts_trtu_m",
        label="Sprzedaż detaliczna – wolumen w cenach stałych",
        unit="indeks 2021=100, wyrównany sezonowo i kalendarzowo",
        frequency="monthly",
        filters={"freq": "M", "indic_bt": "VOL_SLS", "s_adj": "SCA", "unit": "I21"},
        category_dim="nace_r2",
        categories=_categories(
            # key, NACE Rev. 2 code, Polish label[, caveat]
            ("total", "G47", "handel detaliczny ogółem (bez pojazdów)"),
            ("food", "G47_FOOD", "żywność, napoje i wyroby tytoniowe"),
            ("non_food", "G47_NFOOD_X_G473", "towary nieżywnościowe (bez paliw)"),
            ("fuel", "G473", "paliwa na stacjach"),
            (
                "supermarkets",
                "G4711",
                "sklepy niewyspecjalizowane z przewagą żywności (super- i hipermarkety, dyskonty)",
            ),
            ("electronics", "G474", "sprzęt IT, telekomunikacyjny i RTV w sklepach specjalistycznych"),
            ("household", "G475", "wyposażenie domu: meble, AGD, oświetlenie, tekstylia, artykuły żelazne i farby"),
            ("culture_recreation", "G476", "książki, prasa, artykuły sportowe, gry i zabawki"),
            (
                "other_specialised",
                "G477",
                "pozostałe sklepy specjalistyczne łącznie: odzież, obuwie, apteki, kosmetyki, kwiaty, biżuteria",
                "Eurostat nie publikuje dla PL osobnych serii odzieży ani aptek; G477 łączy odzież, obuwie, apteki, "
                "kosmetyki, kwiaty, biżuterię i in.",
            ),
            (
                "online",
                "G4791",
                "sprzedaż wysyłkowa i przez Internet",
                "G4791 to firmy, dla których sprzedaż wysyłkowa lub internetowa jest główną działalnością; sprzedaż "
                "online sieci stacjonarnych liczy się w ich branżach, więc to nie jest cały rynek e-commerce. "
                "Seria jest wąska i zmienna: skokowa zmiana poziomu (np. po przeklasyfikowaniu dużej firmy) nie "
                "zawsze ma flagę przerwy, więc nagły skok potwierdź w innym źródle, zanim uznasz go za trend.",
            ),
        ),
        reading=(
            "Indeks wolumenu sprzedaży w cenach stałych (2021=100), wyrównany sezonowo i kalendarzowo: porównuj "
            "dynamikę w czasie (r/r = wartość wobec tej sprzed 12 mies.), nie poziomy między kategoriami czy krajami."
        ),
    ),
    "consumer_confidence": Indicator(
        dataset="ei_bsco_m",
        label="Koniunktura konsumencka – badanie Komisji Europejskiej",
        unit="saldo odpowiedzi w pkt od -100 do 100, wyrównane sezonowo",
        frequency="monthly",
        filters={"freq": "M", "s_adj": "SA", "unit": "BAL"},
        category_dim="indic",
        categories=_categories(
            (
                "confidence",
                "BS-CSMCI",
                "wskaźnik ufności konsumentów",
                "Wskaźnik ufności to średnia sald 4 pytań: sytuacja finansowa gospodarstwa (ostatnie i następne "
                "12 mies.), ogólna sytuacja gospodarcza kraju (następne 12 mies.), plany większych zakupów.",
            ),
            ("major_purchases", "BS-MP-NY", "plany większych zakupów w ciągu 12 mies."),
            ("financial_situation", "BS-FS-NY", "oczekiwana sytuacja finansowa gospodarstwa w ciągu 12 mies."),
            ("price_expectations", "BS-PT-NY", "oczekiwania cenowe na 12 mies. (wyżej = silniejszy wzrost cen)"),
            ("unemployment_expectations", "BS-UE-NY", "oczekiwania bezrobocia na 12 mies. (wyżej = więcej obaw)"),
            ("savings", "BS-SV-NY", "plany oszczędzania w ciągu 12 mies."),
        ),
        reading=(
            "Saldo = odsetek odpowiedzi pozytywnych minus negatywnych (od -100 do 100), wyrównane sezonowo; liczy "
            "się kierunek zmian. Wartości bywają ujemne, więc w calculate_trend patrz na kierunek i nachylenie, "
            "nie na zmianę procentową."
        ),
    ),
    "inflation": Indicator(
        dataset="prc_hicp_minr",
        label="Inflacja HICP – roczna zmiana cen",
        unit="% r/r, klasyfikacja COICOP 2018",
        frequency="monthly",
        filters={"freq": "M", "unit": "RCH_A"},
        category_dim="coicop18",
        categories=_categories(
            ("total", "TOTAL", "ogółem"),
            ("core", "TOT_X_NRG_FOOD", "inflacja bazowa (bez energii, żywności, alkoholu i tytoniu)"),
            ("food", "CP01", "żywność i napoje bezalkoholowe"),
            ("alcohol_tobacco", "CP02", "napoje alkoholowe i wyroby tytoniowe"),
            ("clothing_footwear", "CP03", "odzież i obuwie"),
            ("clothing", "CP031", "sama odzież (bez obuwia)"),
            ("housing_energy", "CP04", "mieszkanie, woda, energia elektryczna, gaz i opał"),
            ("furnishings", "CP05", "wyposażenie mieszkania i prowadzenie domu"),
            ("health", "CP06", "zdrowie"),
            ("transport", "CP07", "transport"),
            ("communication", "CP08", "informacja i komunikacja (sprzęt, oprogramowanie, usługi)"),
            ("recreation_culture", "CP09", "rekreacja, sport i kultura"),
            ("restaurants_hotels", "CP11", "restauracje i usługi noclegowe"),
            ("food_service", "CP111", "gastronomia: restauracje, kawiarnie, bary, stołówki (bez noclegów)"),
            ("personal_care", "CP131", "higiena osobista: kosmetyki, artykuły i usługi"),
            ("energy", "NRG", "energia"),
            ("services", "SERV", "usługi ogółem"),
        ),
        reading=(
            "Roczna stopa zmian cen w % (r/r): 3.5 = ceny o 3,5% wyższe niż rok wcześniej, wartość ujemna = spadek "
            "cen. W calculate_trend patrz na kierunek i nachylenie (pkt proc.), nie na zmianę procentową."
        ),
    ),
    "online_shoppers": Indicator(
        dataset="isoc_ec_ib20",
        label="Odsetek osób kupujących przez Internet",
        unit="% osób w wieku 16–74 lata, od 2020",
        frequency="annual",
        filters={"freq": "A", "ind_type": "IND_TOTAL", "unit": "PC_IND"},
        category_dim="indic_is",
        categories=_categories(
            ("last_12_months", "I_BLT12", "kupili coś przez Internet w ciągu ostatnich 12 mies."),
            ("last_3_months", "I_BUY3", "kupili coś przez Internet w ciągu ostatnich 3 mies."),
            (
                "frequent",
                "I_BF_HI",
                "kupili przez Internet 6 razy lub częściej w ciągu ostatnich 3 mies.",
                "Częstotliwość zakupów nie jest badana co roku (brak m.in. 2022 i 2024), więc punkty series nie są "
                "równo rozłożone w czasie; uwzględnij to przy calculate_trend.",
            ),
        ),
        reading=(
            "Odsetek wszystkich osób w wieku 16–74 lata (%), badanie roczne prowadzone od 2020 r.; zmiany opisuj "
            "w punktach procentowych."
        ),
    ),
}

DEFAULT_GEO = "PL"
DEFAULT_PERIODS_BACK = 24
MAX_PERIODS_BACK = 120
# Over-fetch so that series published later than the dataset's newest period
# still yield `periods_back` points (see the module docstring).
_EXTRA_PERIODS = {"monthly": 6, "annual": 2}
_FREQUENCY_PL = {"monthly": "miesięcznie", "annual": "rocznie"}
_MAX_LISTED = 12  # entries per flags / missing_periods list (after run compaction)

_ARGS = ("indicator", "category", "geo", "periods_back")
_GEO_RE = re.compile(r"^(?:[A-Z]{2}|EU27_2020)$")
# Common spellings the model may use -> Eurostat geo codes
_GEO_ALIASES = {"GR": "EL", "GB": "UK"}
# EU in English or Polish ("UE"), with or without 27 / 2020: EU, UE27, EU_27, eu-27-2020...
_EU_ALIAS_RE = re.compile(r"^(?:EU|UE)(?:_?27(?:_?2020)?)?$")
_GEO_HELP = (
    "Podaj 2-literowy kod kraju w notacji Eurostatu (np. PL, DE, CZ, FR; Grecja = EL) albo EU27_2020 dla średniej UE."
)

# Eurostat observation flags: fallback labels (responses usually carry their own).
# "|C" is the confidentiality part of a status string (see _flag_codes).
_FLAG_LABELS = {
    "|C": "confidential",
    "b": "break in time series",
    "c": "confidential",
    "d": "definition differs",
    "e": "estimated",
    "f": "forecast",
    "i": "value imputed",
    "n": "not significant",
    "p": "provisional",
    "r": "revised",
    "s": "Eurostat estimate",
    "u": "low reliability",
    "z": "not applicable",
}
_FLAG_MEANING_PL = {
    "|C": "dane poufne, Eurostat ich nie publikuje",
    "b": "przerwa w szeregu, porównania przez ten okres mogą być zaburzone",
    "c": "dane poufne, nieopublikowane",
    "d": "definicja odbiega od standardu",
    "e": "wartość szacunkowa",
    "f": "prognoza",
    "i": "wartość uzupełniona (imputowana) przez Eurostat",
    "n": "wartość nieistotna",
    "p": "dane wstępne, mogą zostać zrewidowane",
    "r": "dane zrewidowane",
    "s": "szacunek Eurostatu",
    "u": "niska wiarygodność",
    "z": "nie dotyczy",
}
_CONFIDENTIAL = frozenset({"c", "|C"})

_BAD_FORMAT = "Eurostat: nieoczekiwany format odpowiedzi (to nie jest JSON-stat). Spróbuj ponownie później."


# ---------------------------------------------------------------------------
# JSON-stat 2.0 reader
# ---------------------------------------------------------------------------
class JsonStat:
    """Minimal reader for one JSON-stat 2.0 dataset with any number of dimensions.

    "value"/"status" may be dicts keyed by the flat index (Eurostat) or dense
    lists; "status" may also be a single string for every cell. A dimension's
    "index" may be a dict (code -> position) or a list of codes, and may be
    omitted for a single-category dimension. Missing cells read as None.
    """

    def __init__(self, doc: Any) -> None:
        if not isinstance(doc, dict):
            raise ToolError(_BAD_FORMAT)
        try:
            self.ids: list[str] = [str(d) for d in doc["id"]]
            self.sizes: list[int] = [int(s) for s in doc["size"]]
            dimensions = doc["dimension"]
            if len(self.ids) != len(self.sizes) or not isinstance(dimensions, dict):
                raise ValueError("id/size/dimension mismatch")
            self.codes: dict[str, list[str]] = {}
            self.labels: dict[str, dict[str, str]] = {}
            for dim, size in zip(self.ids, self.sizes):
                category = (dimensions.get(dim) or {}).get("category") or {}
                codes = _category_codes(category)
                if len(codes) != size:
                    raise ValueError(f"dimension {dim}: {len(codes)} codes, size {size}")
                names = category.get("label") or {}
                self.codes[dim] = codes
                self.labels[dim] = {code: str(names.get(code, code)) for code in codes}
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ToolError(_BAD_FORMAT) from None

        self.label = str(doc.get("label") or "")
        self.updated = str(doc.get("updated") or "")
        self._positions = {dim: {code: i for i, code in enumerate(codes)} for dim, codes in self.codes.items()}
        # Row-major layout: the last dimension varies fastest.
        self._strides = [1] * len(self.sizes)
        for i in range(len(self.sizes) - 2, -1, -1):
            self._strides[i] = self._strides[i + 1] * self.sizes[i + 1]
        self._values = doc.get("value")
        self._status = doc.get("status")
        extension = doc.get("extension") if isinstance(doc.get("extension"), dict) else {}
        status_meta = extension.get("status") if isinstance(extension.get("status"), dict) else {}
        own_labels = status_meta.get("label") if isinstance(status_meta.get("label"), dict) else {}
        # Eurostat labels the confidentiality part with a bar too ("|C": "|confidential").
        own = {str(k): str(v).lstrip("|").strip() for k, v in own_labels.items()}
        self.flag_labels = {**_FLAG_LABELS, **{k: v for k, v in own.items() if v}}

    def label_of(self, dim: str, code: str) -> str | None:
        return self.labels.get(dim, {}).get(code)

    def flag_label(self, code: str) -> str:
        """Readable label of one flag code from _flag_codes ("p" -> "provisional")."""
        return self.flag_labels.get(code) or _FLAG_LABELS.get(code.lower()) or code.lstrip("|")

    def cell(self, coords: dict[str, str]) -> tuple[float | None, str | None]:
        """(value, status flag) at one code per dimension; (None, None) if absent."""
        flat = 0
        for dim, stride in zip(self.ids, self._strides):
            position = self._positions[dim].get(coords.get(dim, ""))
            if position is None:
                return None, None
            flat += position * stride
        return _number(_pick(self._values, flat)), _flag(_pick(self._status, flat))

    def series(self, select: dict[str, str], time_dim: str = "time") -> list[tuple[str, float | None, str | None]]:
        """(period, value, flag) for every period, all other dimensions fixed.

        A dimension left out of `select` must have exactly one category. Returns
        [] when a selected code is not in the response (Eurostat's "no data").
        """
        if time_dim not in self.codes:
            raise ToolError(_BAD_FORMAT)
        coords: dict[str, str] = {}
        for dim in self.ids:
            if dim == time_dim:
                continue
            codes = self.codes[dim]
            code = select.get(dim)
            if code is None:
                if len(codes) > 1:
                    raise ValueError(f"JSON-stat dimension {dim!r} has {len(codes)} categories; select one")
                if not codes:
                    return []
                code = codes[0]
            if code not in self._positions[dim]:
                return []
            coords[dim] = code
        return [(period, *self.cell({**coords, time_dim: period})) for period in self.codes[time_dim]]


def _category_codes(category: dict[str, Any]) -> list[str]:
    index = category.get("index")
    if isinstance(index, list):
        return [str(code) for code in index]
    if isinstance(index, dict):
        return [str(code) for code, _ in sorted(index.items(), key=lambda item: int(item[1]))]
    # JSON-stat lets a single-category dimension omit "index".
    return [str(code) for code in (category.get("label") or {})]


def _pick(container: Any, flat: int) -> Any:
    if isinstance(container, dict):
        return container.get(str(flat))
    if isinstance(container, list):
        return container[flat] if 0 <= flat < len(container) else None
    # JSON-stat allows one status string for every cell; values are never scalar.
    return container if isinstance(container, str) else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _flag(status: Any) -> str | None:
    if isinstance(status, str) and status.strip():
        return status.strip()
    return None


_Point = tuple[str, float | None, str | None]  # (time code, value, status) from JsonStat.series


def _observed(points: list[_Point]) -> list[int]:
    """Positions of the points that have a value."""
    return [i for i, (_, value, _) in enumerate(points) if value is not None]


def _flag_meaning(code: str) -> str:
    return _FLAG_MEANING_PL.get(code) or _FLAG_MEANING_PL.get(code.lower()) or "flaga Eurostatu"


def _flag_codes(status: str | None) -> list[str]:
    """Flag codes in one Eurostat status string.

    Observation flags are letters ("p", "bp"); a confidentiality status follows
    a bar and is kept with it ("|C", "p|C" -> ["p", "|C"]), so it never reads
    as an observation letter.
    """
    if not status:
        return []
    observation, bar, confidentiality = status.partition("|")
    codes = [letter for letter in dict.fromkeys(observation) if letter.isalpha()]
    if bar and confidentiality.strip():
        codes.append("|" + confidentiality.strip())
    return codes


def _compact(indices: list[int], periods: list[str]) -> list[str]:
    """Periods at sorted window `indices`; runs of 3+ consecutive ones become "first..last"."""
    out: list[str] = []
    start = 0
    for i in range(1, len(indices) + 1):
        if i == len(indices) or indices[i] != indices[i - 1] + 1:
            run = indices[start:i]
            if len(run) >= 3:
                out.append(f"{periods[run[0]]}..{periods[run[-1]]}")
            else:
                out.extend(periods[j] for j in run)
            start = i
    return out


_EUROSTAT_MONTH = re.compile(r"^(\d{4})-?M(\d{2})$")


def _period(code: str) -> str:
    """Normalize Eurostat time codes ("2026-08", legacy "2026M08", "2025")."""
    match = _EUROSTAT_MONTH.match(code)
    return f"{match.group(1)}-{match.group(2)}" if match else code


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _Query:
    indicator: str
    category: str
    geo: str
    periods_back: int
    notes: tuple[str, ...] = ()


def _parse_args(payload: Any) -> _Query:
    if not isinstance(payload, dict):
        raise ToolError("Wejście musi być obiektem z polami: indicator, category, geo, periods_back.")
    unknown = sorted(str(k) for k in payload if k not in _ARGS)
    if unknown:
        raise ToolError(
            f"Nieznane pole: {', '.join(unknown)}. Dozwolone: indicator, category, geo, periods_back "
            "(kraj podaj w geo, długość okresu w periods_back)."
        )

    indicator = _key(payload.get("indicator") or "")
    if indicator not in INDICATORS:
        shown = f" '{payload.get('indicator')}'" if indicator else ""
        raise ToolError(f"Nieznany lub brakujący indicator{shown}. Wybierz jeden z: {', '.join(INDICATORS)}.")
    spec = INDICATORS[indicator]
    default_category = next(iter(spec.categories))

    raw_category = payload.get("category")
    category = default_category if raw_category in (None, "") else _key(raw_category)
    if category not in spec.categories:
        raise ToolError(
            f"Kategoria '{raw_category}' nie pasuje do wskaźnika {indicator}. Dostępne: "
            f"{', '.join(spec.categories)}. Pomiń category, aby użyć domyślnej ({default_category})."
        )

    geo, geo_note = _normalize_geo(payload.get("geo"))
    periods_back = _parse_periods_back(payload.get("periods_back"))
    return _Query(indicator, category, geo, periods_back, (geo_note,) if geo_note else ())


def _key(raw: Any) -> str:
    """Lenient enum spelling: "Retail-Sales" / "retail sales" -> "retail_sales"."""
    return re.sub(r"[\s-]+", "_", str(raw).strip().lower())


def _normalize_geo(raw: Any) -> tuple[str, str | None]:
    """Eurostat geo code and an optional note when an alias was translated."""
    if raw is None or raw == "":
        return DEFAULT_GEO, None
    if not isinstance(raw, str):
        raise ToolError(f"Nieprawidłowy geo {raw!r}. {_GEO_HELP}")
    code = re.sub(r"[\s-]+", "_", raw.strip().upper())
    alias = _GEO_ALIASES.get(code)
    if alias is None and code != "EU27_2020" and _EU_ALIAS_RE.match(code):
        # Without this, "UE" (Polish for EU) would pass as a country code and return no data.
        alias = "EU27_2020"
    if alias:
        return alias, f"Kod geo {code} zamieniono na {alias} (kod używany przez Eurostat)."
    if not _GEO_RE.match(code):
        raise ToolError(f"Nieprawidłowy geo '{raw}'. {_GEO_HELP}")
    return code, None


def _parse_periods_back(raw: Any) -> int:
    if raw is None:
        return DEFAULT_PERIODS_BACK
    value = raw
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    elif isinstance(value, str) and value.strip().isdecimal():  # isdigit() would let "²" crash int()
        value = int(value.strip())
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_PERIODS_BACK:
        raise ToolError(
            f"periods_back musi być liczbą całkowitą od 1 do {MAX_PERIODS_BACK} (miesiące dla wskaźników "
            f"miesięcznych, lata dla online_shoppers). Pomiń pole, aby dostać {DEFAULT_PERIODS_BACK}."
        )
    return value


# ---------------------------------------------------------------------------
# Tool definition
# ---------------------------------------------------------------------------
def _tool_description() -> str:
    lines = [
        "Pobiera oficjalny szereg czasowy Eurostatu dla wskaźnika rynku konsumenckiego w kraju UE "
        "(domyślnie PL) albo dla średniej UE (geo=EU27_2020), np. do porównania PL z UE.",
        "Wejście: indicator (wymagany), category (opcjonalna, tylko z listy danego wskaźnika; domyślnie pierwsza), "
        "geo (domyślnie PL), periods_back (liczba ostatnich okresów, domyślnie 24).",
        "Wyjście: series [{period, value}] do przekazania wprost do calculate_trend, etykiety (zbiór, jednostka, "
        "kategoria, kraj, korekta sezonowa), flags {etykieta: okresy} (np. provisional = dane wstępne), "
        "missing_periods i notes; ciąg kolejnych okresów zapisany jako 2025-01..2025-12 obejmuje oba końce; "
        "source.url to strona zbioru do cytowania.",
        "Wskaźniki (indicator) i kategorie (category):",
    ]
    for key, spec in INDICATORS.items():
        categories = "; ".join(f"{name} = {cat.label}" for name, cat in spec.categories.items())
        lines.append(
            f"- {key}: {spec.label} ({_FREQUENCY_PL[spec.frequency]}, {spec.unit}; {spec.dataset}). "
            f"Kategorie: {categories.rstrip('.')}."
        )
    lines.append(
        "Ograniczenia: dane krajowe i branżowe, nie dla marek; publikacja z opóźnieniem 1–3 mies. "
        "(online_shoppers raz w roku); ostatnie okresy bywają wstępne."
    )
    return "\n".join(lines)


def _input_schema() -> dict[str, Any]:
    all_categories = list(dict.fromkeys(name for spec in INDICATORS.values() for name in spec.categories))
    defaults = ", ".join(f"{key} → {next(iter(spec.categories))}" for key, spec in INDICATORS.items())
    return {
        "type": "object",
        "properties": {
            "indicator": {
                "type": "string",
                "enum": list(INDICATORS),
                "description": "Wskaźnik; znaczenie i kategorie w opisie narzędzia.",
            },
            "category": {
                "type": "string",
                "enum": all_categories,
                "description": (
                    "Opcjonalna kategoria, tylko z listy wybranego wskaźnika (opis narzędzia). "
                    f"Domyślnie: {defaults}."
                ),
            },
            "geo": {
                "type": "string",
                "pattern": "^([A-Z]{2}|EU27_2020)$",
                "description": (
                    "Kod kraju Eurostatu: 2 litery (PL, DE, CZ, FR…; Grecja = EL) albo EU27_2020 = średnia UE. "
                    f"Domyślnie {DEFAULT_GEO}."
                ),
            },
            "periods_back": {
                "type": "integer",
                "minimum": 1,
                "maximum": MAX_PERIODS_BACK,
                "description": (
                    "Liczba ostatnich okresów: miesięcy dla wskaźników miesięcznych, lat dla online_shoppers. "
                    f"Domyślnie {DEFAULT_PERIODS_BACK}."
                ),
            },
        },
        "required": ["indicator"],
        "additionalProperties": False,
    }


class EurostatSource(DataSource):
    id = "eurostat"
    name = "Eurostat – statystyki UE"
    kind = SourceKind.statistics
    description = (
        "Oficjalne statystyki Eurostatu dla krajów UE i średniej UE: miesięczny wolumen sprzedaży detalicznej "
        "(ogółem, branże, e-commerce), koniunktura konsumencka, inflacja HICP według kategorii wydatków oraz roczny "
        "odsetek osób kupujących przez Internet. Używaj, by osadzić trend marki lub kategorii w kontekście popytu, "
        "nastrojów konsumentów i cen oraz by porównać Polskę z UE (geo=EU27_2020). Ograniczenia: dane krajowe "
        "i branżowe (nie dla marek ani produktów), publikowane z opóźnieniem 1–3 miesięcy (zakupy online raz "
        "w roku), a najnowsze okresy bywają wstępne."
    )
    capabilities = [
        "Sprzedaż detaliczna (wolumen, miesięcznie): ogółem, żywność, nieżywnościowe, paliwa, super- i hipermarkety, "
        "elektronika, wyposażenie domu, kultura i rekreacja, odzież/obuwie/apteki/kosmetyki łącznie, e-commerce",
        "Koniunktura konsumencka (miesięcznie): ufność konsumentów, plany większych zakupów, oczekiwania finansowe, "
        "cenowe i dotyczące bezrobocia, oszczędzanie",
        "Inflacja HICP r/r (miesięcznie, COICOP 2018): ogółem, bazowa, energia, usługi i główne grupy wydatków "
        "(żywność, odzież i obuwie, transport, restauracje i hotele i in.), osobno sama odzież i gastronomia",
        "Odsetek osób kupujących online (rocznie od 2020): w ciągu 12 i 3 miesięcy oraz częste zakupy",
        "Porównanie Polski z innymi krajami UE i średnią UE; szeregi gotowe dla calculate_trend",
    ]
    homepage = "https://ec.europa.eu/eurostat"

    def __init__(self, http: HttpJson | None = None) -> None:
        self._http = http or HttpJson()

    def tools(self) -> list[Tool]:
        return [
            Tool(
                name="eurostat_indicator",
                description=_tool_description(),
                input_schema=_input_schema(),
                handler=self._indicator,
                tags=["statistics", "eurostat"],
            )
        ]

    def _indicator(self, payload: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        query = _parse_args(payload)
        spec = INDICATORS[query.indicator]
        category = spec.categories[query.category]
        select = {**spec.filters, spec.category_dim: category.code, "geo": query.geo}
        buffer = _EXTRA_PERIODS[spec.frequency]

        requested = query.periods_back + buffer
        table, points = self._fetch(spec, select, requested)
        observed = _observed(points)
        if observed and observed[0] == 0 and observed[-1] + 1 < query.periods_back and len(points) >= requested:
            # The series stopped long before the dataset's newest period, so
            # lastTimePeriod cut off the older part of the window although the
            # dataset has it: ask once more, sized to the series' actual lag.
            lag = len(points) - 1 - observed[-1]
            table, points = self._fetch(spec, select, query.periods_back + lag)
            observed = _observed(points)
        if not observed:
            raise ToolError(_no_data_message(table, query, points))

        # Window of `periods_back` periods ending at the newest observed value;
        # leading empty cells only mean the series starts later.
        last = observed[-1]
        lag = len(points) - 1 - last
        start = max(observed[0], last - query.periods_back + 1)
        window = points[start : last + 1]
        periods = [_period(p) for p, _, _ in window]

        series = [{"period": periods[i], "value": round(v, 2)} for i, (_, v, _) in enumerate(window) if v is not None]
        missing = _compact([i for i, (_, v, _) in enumerate(window) if v is None], periods)
        # Flag label -> window positions; codes are kept for the Polish meanings.
        flagged: dict[str, list[int]] = {}
        codes: dict[str, str] = {}
        for i, (_, _, status) in enumerate(window):
            for code in _flag_codes(status):
                label = table.flag_label(code)
                codes.setdefault(label, code)
                positions = flagged.setdefault(label, [])
                if not positions or positions[-1] != i:
                    positions.append(i)
        flags = {label: _compact(positions, periods) for label, positions in flagged.items()}
        truncated = len(missing) > _MAX_LISTED or any(len(v) > _MAX_LISTED for v in flags.values())

        eurostat_label = table.label_of(spec.category_dim, category.code)
        data: dict[str, Any] = {
            "indicator": query.indicator,
            "indicator_label": spec.label,
            "category": query.category,
            "category_label": category.label,
            "eurostat_category": f"{category.code} – {eurostat_label}" if eurostat_label else category.code,
            "geo": query.geo,
            "geo_label": table.label_of("geo", query.geo) or query.geo,
            "dataset": spec.dataset,
            "dataset_title": table.label,
            "frequency": spec.frequency,
            "unit": table.label_of("unit", spec.filters.get("unit", "")) or spec.unit,
        }
        if "s_adj" in spec.filters:
            adjustment = table.label_of("s_adj", spec.filters["s_adj"])
            if adjustment:
                data["seasonal_adjustment"] = adjustment
        if table.updated:
            data["updated"] = table.updated[:10]
        data["series"] = series
        if flags:
            data["flags"] = {label: listed[-_MAX_LISTED:] for label, listed in flags.items()}
        if missing:
            data["missing_periods"] = missing[-_MAX_LISTED:]

        notes = [spec.reading]
        if category.note:
            notes.append(category.note)
        notes.extend(query.notes)
        if flags:
            meanings = "; ".join(f"{label} = {_flag_meaning(code)}" for label, code in codes.items())
            notes.append(f"Flagi w danych: {meanings}.")
        if missing:
            notes.append("Okresy bez wartości pominięto w series – zob. missing_periods.")
        if truncated:
            notes.append(f"Długie listy w flags/missing_periods skrócono do {_MAX_LISTED} najnowszych pozycji.")
        newest = _period(points[-1][0])
        if lag > buffer:
            notes.append(
                f"Uwaga: seria kończy się na {periods[-1]}, choć zbiór sięga {newest} – publikacja tej serii "
                "mogła zostać wstrzymana; nie traktuj jej jako bieżącego obrazu rynku."
            )
        elif lag:
            notes.append(
                f"Seria kończy się na {periods[-1]}; kolejne okresy nie są jeszcze opublikowane "
                f"(najnowszy okres w zbiorze: {newest})."
            )
        if len(window) < query.periods_back:
            notes.append(
                f"Zwrócono {len(window)} z {query.periods_back} żądanych okresów "
                f"({series[0]['period']}–{series[-1]['period']}); Eurostat nie ma starszych danych tej serii."
            )

        url = DATASET_PAGE.format(dataset=spec.dataset)
        return source_result(self, url=url, data=data, notes=notes)

    def _fetch(self, spec: Indicator, select: dict[str, str], last_n: int) -> tuple[JsonStat, list[_Point]]:
        """One API call: the parsed table and the selected series' (period, value, flag) points."""
        params = {**select, "lastTimePeriod": last_n, "format": "JSON", "lang": "EN"}
        doc = self._http.get(f"{API_URL}/{spec.dataset}", params, label=f"Eurostat ({spec.dataset})")
        if isinstance(doc, dict) and "error" in doc:
            raise ToolError(
                f"Eurostat ({spec.dataset}) zwrócił błąd: {str(doc['error'])[:200]}. "
                "Sprawdź geo i kategorię albo spróbuj później."
            )
        table = JsonStat(doc)
        try:
            return table, table.series(select)
        except ValueError:
            # A dimension we do not filter came back with several categories:
            # the dataset changed shape and this table entry needs updating.
            raise ToolError(
                f"Eurostat zmienił strukturę zbioru {spec.dataset}, więc nie da się jednoznacznie wybrać serii. "
                "Użyj innego wskaźnika albo innego źródła danych."
            ) from None


def _no_data_message(table: JsonStat, query: _Query, points: list[_Point]) -> str:
    spec = INDICATORS[query.indicator]
    if not table.codes.get("geo"):
        return f"Zbiór {spec.dataset} nie zawiera danych dla geo={query.geo}. {_GEO_HELP}"
    default_category = next(iter(spec.categories))
    options = []
    if query.category != default_category:
        options.append(f"inna kategoria (np. {default_category})")
    if query.geo != "EU27_2020":
        options.append("geo=EU27_2020")
    options.append("inny kraj")
    if any(code in _CONFIDENTIAL for _, _, status in points for code in _flag_codes(status)):
        return (
            f"Eurostat oznacza dane {query.indicator}/{query.category} dla geo={query.geo} jako poufne "
            f"(confidential) i ich nie publikuje. Możliwe rozwiązania: {', '.join(options)}."
        )
    options.append("większe periods_back, jeśli kraj mógł przestać publikować tę serię")
    span = f"w ostatnich {len(points)} okresach zbioru" if points else "w zbiorze"
    return (
        f"Eurostat nie ma danych {query.indicator}/{query.category} dla geo={query.geo} {span} {spec.dataset}. "
        f"Możliwe rozwiązania: {', '.join(options)}."
    )
