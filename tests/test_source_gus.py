"""GUS BDL source: offline tests on trimmed copies of real API responses.

Fixtures were captured from https://bdl.stat.gov.pl/api/v1 in 2026-12 and
trimmed (unused fields dropped, fewer items and years). FakeBdl answers like
the live API: searches match a case-insensitive substring of the phrase,
/data/by-variable honours unit-level and repeated year params, and chosen
endpoints can answer the real 429 (BDL counts quotas per endpoint).
"""

from __future__ import annotations

import copy
import json
import re
from datetime import date

import httpx
import pytest

from agentcore.builtin_tools import calculate_trend
from agentcore.memory import InMemoryStore
from agentcore.sources import HttpJson, SourceKind, SourceStatus, gus
from agentcore.sources.gus import GusBdlSource
from agentcore.tools import ToolContext, ToolError

CTX = ToolContext(agent_id="test", run_id="run", user_id=None, memory=InMemoryStore())
FIND = "gus_bdl_find_variables"
DATA = "gus_bdl_variable_data"
N_FIELDS = ("n1", "n2", "n3", "n4", "n5")

# /subjects/search results ("children" and "levels" dropped)
SUBJECTS = [
    {"id": "P2497", "parentId": "G403", "name": "Przeciętne miesięczne wynagrodzenia brutto", "hasVariables": True},
    {"id": "P2498", "parentId": "G579",
     "name": "Przeciętne miesięczne wynagrodzenia brutto w gospodarce narodowej wg PKD 2004", "hasVariables": True},
    {"id": "P2501", "parentId": "G579",
     "name": "Przeciętne miesięczne wynagrodzenia brutto w sektorze przedsiębiorstw wg PKD 2004 (dane kwartalne)",
     "hasVariables": True},
    {"id": "P2687", "parentId": "G403",
     "name": "Przeciętne miesięczne wynagrodzenia brutto w sektorze przedsiębiorstw wg PKD 2007 "
             "(dane krótkookresowe)",
     "hasVariables": True},
    {"id": "P2504", "parentId": "G403",
     "name": "Przeciętne miesięczne wynagrodzenia brutto wg regionów (dane kwartalne)", "hasVariables": True},
    {"id": "P2797", "parentId": "G403", "name": "Przeciętne miesięczne wynagrodzenia brutto wg sekcji PKD",
     "hasVariables": True},
    {"id": "P4609", "parentId": "G403",
     "name": "Przeciętne miesięczne wynagrodzenie brutto według badania Rozkład wynagrodzeń w gospodarce "
             "narodowej",
     "hasVariables": True},
    {"id": "G403", "parentId": "K40", "name": "WYNAGRODZENIA", "hasVariables": False},
    {"id": "K40", "name": "WYNAGRODZENIA I ŚWIADCZENIA SPOŁECZNE", "hasVariables": False},
    {"id": "P2917", "parentId": "G188",
     "name": "Ceny detaliczne wybranych towarów i usług konsumpcyjnych (dane miesięczne)", "hasVariables": True},
    {"id": "G188", "parentId": "K15", "name": "PRZECIĘTNE CENY DETALICZNE TOWARÓW I USŁUG KONSUMPCYJNYCH",
     "hasVariables": False},
    {"id": "G67", "parentId": "K16", "name": "SPRZEDAŻ DETALICZNA", "hasVariables": False},
    {"id": "P2329", "parentId": "G67", "name": "Sprzedaż detaliczna towarów", "hasVariables": True},
    {"id": "P1633", "parentId": "G67",
     "name": "Sprzedaż detaliczna towarów w przedsiębiorstwach o liczbie pracujących powyżej 9 osób",
     "hasVariables": True},
    {"id": "P3860", "parentId": "G67",
     "name": "Sprzedaż detaliczna towarów wg rodzajów działalności przedsiębiorstwa (dane miesięczne)",
     "hasVariables": True},
    {"id": "P3861", "parentId": "G67",
     "name": "Sprzedaż detaliczna towarów wg rodzajów działalności przedsiębiorstwa narastająco do okresów "
             "roku poprzedniego (dane miesięczne)",
     "hasVariables": True},
    {"id": "P3587", "parentId": "G391", "name": "Absolwenci uczelni na 10 tys. ludności", "hasVariables": True},
    {"id": "K3", "name": "LUDNOŚĆ", "hasVariables": False},
    {"id": "P1924", "parentId": "G299", "name": "Ludność ogółem", "hasVariables": True},
    {"id": "P1702", "parentId": "G222", "name": "Ludność korzystająca z oczyszczalni", "hasVariables": True},
    # /subjects/search?name=nocle (API order kept)
    {"id": "P3607", "parentId": "G559", "name": "Placówki gastronomiczne w turystycznych obiektach noclegowych",
     "hasVariables": True},
    {"id": "P2396", "parentId": "G240", "name": "Turystyczne obiekty noclegowe - wskaźniki", "hasVariables": True},
    {"id": "G240", "parentId": "K18", "name": "TURYSTYCZNE OBIEKTY NOCLEGOWE I ICH WYKORZYSTANIE",
     "hasVariables": False},
    {"id": "P2017", "parentId": "G240", "name": "Turystyczne obiekty noclegowe wg rodzajów", "hasVariables": True},
]

