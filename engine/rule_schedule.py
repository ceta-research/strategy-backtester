"""Rebalance sessions, using observed days inside the data and the calendar at its edges."""

from itertools import groupby

from engine.calendar import session_date_for_epoch
from engine.strategy_rule import WEEKDAYS

HISTORY_DAYS = 120  # a quarter and some, so the period a window starts in is seen whole


def _period(day, frequency):
    if frequency == "weekly":
        return day.isocalendar()[:2]
    if frequency == "quarterly":
        return day.year, (day.month - 1) // 3
    return day.year, day.month


def rebalance_epochs(sessions, rebalance, calendar, start_epoch, end_epoch):
    frequency = rebalance["frequency"]
    if frequency == "daily":
        return [s for s in sessions if start_epoch <= s <= end_epoch]

    days = [session_date_for_epoch(s) for s in sessions]
    after = calendar.next_trading_day(days[-1])
    if not calendar.has_holiday_coverage(after.year):
        # The calendar can't name this year's holidays, so a day in the range with no bars counts as one.
        after = max(after, calendar.next_trading_day(session_date_for_epoch(end_epoch)))
    # One neighbour on either side keeps a partial period from creating a spurious rebalance.
    days = [calendar.prev_trading_day(days[0]), *days, after]
    on = rebalance["on"]
    due = []
    for _, group in groupby(days, key=lambda day: _period(day, frequency)):
        period = list(group)
        if frequency == "weekly":
            weekday = WEEKDAYS.index(on)
            day = next((d for d in period if d.weekday() >= weekday), period[-1])
        else:
            day = period[0] if on == "first_trading_day" else period[-1]
        epoch = calendar.session_date_epoch(day)
        if sessions[0] <= epoch <= sessions[-1] and start_epoch <= epoch <= end_epoch:
            due.append(epoch)
    return due
