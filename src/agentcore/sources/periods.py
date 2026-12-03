"""Dates and periods for connector tools: date ranges from tool input, period labels, grouping.

Period labels match calculate_trend: a day is "YYYY-MM-DD", a week is the Monday
that starts it ("YYYY-MM-DD"), a month is "YYYY-MM". A period only partly inside
the requested range (a month that has only begun, a week cut by the start date)
is "partial": connectors mark it so the model does not read it as a drop.
"""

from __future__ import annotations

import calendar
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, TypeVar

from ..tools import ToolError

GRANULARITIES = ("day", "week", "month")
T = TypeVar("T")


@dataclass(frozen=True)
class DateRange:
    start: date
    end: date
    notes: list[str] = field(default_factory=list)  # Polish, e.g. that the end was moved to the last full day

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def previous(self) -> "DateRange":
        """The range of the same length just before this one (for period-over-period comparisons)."""
        end = self.start - timedelta(days=1)
        return DateRange(end - timedelta(days=self.days - 1), end)

    def year_before(self) -> "DateRange":
        """The same calendar days a year earlier (29 February becomes 28 February)."""
        return DateRange(_minus_year(self.start), _minus_year(self.end))


def parse_date(value: Any, field_name: str) -> date:
    """A YYYY-MM-DD date from tool input; ToolError (Polish) otherwise."""
    if isinstance(value, str) and len(value.strip()) == 10:
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            pass
    raise ToolError(f"{field_name}: podaj datę w formacie RRRR-MM-DD.")


def date_range(
    payload: Mapping[str, Any],
    *,
    latest: date,
    default_days: int,
    earliest: date | None = None,
    max_days: int | None = None,
) -> DateRange:
    """start_date/end_date of a tool's input, checked and clipped.

    latest: the last day with data (e.g. yesterday); a later end is moved there with a note.
    default_days: the range length when start_date is missing (ending at end_date).
    earliest: the first day the API has; an earlier start is moved there with a note.
    max_days: the longest range allowed (ToolError beyond it).
    """
    notes: list[str] = []
    end = parse_date(payload["end_date"], "end_date") if payload.get("end_date") else latest
    if end > latest:
        notes.append(f"Koniec zakresu przesunięto na {latest.isoformat()}: późniejszych danych jeszcze nie ma.")
        end = latest
    if payload.get("start_date"):
        start = parse_date(payload["start_date"], "start_date")
    else:
        start = end - timedelta(days=default_days - 1)
    if earliest is not None and start < earliest:
        notes.append(f"Początek zakresu przesunięto na {earliest.isoformat()}: wcześniejszych danych API nie udostępnia.")
        start = earliest
    if start > end:
        raise ToolError(
            f"start_date ({start.isoformat()}) jest późniejsza niż end_date ({end.isoformat()}). "
            "Podaj zakres w przeszłości."
        )
    if max_days is not None and (end - start).days + 1 > max_days:
        raise ToolError(f"Zakres dat jest za długi (maks. {max_days} dni). Skróć go albo użyj szerszej granulacji.")
    return DateRange(start, end, notes)


def check_granularity(value: Any) -> str:
    if value not in GRANULARITIES:
        raise ToolError("granularity: wybierz day, week albo month.")
    return value


def period_start(d: date, granularity: str) -> date:
    if granularity == "day":
        return d
    if granularity == "week":
        return d - timedelta(days=d.weekday())
    if granularity == "month":
        return d.replace(day=1)
    raise ValueError(granularity)


def period_end(start: date, granularity: str) -> date:
    if granularity == "day":
        return start
    if granularity == "week":
        return start + timedelta(days=6)
    if granularity == "month":
        return start.replace(day=calendar.monthrange(start.year, start.month)[1])
    raise ValueError(granularity)


def period_label(d: date, granularity: str) -> str:
    """The label calculate_trend understands for the period containing d."""
    start = period_start(d, granularity)
    return f"{start.year:04d}-{start.month:02d}" if granularity == "month" else start.isoformat()


def is_partial(start: date, granularity: str, within: DateRange) -> bool:
    """True when the period beginning at start is not wholly inside the range."""
    return start < within.start or period_end(start, granularity) > within.end


def group_by_period(items: Iterable[tuple[date, T]], granularity: str) -> dict[date, list[T]]:
    """Items grouped by the start of their period, in time order."""
    groups: dict[date, list[T]] = {}
    for d, item in items:
        groups.setdefault(period_start(d, granularity), []).append(item)
    return dict(sorted(groups.items()))


def all_periods(within: DateRange, granularity: str) -> list[date]:
    """Starts of every period touching the range, in order (to fill gaps with zeros)."""
    starts: list[date] = []
    current = period_start(within.start, granularity)
    while current <= within.end:
        starts.append(current)
        current = period_end(current, granularity) + timedelta(days=1)
    return starts


def _minus_year(d: date) -> date:
    try:
        return d.replace(year=d.year - 1)
    except ValueError:  # 29 February
        return d.replace(year=d.year - 1, day=28)