_SHOPS = "pozostała sprzedaż detaliczna w niewyspecjalizowanych sklepach"
_JAN = "dynamika - miesiąc poprzedni = 100"
_YOY = "dynamika - analogiczny miesiąc poprzedniego roku = 100"
_NIGHTS = "udzielone noclegi ogółem styczeń-grudzień"
# /variables/search and /variables?subject-id= results ("measureUnitId" dropped)
VARIABLES = [
    {"id": 1542347, "subjectId": "P3860", "n1": "styczeń", "n2": _SHOPS, "n3": _JAN, "level": 3,
     "measureUnitName": "-"},
    {"id": 1542348, "subjectId": "P3860", "n1": "styczeń", "n2": _SHOPS, "n3": _YOY, "level": 3,
     "measureUnitName": "-"},
    {"id": 1542367, "subjectId": "P3860", "n1": "luty", "n2": _SHOPS, "n3": _JAN, "level": 3, "measureUnitName": "-"},
    {"id": 1542368, "subjectId": "P3860", "n1": "luty", "n2": _SHOPS, "n3": _YOY, "level": 3, "measureUnitName": "-"},
    {"id": 1543173, "subjectId": "P3861", "n1": "styczeń", "n2": _SHOPS,
     "n3": "dynamika - narastająco do analogicznego okresu poprzedniego roku = 100", "level": 3,
     "measureUnitName": "-"},
    {"id": 1543063, "subjectId": "P3861", "n1": "styczeń-luty", "n2": _SHOPS,
     "n3": "dynamika - narastająco do analogicznego okresu poprzedniego roku = 100", "level": 3,
     "measureUnitName": "-"},
    # /variables/search?subject-id=P3860&name=ogółem
    {"id": 1542339, "subjectId": "P3860", "n1": "styczeń", "n2": "ogółem", "n3": _JAN, "level": 3,
     "measureUnitName": "-"},
    {"id": 1542340, "subjectId": "P3860", "n1": "styczeń", "n2": "ogółem", "n3": _YOY, "level": 3,
     "measureUnitName": "-"},
    {"id": 1542359, "subjectId": "P3860", "n1": "luty", "n2": "ogółem", "n3": _JAN, "level": 3, "measureUnitName": "-"},
    {"id": 1542360, "subjectId": "P3860", "n1": "luty", "n2": "ogółem", "n3": _YOY, "level": 3, "measureUnitName": "-"},
    {"id": 99719, "subjectId": "P1362", "n1": "ludność zameldowana na pobyt czasowy", "n2": "ogółem", "n3": "ogółem",
     "level": 3, "measureUnitName": "osoba"},
    {"id": 99718, "subjectId": "P1362", "n1": "ludność zameldowana na pobyt czasowy", "n2": "ogółem",
     "n3": "mężczyźni", "level": 3, "measureUnitName": "osoba"},
    {"id": 99722, "subjectId": "P1362", "n1": "ludność zameldowana na pobyt czasowy", "n2": "ogółem",
     "n3": "kobiety", "level": 3, "measureUnitName": "osoba"},
    {"id": 64428, "subjectId": "P2497", "n1": "ogółem", "level": 5, "measureUnitName": "zł"},
    {"id": 64429, "subjectId": "P2497",
     "n1": "przeciętne miesięczne wynagrodzenia brutto w relacji do średniej krajowej (Polska=100)",
     "level": 5, "measureUnitName": "%"},
    {"id": 454139, "subjectId": "P2329", "n1": "ogółem", "level": 3, "measureUnitName": "mln zł"},
    {"id": 454140, "subjectId": "P2329", "n1": "na 1 mieszkańca", "level": 3, "measureUnitName": "zł"},
    # /variables/search?name=noclegi (192 hits, 5 kept)
    {"id": 40921, "subjectId": "P2017", "n1": "ogółem", "n2": _NIGHTS, "level": 7, "measureUnitName": "-"},
    {"id": 40947, "subjectId": "P2017", "n1": "hotele", "n2": _NIGHTS, "level": 7, "measureUnitName": "-"},
    {"id": 60298, "subjectId": "P2396", "n1": "udzielone noclegi na 1000 ludności", "n2": "ogółem", "level": 5,
     "measureUnitName": "-"},
    {"id": 1539594, "subjectId": "P2396", "n1": "udzielone noclegi ogółem styczeń-grudzień na 10000 ludności",
     "n2": "ogółem", "level": 5, "measureUnitName": "-"},
    {"id": 1539596, "subjectId": "P2396",
     "n1": "noclegi udzielone turystom krajowym w turystycznych obiektach noclegowych ogółem na 10 tys. mieszkańców",
     "n2": "ogółem", "level": 5, "measureUnitName": "-"},
]

# /variables/{id} (verbatim)
VARIABLE_DETAILS = {
    64428: {"id": 64428, "subjectId": "P2497", "n1": "ogółem", "level": 5, "measureUnitId": 4,
            "measureUnitName": "zł", "years": list(range(2002, 2026))},
    72305: {"id": 72305, "subjectId": "P2137", "n1": "ogółem", "n2": "ogółem", "level": 6, "measureUnitId": 26,
            "measureUnitName": "osoba", "years": list(range(1995, 2026))},
    454140: {"id": 454140, "subjectId": "P2329", "n1": "na 1 mieszkańca", "level": 3, "measureUnitId": 4,
             "measureUnitName": "zł", "years": list(range(2002, 2026))},
    1542339: {"id": 1542339, "subjectId": "P3860", "n1": "styczeń", "n2": "ogółem", "n3": _JAN, "level": 3,
              "measureUnitId": 1, "measureUnitName": "-", "years": list(range(2020, 2027))},
    1542348: {"id": 1542348, "subjectId": "P3860", "n1": "styczeń", "n2": _SHOPS, "n3": _YOY, "level": 3,
              "measureUnitId": 1, "measureUnitName": "-", "years": list(range(2020, 2027))},
}

# Subject descriptions (verbatim, including the API's triple space)
RETAIL_DESCRIPTION = (
    "Dane dotyczą pełnej zbiorowości. Wskaźniki odnoszące się do liczby i struktury ludności (płeć, grupy wieku) "
    "od 2010 roku zostały przeliczone zgodnie z bilansem przygotowanym w oparciu o wyniki NSP 2011. Październik "
    "2022 r. - Wskaźniki odnoszące się do liczby i struktury ludności (płeć, grupy wieku) od 2020 roku zostały "
    "przeliczone zgodnie z bilansem przygotowanym w oparciu o wyniki NSP 2021."
)
TOURISM_DESCRIPTION = (
    "Ogółem i miejsca noclegowe - stan w dniu 31 lipca, udzielone noclegi oraz korzystający z noclegów - stan w "
    "ciągu roku. Od roku 2004 do grupy hotele, motele i pensjonaty wprowadzono podgrupę inne obiekty hotelowe. "
    "Zaliczają się do niej hotele, motele i pensjonaty, którym nie została nadana żadna kategoria oraz obiekty, "
    "które świadczą usługi hotelowe (np. codzienne sprzątanie). Wskaźniki odnoszące się do liczby ludności od "
    "2010 roku zostały przeliczone zgodnie z bilansem przygotowanym w oparciu o wyniki NSP 2011.   Wskaźniki "
    "odnoszące się do liczby i struktury ludności (płeć, grupy wieku) od 2020 roku zostały przeliczone zgodnie z "
    "bilansem przygotowanym w oparciu o wyniki NSP 2021."
)

