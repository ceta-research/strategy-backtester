"""Shared exchange trading calendar: sessions, holidays, half days, special sessions, and time zones.

Reads the canonical schema_version 1 calendar catalog (`engine/data/calendars.json` by default, or
the file named by `STRATEGY_BACKTESTER_CALENDAR_PATH`). Uses Python's stdlib `zoneinfo` so every
exchange's session open/close timestamps and local trading dates respect IANA time zones and DST.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from engine.constants import SECONDS_IN_ONE_DAY

CALENDAR_PATH_ENV = "STRATEGY_BACKTESTER_CALENDAR_PATH"
DEFAULT_CALENDAR_PATH = Path(__file__).resolve().parent / "data" / "calendars.json"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CLOCK_RE = re.compile(r"^(\d{2}):(\d{2})$")

# Fallback aliases for exchanges present in engine configs whose holiday set and hours match a
# catalog entry, applied only when the catalog doesn't declare the exchange directly.
_FALLBACK_ALIASES = {"AMEX": "NYSE"}

# Each data provider's stored daily epoch less 00:00 UTC on the session's trade date.
PROVIDER_CLOCK_SHIFT = {
    "nse_charting": 0,
    "nse_charting_repaired": 0,
    "cr": 0,
    "bhavcopy": -SECONDS_IN_ONE_DAY,
}


def provider_clock_shift(provider: str | None) -> int:
    """Return the stored-epoch offset (seconds) for a known data provider (0 if unknown)."""
    if not provider:
        return 0
    return PROVIDER_CLOCK_SHIFT.get(provider, 0)


class CalendarError(ValueError):
    """Raised when calendar catalog JSON is malformed or violates schema invariants."""


class UnknownExchangeError(KeyError):
    """Raised when an exchange code or alias isn't registered in the calendar catalog."""


def _normalize_code(raw: str) -> str:
    return raw.strip().upper() if isinstance(raw, str) else ""


def _parse_date(raw: date | str) -> date:
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if not isinstance(raw, str) or not _DATE_RE.match(raw):
        raise CalendarError(f"invalid ISO date: {raw!r}")
    try:
        return date.fromisoformat(raw)
    except ValueError as exc:
        raise CalendarError(f"invalid calendar date: {raw!r}") from exc


def _parse_clock(raw: str) -> time:
    if not isinstance(raw, str):
        raise CalendarError(f"invalid clock time: {raw!r}")
    match = _CLOCK_RE.match(raw)
    if not match:
        raise CalendarError(f"invalid clock time (expected HH:MM): {raw!r}")
    hour, minute = int(match.group(1)), int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise CalendarError(f"clock time out of range: {raw!r}")
    return time(hour=hour, minute=minute)


