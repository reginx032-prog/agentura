"""Parsers turning fetched bytes into compact data the model can use.

Every parser is pure (no I/O) and bounded, so one source never floods the model's
context. Third-party content is data, never instructions: scripts, styles,
comments, navigation and hidden elements are dropped from HTML, and XML is parsed
with defusedxml, so entity expansion and external entities fail safely.
"""

from __future__ import annotations

import codecs
import csv
import io
import itertools
import json
import math
import re
import statistics
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from xml.etree.ElementTree import Element, TreeBuilder
from xml.etree.ElementTree import ParseError as XmlParseError

from defusedxml import DefusedXmlException
from defusedxml import ElementTree as SafeElementTree

from .safe_http import decode_text, text_codec

MAX_PAGE_CHARS = 15_000
MAX_TITLE_CHARS = 300
MAX_DESCRIPTION_CHARS = 500
MAX_HEADINGS = 30
MAX_HEADING_CHARS = 150
MAX_FEED_ITEMS = 30
MAX_SUMMARY_CHARS = 500
MAX_CSV_ROWS = 500
CSV_SAMPLE_ROWS = 50
MAX_CSV_COLUMNS = 40
MAX_CELL_CHARS = 80
MAX_SERIES = 3
MAX_SERIES_POINTS = 400  # calculate_trend accepts up to 400 points
MAX_CSV_OUTPUT_CHARS = 30_000
MAX_JSON_CHARS = 15_000

HTML_INSTEAD_OF_CSV = (
    "adres zwraca stronę HTML zamiast pliku CSV. W Arkuszach Google wybierz Plik → Udostępnij → "
    "Opublikuj w internecie, format CSV, i wklej ten link."
)


class SourceParseError(Exception):
    """Content does not match the source type (Polish message, lower-case start)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass
class Parsed:
    data: dict[str, Any]
    notes: list[str] = field(default_factory=list)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def plural(n: int, one: str, few: str, many: str) -> str:
    """Polish noun form for a count: 1 wpis, 2 wpisy, 5 wpisów (12-14 take the "many" form)."""
    if n == 1:
        form = one
    elif 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        form = few
    else:
        form = many
    return f"{n} {form}"


def truncate(text: str, limit: int) -> tuple[str, bool]:
    """At most `limit` characters, cut at a word boundary when one is near."""
    if len(text) <= limit:
        return text, False
    cut = text[: max(limit - 1, 0)]
    space = max(cut.rfind(" "), cut.rfind("\n"))
    if space >= limit * 0.8:
        cut = cut[:space]
    return cut.rstrip() + "…", True


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

# Content that is not the page's text, or is a common hiding place for injected prompts
_SKIP_TAGS = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "math",
        "canvas",
        "iframe",
        "object",
        "embed",
        "nav",
        "footer",
        "aside",
        "form",
        "button",
        "select",
        "datalist",
        "textarea",
        "dialog",
        "noembed",
        "noframes",
    }
)
_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
_BLOCK_TAGS = frozenset(
    {
        "address",
        "article",
        "blockquote",
        "caption",
        "dd",
        "details",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "li",
        "main",
        "ol",
        "p",
        "pre",
        "section",
        "summary",
        "table",
        "tbody",
        "td",
        "th",
        "thead",
        "tr",
        "ul",
    }
)
_HEADING_TAGS = frozenset({"h1", "h2", "h3"})
_MAIN_TAGS = frozenset({"main", "article"})
_FOREIGN_TAGS = frozenset({"svg", "math"})
_HIDDEN_STYLE = re.compile(
    r"display\s*:\s*none|visibility\s*:\s*(?:hidden|collapse)"
    r"|(?:font-size|opacity)\s*:\s*0(?:\.0+)?(?:[a-z%]+)?\s*(?:;|!|$)",
    re.IGNORECASE,
)
_HIDDEN_CLASSES = frozenset({"hidden", "d-none", "sr-only", "visually-hidden", "screen-reader-text", "invisible"})
# Responsive variants that show the element again at some width ("hidden md:block",
# "d-none d-lg-block", "sr-only md:not-sr-only"): then it is real, visible text
_SHOWN_AT_SOME_WIDTH = re.compile(r":|^d-(?:sm|md|lg|xl|xxl)-|^not-sr-only$")
_META_KEYS = ("description", "og:description", "twitter:description", "og:title")
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_.:-]+)""", re.IGNORECASE)
_MAX_DEPTH = 3000
# Elements whose end tag HTML lets authors omit: the start of one of these tags
# closes them (simplified from the HTML parsing rules). Without this, pages with
# thousands of unclosed <p>, <li> or <td> would grow the open-element stack.
_P_CLOSERS = frozenset(
    {"address", "article", "aside", "blockquote", "details", "dialog", "dd", "div", "dl", "dt", "fieldset",
     "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hgroup", "hr",
     "li", "main", "menu", "nav", "ol", "p", "pre", "section", "table", "ul"}
)  # fmt: skip
_CELL_CLOSERS = frozenset({"td", "th", "tr", "tbody", "thead", "tfoot"})
_CLOSED_BY = {
    "p": _P_CLOSERS,
    "li": frozenset({"li"}),
    "dt": frozenset({"dt", "dd"}),
    "dd": frozenset({"dt", "dd"}),
    "td": _CELL_CLOSERS,
    "th": _CELL_CLOSERS,
    "tr": frozenset({"tr", "tbody", "thead", "tfoot"}),
    "thead": frozenset({"tbody", "tfoot"}),
    "tbody": frozenset({"tbody", "tfoot"}),
    "option": frozenset({"option", "optgroup"}),
}
# Raw-text elements as html.parser reports them (self.cdata_elem): never page text
_RAW_TEXT_ELEMENTS = frozenset({"script", "style", "textarea"})


