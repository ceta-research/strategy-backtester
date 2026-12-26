"""Which sessions a rule rebalances on, on both sides of a holiday and at the data's edges."""

import pytest

from engine import rule_schedule
from engine.calendar import get_calendar, session_date_str
from tests.rule_bars import epoch, weekdays


def due(exchange, start, end, frequency, on=None, sessions=None, lead="2024-12-02"):
    """The rebalance dates from start to end, on the calendar's sessions from lead to end."""
    cal = get_calendar(exchange)
    if sessions is None:
        sessions = cal.trading_day_epochs(epoch(lead), epoch(end))
    rebalance = {"frequency": frequency, "execution": "close", **({"on": on} if on else {})}
    found = rule_schedule.rebalance_epochs(sessions, rebalance, cal, epoch(start), epoch(end))
    return [session_date_str(e) for e in found]


def test_daily_is_every_session_in_the_window():
    assert due("NSE", "2025-04-09", "2025-04-16", "daily") == ["2025-04-09", "2025-04-11", "2025-04-15", "2025-04-16"]


@pytest.mark.parametrize("on,want", [
    ("monday", ["2025-05-19", "2025-05-27", "2025-06-02"]),  # Memorial Day, 26 May: the next session that week
    ("tuesday", ["2025-05-20", "2025-05-27", "2025-06-03"]),
    ("wednesday", ["2025-05-21", "2025-05-28", "2025-06-04"]),
    ("thursday", ["2025-05-22", "2025-05-29", "2025-06-05"]),
    ("friday", ["2025-05-23", "2025-05-30", "2025-06-06"]),
])
def test_weekly_runs_once_a_week(on, want):
    assert due("NYSE", "2025-05-19", "2025-06-06", "weekly", on) == want


def test_a_friday_holiday_moves_to_the_weeks_last_session():
    assert due("NYSE", "2025-04-07", "2025-04-25", "weekly", "friday") == ["2025-04-11", "2025-04-17", "2025-04-25"]


def test_before_the_calendars_holidays_the_bars_say_which_days_were_open():
    bars = [e for e in weekdays("2019-03-01", 45) if e != epoch("2019-04-19")]  # Good Friday
    got = due("NYSE", "2019-04-08", "2019-04-26", "weekly", "friday", sessions=bars)
    assert got == ["2019-04-12", "2019-04-18", "2019-04-26"]


def test_a_week_that_ends_in_an_unlisted_holiday_is_complete_once_the_range_passes_it():
    bars = [e for e in weekdays("2019-03-01", 36) if e != epoch("2019-04-19")]  # to Thursday 18 April
    assert due("NYSE", "2019-04-08", "2019-04-21", "weekly", "friday", sessions=bars) == ["2019-04-12", "2019-04-18"]
    assert due("NYSE", "2019-04-08", "2019-04-18", "weekly", "friday", sessions=bars) == ["2019-04-12"]


def test_data_older_than_the_range_completes_no_period_in_the_calendars_years():
    bars = get_calendar("NYSE").trading_day_epochs(epoch("2025-01-02"), epoch("2025-05-20"))
    assert due("NYSE", "2025-04-01", "2025-06-30", "monthly", "last_trading_day", sessions=bars) == ["2025-04-30"]


def test_monthly_first_and_last():
    # NSE closed on Monday 31 March 2025, so the month's last session is Friday the 28th.
    assert due("NSE", "2025-01-01", "2025-04-30", "monthly", "last_trading_day") == [
        "2025-01-31", "2025-02-28", "2025-03-28", "2025-04-30"]
    assert due("NSE", "2025-01-01", "2025-04-30", "monthly", "first_trading_day") == [
        "2025-01-01", "2025-02-01", "2025-03-03", "2025-04-01"]  # 1 February 2025 was a Saturday budget session


def test_quarterly_first_and_last():
    assert due("NYSE", "2025-01-01", "2025-09-30", "quarterly", "last_trading_day") == [
        "2025-03-31", "2025-06-30", "2025-09-30"]
    assert due("NYSE", "2025-01-01", "2025-09-30", "quarterly", "first_trading_day") == [
        "2025-01-02", "2025-04-01", "2025-07-01"]


@pytest.mark.parametrize("end,last", [("2025-03-27", "2025-02-28"), ("2025-03-28", "2025-03-28")])
def test_data_that_ends_inside_a_month_has_no_month_end(end, last):
    assert due("NSE", "2025-01-01", end, "monthly", "last_trading_day")[-1] == last


def test_data_that_ends_inside_a_week_has_no_friday():
    assert due("NYSE", "2025-05-19", "2025-05-29", "weekly", "friday") == ["2025-05-23"]
    assert due("NYSE", "2025-04-07", "2025-04-17", "weekly", "friday") == ["2025-04-11", "2025-04-17"]


def test_data_that_starts_inside_a_month_has_no_month_start():
    got = due("NSE", "2025-03-12", "2025-04-30", "monthly", "first_trading_day", lead="2025-03-12")
    assert got == ["2025-04-01"]


def test_the_window_bounds_are_included_and_earlier_sessions_are_not():
    assert due("NYSE", "2025-03-31", "2025-04-30", "monthly", "last_trading_day") == ["2025-03-31", "2025-04-30"]
    assert due("NYSE", "2025-04-01", "2025-04-30", "monthly", "last_trading_day") == ["2025-04-30"]


def test_no_sessions_give_no_rebalance():
    assert due("NSE", "2025-01-01", "2025-02-01", "daily", sessions=[]) == []