# /subjects/{id} ("availability" trimmed to one year)
SUBJECT_DETAILS = {
    "P2497": {
        "id": "P2497", "parentId": "G403", "name": "Przeciętne miesięczne wynagrodzenia brutto", "hasVariables": True,
        "children": [], "years": list(range(2002, 2026)),
        "availability": [{"year": "2002", "levels": [5], "quarterly": "R"}],
        "dimensions": ["Wyszczególnienie"], "lastUpdate": "2026-09-08T08:53:45.71",
        "description": "Dane dotyczą podmiotów gospodarki narodowej o liczbie pracujących 10 i więcej osób oraz "
                       "jednostek sfery budżetowej niezależnie od liczby pracujących.",
    },
    "P2137": {
        "id": "P2137", "parentId": "G7", "name": "Ludność wg grup wieku i płci", "hasVariables": True,
        "children": [], "years": list(range(1995, 2026)),
        "availability": [{"year": "1995", "levels": [6], "quarterly": "R"}],
        "dimensions": ["Wiek", "Płeć"], "lastUpdate": "2026-05-06T09:18:21.973",
        "description": "Dane wg podziału administracyjnego na dzień 31 grudnia.",
    },
    "P2329": {
        "id": "P2329", "parentId": "G67", "name": "Sprzedaż detaliczna towarów", "hasVariables": True,
        "children": [], "years": list(range(2002, 2026)),
        "availability": [{"year": "2002", "levels": [3], "quarterly": "R"}],
        "dimensions": ["Sprzedaż"], "lastUpdate": "2026-10-14T10:23:35.207", "description": RETAIL_DESCRIPTION,
    },
    "P3860": {
        "id": "P3860", "parentId": "G67",
        "name": "Sprzedaż detaliczna towarów wg rodzajów działalności przedsiębiorstwa (dane miesięczne)",
        "hasVariables": True, "children": [], "years": list(range(2020, 2027)),
        "availability": [{"year": "2020", "levels": [3], "quarterly": "K"}],
        "dimensions": ["Miesiące", "Rodzaje działalności", "Dynamika"], "lastUpdate": "2026-11-12T09:45:45.413",
    },
}

# 404 body (verbatim)
ERROR_404 = {"errors": [{
    "errorResult": "Zasób nie istnieje",
    "errorReason": "Nie znaleziono zasobu o podanym identyfikatorze",
    "errorSolution": "Proszę sprawdzić poprawność identyfikatora zasobu",
    "errorCode": 3,
    "errorHelp": "https://bdl.stat.gov.pl/api/v1/help/code/3",
}]}
# 429 body when the anonymous 12 h quota of the client IP is used up (verbatim, 2026-12-02;
# sent with "Retry-After: 28179 sek" by /variables?subject-id= while other endpoints answered 200)
LIMIT_429 = {"errorResult": "Przekroczono limit wywołań API! Maksymalna ilość żądań to 1000 na 12 godz."}


def bdl_data(variable_id: int, measure_unit_id: int, first_year: int, units: dict) -> dict:
    """The real /data/by-variable shape from {unit_id: (name, [values from first_year])}."""
    return {
        "totalRecords": len(units), "variableId": variable_id, "measureUnitId": measure_unit_id,
        "aggregateId": 1, "lastUpdate": None,
        "results": [
            {"id": uid, "name": name,
             "values": [{"year": str(first_year + i), "val": val, "attrId": 1} for i, val in enumerate(values)]}
            for uid, (name, values) in units.items()
        ],
    }


# /data/by-variable/64428?unit-level=0 (real values 2002-2025)
WAGES_PL = bdl_data(64428, 4, 2002, {"000000000000": ("POLSKA", [
    2239.56, 2314.66, 2409.69, 2506.93, 2636.81, 2866.04, 3158.48, 3315.38, 3435.0, 3625.21, 3744.38, 3877.43,
    4003.99, 4150.86, 4290.52, 4527.89, 4834.76, 5181.63, 5523.32, 6001.02, 6705.62, 7595.3, 8630.27, 9371.11,
])})
# /data/by-variable/64428?unit-level=2 (real values 2019-2025, in API order)
WAGES_WOJ = bdl_data(64428, 4, 2019, {
    "011200000000": ("MAŁOPOLSKIE", [5098.26, 5536.07, 6046.95, 6824.68, 7736.56, 8818.71, 9613.68]),
    "012400000000": ("ŚLĄSKIE", [5177.86, 5450.86, 5907.84, 6727.57, 7611.38, 8537.54, 9204.61]),
    "020800000000": ("LUBUSKIE", [4559.96, 4832.07, 5286.5, 6014.38, 6882.46, 7887.19, 8497.37]),
    "023000000000": ("WIELKOPOLSKIE", [4687.39, 4985.75, 5379.43, 6019.68, 6772.06, 7759.22, 8315.7]),
    "023200000000": ("ZACHODNIOPOMORSKIE", [4769.71, 5099.49, 5549.85, 6169.94, 7007.4, 8027.37, 8748.11]),
    "030200000000": ("DOLNOŚLĄSKIE", [5323.55, 5693.69, 6242.88, 6945.01, 7850.3, 8867.46, 9577.68]),
    "031600000000": ("OPOLSKIE", [4712.47, 5078.51, 5492.82, 6134.18, 6975.81, 7958.35, 8709.5]),
    "040400000000": ("KUJAWSKO-POMORSKIE", [4494.37, 4831.73, 5286.83, 5888.55, 6721.48, 7710.78, 8409.11]),
    "042200000000": ("POMORSKIE", [5142.01, 5484.46, 5994.33, 6696.84, 7550.99, 8620.28, 9413.62]),
    "042800000000": ("WARMIŃSKO-MAZURSKIE", [4319.51, 4709.12, 5126.75, 5674.89, 6447.09, 7529.41, 8207.95]),
    "051000000000": ("ŁÓDZKIE", [4790.1, 5148.38, 5622.29, 6210.68, 7052.93, 8096.32, 8795.68]),
    "052600000000": ("ŚWIĘTOKRZYSKIE", [4490.41, 4800.21, 5262.19, 5782.6, 6585.16, 7664.18, 8361.83]),
    "060600000000": ("LUBELSKIE", [4564.85, 4914.95, 5318.68, 5909.6, 6774.52, 7771.05, 8495.36]),
    "061800000000": ("PODKARPACKIE", [4388.16, 4707.81, 5172.11, 5662.53, 6436.15, 7514.69, 8195.62]),
    "062000000000": ("PODLASKIE", [4575.88, 4929.64, 5412.89, 6012.94, 6805.04, 7850.16, 8580.2]),
    "071400000000": ("MAZOWIECKIE", [6248.47, 6581.81, 7108.2, 7913.14, 8928.6, 10018.71, 10914.07]),
})
# /data/by-variable/72305?unit-level=0&year=2015&year=2020&year=2025 (verbatim)
POPULATION_PL = {
    "totalRecords": 1, "variableId": 72305, "measureUnitId": 26, "aggregateId": 1, "lastUpdate": None,
    "results": [{"id": "000000000000", "name": "POLSKA", "values": [
        {"year": "2015", "val": 38437239, "attrId": 1},
        {"year": "2020", "val": 38088564, "attrId": 1},
        {"year": "2025", "val": 37332510, "attrId": 1},
    ]}],
}
# /data/by-variable/454140 (retail sales per inhabitant, zł; real values 2020-2025, API order)
RETAIL_WOJ = bdl_data(454140, 4, 2020, {
    "011200000000": ("MAŁOPOLSKIE", [19422, 21643, 27807, 28213, 28415, 30800]),
    "012400000000": ("ŚLĄSKIE", [15436, 17497, 19353, 19438, 20193, 23761]),
    "020800000000": ("LUBUSKIE", [16472, 18423, 20887, 17471, 20899, 22814]),
    "023000000000": ("WIELKOPOLSKIE", [52298, 59647, 71432, 78829, 85384, 90691]),
    "023200000000": ("ZACHODNIOPOMORSKIE", [15749, 17339, 20023, 22118, 22004, 19355]),
    "030200000000": ("DOLNOŚLĄSKIE", [19096, 22384, 25533, 27549, 27724, 29130]),
    "031600000000": ("OPOLSKIE", [11221, 12003, 13606, 13403, 11118, 13767]),
    "040400000000": ("KUJAWSKO-POMORSKIE", [13137, 14950, 16926, 16165, 18579, 18025]),
    "042200000000": ("POMORSKIE", [19048, 22227, 27759, 31073, 31697, 32838]),
    "042800000000": ("WARMIŃSKO-MAZURSKIE", [10968, 12540, 13390, 14801, 11686, 11697]),
    "051000000000": ("ŁÓDZKIE", [18615, 19764, 23295, 24468, 27105, 29228]),
    "052600000000": ("ŚWIĘTOKRZYSKIE", [11749, 12640, 16013, 14456, 15052, 16474]),
    "060600000000": ("LUBELSKIE", [14412, 15815, 21836, 25504, 25940, 21828]),
    "061800000000": ("PODKARPACKIE", [11904, 12987, 15564, 16732, 16363, 18477]),
    "062000000000": ("PODLASKIE", [14998, 16707, 19025, 21030, 18384, 20636]),
    "071400000000": ("MAZOWIECKIE", [44269, 49938, 58964, 62331, 64072, 65099]),
})
RETAIL_PL = bdl_data(454140, 4, 2020, {"000000000000": ("POLSKA", [23329, 26324, 31340, 33310, 34521, 36123])})
# /data/by-variable/1542339?unit-level=0&year=2024&year=2025&year=2026: January sales, December = 100 (verbatim)
JANUARY_PL = bdl_data(1542339, 1, 2024, {"000000000000": ("POLSKA", [80.3, 83.0, 82.1])})
# /data/by-variable/1542348?unit-level=0&year=2024&year=2025&year=2026: Poland-level values withheld (verbatim)
WITHHELD_PL = {
    "totalRecords": 1, "variableId": 1542348, "measureUnitId": 1, "aggregateId": 1, "lastUpdate": None,
    "results": [{"id": "000000000000", "name": "POLSKA", "values": [
        {"year": "2024", "val": 0.0, "attrId": 4},
        {"year": "2025", "val": 0.0, "attrId": 91},
        {"year": "2026", "val": 0.0, "attrId": 91},
    ]}],
}
SERIES_DATA = {
    (64428, 0): WAGES_PL, (64428, 2): WAGES_WOJ, (72305, 0): POPULATION_PL,
    (454140, 0): RETAIL_PL, (454140, 2): RETAIL_WOJ, (1542339, 0): JANUARY_PL, (1542348, 0): WITHHELD_PL,
}
NO_DATA_ATTRS = {4, 14, 15, 50, 91}  # the API sends val 0 with these