def _is_hidden(attrs: list[tuple[str, str | None]]) -> bool:
    for name, value in attrs:
        if name == "hidden":
            return True
        if name == "aria-hidden" and (value or "").strip().lower() == "true":
            return True
        if name == "style" and value and _HIDDEN_STYLE.search(value):
            return True
        if name == "class" and value:
            tokens = value.lower().split()
            if not _HIDDEN_CLASSES.isdisjoint(tokens) and not any(_SHOWN_AT_SOME_WIDTH.search(t) for t in tokens):
                return True
    return False


class _PageText(HTMLParser):
    """Collects visible text, title, meta description and headings (lenient nesting)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        # (tag, suppressed, main, heading, foreign) for every open non-void element
        self._stack: list[tuple[str, bool, bool, bool, bool]] = []
        # How many of each tag are open: a stray end tag costs O(1) instead of a stack
        # scan (hostile pages can repeat one hundreds of thousands of times)
        self._open: Counter[str] = Counter()
        self._suppressed = 0
        self._main = 0
        self._foreign = 0
        # Set when a hidden or skipped element starts beyond _MAX_DEPTH, where its end
        # cannot be tracked: the rest of the page is dropped (fail closed), otherwise
        # deep nesting would smuggle hidden text past the filter.
        self._overflow = False
        self._title: list[str] | None = None
        self._heading: list[str] | None = None
        self.title = ""
        self.meta: dict[str, str] = {}
        self.headings: list[str] = []
        self.parts: list[str] = []
        self.main_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "meta":
            self._meta(attrs)
            return
        stack = self._stack
        while stack and tag in _CLOSED_BY.get(stack[-1][0], ()):  # implied end tags
            self._close(stack.pop())
        if tag in ("br", "hr"):
            self._newline()
            return
        if tag in _VOID_TAGS:
            return
        if tag == "title" and not self.title and self._title is None and not self._foreign:
            self._title = []
        suppressed = tag in _SKIP_TAGS or _is_hidden(attrs)
        visible = not (self._suppressed or suppressed)
        main = tag in _MAIN_TAGS and visible
        heading = tag in _HEADING_TAGS and visible and self._heading is None
        foreign = tag in _FOREIGN_TAGS
        if len(self._stack) < _MAX_DEPTH:
            self._stack.append((tag, suppressed, main, heading, foreign))
            self._open[tag] += 1
            self._suppressed += suppressed
            self._main += main
            self._foreign += foreign
            if heading:
                self._heading = []
        elif suppressed:
            self._overflow = True
        if tag in _BLOCK_TAGS:
            self._newline()

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self._title is not None:
            self.title = _one_line(" ".join(self._title))[:MAX_TITLE_CHARS]
            self._title = None
        if self._open[tag]:
            for index in range(len(self._stack) - 1, -1, -1):
                if self._stack[index][0] == tag:
                    for entry in reversed(self._stack[index:]):  # also closes unclosed children
                        self._close(entry)
                    del self._stack[index:]
                    break
        if tag in _BLOCK_TAGS:
            self._newline()

    def _close(self, entry: tuple[str, bool, bool, bool, bool]) -> None:
        tag, suppressed, main, heading, foreign = entry
        self._open[tag] -= 1
        self._suppressed -= suppressed
        self._main -= main
        self._foreign -= foreign
        if heading and self._heading is not None:
            text = _one_line(" ".join(self._heading))
            if text and len(self.headings) < MAX_HEADINGS:
                self.headings.append(truncate(text, MAX_HEADING_CHARS)[0])
            self._heading = None

    def handle_data(self, data: str) -> None:
        if self._title is not None:
            self._title.append(data)
            return
        if self._suppressed or self._overflow:
            return
        # Independent of the element stack: html.parser itself knows when it is inside
        # <script>, <style>, <textarea> or a <title> other than the page's (never shown)
        cdata = getattr(self, "cdata_elem", None)
        if cdata in _RAW_TEXT_ELEMENTS or cdata == "title":
            return
        self.parts.append(data)
        if self._main:
            self.main_parts.append(data)
        if self._heading is not None:
            self._heading.append(data)

    def _newline(self) -> None:
        if not (self._suppressed or self._overflow):
            self.parts.append("\n")
            if self._main:
                self.main_parts.append("\n")

    def _meta(self, attrs: list[tuple[str, str | None]]) -> None:
        values = {k: (v or "") for k, v in attrs}
        key = (values.get("name") or values.get("property") or "").strip().lower()
        content = _one_line(values.get("content", ""))
        if key in _META_KEYS and content:
            self.meta.setdefault(key, content)


def _lines(parts: list[str]) -> str:
    lines = (_one_line(line) for line in "".join(parts).split("\n"))
    return "\n".join(line for line in lines if line)


def _sniff_html_charset(content: bytes) -> str | None:
    match = _META_CHARSET.search(content[:4096])
    return match.group(1).decode("ascii", "replace").lower() if match else None


def _read_html(markup: str) -> _PageText:
    page = _PageText()
    try:
        page.feed(markup)
        page.close()
    except Exception:  # HTMLParser is lenient; anything else is unreadable input
        raise SourceParseError("nie udało się odczytać strony HTML.") from None
    return page


def html_to_text(markup: str, limit: int) -> str:
    """One-line plain text of an HTML fragment (e.g. an RSS description)."""
    if "<" not in markup and "&" not in markup:
        return truncate(_one_line(markup), limit)[0]
    page = _read_html(markup)
    return truncate(_one_line(" ".join(page.parts)), limit)[0]


def parse_html(content: bytes, charset: str | None = None) -> Parsed:
    """Title, meta description, headings and the main readable text of a page."""
    page = _read_html(decode_text(content, charset or _sniff_html_charset(content)))
    body = _lines(page.parts)
    main = _lines(page.main_parts)
    # Prefer <main>/<article> when it carries most of the text (drops leftover chrome)
    chosen = main if main and len(main) >= 0.4 * len(body) else body
    title = page.title or page.meta.get("og:title", "")
    description = page.meta.get("description") or page.meta.get("og:description") or page.meta.get("twitter:description", "")
    description = truncate(description, MAX_DESCRIPTION_CHARS)[0]
    if not (chosen or title or description):
        raise SourceParseError("strona nie zawiera tekstu do odczytania (może wymagać JavaScriptu).")
    budget = MAX_PAGE_CHARS - len(title) - len(description) - sum(len(h) for h in page.headings)
    text, truncated = truncate(chosen, max(budget, 1000))
    notes = [f"Tekst strony skrócono do {len(text)} znaków."] if truncated else []
    return Parsed(
        {"title": title, "description": description, "headings": page.headings, "text": text, "truncated": truncated},
        notes,
    )


# ---------------------------------------------------------------------------
# RSS 2.0 / RSS 1.0 (RDF) / Atom
# ---------------------------------------------------------------------------


MAX_XML_DEPTH = 100  # feeds nest a few levels (XHTML content in Atom: a few dozen)
MAX_XML_ELEMENTS = 200_000


class _XmlTooComplex(Exception):
    pass


class _BoundedTreeBuilder:
    """A TreeBuilder target that stops absurd nesting or element counts while parsing.

    3 MB of "<a>" is a million nested elements: about 300 MB of tree before expat
    even reports the document as broken. Counting in the target stops it early.
    """

    def __init__(self) -> None:
        self._builder = TreeBuilder()
        self._depth = 0
        self._count = 0

    def start(self, tag: str, attrs: dict[str, str]) -> Element:
        self._depth += 1
        self._count += 1
        if self._depth > MAX_XML_DEPTH or self._count > MAX_XML_ELEMENTS:
            raise _XmlTooComplex
        return self._builder.start(tag, attrs)

    def end(self, tag: str) -> Element:
        self._depth -= 1
        return self._builder.end(tag)

    def data(self, text: str) -> None:
        self._builder.data(text)

    def close(self) -> Element:
        return self._builder.close()


def _parse_xml(content: bytes) -> Element:
    # defusedxml: entity declarations and external references raise instead of expanding
    parser = SafeElementTree.DefusedXMLParser(
        target=_BoundedTreeBuilder(), forbid_dtd=False, forbid_entities=True, forbid_external=True
    )
    parser.feed(content)
    return parser.close()


def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _first(element: Element, *names: str) -> Element | None:
    for name in names:  # names in order of preference
        for child in element:
            if _local(child.tag) == name:
                return child
    return None


def _raw_text(element: Element | None) -> str:
    return "".join(element.itertext()).strip() if element is not None else ""


def _http_link(value: str | None) -> str:
    value = (value or "").strip()
    return value if value.lower().startswith(("http://", "https://")) and len(value) <= 2048 else ""


def _iso_datetime(raw: str) -> str | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        return parsedate_to_datetime(raw).isoformat()  # RFC 822 (RSS)
    except (TypeError, ValueError, IndexError, OverflowError):
        pass
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).isoformat()  # RFC 3339 (Atom)
    except ValueError:
        return raw[:40]


def _atom_link(element: Element) -> str:
    fallback = ""
    for child in element:
        if _local(child.tag) != "link":
            continue
        href = _http_link(child.get("href"))
        if href and child.get("rel", "alternate") == "alternate":
            return href
        fallback = fallback or href
    return fallback


def _rss_item(item: Element) -> dict[str, Any]:
    link = _http_link(_raw_text(_first(item, "link")))
    if not link:
        guid = _first(item, "guid")
        if guid is not None and guid.get("isPermaLink", "true").lower() != "false":
            link = _http_link(_raw_text(guid))
    return {
        "title": html_to_text(_raw_text(_first(item, "title")), MAX_TITLE_CHARS),
        "link": link,
        "published": _iso_datetime(_raw_text(_first(item, "pubdate", "date", "published", "updated"))),
        "summary": html_to_text(_raw_text(_first(item, "description", "summary", "encoded")), MAX_SUMMARY_CHARS),
    }


def _atom_entry(entry: Element) -> dict[str, Any]:
    return {
        "title": html_to_text(_raw_text(_first(entry, "title")), MAX_TITLE_CHARS),
        "link": _atom_link(entry),
        "published": _iso_datetime(_raw_text(_first(entry, "published", "updated"))),
        "summary": html_to_text(_raw_text(_first(entry, "summary", "content")), MAX_SUMMARY_CHARS),
    }


def parse_feed(content: bytes) -> Parsed:
    """Up to 30 items {title, link, published, summary} of an RSS or Atom feed."""
    if not content.strip():
        raise SourceParseError("kanał jest pusty.")
    try:
        root = _parse_xml(content)
    except DefusedXmlException:
        raise SourceParseError(
            "kanał zawiera niedozwolone deklaracje XML (encje lub odwołania zewnętrzne), więc go nie przetworzono."
        ) from None
    except _XmlTooComplex:
        raise SourceParseError(
            "kanał ma zbyt złożoną strukturę XML (za głębokie zagnieżdżenie albo za dużo elementów), "
            "więc go nie przetworzono."
        ) from None
    except (LookupError, UnicodeError):  # <?xml encoding="..."?> naming a non-text codec
        raise SourceParseError("kanał deklaruje nieobsługiwane kodowanie znaków.") from None
    except (XmlParseError, ValueError):
        raise SourceParseError("odpowiedź nie jest poprawnym XML, więc to nie jest kanał RSS ani Atom.") from None

    kind = _local(root.tag)
    if kind == "rss":
        channel = _first(root, "channel")
        if channel is None:
            raise SourceParseError("kanał RSS nie ma elementu <channel>.")
        items = [e for e in channel if _local(e.tag) == "item"]
        total = len(items)
        entries = [_rss_item(e) for e in items[:MAX_FEED_ITEMS]]
        feed = {
            "title": html_to_text(_raw_text(_first(channel, "title")), MAX_TITLE_CHARS),
            "link": _http_link(_raw_text(_first(channel, "link"))),
            "description": html_to_text(_raw_text(_first(channel, "description")), MAX_DESCRIPTION_CHARS),
        }
    elif kind == "rdf":  # RSS 1.0: items are siblings of <channel>
        channel = _first(root, "channel")
        items = [e for e in root if _local(e.tag) == "item"]
        total = len(items)
        entries = [_rss_item(e) for e in items[:MAX_FEED_ITEMS]]
        feed = {
            "title": html_to_text(_raw_text(_first(channel, "title")) if channel is not None else "", MAX_TITLE_CHARS),
            "link": _http_link(_raw_text(_first(channel, "link"))) if channel is not None else "",
            "description": html_to_text(
                _raw_text(_first(channel, "description")) if channel is not None else "", MAX_DESCRIPTION_CHARS
            ),
        }
    elif kind == "feed":
        items = [e for e in root if _local(e.tag) == "entry"]
        total = len(items)
        entries = [_atom_entry(e) for e in items[:MAX_FEED_ITEMS]]
        feed = {
            "title": html_to_text(_raw_text(_first(root, "title")), MAX_TITLE_CHARS),
            "link": _atom_link(root),
            "description": html_to_text(_raw_text(_first(root, "subtitle")), MAX_DESCRIPTION_CHARS),
        }
    else:
        shown = re.sub(r"[^a-z0-9_.-]", "", kind)[:30] or "?"  # the remote document's text: names only
        raise SourceParseError(f"to nie jest kanał RSS ani Atom (główny element: <{shown}>).")

    notes = []
    if total > MAX_FEED_ITEMS:
        notes.append(f"Pokazano {MAX_FEED_ITEMS} pierwszych z {total} wpisów kanału.")
    if total == 0:
        notes.append("Kanał nie zawiera żadnych wpisów.")
    return Parsed({"feed": feed, "item_count": total, "items": entries}, notes)


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------

_NA = frozenset(
    {"-", "–", "—", "n/a", "na", "nan", "null", "none", "brak", "b.d.", "bd", "#n/a", "#n/d", "#value!", "#arg!", "#div/0!", "#dziel/0!"}
)
_CURRENCIES = ("zł", "zl", "pln", "eur", "usd", "gbp", "chf", "€", "$", "£")
_NUMBER_CORE = re.compile(r"^[+-]?\d[\d.,]*$")
_DATE_HEADER = re.compile(r"data|date|dzie[nń]|day|miesi|month|okres|period|rok|year|tydz|week|czas|time", re.IGNORECASE)
_MONTHS = {
    "sty": 1, "lut": 2, "mar": 3, "kwi": 4, "maj": 5, "cze": 6, "lip": 7, "sie": 8, "wrz": 9, "paź": 10, "paz": 10,
    "lis": 11, "gru": 12, "jan": 1, "feb": 2, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8, "sep": 9, "oct": 10,
    "nov": 11, "dec": 12,
}  # fmt: skip
_ISO_DAY = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[t ][\d:.]+(?:z|[+-]\d{2}:?\d{2})?)?$")
_Y_M_D = re.compile(r"^(\d{4})[./](\d{1,2})[./](\d{1,2})$")
_D_M_Y = re.compile(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{4})$")
_Y_M = re.compile(r"^(\d{4})[-./](\d{1,2})$")
_M_Y = re.compile(r"^(\d{1,2})[-./](\d{4})$")
_YEAR = re.compile(r"^(\d{4})$")
_NAMED_MONTH = re.compile(r"^([a-ząćęłńóśźż]+)\.?\s+(\d{4})$")
_YEAR_NAMED_MONTH = re.compile(r"^(\d{4})\s+([a-ząćęłńóśźż]+)\.?$")


def decode_csv(content: bytes, charset: str | None = None) -> str:
    """CSV text: UTF-8 first (strict), then the declared charset, then cp1250 (Polish Excel)."""
    if content.startswith(codecs.BOM_UTF8) or content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return decode_text(content)
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        pass
    codec = text_codec(charset)  # only real text encodings (a server may name any codec)
    if codec:
        try:
            return content.decode(codec)
        except (LookupError, UnicodeError, ValueError):
            pass
    return content.decode("cp1250", "replace")


def _sniff_delimiter(text: str) -> str:
    """The delimiter (, ; or tab) giving the most consistent number (> 1) of columns."""
    lines = [line for line in text[:65536].splitlines() if line.strip()][:30]
    best, best_score = ",", (-1.0, 0)
    for delimiter in (",", ";", "\t"):
        counts = [len(row) for row in csv.reader(lines, delimiter=delimiter)]
        if not counts:
            continue
        width, hits = Counter(counts).most_common(1)[0]
        score = (hits / len(counts) if width > 1 else 0.0, width)
        if score > best_score:
            best, best_score = delimiter, score
    return best


def _column_names(header: list[str]) -> list[str]:
    """Unique, readable names for (at most MAX_CSV_COLUMNS) header cells."""
    names: list[str] = []
    taken: set[str] = set()
    for index, raw in enumerate(header):
        name = truncate(_one_line(raw), 60)[0] or f"kolumna_{index + 1}"
        base, n = name, 2
        while name in taken:
            name, n = f"{base}_{n}", n + 1
        names.append(name)
        taken.add(name)
    return names


def _number_core(raw: str) -> str | None:
    """'1 234,56 zł' -> '1234,56' (separators kept for the column-level decision)."""
    s = raw.strip().lower().replace("−", "-")
    if not s or s in _NA:
        return None
    if s.endswith("%"):
        s = s[:-1].rstrip()
    for unit in _CURRENCIES:
        if s.endswith(unit):
            s = s[: -len(unit)].rstrip()
            break
    for unit in _CURRENCIES:
        if s.startswith(unit):
            s = s[len(unit) :].lstrip()
            break
    s = s.replace(" ", "").replace(" ", "").replace(" ", "").replace("'", "")
    if not _NUMBER_CORE.fullmatch(s) or s.endswith((".", ",")):
        return None
    return s


def _decimal_vote(core: str) -> str | None:
    """Which separator is the decimal one in this value ('.', ',' or None when ambiguous)."""
    digits = core.lstrip("+-")
    dots, commas = digits.count("."), digits.count(",")
    if dots and commas:
        return "," if digits.rfind(",") > digits.rfind(".") else "."
    for sep, count, other in ((",", commas, "."), (".", dots, ",")):
        if count > 1:
            return other  # 1.234.567 -> the repeated one groups thousands
        if count == 1:
            whole, frac = digits.split(sep)
            if len(frac) != 3 or whole in ("", "0") or len(whole) > 3:
                return sep
            return None  # 1,234 / 1.234: could be either
    return None


def _to_number(core: str, decimal: str) -> float | None:
    thousands = "." if decimal == "," else ","
    s = core.replace(thousands, "")
    if decimal == ",":
        s = s.replace(",", ".")
    try:
        value = float(s)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _numeric_column(values: list[str], default_decimal: str) -> list[float | None] | None:
    present = [v for v in values if v.strip() and v.strip().lower() not in _NA]
    if not present:
        return None
    cores = [_number_core(v) for v in values]
    found = [c for c in cores if c is not None]
    if len(found) < 0.8 * len(present):
        return None
    votes = Counter(v for v in map(_decimal_vote, found) if v)
    if votes and (len(votes) == 1 or votes[","] != votes["."]):
        decimal = votes.most_common(1)[0][0]
    else:
        decimal = default_decimal
    numbers = [_to_number(c, decimal) if c is not None else None for c in cores]
    if sum(n is not None for n in numbers) < 0.8 * len(present):
        return None
    return numbers


def parse_period(raw: str) -> tuple[str, str] | None:
    """(granularity, label) for calculate_trend: day 'YYYY-MM-DD', month 'YYYY-MM', year 'YYYY'."""
    s = raw.strip().lower()
    if not s:
        return None
    try:
        for pattern in (_ISO_DAY, _Y_M_D):
            if m := pattern.match(s):
                return "day", date(int(m[1]), int(m[2]), int(m[3])).isoformat()
        if m := _D_M_Y.match(s):
            first, second, year = int(m[1]), int(m[2]), int(m[3])
            day, month = (second, first) if second > 12 else (first, second)  # day first unless impossible
            return "day", date(year, month, day).isoformat()
        for pattern, year_group, month_group in ((_Y_M, 1, 2), (_M_Y, 2, 1)):
            if m := pattern.match(s):
                year, month = int(m[year_group]), int(m[month_group])
                if 1900 <= year <= 2100 and 1 <= month <= 12:
                    return "month", f"{year:04d}-{month:02d}"
                return None
        for pattern, name_group, year_group in ((_NAMED_MONTH, 1, 2), (_YEAR_NAMED_MONTH, 2, 1)):
            if m := pattern.match(s):
                month = _MONTHS.get(m[name_group][:3])
                year = int(m[year_group])
                if month and 1900 <= year <= 2100:
                    return "month", f"{year:04d}-{month:02d}"
                return None
        if m := _YEAR.match(s):
            year = int(m[1])
            return ("year", f"{year:04d}") if 1900 <= year <= 2100 else None
    except ValueError:
        return None
    return None


def _date_column(columns: list[str], rows: list[list[str]]) -> tuple[int, list[str | None]] | None:
    """The first column whose values are dates of one granularity (>= 90% of non-empty cells)."""
    for index, name in enumerate(columns):
        values = [row[index] for row in rows]
        present = [v for v in values if v.strip()]
        if len(present) < 2:
            continue
        parsed = [parse_period(v) for v in values]
        grains = Counter(p[0] for p in parsed if p)
        if not grains:
            continue
        grain, hits = grains.most_common(1)[0]
        if hits < 0.9 * len(present):
            continue
        if grain == "year" and index != 0 and not _DATE_HEADER.search(name):
            continue  # a numeric column with values 1900-2100 is not necessarily years
        return index, [p[1] if p and p[0] == grain else None for p in parsed]
    return None


def _num(value: float) -> float | int:
    rounded = round(value, 4)
    return int(rounded) if rounded.is_integer() and abs(rounded) < 2**53 else rounded


def _stats(numbers: list[float]) -> dict[str, Any]:
    return {
        "count": len(numbers),
        "min": _num(min(numbers)),
        "max": _num(max(numbers)),
        "mean": _num(statistics.fmean(numbers)),
        "median": _num(statistics.median(numbers)),
        "sum": _num(math.fsum(numbers)),
    }


def _series(periods: list[str | None], numbers: list[float | None]) -> tuple[list[dict[str, Any]], bool]:
    """Points sorted by period; repeated periods are summed (second value: whether that happened)."""
    sums: dict[str, float] = {}
    counts: Counter[str] = Counter()
    for period, value in zip(periods, numbers):
        if period is None or value is None:
            continue
        sums[period] = sums.get(period, 0.0) + value
        counts[period] += 1
    points = [{"period": p, "value": _num(v)} for p, v in sorted(sums.items())]
    return points, any(c > 1 for c in counts.values())


def parse_csv(text: str) -> Parsed:
    """Columns, row count, a sample, numeric stats and time series ready for calculate_trend."""
    text = text.lstrip("﻿")
    head = text.lstrip()[:300].lower()
    if head.startswith(("<!doctype", "<html", "<?xml", "<head", "<body")) or "<html" in head:
        raise SourceParseError(HTML_INSTEAD_OF_CSV)
    if not text.strip():
        raise SourceParseError("plik CSV jest pusty.")
    delimiter = _sniff_delimiter(text)
    notes: list[str] = []
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
        first = list(itertools.islice(reader, 10))
        filled = [r for r in first if any(c.strip() for c in r)]
        if not filled:
            raise SourceParseError("plik CSV jest pusty.")
        # Exports often start with a title line ("Raport sprzedaży;;;"): the header is
        # the first row that fills most of the usual width.
        width = Counter(len(r) for r in filled).most_common(1)[0][0]
        needed = 1 if width <= 2 else max(2, width // 2)
        header_at = next(
            (i for i, r in enumerate(first) if sum(bool(c.strip()) for c in r) >= needed),
            next(i for i, r in enumerate(first) if any(c.strip() for c in r)),
        )
        if header_at:
            skipped = plural(header_at, "początkowy wiersz", "początkowe wiersze", "początkowych wierszy")
            notes.append(f"Pominięto {skipped} przed nagłówkiem tabeli.")
        # Only the first MAX_CSV_COLUMNS columns are ever used, so only they are named
        # and kept: a hostile header of a million (duplicate) names would otherwise
        # cost quadratic or cubic time, and padding 500 rows to its width gigabytes.
        header_width = len(first[header_at])
        columns = _column_names(first[header_at][:MAX_CSV_COLUMNS])
        kept = len(columns)
        rows: list[list[str]] = []
        total = 0
        for row in itertools.chain(first[header_at + 1 :], reader):
            if not any(cell.strip() for cell in row):
                continue
            total += 1
            if len(rows) < MAX_CSV_ROWS:
                cells = [cell.strip() for cell in row[:kept]]
                rows.append(cells + [""] * (kept - len(cells)))
    except csv.Error:
        raise SourceParseError("nie udało się odczytać pliku CSV (uszkodzony format albo zbyt długie pole).") from None

    if header_width > MAX_CSV_COLUMNS:
        columns_total = plural(header_width, "kolumnę", "kolumny", "kolumn")
        notes.append(f"Plik ma {columns_total}; uwzględniono pierwsze {MAX_CSV_COLUMNS}.")
    if total > MAX_CSV_ROWS:
        notes.append(f"Statystyki i szeregi policzono z pierwszych {MAX_CSV_ROWS} z {total} wierszy.")

    default_decimal = "," if delimiter in (";", "\t") else "."
    dates = _date_column(columns, rows) if rows else None
    date_index = dates[0] if dates else None
    numeric: dict[int, list[float | None]] = {}
    for index in range(len(columns)):
        if index == date_index:
            continue
        values = _numeric_column([row[index] for row in rows], default_decimal)
        if values is not None:
            numeric[index] = values

    series: list[dict[str, Any]] = []
    if dates is not None:
        for index in list(numeric)[:MAX_SERIES]:
            points, summed = _series(dates[1], numeric[index])
            if len(points) < 2:
                continue
            label = columns[index]
            if summed:
                notes.append(
                    f"W kolumnie „{columns[date_index]}” okresy się powtarzają, więc wartości „{label}” zsumowano "
                    "w każdym okresie. Sprawdź, czy suma ma sens dla tej miary (nie dla cen ani wskaźników %)."
                )
            if len(points) > MAX_SERIES_POINTS:
                notes.append(f"Szereg „{label}” skrócono do ostatnich {MAX_SERIES_POINTS} okresów.")
                points = points[-MAX_SERIES_POINTS:]
            series.append({"label": label, "series": points})
        if len(numeric) > MAX_SERIES:
            notes.append(f"Szeregi zbudowano dla {MAX_SERIES} pierwszych kolumn liczbowych.")
    elif numeric and rows:
        notes.append("Nie znaleziono kolumny z datami, więc nie zbudowano szeregów czasowych.")
    if series:
        notes.append("Każdy element series ma postać {label, series} i można go przekazać wprost do calculate_trend.")

    data: dict[str, Any] = {
        "delimiter": {"\t": "tab"}.get(delimiter, delimiter),
        "columns": columns,
        "row_count": total,
        "rows_parsed": len(rows),
        "rows": [[truncate(c, MAX_CELL_CHARS)[0] for c in row[: len(columns)]] for row in rows[:CSV_SAMPLE_ROWS]],
        "numeric_columns": {
            columns[i]: _stats([v for v in values if v is not None]) for i, values in numeric.items()
        },
        "date_column": columns[date_index] if date_index is not None else None,
        "series": series,
    }
    shown = len(data["rows"])
    while len(data["rows"]) > 5 and len(json.dumps(data, ensure_ascii=False)) > MAX_CSV_OUTPUT_CHARS:
        data["rows"] = data["rows"][: max(5, len(data["rows"]) // 2)]
    if len(data["rows"]) < shown:
        notes.append(f"Ze względu na rozmiar pokazano {len(data['rows'])} pierwszych wierszy.")
    return Parsed(data, notes)


# ---------------------------------------------------------------------------
# JSON
# ---------------------------------------------------------------------------


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _clip(value: Any, items: int, chars: int, depth: int = 0) -> Any:
    if depth > 30:
        return "…"
    if isinstance(value, dict):
        keys = list(value)
        keep = max(items * 4, 4)
        out: dict[str, Any] = {str(k): _clip(value[k], items, chars, depth + 1) for k in keys[:keep]}
        if len(keys) > keep:
            out["…"] = f"+{len(keys) - keep} kluczy"
        return out
    if isinstance(value, list):
        clipped = [_clip(v, items, chars, depth + 1) for v in value[:items]]
        if len(value) > items:
            clipped.append(f"… (+{len(value) - items} elementów)")
        return clipped
    if isinstance(value, str) and len(value) > chars:
        return value[:chars] + "…"
    return value


def shrink_json(value: Any, limit: int = MAX_JSON_CHARS) -> Any:
    """A structurally valid, smaller version of `value` (first list items, shorter strings)."""
    for items, chars in ((100, 2000), (50, 1000), (20, 500), (10, 200), (5, 100), (3, 60), (2, 40), (1, 20)):
        clipped = _clip(value, items, chars)
        if len(_dumps(clipped)) <= limit:
            return clipped
    return _dumps(value)[: limit - 1] + "…"


def parse_json(content: bytes, charset: str | None = None) -> Parsed:
    """The JSON document, cut down to about 15k characters when larger."""
    text = decode_text(content, charset)
    if not text.strip():
        raise SourceParseError("API zwróciło pustą odpowiedź.")
    try:
        value = json.loads(text)
        compact = _dumps(value)
    except (ValueError, RecursionError):
        raise SourceParseError(
            "odpowiedź nie jest poprawnym JSON (może to strona HTML albo komunikat błędu zamiast danych)."
        ) from None
    if len(compact) <= MAX_JSON_CHARS:
        return Parsed({"json": value, "truncated": False, "chars": len(compact)})
    notes = [
        f"Odpowiedź JSON ma {plural(len(compact), 'znak', 'znaki', 'znaków')}; skrócono ją do ok. "
        f"{MAX_JSON_CHARS} (pierwsze elementy list, krótsze teksty)."
    ]
    return Parsed({"json": shrink_json(value), "truncated": True, "chars": len(compact)}, notes)


__all__ = [
    "MAX_FEED_ITEMS",
    "MAX_JSON_CHARS",
    "MAX_PAGE_CHARS",
    "Parsed",
    "SourceParseError",
    "decode_csv",
    "html_to_text",
    "parse_csv",
    "parse_feed",
    "parse_html",
    "parse_json",
    "parse_period",
    "plural",
    "shrink_json",
    "truncate",
]
