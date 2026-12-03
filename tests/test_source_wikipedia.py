"""Offline tests for the Wikipedia source.

Fixtures are trimmed copies of real responses observed on 2026-12-02 from
pl/en.wikipedia.org (Action API) and wikimedia.org (pageviews REST API).
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from urllib.parse import unquote

import httpx
import pytest

from agentcore.memory import InMemoryStore
from agentcore.sources import HttpJson, SourceKind, SourceStatus
from agentcore.sources import wikipedia
from agentcore.sources.wikipedia import WikipediaSource
from agentcore.tools import ToolContext, ToolError

# -- real data (views copied verbatim from the API responses) -----------------------

# pl "Len", monthly from 2024-11; 1551 is the full November 2024 (from a request starting
# 20241101). The last value is the partial month 2026-12 (only 2026-12-01 was published
# when the data was fetched on 2026-12-02).
LEN_NOV_2024 = 1551
LEN_MONTHLY = [1404, 1707, 1320, 1445, 1377, 1536, 1388, 1264, 1212, 1267, 1608, 1576,
               1071, 1042, 858, 1113, 1170, 1197, 1395, 1448, 1048, 1112, 1238, 689, 24]
# pl "LEN" (a disambiguation page), monthly from 2024-12; zero months come back as 0
LEN_DISAMBIG_MONTHLY = [1, 3, 1, 1, 1, 8, 4, 8, 6, 10, 3, 5, 3, 3, 0, 1, 4, 4, 1, 1, 1, 6, 5, 4, 0]
# en "Flax" and "AC/DC", monthly from 2024-12 (last value: partial 2026-12)
FLAX_MONTHLY = [28926, 33925, 29810, 33161, 33903, 33238, 30414, 30974, 30946, 28652, 28560, 27592,
                26529, 29036, 26589, 26318, 27422, 29731, 27341, 25778, 29541, 24500, 23590, 19693, 594]
ACDC_MONTHLY = [238670, 199984, 236961, 197969, 254867, 269369, 232605, 265037, 236935, 159345,
                154675, 289944, 173922, 142813, 135077, 155181, 146306, 148024, 135144, 197133,
                200224, 197502, 143902, 124506, 3223]
# pl "Len", daily 2026-09-01 .. 2026-12-01
LEN_DAILY = [37, 28, 41, 28, 24, 30, 32, 37, 36, 36, 34, 30, 41, 21, 29, 33, 31, 22, 23, 31, 47, 25,
             46, 62, 52, 30, 41, 85, 59, 41, 79, 35, 30, 38, 69, 50, 53, 45, 31, 31, 43, 37, 26, 30,
             51, 24, 32, 44, 33, 47, 45, 48, 28, 29, 37, 37, 41, 38, 54, 27, 26, 24, 33, 27, 24, 26,
             25, 21, 25, 20, 18, 26, 30, 25, 27, 23, 20, 30, 24, 21, 19, 13, 26, 21, 17, 22, 24, 20,
             14, 17, 27, 24]
# pl "Konklawe 2025": the API omits the months before the article existed
KONKLAWE_MONTHLY = [28027, 80858, 2708, 2071, 1826, 1458, 1486, 1813, 2053]

PAGEVIEWS = {
    ("pl.wikipedia", "Len", "monthly"): ("2024-11", [LEN_NOV_2024, *LEN_MONTHLY]),
    ("pl.wikipedia", "LEN", "monthly"): ("2024-12", LEN_DISAMBIG_MONTHLY),
    ("en.wikipedia", "Flax", "monthly"): ("2024-12", FLAX_MONTHLY),
    ("en.wikipedia", "AC/DC", "monthly"): ("2024-12", ACDC_MONTHLY),
    ("pl.wikipedia", "Len", "daily"): ("2026-09-01", LEN_DAILY),
    ("pl.wikipedia", "Konklawe 2025", "monthly"): ("2025-04", KONKLAWE_MONTHLY),
}

NOT_FOUND = {
    "detail": "The date(s) you used are valid, but we either do not have data for those date(s), "
    "or the project you asked for is not loaded yet. Please check documentation for more information",
    "method": "get",
    "status": 404,
    "title": "Not Found",
    "type": "about:blank",
}
ROBOT_POLICY_403 = "Please respect our robot policy https://w.wiki/4wJS when crawling us."

# Action API (formatversion=2) title lookups, keyed by (lang, titles param)
TITLES = {
    ("pl", "Len|Odzież lniana|LEN"): {
        "batchcomplete": True,
        "query": {
            "pages": [
                {"ns": 0, "title": "Odzież lniana", "missing": True},
                {"pageid": 171954, "ns": 0, "title": "Len"},
                {"pageid": 2704654, "ns": 0, "title": "LEN", "pageprops": {"disambiguation": ""}},
            ]
        },
    },
    ("pl", "Len"): {"batchcomplete": True, "query": {"pages": [{"pageid": 171954, "ns": 0, "title": "Len"}]}},
    ("pl", "LEN"): {
        "batchcomplete": True,
        "query": {"pages": [{"pageid": 2704654, "ns": 0, "title": "LEN", "pageprops": {"disambiguation": ""}}]},
    },
    ("pl", "len|Len|Kategoria:Len"): {
        "batchcomplete": True,
        "query": {
            "normalized": [{"fromencoded": False, "from": "len", "to": "Len"}],
            "pages": [
                {"ns": 14, "title": "Kategoria:Len", "missing": True},
                {"pageid": 171954, "ns": 0, "title": "Len"},
            ],
        },
    },
    ("pl", "Konklawe 2025"): {
        "batchcomplete": True,
        "query": {"pages": [{"pageid": 5873341, "ns": 0, "title": "Konklawe 2025"}]},
    },
    ("en", "linseed|AC/DC"): {
        "batchcomplete": True,
        "query": {
            "normalized": [{"fromencoded": False, "from": "linseed", "to": "Linseed"}],
            "redirects": [{"from": "Linseed", "to": "Flax"}],
            "pages": [
                {"pageid": 38869, "ns": 0, "title": "Flax"},
                {"pageid": 149225, "ns": 0, "title": "AC/DC"},
            ],
        },
    },
}

# Action API full-text searches, keyed by (lang, srsearch)
SEARCHES = {
    ("pl", "odzież lniana"): {
        "batchcomplete": True,
        "query": {
            "searchinfo": {"totalhits": 5, "suggestion": "odwilż lenina", "suggestionsnippet": "<em>odwilż lenina</em>"},
            "search": [
                {"ns": 0, "title": "Płótno", "pageid": 197057,
                 "snippet": "barwiona, stosowana na bieliznę, damską <span class=\"searchmatch\">odzież</span>, wyroby "
                 "dekoracyjne itp. płótno krawieckie – gruba tkanina <span class=\"searchmatch\">lniana</span> z "
                 "surowej przędzy dodatkowo usztywniona"},
                {"ns": 0, "title": "Strój pszczyński", "pageid": 5641580,
                 "snippet": "statusu majątkowego, jednak każdy z nich miał wspólne elementy takie jak "
                 "<span class=\"searchmatch\">lniana</span> koszula, żupan i spodnie wpuszczane w buty. Innymi "
                 "elementami były: Koszula:"},
                {"ns": 0, "title": "Bokserki", "pageid": 697881,
                 "snippet": "średniowieczu bielizna męska była bardziej rozbudowana. Należała do niej biała, "
                 "<span class=\"searchmatch\">lniana</span> koszula z długim rękawem i luźne, długie, również "
                 "lniane, spodenki wiązane"},
            ],
        },
    },
    ("en", "linen clothing"): {
        "batchcomplete": "",
        "query": {
            "searchinfo": {"totalhits": 2225, "suggestion": "lines clothing", "suggestionsnippet": "lines clothing"},
            "search": [
                {"ns": 0, "title": "Linen", "pageid": 56212,
                 "snippet": "use in <span class=\"searchmatch\">clothing</span> and household items. <span "
                 "class=\"searchmatch\">Linen</span> is very strong and absorbent and dries faster than cotton."},
                {"ns": 0, "title": "Linens", "pageid": 2053455,
                 "snippet": "The tradition of calling household fabric goods &quot;<span class=\"searchmatch\">"
                 "linens</span>&quot; dates"},
            ],
        },
    },
    ("pl", "xqzvjkw lniana"): {
        "batchcomplete": "",
        "query": {
            "searchinfo": {"totalhits": 0, "suggestion": "xqzvjkw lenina", "suggestionsnippet": "xqzvjkw <em>lenina</em>"},
            "search": [],
        },
    },
}


# -- fake Wikimedia ------------------------------------------------------------------


def _timestamps(first: str, n: int, granularity: str) -> list[str]:
    if not n:
        return []
    if granularity == "monthly":
        year, month = int(first[:4]), int(first[5:7])
        out = []
        for _ in range(n):
            out.append(f"{year:04d}{month:02d}0100")
            year, month = (year + 1, 1) if month == 12 else (year, month + 1)
        return out
    start = date.fromisoformat(first)
    return [(start + timedelta(days=k)).strftime("%Y%m%d00") for k in range(n)]


class FakeWikimedia:
    """Serves the fixtures the way the live APIs do (range filter, 404 without data)."""

    def __init__(self, published_until: date) -> None:
        self.published_until = published_until.strftime("%Y%m%d")
        self.requests: list[httpx.Request] = []
        self.status_for: dict[str, int] = {}  # URL fragment -> forced HTTP status
        self.json_for: dict[str, object] = {}  # URL fragment -> forced 200 JSON body
        # article -> last day with any traffic; like the real API, quieter days are not stored
        self.last_traffic_day: dict[str, date] = {}
        self.connect_error_host: str | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == self.connect_error_host:
            raise httpx.ConnectError("name resolution failed", request=request)
        for fragment, status in self.status_for.items():
            if fragment in str(request.url):
                return httpx.Response(status, text=ROBOT_POLICY_403 if status == 403 else "error")
        for fragment, body in self.json_for.items():
            if fragment in str(request.url):
                return httpx.Response(200, json=body)
        if request.url.path == "/w/api.php":
            lang, params = request.url.host.split(".")[0], request.url.params
            if params.get("list") == "search":
                return httpx.Response(200, json=SEARCHES[(lang, params["srsearch"])])
            return httpx.Response(200, json=TITLES[(lang, params["titles"])])
        return self._pageviews(request)

    def _pageviews(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.raw_path.decode().split("/")
        project, access, agent, article, granularity, start, end = parts[6:13]
        assert (access, agent) == ("all-access", "user")
        title = unquote(article).replace("_", " ")
        first, values = PAGEVIEWS.get((project, title, granularity), ("2000-01", []))
        last_traffic = self.last_traffic_day.get(title, date.max).strftime("%Y%m%d")
        items = []
        for timestamp, views in zip(_timestamps(first, len(values), granularity), values):
            # A month is returned when any of its days in [start, end] is published
            in_range = start[:6] <= timestamp[:6] <= end[:6] if granularity == "monthly" else start <= timestamp[:8] <= end
            if in_range and timestamp[:8] <= min(self.published_until, last_traffic):
                items.append({"project": project, "article": unquote(article), "granularity": granularity,
                              "timestamp": timestamp, "access": access, "agent": agent, "views": views})
        if not items:
            return httpx.Response(404, json=NOT_FOUND)
        return httpx.Response(200, json={"items": items})

    def pageview_paths(self) -> list[str]:
        return [r.url.raw_path.decode() for r in self.requests if r.url.host == "wikimedia.org"]


@pytest.fixture
def ctx() -> ToolContext:
    return ToolContext(agent_id="t", run_id="r", user_id=None, memory=InMemoryStore())


def make(monkeypatch, today: date, published_until: date | None = None):
    monkeypatch.setattr(wikipedia, "_utc_today", lambda: today)
    fake = FakeWikimedia(published_until or today - timedelta(days=1))
    source = WikipediaSource(HttpJson(transport=httpx.MockTransport(fake), retry_delay=0))
    return {t.name: t for t in source.tools()}, fake


def periods(article: dict) -> list[str]:
    return [p["period"] for p in article["series"]]


# -- metadata ------------------------------------------------------------------------


def test_source_metadata_and_tool_contract():
    source = WikipediaSource(HttpJson(transport=httpx.MockTransport(lambda r: httpx.Response(500)), retry_delay=0))
    assert source.id == "wikipedia"
    assert source.kind == SourceKind.interest
    assert source.name and source.description and source.capabilities and source.homepage
    assert source.info(None, None).status == SourceStatus.ready

    tools = source.tools()
    assert [t.name for t in tools] == ["wikipedia_find_articles", "wikipedia_pageviews"]
    required = {"wikipedia_find_articles": ["query"], "wikipedia_pageviews": ["articles"]}
    for t in tools:
        assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", t.name) and t.name.startswith("wikipedia_")
        schema = t.input_schema
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert schema["required"] == required[t.name]
        assert set(schema["required"]) <= set(schema["properties"])
        assert all(p.get("description") for p in schema["properties"].values())
    props = tools[1].input_schema["properties"]
    assert props["granularity"]["enum"] == ["monthly", "daily"]
    # The schema patterns accept what the handlers document and reject what they refuse
    for key in ("start", "end"):
        assert all(re.match(props[key]["pattern"], v) for v in ("2024", "2024-01", "2024-01-15"))
        assert not re.match(props[key]["pattern"], "05/2024")
    lang_pattern = tools[0].input_schema["properties"]["lang"]["pattern"]
    assert all(re.match(lang_pattern, v) for v in ("pl", "en", "simple", "zh-min-nan", "be-tarask"))
    assert not re.match(lang_pattern, "Polish!")


# -- wikipedia_find_articles -----------------------------------------------------------


def test_find_articles_returns_exact_titles_urls_and_clean_snippets(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    out = json.loads(tools["wikipedia_find_articles"].run({"query": " odzież   lniana ", "limit": 3}, ctx))

    params = fake.requests[0].url.params
    assert fake.requests[0].url.host == "pl.wikipedia.org"
    assert (params["list"], params["srsearch"], params["srnamespace"], params["srlimit"]) == (
        "search", "odzież lniana", "0", "3")

    data = out["data"]
    assert data["total_hits"] == 5
    assert [r["title"] for r in data["results"]] == ["Płótno", "Strój pszczyński", "Bokserki"]
    assert data["results"][0]["url"] == "https://pl.wikipedia.org/wiki/P%C5%82%C3%B3tno"
    assert data["results"][1]["url"] == "https://pl.wikipedia.org/wiki/Str%C3%B3j_pszczy%C5%84ski"
    snippets = [r["snippet"] for r in data["results"]]
    assert all("<" not in s and len(s) <= 161 for s in snippets)
    assert snippets[0].startswith("barwiona, stosowana na bieliznę, damską odzież")
    assert snippets[2].endswith("…")  # long snippet cut at a word boundary
    assert "did_you_mean" not in data  # the (poor) spelling hint only shows without results
    assert out["source"]["id"] == "wikipedia" and out["source"]["kind"] == "interest"
    assert out["source"]["url"].startswith("https://pl.wikipedia.org/w/index.php?search=odzie%C5%BC+lniana")
    assert any("wikipedia_pageviews" in n for n in out["notes"])


def test_find_articles_other_language_unescapes_entities(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    out = tools["wikipedia_find_articles"].handler({"query": "linen clothing", "lang": "EN", "limit": 2}, ctx)
    assert fake.requests[0].url.host == "en.wikipedia.org"
    titles = [r["title"] for r in out["data"]["results"]]
    assert titles == ["Linen", "Linens"]
    assert out["data"]["results"][1]["snippet"] == 'The tradition of calling household fabric goods "linens" dates'


def test_find_articles_without_results_suggests_a_simpler_query(monkeypatch, ctx):
    tools, _ = make(monkeypatch, date(2026, 12, 2))
    out = tools["wikipedia_find_articles"].handler({"query": "xqzvjkw lniana"}, ctx)
    assert out["data"]["results"] == []
    assert out["data"]["total_hits"] == 0
    assert out["data"]["did_you_mean"] == "xqzvjkw lenina"
    assert "krótszej frazy" in out["notes"][0]


def test_snippet_cleanup_drops_tags_and_invisible_characters():
    # Real snippet from pl search for "len" (contains a U+FEFF inside the match)
    raw = ("<span class=\"searchmatch\">Lens</span> (wymowa) – gmina we Francji, w regionie Hauts-de-France, "
           "w departamencie Pas-de-Calais, w kantonie <span class=\"searchmatch\">Lens\ufeff</span>(inne języki).")
    cleaned = wikipedia._clean_snippet(raw)
    assert "\ufeff" not in cleaned and "<" not in cleaned
    assert "w kantonie Lens(inne języki)." in cleaned
    short = wikipedia._clean_snippet(raw, limit=40)
    assert short == "Lens (wymowa) – gmina we Francji, w…"
    assert wikipedia._clean_snippet("a\u00adb\u200bc\u2060d") == "abcd"


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({"query": "   "}, "Podaj query"),
        ({"query": "x" * 301}, "za długie"),
        ({"query": "len", "limit": 11}, "limit"),
        ({"query": "len", "limit": True}, "limit"),
        ({"query": "len", "lang": "Polish!"}, "kod języka"),
        ({"query": "len", "lang": "www"}, "kod języka"),
    ],
)
def test_find_articles_validates_input(monkeypatch, ctx, payload, fragment):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    with pytest.raises(ToolError, match=fragment):
        tools["wikipedia_find_articles"].handler(payload, ctx)
    assert fake.requests == []


# -- wikipedia_pageviews ---------------------------------------------------------------


def test_pageviews_monthly_uses_complete_months_and_compares_year_on_year(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    raw = tools["wikipedia_pageviews"].run({"articles": ["Len"]}, ctx)
    out = json.loads(raw)

    # 24 complete months, a spare month in case November must go, and one probe day
    # proving November is fully published - all in a single request
    assert fake.pageview_paths() == [
        "/api/rest_v1/metrics/pageviews/per-article/pl.wikipedia/all-access/user/Len/monthly/20241101/20261201"
    ]
    data = out["data"]
    assert (data["granularity"], data["range"]) == ("monthly", {"start": "2024-12", "end": "2026-11"})
    (article,) = data["articles"]
    assert article["title"] == "Len" and article["url"] == "https://pl.wikipedia.org/wiki/Len"
    assert article["series"][0] == {"period": "2024-12", "value": 1404}
    assert article["series"][-1] == {"period": "2026-11", "value": 689}  # the partial December is excluded
    assert len(article["series"]) == 24
    assert article["total"] == sum(LEN_MONTHLY[:24])
    assert article["mean"] == round(sum(LEN_MONTHLY[:24]) / 24, 2)
    assert article["peak"] == {"period": "2025-01", "value": 1707}
    assert article["peak_to_median"] == 1.35  # 1707 / median 1265.5
    assert article["comparison"] == {
        "last_month_yoy": {"period": "2026-11", "value": 689, "year_ago": 1576, "change_pct": -56.28},
        "last_3_months_yoy": {"period": "2026-09..2026-11", "value": 3039, "year_ago": 4451, "change_pct": -31.72},
    }
    assert "notes" not in article
    assert out["source"]["url"] == (
        "https://pageviews.wmcloud.org/?project=pl.wikipedia.org&platform=all-access&agent=user"
        "&redirects=0&start=2024-12-01&end=2026-11-30&pages=Len"
    )
    assert any("calculate_trend" in n for n in out["notes"])
    assert any("nie sprzedaż" in n for n in out["notes"])
    assert len(raw) < 2500  # compact enough to be cheap model input


def test_pageviews_missing_article_does_not_fail_the_call(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    out = tools["wikipedia_pageviews"].handler({"articles": ["Len", "Odzież lniana", "LEN"]}, ctx)

    len_entry, missing, disambiguation = out["data"]["articles"]
    assert len(len_entry["series"]) == 24
    assert missing == {
        "requested": "Odzież lniana",
        "error": "Brak artykułu 'Odzież lniana' w pl.wikipedia. Znajdź dokładny tytuł przez wikipedia_find_articles.",
    }
    assert disambiguation["title"] == "LEN"
    assert disambiguation["series"][14] == {"period": "2026-02", "value": 0}
    assert "ujednoznaczniająca" in disambiguation["notes"][0]
    # one title lookup + pageviews only for the two existing articles
    assert len(fake.requests) == 3
    assert [p.split("/")[9] for p in fake.pageview_paths()] == ["Len", "LEN"]
    assert out["source"]["url"].endswith("&pages=Len|LEN")


def test_pageviews_resolves_redirects_and_encodes_titles(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    out = tools["wikipedia_pageviews"].handler(
        {"articles": ["linseed", "AC/DC"], "lang": "en", "months_back": 13}, ctx
    )

    assert fake.pageview_paths() == [
        "/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user/Flax/monthly/20251001/20261201",
        "/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user/AC%2FDC/monthly/20251001/20261201",
    ]
    flax, acdc = out["data"]["articles"]
    assert (flax["requested"], flax["title"], flax["redirected_from"]) == ("linseed", "Flax", "Linseed")
    assert periods(flax)[0] == "2025-11" and periods(flax)[-1] == "2026-11"
    # 13 months allow a single-month comparison only
    assert flax["comparison"] == {
        "last_month_yoy": {"period": "2026-11", "value": 19693, "year_ago": 27592, "change_pct": -28.63}
    }
    assert acdc["title"] == "AC/DC" and "requested" not in acdc
    assert acdc["url"] == "https://en.wikipedia.org/wiki/AC/DC"
    assert acdc["comparison"]["last_month_yoy"]["change_pct"] == -57.06
    assert "pages=Flax|AC%2FDC" in out["source"]["url"]


def test_pageviews_skips_last_month_until_it_is_fully_published(monkeypatch, ctx):
    # On 2026-12-01 nothing from December is published, so November may be partial
    tools, fake = make(monkeypatch, date(2026, 12, 1), published_until=date(2026, 11, 30))
    out = tools["wikipedia_pageviews"].handler({"articles": ["Len"]}, ctx)

    (article,) = out["data"]["articles"]
    # The spare month keeps the requested 24 points
    assert fake.pageview_paths()[0].endswith("/Len/monthly/20241101/20261201")
    assert out["data"]["range"] == {"start": "2024-11", "end": "2026-10"}
    assert len(article["series"]) == 24
    assert article["series"][0] == {"period": "2024-11", "value": LEN_NOV_2024}
    assert article["comparison"]["last_month_yoy"] == {
        "period": "2026-10", "value": 1238, "year_ago": 1608, "change_pct": -23.01
    }
    assert any("Pominięto 2026-11" in n for n in out["notes"])
    assert "start=2024-11-01&end=2026-10-31" in out["source"]["url"]

    # months_back=13 still yields 13 months, so the year-on-year comparison survives
    out = tools["wikipedia_pageviews"].handler({"articles": ["Len"], "months_back": 13}, ctx)
    (article,) = out["data"]["articles"]
    assert periods(article)[0] == "2025-10" and len(article["series"]) == 13
    assert article["comparison"]["last_month_yoy"]["change_pct"] == -23.01


def test_pageviews_low_traffic_month_is_kept_after_the_publication_lag(monkeypatch, ctx):
    # "LEN" had no traffic at all in December, so the API stores no December day for it.
    # On 2026-12-10 November is surely published: the missing probe must not drop it.
    tools, fake = make(monkeypatch, date(2026, 12, 10))
    fake.last_traffic_day["LEN"] = date(2026, 11, 30)
    out = tools["wikipedia_pageviews"].handler({"articles": ["LEN"], "months_back": 3}, ctx)
    assert periods(out["data"]["articles"][0]) == ["2026-09", "2026-10", "2026-11"]
    assert out["data"]["articles"][0]["series"][-1] == {"period": "2026-11", "value": 4}
    assert not any("Pominięto" in n for n in out["notes"])
    assert fake.pageview_paths()[0].endswith("/LEN/monthly/20260901/20261201")

    # Within the publication lag the same gap is ambiguous: November goes, 3 points stay
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    fake.last_traffic_day["LEN"] = date(2026, 11, 30)
    out = tools["wikipedia_pageviews"].handler({"articles": ["LEN"], "months_back": 3}, ctx)
    assert periods(out["data"]["articles"][0]) == ["2026-08", "2026-09", "2026-10"]
    assert any("Pominięto 2026-11" in n for n in out["notes"])


def test_pageviews_daily_trims_unpublished_days_and_compares_weeks(monkeypatch, ctx):
    # On 2026-12-03 the data for 2026-12-02 is not published yet
    tools, fake = make(monkeypatch, date(2026, 12, 3), published_until=date(2026, 12, 1))
    out = tools["wikipedia_pageviews"].handler({"articles": ["Len"], "granularity": "daily"}, ctx)

    assert fake.pageview_paths()[0].endswith("/Len/daily/20260903/20261202")
    (article,) = out["data"]["articles"]
    assert out["data"]["range"] == {"start": "2026-09-03", "end": "2026-12-01"}
    assert len(article["series"]) == 90
    assert article["series"][-1] == {"period": "2026-12-01", "value": 24}
    assert article["peak"] == {"period": "2026-09-28", "value": 85}
    assert article["comparison"]["last_7_days"] == {
        "period": "2026-11-25..2026-12-01", "value": 148, "previous": 141, "change_pct": 4.96
    }
    last28, prev28 = sum(LEN_DAILY[-28:]), sum(LEN_DAILY[-56:-28])
    assert article["comparison"]["last_28_days"]["value"] == last28
    assert article["comparison"]["last_28_days"]["previous"] == prev28
    assert any("Dane dostępne do 2026-12-01" in n for n in out["notes"])


def test_pageviews_daily_treats_old_missing_days_as_zero(monkeypatch, ctx):
    # No traffic after 2026-11-20 (nothing stored) although data up to 2026-12-01 is published.
    # Days older than the publication lag are real zeros; only the last 3 days stay out.
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    fake.last_traffic_day["Len"] = date(2026, 11, 20)
    out = tools["wikipedia_pageviews"].handler({"articles": ["Len"], "granularity": "daily"}, ctx)

    (article,) = out["data"]["articles"]
    assert out["data"]["range"] == {"start": "2026-09-02", "end": "2026-11-28"}
    nov_20 = LEN_DAILY[(date(2026, 11, 20) - date(2026, 9, 1)).days]
    assert article["series"][-9] == {"period": "2026-11-20", "value": nov_20}
    assert article["series"][-8:] == [{"period": f"2026-11-{d}", "value": 0} for d in range(21, 29)]
    assert any("Dane dostępne do 2026-11-28" in n for n in out["notes"])

    # An explicit range that ended long ago is never trimmed: its quiet days are zeros
    out = tools["wikipedia_pageviews"].handler(
        {"articles": ["Len"], "granularity": "daily", "start": "2026-11-01", "end": "2026-11-25"}, ctx
    )
    assert periods(out["data"]["articles"][0])[-1] == "2026-11-25"
    assert out["data"]["articles"][0]["series"][-1]["value"] == 0
    assert not any("Dane dostępne" in n for n in out["notes"])


def test_pageviews_daily_with_many_articles_stays_within_the_point_budget(monkeypatch, ctx):
    # 5 articles x 91 days would be ~23k characters of model input: the default window shrinks
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    fake.status_for["/w/api.php"] = 503  # titles are then used as given (no lookup fixture needed)
    articles = ["Len", "Bawełna", "Wełna", "Jedwab", "Poliester"]
    out = tools["wikipedia_pageviews"].handler({"articles": articles, "granularity": "daily"}, ctx)

    budget = wikipedia.MAX_POINTS // 5
    assert budget == 60
    assert all(p.endswith("/daily/20261003/20261201") for p in fake.pageview_paths())
    len_entry = out["data"]["articles"][0]
    assert len(len_entry["series"]) == budget and len_entry["series"][0]["period"] == "2026-10-03"
    assert "last_28_days" in len_entry["comparison"]  # 60 days still allow the 28-day comparison
    assert any("skrócono do 60 dni" in n for n in out["notes"])
    assert all("wikipedia_find_articles" in a["error"] for a in out["data"]["articles"][1:])


def test_pageviews_new_article_starts_at_its_first_data(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 3, 10))
    out = tools["wikipedia_pageviews"].handler(
        {"articles": ["Konklawe 2025"], "start": "2024-06", "end": "2025-12"}, ctx
    )

    assert fake.pageview_paths()[0].endswith("/Konklawe_2025/monthly/20240601/20260101")
    (article,) = out["data"]["articles"]
    assert periods(article) == [f"2025-{m:02d}" for m in range(4, 13)]
    assert article["peak"] == {"period": "2025-05", "value": 80858}
    assert article["peak_to_median"] == 39.39  # a media-event spike
    assert "comparison" not in article
    assert any("Brak danych przed 2025-04" in n for n in article["notes"])
    assert any("rok do roku" in n for n in article["notes"])


def test_pageviews_duplicates_and_non_articles_are_reported_per_entry(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    out = tools["wikipedia_pageviews"].handler(
        {"articles": ["len", "Len", "Kategoria:Len", "A<B"], "months_back": 3}, ctx
    )

    first, duplicate, category, invalid = out["data"]["articles"]
    assert (first["requested"], first["title"]) == ("len", "Len")
    assert periods(first) == ["2026-09", "2026-10", "2026-11"]
    assert duplicate == {"requested": "Len", "same_as": "Len"}
    assert category["requested"] == "Kategoria:Len" and "Brak artykułu" in category["error"]
    assert invalid["requested"] == "A<B" and "niedozwolone znaki" in invalid["error"]
    assert len(fake.pageview_paths()) == 1  # the same article is fetched once


def test_pageviews_clips_range_to_complete_periods_and_data_start(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    out = tools["wikipedia_pageviews"].handler({"articles": ["Len"], "end": "2030-05", "months_back": 3}, ctx)
    assert periods(out["data"]["articles"][0]) == ["2026-09", "2026-10", "2026-11"]
    assert any("przycięto do 2026-11" in n for n in out["notes"])

    out = tools["wikipedia_pageviews"].handler({"articles": ["Len"], "start": "2014-01", "end": "2016-06"}, ctx)
    assert fake.pageview_paths()[-1].endswith("/Len/monthly/20150701/20160701")
    assert any("od 2015-07" in n for n in out["notes"])
    # no data in the fixture for 2015-2016: the API answers 404, reported per article
    assert "wikipedia_find_articles" in out["data"]["articles"][0]["error"]


def test_pageviews_falls_back_to_given_titles_when_lookup_fails(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    fake.status_for["/w/api.php"] = 503
    out = tools["wikipedia_pageviews"].handler({"articles": ["nieistniejący artykuł xyz"]}, ctx)

    (entry,) = out["data"]["articles"]
    assert entry["title"] == "Nieistniejący artykuł xyz"
    assert "wikipedia_find_articles" in entry["error"]
    assert any("Nie udało się zweryfikować tytułów" in n for n in out["notes"])
    assert fake.pageview_paths()[0].split("/")[9] == "Nieistniej%C4%85cy_artyku%C5%82_xyz"


def test_pageviews_one_failing_article_keeps_the_others(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    fake.status_for["/user/LEN/"] = 503
    out = tools["wikipedia_pageviews"].handler({"articles": ["Len", "Odzież lniana", "LEN"]}, ctx)
    len_entry, _, failed = out["data"]["articles"]
    assert len(len_entry["series"]) == 24
    assert failed == {"title": "LEN", "error": "Wikipedia (odsłony): błąd HTTP 503."}


def test_pageviews_fails_when_every_request_fails(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    fake.status_for["wikimedia.org"] = 503
    with pytest.raises(ToolError, match="HTTP 503"):
        tools["wikipedia_pageviews"].handler({"articles": ["Len"]}, ctx)


def test_pageviews_ignores_malformed_items(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    good = {"project": "pl.wikipedia", "article": "Len", "granularity": "monthly", "timestamp": "2026110100",
            "access": "all-access", "agent": "user", "views": 689}
    fake.json_for["/user/Len/monthly/"] = {
        "items": [good, "junk", None, {"timestamp": None, "views": 5}, {"timestamp": "2026100100"},
                  {**good, "timestamp": "2026120100", "views": 24}]
    }
    out = tools["wikipedia_pageviews"].handler({"articles": ["Len"], "months_back": 1}, ctx)
    assert out["data"]["articles"][0]["series"] == [{"period": "2026-11", "value": 689}]


@pytest.mark.parametrize("blocked_host", ["wikipedia.org", "wikimedia.org"])
def test_robot_policy_rejection_explains_the_user_agent_fix(monkeypatch, ctx, blocked_host):
    # Live finding: Wikimedia answers httpx with the default (contact-less) User-Agent with 403
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    fake.status_for[blocked_host] = 403
    if blocked_host == "wikipedia.org":
        with pytest.raises(ToolError, match="SOURCES_USER_AGENT"):
            tools["wikipedia_find_articles"].handler({"query": "len"}, ctx)
    with pytest.raises(ToolError, match="SOURCES_USER_AGENT"):
        tools["wikipedia_pageviews"].handler({"articles": ["Len", "Odzież lniana", "LEN"]}, ctx)
    assert len(fake.pageview_paths()) <= 1  # stops at the first rejection


def test_robot_policy_rejection_pauses_requests_and_marks_source_unavailable(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    source = tools["wikipedia_pageviews"].handler.__self__
    fake.status_for["wikimedia.org"] = 403
    with pytest.raises(ToolError, match="SOURCES_USER_AGENT"):
        tools["wikipedia_pageviews"].handler({"articles": ["Len"]}, ctx)
    assert source.status(None, None) == SourceStatus.unavailable
    assert source.info(None, None).status == SourceStatus.unavailable

    sent = len(fake.requests)
    with pytest.raises(ToolError, match="SOURCES_USER_AGENT"):
        tools["wikipedia_find_articles"].handler({"query": "odzież lniana"}, ctx)
    assert len(fake.requests) == sent  # nothing is sent while paused

    monkeypatch.setattr(wikipedia, "monotonic", lambda: 10.0**12)  # the pause is over
    del fake.status_for["wikimedia.org"]
    assert source.status(None, None) == SourceStatus.ready
    out = tools["wikipedia_find_articles"].handler({"query": "odzież lniana"}, ctx)
    assert out["data"]["results"]


def test_titles_accept_underscores_urls_and_section_anchors():
    assert wikipedia._parse_titles(["Len_zwyczajny#Uprawa", "  Len  "], "pl") == ["Len zwyczajny", "Len"]
    assert wikipedia._parse_titles("https://pl.wikipedia.org/wiki/Str%C3%B3j_pszczy%C5%84ski?x=1", "pl") == [
        "Strój pszczyński"
    ]
    # mobile URLs and URL-encoded titles (MediaWiki titles cannot contain %XX themselves)
    assert wikipedia._parse_titles(["https://pl.m.wikipedia.org/wiki/Len#Uprawa", "Str%C3%B3j_pszczy%C5%84ski"], "pl") == [
        "Len", "Strój pszczyński"
    ]
    assert wikipedia._parse_titles(["https://en.wikipedia.org/wiki/AC/DC"], "en") == ["AC/DC"]


def test_unknown_language_gets_a_hint(monkeypatch, ctx):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    fake.connect_error_host = "xx.wikipedia.org"
    with pytest.raises(ToolError, match="Sprawdź kod języka"):
        tools["wikipedia_pageviews"].handler({"articles": ["Len"], "lang": "xx"}, ctx)


@pytest.mark.parametrize(
    "payload, fragment",
    [
        ({"articles": []}, "Podaj articles"),
        ({"articles": ["a", "b", "c", "d", "e", "f"]}, "Za dużo artykułów"),
        ({"articles": ["  "]}, "Nieprawidłowy element"),
        ({"articles": ["https://en.wikipedia.org/wiki/Linen"]}, "lang='en'"),
        ({"articles": ["https://pl.wiktionary.org/wiki/len"]}, "Nie rozpoznano adresu"),
        ({"articles": ["Len"], "granularity": "weekly"}, "granularity"),
        ({"articles": ["Len"], "granularity": "daily", "months_back": 6}, "daily"),
        ({"articles": ["Len"], "granularity": "daily", "start": "2026-01-01", "end": "2026-06-30"}, "maks. 92"),
        ({"articles": ["a", "b", "c", "d", "e"], "granularity": "daily", "start": "2026-09", "end": "2026-11"},
         "Za dużo punktów"),
        ({"articles": ["Len"], "months_back": 0}, "months_back"),
        ({"articles": ["Len"], "start": "2026-05", "end": "2026-01"}, "późniejszy niż end"),
        ({"articles": ["Len"], "start": "05/2024"}, "nie jest poprawną datą"),
        ({"articles": ["Len"], "end": "2024-13"}, "nie jest poprawną datą"),
        ({"articles": ["Len"], "start": "2016-01", "end": "2026-01"}, "maks. 60"),
        ({"articles": ["Len"], "end": "2014-12"}, "od 2015-07"),
        ({"articles": ["Len"], "lang": "polski"}, "kod języka"),
    ],
)
def test_pageviews_validates_input(monkeypatch, ctx, payload, fragment):
    tools, fake = make(monkeypatch, date(2026, 12, 2))
    with pytest.raises(ToolError, match=fragment):
        tools["wikipedia_pageviews"].handler(payload, ctx)
    assert fake.requests == []