class FakeBdl:
    """MockTransport handler that answers like the live BDL API."""

    def __init__(
        self,
        *,
        attrs: dict | None = None,
        vals: dict | None = None,
        details: dict | None = None,
        status: int | None = None,
        blocked: set[str] | None = None,
    ):
        self.requests: list[httpx.Request] = []
        self.attrs = attrs or {}  # (unit name, year) -> attrId, to exercise quality flags
        self.vals = vals or {}  # (unit name, year) -> raw "val", to exercise odd payloads
        self.details = {**VARIABLE_DETAILS, **(details or {})}
        self.status = status
        self.blocked = blocked or set()  # paths answered with the real 429 (per-endpoint quota)

    def paths(self) -> list[str]:
        return [r.url.path.removeprefix("/api/v1") for r in self.requests]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status:
            return httpx.Response(self.status)
        q = request.url.params
        assert (q.get("format"), q.get("lang")) == ("json", "pl")
        path = request.url.path.removeprefix("/api/v1")
        if path in self.blocked:
            return httpx.Response(429, json=LIMIT_429, headers={"Retry-After": "28179 sek"})
        if path == "/subjects/search":
            name = q["name"].lower()
            return _page([s for s in SUBJECTS if name in s["name"].lower()], q)
        if path in ("/variables/search", "/variables"):
            name, sid = q.get("name", "").lower(), q.get("subject-id")
            hits = [
                v for v in VARIABLES
                if (sid is None or v["subjectId"] == sid) and any(name in v[k].lower() for k in N_FIELDS if k in v)
            ]
            return _page(hits, q)
        if m := re.fullmatch(r"/variables/(\d+)", path):
            return _found(self.details.get(int(m[1])))
        if m := re.fullmatch(r"/subjects/(P\d+)", path):
            return _found(SUBJECT_DETAILS.get(m[1]))
        if m := re.fullmatch(r"/data/by-variable/(\d+)", path):
            return self._data(int(m[1]), q)
        return _found(None)

    def _data(self, variable_id: int, q: httpx.QueryParams) -> httpx.Response:
        source = SERIES_DATA.get((variable_id, int(q["unit-level"])))
        if source is None:
            return httpx.Response(200, json={"totalRecords": 0, "variableId": variable_id, "results": []})
        years = set(q.get_list("year"))
        data = copy.deepcopy(source)
        for unit in data["results"]:
            unit["values"] = [v for v in unit["values"] if not years or v["year"] in years]
            for v in unit["values"]:
                attr = self.attrs.get((unit["name"], v["year"]))
                if attr is not None:
                    v["attrId"] = attr
                    if attr in NO_DATA_ATTRS:
                        v["val"] = 0
                if (unit["name"], v["year"]) in self.vals:
                    v["val"] = self.vals[(unit["name"], v["year"])]
        return httpx.Response(200, json=data)


def _page(hits: list, q: httpx.QueryParams) -> httpx.Response:
    size = int(q.get("page-size", 10))
    return httpx.Response(200, json={"totalRecords": len(hits), "page": 0, "pageSize": size, "results": hits[:size]})


def _found(body: dict | None) -> httpx.Response:
    return httpx.Response(200, json=body) if body is not None else httpx.Response(404, json=ERROR_404)