def _date_to_utc_midnight_epoch(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def _clock_minutes(t: time) -> int:
    return t.hour * 60 + t.minute


@dataclass(frozen=True)
class TimeWindow:
    """Exchange-local [open, close) clock window."""

    open: time
    close: time

    @property
    def open_minute(self) -> int:
        return _clock_minutes(self.open)

    @property
    def close_minute(self) -> int:
        return _clock_minutes(self.close)

    def on_date(self, d: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
        return (
            datetime(d.year, d.month, d.day, self.open.hour, self.open.minute, tzinfo=tz),
            datetime(d.year, d.month, d.day, self.close.hour, self.close.minute, tzinfo=tz),
        )


@dataclass(frozen=True)
class Holiday:
    date: date
    name: str


@dataclass(frozen=True)
class HalfDay:
    date: date
    open: time
    close: time
    name: str
    pre_open: TimeWindow | None = None
    post_close: TimeWindow | None = None


@dataclass(frozen=True)
class SpecialSession:
    date: date
    open: time | None
    close: time | None
    name: str
    pre_open: TimeWindow | None = None
    post_close: TimeWindow | None = None
    hours_pending: bool = False


@dataclass(frozen=True)
class Session:
    """Resolved session schedule for one exchange on one exchange-local date."""

    exchange: str
    date: date
    timezone: str
    is_trading_day: bool
    is_holiday: bool = False
    is_half_day: bool = False
    is_special: bool = False
    reason: str = ""
    open_at: datetime | None = None
    close_at: datetime | None = None
    pre_open: tuple[datetime, datetime] | None = None
    post_close: tuple[datetime, datetime] | None = None
    intraday_square_off_at: datetime | None = None
    hours_pending: bool = False

    @property
    def date_epoch(self) -> int:
        """Canonical 00:00 UTC epoch for this exchange-local trade date."""
        return _date_to_utc_midnight_epoch(self.date)

    @property
    def open_epoch(self) -> int | None:
        return int(self.open_at.timestamp()) if self.open_at is not None else None

    @property
    def close_epoch(self) -> int | None:
        return int(self.close_at.timestamp()) if self.close_at is not None else None

    @property
    def open_minute(self) -> int | None:
        return _clock_minutes(self.open_at.timetz()) if self.open_at is not None else None

    @property
    def close_minute(self) -> int | None:
        return _clock_minutes(self.close_at.timetz()) if self.close_at is not None else None

    @property
    def duration_minutes(self) -> int:
        if self.open_at is None or self.close_at is None:
            return 0
        return int((self.close_at - self.open_at).total_seconds() // 60)


@dataclass(frozen=True)
class _HolidaySet:
    covered_years: tuple[int, ...]
    covered_year_set: frozenset[int]
    source: str
    holidays: Mapping[date, Holiday]
    half_days: Mapping[date, HalfDay]
    special_sessions: Mapping[date, SpecialSession]


class ExchangeCalendar:
    """Immutable trading calendar for a single exchange."""

    def __init__(
        self,
        *,
        code: str,
        mic: str,
        name: str,
        country: str,
        currency: str,
        timezone_name: str,
        tz: ZoneInfo,
        aliases: tuple[str, ...],
        weekdays: frozenset[int],
        regular_session: TimeWindow,
        pre_open: TimeWindow | None,
        post_close: TimeWindow | None,
        intraday_square_off: time | None,
        settlement_days: int,
        holiday_set: _HolidaySet,
    ) -> None:
        self.code = code
        self.mic = mic
        self.name = name
        self.country = country
        self.currency = currency
        self.timezone = timezone_name
        self.tz = tz
        self.aliases = aliases
        self.weekdays = weekdays
        self.regular_session = regular_session
        self.pre_open = pre_open
        self.post_close = post_close
        self.intraday_square_off = intraday_square_off
        self.settlement_days = settlement_days
        self._holidays = holiday_set

    @property
    def covered_years(self) -> tuple[int, ...]:
        return self._holidays.covered_years

    def has_holiday_coverage(self, year: int) -> bool:
        return year in self._holidays.covered_year_set

    def _is_weekday(self, d: date) -> bool:
        # Catalog uses Sunday=0, Monday=1 .. Saturday=6 (matching Go time.Weekday).
        return (d.isoweekday() % 7) in self.weekdays

    def _square_off_on(self, d: date, open_at: datetime, close_at: datetime) -> datetime | None:
        if self.intraday_square_off is None:
            return None
        sq = datetime(
            d.year,
            d.month,
            d.day,
            self.intraday_square_off.hour,
            self.intraday_square_off.minute,
            tzinfo=self.tz,
        )
        if open_at <= sq <= close_at:
            return sq
        return close_at

    def session_for_date(self, d: date | str) -> Session:
        day = _parse_date(d)
        if day in self._holidays.special_sessions:
            sp = self._holidays.special_sessions[day]
            if sp.hours_pending:
                return Session(
                    exchange=self.code,
                    date=day,
                    timezone=self.timezone,
                    is_trading_day=True,
                    is_special=True,
                    reason=sp.name,
                    hours_pending=True,
                )
            assert sp.open is not None and sp.close is not None
            open_at, close_at = TimeWindow(sp.open, sp.close).on_date(day, self.tz)
            return Session(
                exchange=self.code,
                date=day,
                timezone=self.timezone,
                is_trading_day=True,
                is_special=True,
                reason=sp.name,
                open_at=open_at,
                close_at=close_at,
                pre_open=sp.pre_open.on_date(day, self.tz) if sp.pre_open else None,
                post_close=sp.post_close.on_date(day, self.tz) if sp.post_close else None,
                intraday_square_off_at=self._square_off_on(day, open_at, close_at),
            )
        if day in self._holidays.holidays:
            hol = self._holidays.holidays[day]
            return Session(
                exchange=self.code,
                date=day,
                timezone=self.timezone,
                is_trading_day=False,
                is_holiday=True,
                reason=hol.name,
            )
        if not self._is_weekday(day):
            return Session(
                exchange=self.code,
                date=day,
                timezone=self.timezone,
                is_trading_day=False,
                reason="weekend",
            )
        if day in self._holidays.half_days:
            hd = self._holidays.half_days[day]
            open_at, close_at = TimeWindow(hd.open, hd.close).on_date(day, self.tz)
            pre = hd.pre_open or self.pre_open
            post = hd.post_close if hd.post_close is not None else self.post_close
            return Session(
                exchange=self.code,
                date=day,
                timezone=self.timezone,
                is_trading_day=True,
                is_half_day=True,
                reason=hd.name,
                open_at=open_at,
                close_at=close_at,
                pre_open=pre.on_date(day, self.tz) if pre else None,
                post_close=post.on_date(day, self.tz) if post else None,
                intraday_square_off_at=self._square_off_on(day, open_at, close_at),
            )
        open_at, close_at = self.regular_session.on_date(day, self.tz)
        return Session(
            exchange=self.code,
            date=day,
            timezone=self.timezone,
            is_trading_day=True,
            open_at=open_at,
            close_at=close_at,
            pre_open=self.pre_open.on_date(day, self.tz) if self.pre_open else None,
            post_close=self.post_close.on_date(day, self.tz) if self.post_close else None,
            intraday_square_off_at=self._square_off_on(day, open_at, close_at),
        )

    def session_at(self, ts: datetime | int | float) -> Session:
        if isinstance(ts, (int, float)):
            dt = datetime.fromtimestamp(ts, tz=self.tz)
        elif ts.tzinfo is None:
            dt = ts.replace(tzinfo=timezone.utc).astimezone(self.tz)
        else:
            dt = ts.astimezone(self.tz)
        return self.session_for_date(dt.date())

    def session_date_for_epoch(self, epoch: int | float) -> date:
        """Convert a Unix timestamp to this exchange's local calendar date."""
        return datetime.fromtimestamp(epoch, tz=self.tz).date()

    def session_date_epoch(self, d: date | str) -> int:
        """Canonical 00:00 UTC epoch key for exchange-local date d."""
        return _date_to_utc_midnight_epoch(_parse_date(d))

    def epoch_to_session_date_epoch(self, epoch: int | float) -> int:
        """Convert a wall-clock Unix timestamp to its exchange-local date's 00:00 UTC key."""
        return _date_to_utc_midnight_epoch(self.session_date_for_epoch(epoch))

    def resolve_session_date_epoch(self, epoch: int | float) -> int:
        """Resolve an epoch to its canonical daily key.

        Midnight-UTC date keys (`epoch % 86400 == 0`) already denote a trade date and stay on that
        calendar date. Non-midnight timestamps (e.g. IST midnight at 18:30 UTC or an intraday
        session timestamp) resolve in this exchange's IANA time zone.
        """
        int_epoch = int(epoch)
        if epoch == int_epoch and int_epoch % SECONDS_IN_ONE_DAY == 0:
            return int_epoch
        return self.epoch_to_session_date_epoch(epoch)

    def session_open_epoch(self, d: date | str) -> int | None:
        return self.session_for_date(d).open_epoch

    def session_close_epoch(self, d: date | str) -> int | None:
        return self.session_for_date(d).close_epoch

    def session_minutes(self, d: date | str | None = None) -> tuple[int, int] | None:
        """Exchange-local (open_minute, close_minute) since midnight, or None if closed."""
        if d is None:
            return self.regular_session.open_minute, self.regular_session.close_minute
        sess = self.session_for_date(d)
        if not sess.is_trading_day or sess.open_minute is None or sess.close_minute is None:
            return None
        return sess.open_minute, sess.close_minute

    def session_bar_count(self, d: date | str | None = None) -> int:
        """Number of 1-minute bars in the session (0 if closed)."""
        if d is None:
            return self.regular_session.close_minute - self.regular_session.open_minute
        return self.session_for_date(d).duration_minutes

    def square_off_at(self, d: date | str, *, buffer_minutes: int = 5) -> datetime | None:
        """Exchange-local tz-aware datetime for intraday square-off, or None if closed."""
        sess = self.session_for_date(d)
        if not sess.is_trading_day or sess.open_at is None or sess.close_at is None:
            return None
        if sess.intraday_square_off_at is not None:
            return sess.intraday_square_off_at
        buffered = sess.close_at - timedelta(minutes=buffer_minutes)
        return max(sess.open_at, buffered)

    def square_off_epoch(self, d: date | str, *, buffer_minutes: int = 5) -> int | None:
        """DST-aware UTC epoch seconds for intraday square-off, or None if closed."""
        sq = self.square_off_at(d, buffer_minutes=buffer_minutes)
        return int(sq.timestamp()) if sq is not None else None

    def square_off_minute(self, d: date | str | None = None, buffer_minutes: int = 5) -> int | None:
        """Exchange-local minute since midnight for intraday square-off."""
        if d is None:
            if self.intraday_square_off is not None:
                return _clock_minutes(self.intraday_square_off)
            return max(self.regular_session.open_minute, self.regular_session.close_minute - buffer_minutes)
        sq = self.square_off_at(d, buffer_minutes=buffer_minutes)
        return _clock_minutes(sq.timetz()) if sq is not None else None

    def minute_range_for_dates(self, start: date | str, end: date | str) -> tuple[int, int]:
        """Inclusive (min_open_minute, max_close_minute) covering all trading sessions in [start, end]."""
        sessions = self.sessions_in_range(start, end, include_closed=False)
        return (
            min((s.open_minute for s in sessions if s.open_minute is not None), default=self.regular_session.open_minute),
            max((s.close_minute for s in sessions if s.close_minute is not None), default=self.regular_session.close_minute),
        )

    def is_trading_day(self, d: date | str) -> bool:
        return self.session_for_date(d).is_trading_day

    def is_holiday(self, d: date | str) -> tuple[bool, str]:
        day = _parse_date(d)
        hol = self._holidays.holidays.get(day)
        return (True, hol.name) if hol else (False, "")

    def is_half_day(self, d: date | str) -> tuple[bool, str]:
        day = _parse_date(d)
        hd = self._holidays.half_days.get(day)
        return (True, hd.name) if hd else (False, "")

    def trading_days(self, start: date | str, end: date | str) -> list[date]:
        s = _parse_date(start)
        e = _parse_date(end)
        if s > e:
            raise CalendarError(f"invalid date range: {s} > {e}")
        out: list[date] = []
        cur = s
        while cur <= e:
            if self.is_trading_day(cur):
                out.append(cur)
            cur += timedelta(days=1)
        return out

    def trading_day_epochs(
        self,
        start_epoch: int,
        end_epoch: int,
        *,
        clock_shift: int = 0,
    ) -> list[int]:
        """Sorted daily epochs for every calendar trading day whose shifted epoch lies in [start_epoch, end_epoch]."""
        if start_epoch > end_epoch:
            return []
        lo_date = datetime.fromtimestamp(start_epoch - clock_shift, tz=timezone.utc).date() - timedelta(days=1)
        hi_date = datetime.fromtimestamp(end_epoch - clock_shift, tz=timezone.utc).date() + timedelta(days=1)
        epochs = [
            _date_to_utc_midnight_epoch(day) + clock_shift
            for day in self.trading_days(lo_date, hi_date)
        ]
        return [ep for ep in epochs if start_epoch <= ep <= end_epoch]

    def sessions_in_range(
        self,
        start: date | str,
        end: date | str,
        *,
        include_closed: bool = False,
    ) -> list[Session]:
        s = _parse_date(start)
        e = _parse_date(end)
        if s > e:
            raise CalendarError(f"invalid date range: {s} > {e}")
        out: list[Session] = []
        cur = s
        while cur <= e:
            sess = self.session_for_date(cur)
            if include_closed or sess.is_trading_day:
                out.append(sess)
            cur += timedelta(days=1)
        return out

    def next_trading_day(self, d: date | str) -> date:
        cur = _parse_date(d) + timedelta(days=1)
        for _ in range(370):
            if self.is_trading_day(cur):
                return cur
            cur += timedelta(days=1)
        raise CalendarError(f"no trading day found after {d} for {self.code}")

    def prev_trading_day(self, d: date | str) -> date:
        cur = _parse_date(d) - timedelta(days=1)
        for _ in range(370):
            if self.is_trading_day(cur):
                return cur
            cur -= timedelta(days=1)
        raise CalendarError(f"no trading day found before {d} for {self.code}")

    def add_trading_days(self, d: date | str, n: int) -> date:
        cur = _parse_date(d)
        step = self.next_trading_day if n >= 0 else self.prev_trading_day
        for _ in range(abs(n)):
            cur = step(cur)
        return cur

    def holidays(self, year: int) -> list[Holiday]:
        return sorted((h for h in self._holidays.holidays.values() if h.date.year == year), key=lambda h: h.date)

    def half_days(self, year: int) -> list[HalfDay]:
        return sorted((h for h in self._holidays.half_days.values() if h.date.year == year), key=lambda h: h.date)

    def special_sessions(self, year: int) -> list[SpecialSession]:
        return sorted(
            (s for s in self._holidays.special_sessions.values() if s.date.year == year),
            key=lambda s: s.date,
        )


class CalendarRegistry:
    """Immutable lookup of all exchanges loaded from a shared calendar catalog."""

    def __init__(self, by_code: dict[str, ExchangeCalendar], aliases: dict[str, str]) -> None:
        self._by_code = dict(by_code)
        self._aliases = dict(aliases)
        self._codes = tuple(sorted(self._by_code))

    @property
    def codes(self) -> tuple[str, ...]:
        return self._codes

    def list(self) -> list[ExchangeCalendar]:
        return [self._by_code[c] for c in self._codes]

    def get(self, exchange: str) -> ExchangeCalendar:
        code = _normalize_code(exchange)
        if code in self._by_code:
            return self._by_code[code]
        target = self._aliases.get(code)
        if target is not None:
            return self._by_code[target]
        fallback = _FALLBACK_ALIASES.get(code)
        if fallback is not None and fallback in self._by_code:
            return self._by_code[fallback]
        raise UnknownExchangeError(f"unknown exchange: {exchange!r}")

    def try_get(self, exchange: str | None) -> ExchangeCalendar | None:
        if not exchange:
            return None
        try:
            return self.get(exchange)
        except UnknownExchangeError:
            return None

    def exchange_currencies(self) -> dict[str, str]:
        """Map every canonical exchange code, catalog alias, and fallback alias to its ISO currency."""
        currencies = {code: cal.currency for code, cal in self._by_code.items()}
        for alias, target in self._aliases.items():
            currencies[alias] = self._by_code[target].currency
        for alias, target in _FALLBACK_ALIASES.items():
            if alias not in currencies and target in self._by_code:
                currencies[alias] = self._by_code[target].currency
        return currencies


def _parse_window(raw: Any, label: str) -> TimeWindow:
    if not isinstance(raw, dict):
        raise CalendarError(f"{label}: expected object with open and close")
    unknown = set(raw) - {"open", "close"}
    if unknown:
        raise CalendarError(f"{label}: unexpected fields {sorted(unknown)}")
    if "open" not in raw or "close" not in raw:
        raise CalendarError(f"{label}: open and close are required")
    open_t = _parse_clock(raw["open"])
    close_t = _parse_clock(raw["close"])
    if open_t >= close_t:
        raise CalendarError(f"{label}: open {raw['open']} must precede close {raw['close']}")
    return TimeWindow(open=open_t, close=close_t)


def _require_list(raw: dict[str, Any], key: str, label: str) -> list[Any]:
    if key not in raw:
        return []
    val = raw[key]
    if not isinstance(val, list):
        raise CalendarError(f"{label}.{key}: must be a list")
    return val


def _parse_optional_window(raw: dict[str, Any], key: str, label: str) -> TimeWindow | None:
    if key not in raw or raw[key] is None:
        return None
    return _parse_window(raw[key], f"{label}.{key}")


def _parse_holiday_set(name: str, raw: Any) -> _HolidaySet:
    if not isinstance(name, str) or not name.strip():
        raise CalendarError("holiday_set name must not be empty")
    if not isinstance(raw, dict):
        raise CalendarError(f"holiday_set {name!r}: expected object")
    unknown = set(raw) - {"covered_years", "source", "holidays", "half_days", "special_sessions"}
    if unknown:
        raise CalendarError(f"holiday_set {name!r}: unexpected fields {sorted(unknown)}")

    raw_years = _require_list(raw, "covered_years", f"holiday_set {name!r}")
    if not all(isinstance(y, int) and not isinstance(y, bool) for y in raw_years):
        raise CalendarError(f"holiday_set {name!r}: covered_years must be a list of ints")
    covered_years = tuple(sorted(set(raw_years)))

    raw_source = raw.get("source", "")
    if raw_source is not None and not isinstance(raw_source, str):
        raise CalendarError(f"holiday_set {name!r}: source must be a string")

    holidays: dict[date, Holiday] = {}
    for item in _require_list(raw, "holidays", f"holiday_set {name!r}"):
        if not isinstance(item, dict) or set(item) - {"date", "name"}:
            raise CalendarError(f"holiday_set {name!r}: malformed holiday entry")
        day = _parse_date(item.get("date"))
        raw_name = item.get("name")
        hname = raw_name.strip() if isinstance(raw_name, str) else ""
        if not hname:
            raise CalendarError(f"holiday_set {name!r}: holiday {day} missing name")
        if day in holidays:
            raise CalendarError(f"holiday_set {name!r}: duplicate holiday date {day}")
        holidays[day] = Holiday(date=day, name=hname)

    half_days: dict[date, HalfDay] = {}
    for item in _require_list(raw, "half_days", f"holiday_set {name!r}"):
        if not isinstance(item, dict) or set(item) - {"date", "open", "close", "pre_open", "post_close", "name"}:
            raise CalendarError(f"holiday_set {name!r}: malformed half_day entry")
        day = _parse_date(item.get("date"))
        win = _parse_window({"open": item.get("open"), "close": item.get("close")}, f"{name}.half_days[{day}]")
        raw_name = item.get("name")
        hname = raw_name.strip() if isinstance(raw_name, str) else ""
        if not hname:
            raise CalendarError(f"holiday_set {name!r}: half_day {day} missing name")
        if day in half_days:
            raise CalendarError(f"holiday_set {name!r}: duplicate half_day date {day}")
        if day in holidays:
            raise CalendarError(f"holiday_set {name!r}: date {day} cannot be both holiday and half_day")
        pre = _parse_optional_window(item, "pre_open", f"{name}.half_days[{day}]")
        post = _parse_optional_window(item, "post_close", f"{name}.half_days[{day}]")
        half_days[day] = HalfDay(date=day, open=win.open, close=win.close, name=hname, pre_open=pre, post_close=post)

    specials: dict[date, SpecialSession] = {}
    special_fields = {"date", "open", "close", "pre_open", "post_close", "name", "hours_pending"}
    for item in _require_list(raw, "special_sessions", f"holiday_set {name!r}"):
        if not isinstance(item, dict) or set(item) - special_fields:
            raise CalendarError(f"holiday_set {name!r}: malformed special_session entry")
        day = _parse_date(item.get("date"))
        raw_name = item.get("name")
        sname = raw_name.strip() if isinstance(raw_name, str) else ""
        if not sname:
            raise CalendarError(f"holiday_set {name!r}: special_session {day} missing name")
        if day in specials:
            raise CalendarError(f"holiday_set {name!r}: duplicate special_session date {day}")
        if day in holidays or day in half_days:
            raise CalendarError(f"holiday_set {name!r}: date {day} conflicts with holiday or half_day")
        if "hours_pending" in item:
            if item["hours_pending"] is not True or set(item) - {"date", "name", "hours_pending"}:
                raise CalendarError(f"{name}.special[{day}]: hours_pending must be true with no time fields")
            specials[day] = SpecialSession(date=day, open=None, close=None, name=sname, hours_pending=True)
            continue
        win = _parse_window({"open": item.get("open"), "close": item.get("close")}, f"{name}.special[{day}]")
        pre = _parse_optional_window(item, "pre_open", f"{name}.special[{day}]")
        post = _parse_optional_window(item, "post_close", f"{name}.special[{day}]")
        specials[day] = SpecialSession(
            date=day, open=win.open, close=win.close, name=sname, pre_open=pre, post_close=post
        )

    return _HolidaySet(
        covered_years=covered_years,
        covered_year_set=frozenset(covered_years),
        source=raw_source or "",
        holidays=holidays,
        half_days=half_days,
        special_sessions=specials,
    )


def _require_str(raw: dict[str, Any], key: str, label: str, *, allow_empty: bool = False) -> str:
    val = raw.get(key)
    if not isinstance(val, str):
        raise CalendarError(f"{label}.{key}: must be a string")
    stripped = val.strip()
    if not allow_empty and not stripped:
        raise CalendarError(f"{label}.{key}: must not be empty")
    return stripped


def load_registry_from_json(raw: str | bytes | dict[str, Any]) -> CalendarRegistry:
    """Parse and strictly validate a schema_version 1 calendar catalog."""
    if isinstance(raw, (str, bytes)):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CalendarError(f"invalid calendar JSON: {exc}") from exc
    elif isinstance(raw, dict):
        payload = raw
    else:
        raise CalendarError("calendar payload must be JSON string, bytes, or dict")

    if not isinstance(payload, dict):
        raise CalendarError("calendar catalog root must be a JSON object")
    unknown_top = set(payload) - {"schema_version", "holiday_sets", "exchanges"}
    if unknown_top:
        raise CalendarError(f"unexpected top-level calendar fields: {sorted(unknown_top)}")
    sv = payload.get("schema_version")
    if not isinstance(sv, int) or isinstance(sv, bool) or sv != 1:
        raise CalendarError(f"unsupported schema_version: {sv!r}")

    raw_sets = payload.get("holiday_sets")
    if not isinstance(raw_sets, dict):
        raise CalendarError("holiday_sets must be an object")
    holiday_sets = {name: _parse_holiday_set(name, cfg) for name, cfg in raw_sets.items()}

    raw_exchanges = payload.get("exchanges")
    if not isinstance(raw_exchanges, list) or not raw_exchanges:
        raise CalendarError("exchanges must be a non-empty list")

    allowed_ex_fields = {
        "code",
        "mic",
        "name",
        "country",
        "currency",
        "timezone",
        "aliases",
        "weekdays",
        "regular_session",
        "pre_open",
        "post_close",
        "intraday_square_off",
        "settlement_days",
        "holiday_set",
    }

    by_code: dict[str, ExchangeCalendar] = {}
    aliases: dict[str, str] = {}

    for item in raw_exchanges:
        if not isinstance(item, dict):
            raise CalendarError("each exchange entry must be an object")
        unknown = set(item) - allowed_ex_fields
        if unknown:
            raise CalendarError(f"exchange {item.get('code')!r}: unexpected fields {sorted(unknown)}")
        code = _normalize_code(_require_str(item, "code", "exchange"))
        tz_name = _require_str(item, "timezone", f"exchange {code}")
        try:
            tz = ZoneInfo(tz_name)
        except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
            raise CalendarError(f"exchange {code}: invalid timezone {tz_name!r}") from exc

        hs_name = _require_str(item, "holiday_set", f"exchange {code}")
        if hs_name not in holiday_sets:
            raise CalendarError(f"exchange {code}: unknown holiday_set {hs_name!r}")

        raw_weekdays = item.get("weekdays")
        if (
            not isinstance(raw_weekdays, list)
            or not raw_weekdays
            or not all(isinstance(w, int) and not isinstance(w, bool) and 0 <= w <= 6 for w in raw_weekdays)
        ):
            raise CalendarError(f"exchange {code}: weekdays must be non-empty ints in 0..6")

        settlement = item.get("settlement_days", 0)
        if not isinstance(settlement, int) or isinstance(settlement, bool) or settlement < 0:
            raise CalendarError(f"exchange {code}: settlement_days must be a non-negative int")

        reg_session = _parse_window(item.get("regular_session"), f"{code}.regular_session")
        pre_open = _parse_optional_window(item, "pre_open", code)
        post_close = _parse_optional_window(item, "post_close", code)
        if "intraday_square_off" in item and item["intraday_square_off"] is not None:
            sq_time = _parse_clock(item["intraday_square_off"])
        else:
            sq_time = None

        raw_aliases = _require_list(item, "aliases", f"exchange {code}")
        norm_alias_list: list[str] = []
        for a in raw_aliases:
            if not isinstance(a, str) or not a.strip():
                raise CalendarError(f"exchange {code}: aliases must be non-empty strings")
            norm_alias_list.append(_normalize_code(a))
        norm_aliases = tuple(norm_alias_list)

        if code in by_code:
            raise CalendarError(f"duplicate exchange code: {code!r}")
        if code in aliases:
            raise CalendarError(f"exchange code {code!r} collides with alias for {aliases[code]!r}")

        mic = _normalize_code(_require_str(item, "mic", f"exchange {code}", allow_empty=True)) if "mic" in item else ""
        ex_name = _require_str(item, "name", f"exchange {code}", allow_empty=True) if "name" in item else ""
        country = (
            _normalize_code(_require_str(item, "country", f"exchange {code}", allow_empty=True))
            if "country" in item
            else ""
        )
        currency = (
            _normalize_code(_require_str(item, "currency", f"exchange {code}", allow_empty=True))
            if "currency" in item
            else ""
        )

        cal = ExchangeCalendar(
            code=code,
            mic=mic,
            name=ex_name,
            country=country,
            currency=currency,
            timezone_name=tz_name,
            tz=tz,
            aliases=norm_aliases,
            weekdays=frozenset(raw_weekdays),
            regular_session=reg_session,
            pre_open=pre_open,
            post_close=post_close,
            intraday_square_off=sq_time,
            settlement_days=settlement,
            holiday_set=holiday_sets[hs_name],
        )
        by_code[code] = cal
        for alias in norm_aliases:
            if alias in by_code:
                raise CalendarError(f"alias {alias!r} for {code!r} collides with exchange code")
            if alias in aliases:
                raise CalendarError(f"duplicate alias {alias!r} for {aliases[alias]!r} and {code!r}")
            aliases[alias] = code

    return CalendarRegistry(by_code, aliases)


@lru_cache(maxsize=8)
def _load_cached_file(resolved_path: str) -> CalendarRegistry:
    with open(resolved_path, "rb") as fh:
        return load_registry_from_json(fh.read())


def load_registry(path: str | os.PathLike[str] | None = None) -> CalendarRegistry:
    """Load a calendar registry from path, `STRATEGY_BACKTESTER_CALENDAR_PATH`, or the bundled file."""
    target = path if path is not None else os.environ.get(CALENDAR_PATH_ENV) or DEFAULT_CALENDAR_PATH
    with open(target, "rb") as fh:
        return load_registry_from_json(fh.read())


def default_registry() -> CalendarRegistry:
    """Return the cached registry for `STRATEGY_BACKTESTER_CALENDAR_PATH` or `engine/data/calendars.json`."""
    target = os.environ.get(CALENDAR_PATH_ENV) or str(DEFAULT_CALENDAR_PATH)
    return _load_cached_file(os.path.abspath(target))


def get_calendar(exchange: str) -> ExchangeCalendar:
    """Look up an exchange calendar by code or alias (e.g. NSE, US, NYSE, NASDAQ, LSE)."""
    return default_registry().get(exchange)


def try_get_calendar(exchange: str | None) -> ExchangeCalendar | None:
    """Look up an exchange calendar, returning None when the exchange isn't in the shared catalog."""
    return default_registry().try_get(exchange)


def session_date_for_epoch(epoch: int | float, exchange: str | None = None) -> date:
    """Return the exchange-local session date for epoch (or UTC date when no calendar is known)."""
    cal = try_get_calendar(exchange)
    if cal is not None:
        return cal.session_date_for_epoch(epoch)
    return datetime.fromtimestamp(epoch, tz=timezone.utc).date()


def session_date_str(epoch: int | float, exchange: str | None = None) -> str:
    """Format epoch as YYYY-MM-DD in the exchange's time zone (UTC fallback when exchange is unknown)."""
    return session_date_for_epoch(epoch, exchange).isoformat()


def resolve_session_date_epoch(epoch: int | float, exchange: str | None = None) -> int:
    """Resolve an epoch to its canonical 00:00 UTC session-date key using the exchange's time zone."""
    cal = try_get_calendar(exchange)
    if cal is not None:
        return cal.resolve_session_date_epoch(epoch)
    int_epoch = int(epoch)
    return int_epoch - (int_epoch % SECONDS_IN_ONE_DAY)


def date_grid_epochs(
    min_epoch: int,
    max_epoch: int,
    *,
    exchange: str | None = None,
    calendar_only: bool = False,
    provider: str | None = None,
    clock_shift: int | None = None,
) -> list[int]:
    """Generate the daily epoch grid for [min_epoch, max_epoch].

    When `calendar_only=True` and `exchange` resolves to a shared calendar, yields only that
    exchange's trading days (shifted by `clock_shift` or `provider_clock_shift(provider)`);
    otherwise yields every UTC calendar day for backward compatibility.
    """
    if calendar_only:
        cal = try_get_calendar(exchange)
        if cal is not None:
            shift = provider_clock_shift(provider) if clock_shift is None else clock_shift
            return cal.trading_day_epochs(min_epoch, max_epoch, clock_shift=shift)
    return list(range(min_epoch, max_epoch + SECONDS_IN_ONE_DAY, SECONDS_IN_ONE_DAY))