@pytest.fixture(autouse=True)
def fresh_rate_guard(monkeypatch):
    # The guard is process-wide on purpose; tests must not leak a 429 pause.
    monkeypatch.setattr(gus, "_GUARD", gus._RateGuard())


def make_source(fake: FakeBdl) -> GusBdlSource:
    return GusBdlSource(HttpJson(transport=httpx.MockTransport(fake), retry_delay=0), min_interval=0)


def call(source: GusBdlSource, tool_name: str, payload: dict) -> dict:
    tool = next(t for t in source.tools() if t.name == tool_name)
    return json.loads(tool.run(payload, CTX))  # also proves the output is JSON-serialisable


def by_name(units: list[dict]) -> dict[str, dict]:
    return {u["unit_name"]: u for u in units}


# ------------------------------------------------------------------ contract


def test_source_metadata_and_tool_schemas():
    source = make_source(FakeBdl())
    assert source.id == "gus_bdl"
    assert source.kind is SourceKind.statistics
    assert "ROCZNE" in source.description and "Eurostat" in source.description
    assert "Kraków → małopolskie" in source.description  # no promise of powiat/gmina data
    assert source.capabilities and source.homepage.startswith("https://bdl.stat.gov.pl")
    info = source.info(None, None)
    assert info.status is SourceStatus.ready and info.requires_credentials is False

    tools = {t.name: t for t in source.tools()}
    assert set(tools) == {FIND, DATA}
    for t in tools.values():
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", t.name) and t.name.startswith(f"{source.id}_")
        schema = t.input_schema
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert set(schema["required"]) <= set(schema["properties"])
    assert tools[FIND].input_schema["required"] == ["query"]
    assert re.fullmatch(tools[FIND].input_schema["properties"]["subject_id"]["pattern"], "P2497")
    props = tools[DATA].input_schema["properties"]
    assert tools[DATA].input_schema["required"] == ["variable_id"]
    assert props["area"]["enum"] == ["polska", "wojewodztwa"]
    assert len(props["wojewodztwo"]["enum"]) == 16 and "małopolskie" in props["wojewodztwo"]["enum"]
    assert props["years"]["items"]["maximum"] == date.today().year


# ------------------------------------------------------------------ find


def test_find_retries_with_stem_and_expands_best_subject():
    fake = FakeBdl()
    out = call(make_source(fake), FIND, {"query": "przeciętne miesięczne wynagrodzenie"})

    # Literal phrase: 1 subject (singular "wynagrodzenie"), 0 variables -> one stem retry.
    assert fake.paths() == ["/subjects/search", "/variables/search", "/subjects/search", "/variables"]
    assert fake.requests[2].url.params["name"] == "wynagrodze"
    assert fake.requests[3].url.params["subject-id"] == "P2497"

    assert out["source"]["id"] == "gus_bdl" and out["source"]["kind"] == "statistics"
    assert out["source"]["url"].startswith("https://bdl.stat.gov.pl/api/v1/variables/search?")
    variables = out["data"]["variables"]
    assert variables[0] == {
        "id": 64428, "name": "ogółem", "subject_id": "P2497",
        "subject": "Przeciętne miesięczne wynagrodzenia brutto", "unit": "zł", "level": 5,
    }
    assert [v["id"] for v in variables] == [64428, 64429]
    subject_ids = [s["id"] for s in out["data"]["subjects"]]
    assert "P2497" not in subject_ids and "P4609" in subject_ids
    assert all(s.startswith("P") for s in subject_ids) and len(subject_ids) <= 5
    assert any("wynagrodze" in n for n in out["notes"])


def test_find_collapses_monthly_variables_and_prefers_annual_subject():
    fake = FakeBdl()
    out = call(make_source(fake), FIND, {"query": "sprzedaż detaliczna"})

    assert fake.paths() == ["/subjects/search", "/variables/search", "/variables"]
    assert fake.requests[2].url.params["subject-id"] == "P2329"
    variables = out["data"]["variables"]
    assert [v["id"] for v in variables[:2]] == [454139, 454140]
    assert variables[0]["unit"] == "mln zł" and variables[0]["subject"] == "Sprzedaż detaliczna towarów"

    # 6 monthly variables = 3 series split by month -> one entry per series.
    monthly = variables[2:]
    assert len(monthly) == 3
    assert {v["id"] for v in monthly} == {1542347, 1542348, 1543173}
    for v in monthly:
        assert "styczeń" not in v["name"] and v["name"].startswith(_SHOPS)
        assert "to id dotyczy: styczeń" in v["split"]
        assert v["unit"] == "bez jednostki"
    assert any("Eurostat" in n for n in out["notes"])
    assert not any(n.startswith("Wyników jest więcej") for n in out["notes"])  # nothing was cut
    assert "P2329" not in [s["id"] for s in out["data"]["subjects"]]


def test_find_puts_verified_population_variable_first():
    out = call(make_source(FakeBdl()), FIND, {"query": "ludność", "limit": 3})
    variables = out["data"]["variables"]
    assert len(variables) == 3
    assert variables[0]["id"] == 72305 and variables[0]["subject"] == "Ludność wg grup wieku i płci"
    assert variables[1]["name"] == "ludność zameldowana na pobyt czasowy; ogółem; ogółem"
    assert "subject" not in variables[1]  # P1362 was never seen in a subject search
    assert any(n.startswith("Wyników jest więcej") for n in out["notes"])  # 4 matches, limit 3


def test_find_drops_region_and_year_words_from_the_phrase():
    # BDL matches the literal phrase, and no name contains a region or a year.
    fake = FakeBdl()
    out = call(make_source(fake), FIND, {"query": "ludność Małopolska 2024", "limit": 3})
    assert fake.requests[0].url.params["name"] == "ludność"
    assert out["data"]["variables"][0]["id"] == 72305
    assert any(n.startswith("Pominięto w frazie: Małopolska, 2024") for n in out["notes"])

    with pytest.raises(ToolError, match="tylko region lub lata"):
        call(make_source(fake), FIND, {"query": "Kraków 2025"})


@pytest.mark.parametrize(
    "query, cleaned",
    [
        ("turystyka w Krakowie", "turystyka"),
        ("liczba turystów w Krakowie w 2024 r.", "liczba turystów"),
        ("ludność województwa małopolskiego 2015-2024", "ludność"),
        ("sprzedaż detaliczna w Polsce", "sprzedaż detaliczna"),
        ("wynagrodzenia brutto", "wynagrodzenia brutto"),
        ("ludność w wieku 15 lat", "ludność w wieku 15 lat"),
    ],
)
def test_clean_query_keeps_only_the_topic(query, cleaned):
    assert gus._clean_query(query)[0] == cleaned


def test_featured_ids_need_every_query_word():
    # 'ceny detaliczne' (prices) shares 'detalicz' with retail sales but must not get them.
    out = call(make_source(FakeBdl()), FIND, {"query": "ceny detaliczne"})
    ids = [v["id"] for v in out["data"]["variables"]]
    assert 454139 not in ids and 454140 not in ids
    assert "P2329" in [s["id"] for s in out["data"]["subjects"]]
    assert any("subject_id" in n for n in out["notes"])  # tells the model how to drill down

    # Synonyms still count: 'płace' asks about wages.
    out = call(make_source(FakeBdl()), FIND, {"query": "płace"})
    assert [v["id"] for v in out["data"]["variables"]] == [64428, 64429]


def test_find_looks_up_subjects_for_context_when_only_variables_match():
    # Real: 'noclegi' matches 192 variables but no subject ('noclegów', 'noclegowe').
    fake = FakeBdl()
    out = call(make_source(fake), FIND, {"query": "noclegi w Krakowie"})
    assert [r.url.params["name"] for r in fake.requests[:3]] == ["noclegi", "noclegi", "nocle"]
    assert fake.requests[3].url.params["subject-id"] == "P2396"
    variables = out["data"]["variables"]
    assert len(variables) == 5
    assert all(v["subject"].startswith("Turystyczne obiekty noclegowe") for v in variables)
    assert {"P2017", "P3607"} <= {s["id"] for s in out["data"]["subjects"]}


def test_find_without_results_gives_actionable_hint():
    fake = FakeBdl()
    out = call(make_source(fake), FIND, {"query": "kryptowaluty"})
    assert out["data"] == {"variables": [], "subjects": []}
    assert "krótszej frazy" in out["notes"][-1]
    assert fake.paths() == ["/subjects/search", "/variables/search", "/subjects/search"]


def test_find_in_subject_lists_its_variables():
    fake = FakeBdl()
    source = make_source(fake)
    out = call(source, FIND, {"query": "", "subject_id": "p2497"})
    assert fake.paths() == ["/subjects/P2497", "/variables"]
    assert out["data"]["subject_id"] == "P2497"
    assert out["data"]["subject"] == "Przeciętne miesięczne wynagrodzenia brutto"
    assert out["data"]["variables"][0] == {"id": 64428, "name": "ogółem", "unit": "zł", "level": 5}

    narrowed = call(source, FIND, {"query": "relacji", "subject_id": "P2497"})
    assert [v["id"] for v in narrowed["data"]["variables"]] == [64429]
    assert fake.requests[-1].url.params["subject-id"] == "P2497"


def test_find_in_subject_shows_all_variables_when_the_phrase_matches_none():
    fake = FakeBdl()
    out = call(make_source(fake), FIND, {"query": "zarobki", "subject_id": "P2497"})
    assert fake.paths() == ["/subjects/P2497", "/variables/search", "/variables"]
    assert [v["id"] for v in out["data"]["variables"]] == [64428, 64429]
    assert any("nie pasuje do nazw zmiennych" in n for n in out["notes"])


def test_find_in_monthly_subject_collapses_months_and_labels_dimensions():
    out = call(make_source(FakeBdl()), FIND, {"query": "ogółem", "subject_id": "P3860"})
    variables = out["data"]["variables"]
    assert [v["id"] for v in variables] == [1542339, 1542340]  # 4 monthly ids, 2 series
    assert variables[0]["name"] == "rodzaje działalności: ogółem; dynamika: dynamika - miesiąc poprzedni = 100"
    assert variables[0]["split"].endswith("to id dotyczy: styczeń")


def test_find_clamps_limit_with_a_note():
    out = call(make_source(FakeBdl()), FIND, {"query": "sprzedaż detaliczna", "limit": 40})
    assert "limit ograniczono do 15." in out["notes"]


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({"query": " "}, "min. 2 znaki"),
        ({"query": "x", "subject_id": "G403"}, "P2497"),
        ({"query": "ludność", "limit": "dużo"}, "liczbą całkowitą"),
        ({"query": "ludność", "limit": 0}, "co najmniej 1"),
        ({"query": 5}, "tekstem"),
    ],
)
def test_find_input_errors(payload, fragment):
    fake = FakeBdl()
    with pytest.raises(ToolError, match=fragment):
        call(make_source(fake), FIND, payload)
    assert fake.requests == []


# ------------------------------------------------------------------ data


def test_variable_data_for_poland_is_ready_for_calculate_trend():
    fake = FakeBdl()
    out = call(make_source(fake), DATA, {"variable_id": 64428, "last_years": 3})

    assert fake.paths() == ["/variables/64428", "/subjects/P2497", "/data/by-variable/64428"]
    data_request = fake.requests[-1].url.params
    assert data_request["unit-level"] == "0" and data_request.get_list("year") == ["2023", "2024", "2025"]

    data = out["data"]
    assert data["variable"] == "Przeciętne miesięczne wynagrodzenia brutto – ogółem"
    assert (data["variable_id"], data["subject_id"], data["measure_unit"]) == (64428, "P2497", "zł")
    assert (data["area"], data["last_update"]) == ("polska", "2026-09-08")
    assert data["units"] == [{"unit_name": "Polska", "series": [
        {"period": "2023", "value": 7595.3},
        {"period": "2024", "value": 8630.27},
        {"period": "2025", "value": 9371.11},
    ]}]
    assert out["source"]["url"].endswith("/data/by-variable/64428?format=json&lang=pl&unit-level=0"
                                         "&year=2023&year=2024&year=2025")
    assert any("10 i więcej osób" in n for n in out["notes"])  # methodology caveat from the subject

    trend = calculate_trend.handler({"label": "wynagrodzenie", "series": data["units"][0]["series"]}, CTX)
    assert trend["direction"] == "rising" and trend["pct_change_total"] == 23.38


def test_variable_data_for_voivodeships_sorted_with_flags_and_gaps():
    # Real response with two attrIds changed: 9 = "szacunki wstępne", 50 = "dana jeszcze niedostępna".
    fake = FakeBdl(attrs={("MAZOWIECKIE", "2025"): 9, ("LUBUSKIE", "2024"): 50})
    out = call(make_source(fake), DATA, {"variable_id": 64428, "area": "wojewodztwa"})

    params = fake.requests[-1].url.params
    assert params["unit-level"] == "2" and params["page-size"] == "20"
    assert params.get_list("year") == [str(y) for y in range(2020, 2026)]  # default: last 6 years

    units = out["data"]["units"]
    names = [u["unit_name"] for u in units]
    assert len(units) == 16
    assert names[:5] == ["Dolnośląskie", "Kujawsko-pomorskie", "Lubelskie", "Lubuskie", "Łódzkie"]
    assert names[-4:] == ["Świętokrzyskie", "Warmińsko-mazurskie", "Wielkopolskie", "Zachodniopomorskie"]

    units = by_name(units)
    assert units["Mazowieckie"]["flags"] == {"2025": "szacunek wstępny"}
    assert units["Mazowieckie"]["series"][-1] == {"period": "2025", "value": 10914.07}
    lubuskie = units["Lubuskie"]
    assert lubuskie["missing"] == {"2024": "dana jeszcze niedostępna"}
    assert [p["period"] for p in lubuskie["series"]] == ["2020", "2021", "2022", "2023", "2025"]
    assert all(p["value"] > 0 for p in lubuskie["series"])  # no placeholder zero
    assert "flags" not in units["Opolskie"] and "missing" not in units["Opolskie"]
    notes = " ".join(out["notes"])
    assert "szacunek wstępny" in notes and "missing" in notes


def test_period_without_data_in_any_voivodeship_is_reported_once():
    names = [u["name"] for u in WAGES_WOJ["results"]]
    fake = FakeBdl(attrs={(name, "2025"): 50 for name in names})
    out = call(make_source(fake), DATA, {"variable_id": 64428, "area": "wojewodztwa"})
    units = out["data"]["units"]
    assert all(u["series"][-1]["period"] == "2024" and "missing" not in u for u in units)
    assert any("2025 (dana jeszcze niedostępna)" in n for n in out["notes"])


def test_voivodeship_retail_sales_warn_about_seat_allocation():
    source = make_source(FakeBdl())
    out = call(source, DATA, {"variable_id": 454140, "area": "wojewodztwa"})
    units = by_name(out["data"]["units"])
    # Real 2025 values: head offices of big chains put Wielkopolskie at 2.5x the national level.
    assert units["Wielkopolskie"]["series"][-1] == {"period": "2025", "value": 90691}
    assert any("siedziby przedsiębiorstwa" in n for n in out["notes"])
    assert any(n.endswith("NSP 2021.") for n in out["notes"])  # 394-char methodology kept whole

    poland = call(source, DATA, {"variable_id": 454140})
    assert poland["data"]["units"][0]["series"][-1] == {"period": "2025", "value": 36123}
    assert not any("siedziby" in n for n in poland["notes"])


def test_single_voivodeship_is_compact_and_reuses_the_cached_response():
    fake = FakeBdl()
    source = make_source(fake)
    everything = call(source, DATA, {"variable_id": 454140, "area": "wojewodztwa"})
    sent = len(fake.requests)

    one = call(source, DATA, {"variable_id": 454140, "wojewodztwo": "Malopolskie"})  # spelling is forgiven
    assert len(fake.requests) == sent  # same unit-level=2 query, served from the HttpJson cache
    assert one["data"]["area"] == "wojewodztwa"
    assert one["data"]["units"] == [{"unit_name": "Małopolskie", "series": [
        {"period": str(year), "value": value}
        for year, value in zip(range(2020, 2026), [19422, 21643, 27807, 28213, 28415, 30800])
    ]}]
    assert 3 * len(json.dumps(one, ensure_ascii=False)) < len(json.dumps(everything, ensure_ascii=False))

    both = call(source, DATA, {"variable_id": 454140, "area": "polska", "wojewodztwo": "małopolskie"})
    assert [u["unit_name"] for u in both["data"]["units"]] == ["Małopolskie"]
    assert any("area='polska'" in n for n in both["notes"])


def test_one_month_variable_gets_month_periods():
    out = call(make_source(FakeBdl()), DATA, {"variable_id": 1542339, "last_years": 3})
    data = out["data"]
    assert data["variable"] == (
        "Sprzedaż detaliczna towarów wg rodzajów działalności przedsiębiorstwa (dane miesięczne) – miesiące: "
        "styczeń; rodzaje działalności: ogółem; dynamika: dynamika - miesiąc poprzedni = 100"
    )
    assert data["units"][0]["series"] == [
        {"period": "2024-01", "value": 80.3},
        {"period": "2025-01", "value": 83},
        {"period": "2026-01", "value": 82.1},
    ]
    assert any("RRRR-MM" in n and "Eurostat" in n for n in out["notes"])


def test_variable_without_any_value_says_why_and_what_else_to_try():
    # Real: the Poland-level values of this monthly variable are withheld (attrId 4 and 91, val 0).
    with pytest.raises(ToolError) as error:
        call(make_source(FakeBdl()), DATA, {"variable_id": 1542348, "last_years": 3})
    message = str(error.value)
    asked, tries = message.split("Spróbuj:")
    assert "area='polska'" in asked and "tajemnica statystyczna" in asked
    assert "area='wojewodztwa'" in tries and "area='polska'" not in tries  # only what was not tried yet
    assert "Eurostat" in tries


def test_variable_data_explicit_years_with_dimension_labels():
    fake = FakeBdl()
    out = call(make_source(fake), DATA, {"variable_id": 72305, "years": [2025, 2015, 2020, 2015]})
    assert fake.requests[-1].url.params.get_list("year") == ["2015", "2020", "2025"]
    data = out["data"]
    assert data["variable"] == "Ludność wg grup wieku i płci – wiek: ogółem; płeć: ogółem"
    assert data["measure_unit"] == "osoba"
    assert data["units"][0]["series"] == [
        {"period": "2015", "value": 38437239},
        {"period": "2020", "value": 38088564},
        {"period": "2025", "value": 37332510},
    ]
    assert any("31 grudnia" in n for n in out["notes"])


def test_variable_data_skips_years_outside_availability():
    this_year = date.today().year  # 2026 or later: never in the 1995-2025 fixture
    payload = {"variable_id": 72305, "years": [2015, this_year], "last_years": 40}  # last_years is ignored
    out = call(make_source(FakeBdl()), DATA, payload)
    assert out["data"]["units"][0]["series"] == [{"period": "2015", "value": 38437239}]
    assert any(f"Pominięto lata bez danych w BDL: {this_year}" in n for n in out["notes"])
    assert not any("last_years" in n for n in out["notes"])


def test_variable_data_turns_non_numeric_values_into_gaps():
    fake = FakeBdl(vals={("POLSKA", "2024"): None})
    out = call(make_source(fake), DATA, {"variable_id": 64428, "last_years": 3, "area": "Polska"})
    unit = out["data"]["units"][0]
    assert [p["period"] for p in unit["series"]] == ["2023", "2025"]
    assert unit["missing"] == {"2024": "brak wartości liczbowej"}


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({"variable_id": "abc"}, "liczbą całkowitą"),
        ({"variable_id": 0}, "variable_id"),
        ({"variable_id": 64428, "area": "powiaty"}, "'polska' albo 'wojewodztwa'"),
        ({"variable_id": 64428, "wojewodztwo": "Kraków"}, "Kraków → małopolskie"),
        ({"variable_id": 64428, "wojewodztwo": 12}, "Nieznane województwo"),
        ({"variable_id": 64428, "years": [1990]}, "1995"),
        ({"variable_id": 64428, "years": "2020"}, "listą lat"),
        ({"variable_id": 64428, "years": list(range(2000, 2016))}, "najwyżej 15"),
        ({"variable_id": 64428, "last_years": 0}, "co najmniej 1"),
    ],
)
def test_variable_data_input_errors(payload, fragment):
    fake = FakeBdl()
    with pytest.raises(ToolError, match=fragment):
        call(make_source(fake), DATA, payload)
    assert fake.requests == []


def test_variable_data_years_without_data_name_available_range():
    with pytest.raises(ToolError, match="2002–2025"):
        call(make_source(FakeBdl()), DATA, {"variable_id": 64428, "years": [1996, 1997]})


def test_variable_data_refuses_voivodeships_for_country_level_variable():
    fake = FakeBdl(details={64428: {**VARIABLE_DETAILS[64428], "level": 0}})  # modified copy
    with pytest.raises(ToolError, match="area='polska'"):
        call(make_source(fake), DATA, {"variable_id": 64428, "area": "wojewodztwa"})
    assert fake.paths() == ["/variables/64428"]


def test_unknown_variable_points_to_find_tool():
    with pytest.raises(ToolError, match=FIND):
        call(make_source(FakeBdl()), DATA, {"variable_id": 987654321})


def test_bad_request_gets_an_actionable_message():
    with pytest.raises(ToolError, match="HTTP 400.*popraw parametry"):
        call(make_source(FakeBdl(status=400)), DATA, {"variable_id": 64428})


def test_methodology_note_is_cut_at_a_sentence_end():
    clipped = gus._clip(TOURISM_DESCRIPTION, 400)
    assert clipped.endswith("(np. codzienne sprzątanie).") and len(clipped) <= 400
    assert gus._clip(RETAIL_DESCRIPTION, 300).endswith("NSP 2011.")  # "2022 r. - ..." is no sentence end
    assert gus._clip("słowo " * 100, 50).endswith("…")


# ------------------------------------------------------------------ rate limits


def test_find_survives_a_rate_limited_endpoint():
    # Live state on 2026-12-02: only /variables?subject-id= answered 429 (12 h quota of the IP).
    fake = FakeBdl(blocked={"/variables"})
    source = make_source(fake)
    out = call(source, FIND, {"query": "sprzedaż detaliczna"})
    assert fake.paths() == ["/subjects/search", "/variables/search", "/variables", "/variables"]  # 1 retry
    variables = out["data"]["variables"]
    assert [v["id"] for v in variables[:2]] == [454139, 454140]  # verified core ids need no listing
    assert len(variables) == 5  # + 3 monthly series from the variable search
    assert "P2329" in [s["id"] for s in out["data"]["subjects"]]  # can be opened later with subject_id
    assert any("lista zmiennych tematu P2329" in n and "limit" in n for n in out["notes"])

    # The paused endpoint is not called again; the others still are.
    fake.requests.clear()
    wages = call(source, FIND, {"query": "przeciętne miesięczne wynagrodzenie"})
    assert "/variables" not in fake.paths() and "/subjects/search" in fake.paths()
    assert [v["id"] for v in wages["data"]["variables"]] == [64428, 64429]
    data = call(source, DATA, {"variable_id": 64428, "last_years": 3})
    assert data["data"]["units"][0]["series"][-1] == {"period": "2025", "value": 9371.11}


def test_variable_data_survives_unavailable_subject_details():
    fake = FakeBdl(blocked={"/subjects/P2497"})
    out = call(make_source(fake), DATA, {"variable_id": 64428, "last_years": 3})
    assert fake.paths() == ["/variables/64428", "/subjects/P2497", "/subjects/P2497", "/data/by-variable/64428"]
    assert out["data"]["variable"] == "Przeciętne miesięczne wynagrodzenia brutto – ogółem"  # known core subject
    assert out["data"]["units"][0]["series"][-1] == {"period": "2025", "value": 9371.11}
    assert "last_update" not in out["data"]
    assert any("opis tematu P2497" in n for n in out["notes"])


def test_rate_limit_pauses_only_the_limited_endpoints():
    fake = FakeBdl(status=429)
    source = make_source(fake)
    with pytest.raises(ToolError, match="limit zapytań API"):
        call(source, FIND, {"query": "ludność"})
    assert fake.paths() == ["/subjects/search"] * 2 + ["/variables/search"] * 2  # HttpJson retried once

    # Paused process-wide: no further requests, an answer that says what to do instead.
    fake.requests.clear()
    with pytest.raises(ToolError, match="Eurostat"):
        call(make_source(fake), FIND, {"query": "wynagrodzenia"})
    assert fake.requests == []

    # Another endpoint is still tried once (then paused too).
    with pytest.raises(ToolError, match="limit zapytań API"):
        call(source, DATA, {"variable_id": 64428})
    assert fake.paths() == ["/variables/64428"] * 2


# ------------------------------------------------------------------ client id, throttle


def test_client_id_env_is_sent_as_header(monkeypatch):
    fake = FakeBdl()
    monkeypatch.setattr(
        gus, "HttpJson", lambda **kw: HttpJson(transport=httpx.MockTransport(fake), retry_delay=0, **kw)
    )
    payload = {"variable_id": 72305, "years": [2015, 2020, 2025]}

    monkeypatch.setenv("GUS_BDL_CLIENT_ID", "test-client")
    call(GusBdlSource(min_interval=0), DATA, payload)
    assert {r.headers.get("x-clientid") for r in fake.requests} == {"test-client"}

    monkeypatch.delenv("GUS_BDL_CLIENT_ID")
    fake.requests.clear()
    call(GusBdlSource(min_interval=0), DATA, payload)
    assert fake.requests and all("x-clientid" not in r.headers for r in fake.requests)


def test_rate_guard_spaces_requests_and_pauses_per_endpoint(monkeypatch):
    sleeps: list[float] = []
    monkeypatch.setattr(gus.time, "sleep", sleeps.append)
    guard = gus._RateGuard()
    guard.wait(0.25)
    guard.wait(0.25)
    guard.wait(0)
    assert len(sleeps) == 1 and 0.2 < sleeps[0] <= 0.25
    assert guard.blocked_for("/variables") == 0
    guard.block("/variables", 60)
    assert 59 < guard.blocked_for("/variables") <= 60
    assert guard.blocked_for("/variables/search") == 0
    assert gus._endpoint("/variables/454140") == gus._endpoint("/variables/64428") == "/variables/{id}"
    assert (gus._endpoint("/subjects/P2329"), gus._endpoint("/variables")) == ("/subjects/{id}", "/variables")
