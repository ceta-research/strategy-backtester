"""Tests for engine/calendar.py and shared-calendar integration across the engine."""

from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock

import polars as pl
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import benchmark as B  # noqa: E402
from engine import calendar as C  # noqa: E402
from engine import charges as CH  # noqa: E402
from engine import intraday_breakout_pipeline as IBP  # noqa: E402
from engine import intraday_pipeline as IP  # noqa: E402
from engine import intraday_simulator_v2 as ISIM  # noqa: E402
from engine import intraday_sql_builder as ISQL  # noqa: E402
from engine import scanner, simulator, utils  # noqa: E402
from engine.constants import SECONDS_IN_ONE_DAY as DAY  # noqa: E402
from engine.data_provider import _epoch_to_date_str  # noqa: E402
from engine.rule_evaluator import evaluate_rule  # noqa: E402
from engine.signals import base as signals_base  # noqa: E402
from lib.cloud_orchestrator import CloudOrchestrator  # noqa: E402
from tests.api_stub import parquet_bytes, stub_queries  # noqa: E402
from tests.test_intraday_simulator_v2 import make_bars, make_signal_matrix_from_bars  # noqa: E402


def _utc_epoch(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


def _add_special(catalog: dict, **fields) -> None:
    catalog["holiday_sets"]["IN_EQUITIES"]["special_sessions"].append(
        {"date": "2026-07-15", "name": "Evening Session", **fields})


# ── Registry loading & validation ────────────────────────────────────────


def test_default_registry_loads_wired_exchanges_and_aliases():
    reg = C.default_registry()
    assert reg.codes == ("BSE", "LSE", "NASDAQ", "NSE", "NYSE")
    assert reg.get("NSE").timezone == "Asia/Kolkata"
    assert reg.get("xnse").code == "NSE"
    assert reg.get("US").code == "NYSE"
    assert reg.get("AMEX").code == "NYSE"
    assert reg.get("xlon").code == "LSE"
    assert reg.get("LSE").currency == "GBP"
    assert reg.try_get("UNKNOWN_EXCHANGE") is None
    with pytest.raises(C.UnknownExchangeError):
        reg.get("UNKNOWN_EXCHANGE")


def test_env_path_override_loads_custom_catalog(tmp_path, monkeypatch):
    custom = json.loads(C.DEFAULT_CALENDAR_PATH.read_text())
    custom["holiday_sets"]["IN_EQUITIES"]["holidays"].append(
        {"date": "2026-07-15", "name": "Custom Test Holiday"}
    )
    override_file = tmp_path / "custom_calendars.json"
    override_file.write_text(json.dumps(custom))

    monkeypatch.setenv(C.CALENDAR_PATH_ENV, str(override_file))
    cal = C.get_calendar("NSE")
    is_hol, name = cal.is_holiday("2026-07-15")
    assert is_hol is True
    assert name == "Custom Test Holiday"
    assert cal.is_trading_day("2026-07-15") is False


@pytest.mark.parametrize("mutator", [
    lambda d: d.update({"schema_version": 2}),
    lambda d: d.update({"schema_version": True}),
    lambda d: d.update({"schema_version": 1.0}),
    lambda d: d.update({"exchanges": []}),
    lambda d: d["exchanges"][0].update({"timezone": "Invalid/Timezone"}),
    lambda d: d["exchanges"][0].update({"holiday_set": "MISSING"}),
    lambda d: d["exchanges"][0].update({"regular_session": {"open": "15:30", "close": "09:15"}}),
    lambda d: d["exchanges"][0].update({"pre_open": {}}),
    lambda d: d["exchanges"][0].update({"intraday_square_off": ""}),
    lambda d: d["exchanges"][0].update({"intraday_square_off": False}),
    lambda d: d["exchanges"][0].update({"aliases": [123]}),
    lambda d: d["holiday_sets"]["IN_EQUITIES"].update({"holidays": {}}),
    lambda d: d["holiday_sets"]["IN_EQUITIES"].update({"holidays": None}),
    lambda d: d["holiday_sets"]["IN_EQUITIES"]["holidays"].append({"date": "2025-10-21", "name": "Clashes Special"}),
    lambda d: d["exchanges"].append({**d["exchanges"][0]}),
    *[lambda d, flag=flag, hours=hours: _add_special(d, hours_pending=flag, **hours)
      for flag in (False, None, 1, "true") for hours in ({}, {"open": "18:00", "close": "19:00"})],
    *[lambda d, key=key, value=value: _add_special(d, hours_pending=True, **{key: value})
      for key, value in (("open", "18:00"), ("close", "19:00"), ("open", None), ("close", None),
                         ("pre_open", {"open": "17:45", "close": "18:00"}), ("pre_open", None),
                         ("post_close", {"open": "19:10", "close": "19:20"}), ("post_close", None))],
    lambda d: _add_special(d),
    lambda d: d["holiday_sets"]["IN_EQUITIES"]["half_days"].append(
        {"date": "2026-07-15", "open": "09:15", "close": "12:00", "name": "Short", "hours_pending": True}),
    lambda d: d["holiday_sets"]["IN_EQUITIES"]["holidays"].append(
        {"date": "2026-07-15", "name": "Closed", "hours_pending": True}),
])
def test_invalid_catalog_is_rejected(mutator):
    payload = json.loads(C.DEFAULT_CALENDAR_PATH.read_text())
    mutator(payload)
    with pytest.raises(C.CalendarError):
        C.load_registry_from_json(payload)


# ── Holidays, half days, special sessions, and DST ───────────────────────


def test_nse_holidays_and_weekend_special_sessions():
    nse = C.get_calendar("NSE")

    # Republic Day 2026 (Monday) is a holiday
    hol = nse.session_for_date("2026-01-26")
    assert hol.is_trading_day is False
    assert hol.is_holiday is True
    assert hol.reason == "Republic Day"
    assert hol.open_epoch is None and hol.close_epoch is None

    # Union Budget 2026 (Sunday) is a special full session
    budget = nse.session_for_date("2026-02-01")
    assert budget.date.weekday() == 6
    assert budget.is_trading_day is True
    assert budget.is_special is True
    assert budget.open_minute == 555  # 09:15
    assert budget.close_minute == 930  # 15:30
    assert budget.open_epoch == _utc_epoch(2026, 2, 1, 3, 45)
    assert budget.close_epoch == _utc_epoch(2026, 2, 1, 10, 0)

    # Diwali Muhurat 2025 (13:45-14:45 IST): square-off (15:20) clamps to close (14:45)
    muhurat = nse.session_for_date("2025-10-21")
    assert muhurat.is_trading_day is True
    assert muhurat.is_special is True
    assert muhurat.duration_minutes == 60
    assert nse.square_off_minute("2025-10-21") == 14 * 60 + 45


def test_nyse_and_lse_dst_and_half_days():
    nyse = C.get_calendar("NYSE")
    lse = C.get_calendar("LSE")

    # NYSE EST (UTC-5): 2026-01-15 -> 09:30 EST = 14:30 UTC, 16:00 EST = 21:00 UTC
    assert nyse.session_open_epoch("2026-01-15") == _utc_epoch(2026, 1, 15, 14, 30)
    assert nyse.session_close_epoch("2026-01-15") == _utc_epoch(2026, 1, 15, 21, 0)

    # NYSE EDT (UTC-4): 2026-07-15 -> 09:30 EDT = 13:30 UTC, 16:00 EDT = 20:00 UTC
    assert nyse.session_open_epoch("2026-07-15") == _utc_epoch(2026, 7, 15, 13, 30)
    assert nyse.session_close_epoch("2026-07-15") == _utc_epoch(2026, 7, 15, 20, 0)

    # NYSE Black Friday half day (2025-11-28): 09:30-13:00 EST = 210 bars
    bf = nyse.session_for_date("2025-11-28")
    assert bf.is_trading_day is True
    assert bf.is_half_day is True
    assert bf.duration_minutes == 210
    assert bf.close_epoch == _utc_epoch(2025, 11, 28, 18, 0)
    assert nyse.square_off_minute("2025-11-28", buffer_minutes=5) == 12 * 60 + 55

    # NYSE MLK Day 2026-01-19 is a holiday
    assert nyse.is_trading_day("2026-01-19") is False
    assert nyse.is_holiday("2026-01-19") == (True, "Martin Luther King, Jr. Day")

    # LSE GMT (UTC+0) vs BST (UTC+1) and Christmas Eve half day (08:00-12:30 = 270 bars)
    assert lse.session_open_epoch("2026-01-15") == _utc_epoch(2026, 1, 15, 8, 0)
    assert lse.session_close_epoch("2026-01-15") == _utc_epoch(2026, 1, 15, 16, 30)
    assert lse.session_open_epoch("2026-07-15") == _utc_epoch(2026, 7, 15, 7, 0)
    assert lse.session_close_epoch("2026-07-15") == _utc_epoch(2026, 7, 15, 15, 30)
    assert lse.is_trading_day("2026-04-06") is False  # Easter Monday
    assert lse.session_bar_count("2026-12-24") == 270


def test_exchange_local_session_date_differs_from_utc_only_epoch():
    nse = C.get_calendar("NSE")
    nyse = C.get_calendar("NYSE")

    # 2025-02-02 18:30 UTC is 2025-02-03 00:00 IST (Monday on NSE, Sunday in UTC)
    ist_midnight = _utc_epoch(2025, 2, 2, 18, 30)
    assert nse.session_date_for_epoch(ist_midnight) == date(2025, 2, 3)
    assert _epoch_to_date_str(ist_midnight, exchange="NSE") == "2025-02-03"
    assert _epoch_to_date_str(ist_midnight) == "2025-02-02"  # default UTC preserved
    assert nse.resolve_session_date_epoch(ist_midnight) == _utc_epoch(2025, 2, 3)

    # 2026-01-15 02:00 UTC is 2026-01-14 21:00 EST (Wednesday on NYSE, Thursday in UTC)
    us_evening_utc = _utc_epoch(2026, 1, 15, 2, 0)
    assert nyse.session_date_for_epoch(us_evening_utc) == date(2026, 1, 14)
    assert nyse.resolve_session_date_epoch(us_evening_utc) == _utc_epoch(2026, 1, 14)

    # Midnight-UTC date keys keep their calendar date even for western-hemisphere exchanges
    midnight_key = _utc_epoch(2026, 1, 15, 0, 0)
    assert nyse.resolve_session_date_epoch(midnight_key) == midnight_key


def test_trading_day_navigation_skips_holidays_and_weekends():
    nse = C.get_calendar("NSE")
    # 2026-01-23 (Fri) -> skips Sat/Sun + Mon 2026-01-26 (Republic Day) -> Tue 2026-01-27
    assert nse.next_trading_day("2026-01-23") == date(2026, 1, 27)
    assert nse.prev_trading_day("2026-01-27") == date(2026, 1, 23)
    assert nse.add_trading_days("2026-01-23", 2) == date(2026, 1, 28)

    # 2026-01-30 (Fri) -> skips Sat 2026-01-31 -> hits Sun 2026-02-01 (Union Budget special session)
    assert nse.next_trading_day("2026-01-30") == date(2026, 2, 1)


# ── Engine integration: simulator, utils, scanner, signals/base ──────────


def test_simulator_resolves_non_midnight_start_epoch_in_exchange_tz_and_skips_holidays():
    # Start timestamp is 2026-01-22 18:30 UTC = 2026-01-23 00:00 IST (Friday on NSE).
    # MTM includes Thu Jan 22 (must be excluded since IST date is Jan 23), Fri Jan 23,
    # Sat Jan 24, Sun Jan 25, Mon Jan 26 (Republic Day holiday), Tue Jan 27.
    thu = _utc_epoch(2026, 1, 22)
    fri = _utc_epoch(2026, 1, 23)
    sat = _utc_epoch(2026, 1, 24)
    sun = _utc_epoch(2026, 1, 25)
    mon_hol = _utc_epoch(2026, 1, 26)
    tue = _utc_epoch(2026, 1, 27)

    stats = {
        ep: {"NSE:TCS": {"close": 100.0 + i, "avg_txn": 1_000_000_000.0}}
        for i, ep in enumerate([thu, fri, sat, sun, mon_hol, tue])
    }
    df_orders = pl.DataFrame([{
        "instrument": "NSE:TCS",
        "entry_epoch": fri,
        "exit_epoch": tue,
        "entry_price": 100.0,
        "exit_price": 104.0,
    }])
    context = {
        "exchange": "NSE",
        "calendar_sessions_only": True,
        "start_margin": 1_000_000,
        "start_epoch": _utc_epoch(2026, 1, 22, 18, 30),  # 2026-01-23 00:00 IST
        "end_epoch": tue,
        "slippage_rate": 0.0,
    }
    sim_cfg = {
        "max_positions": 5,
        "max_positions_per_instrument": 1,
        "order_value": {"type": "fixed", "value": 100_000},
    }
    day_log, _, _, _, trade_log = simulator.process(context, df_orders, stats, {}, sim_cfg, "cal_test")

    logged_epochs = [d["log_date_epoch"] for d in day_log]
    assert logged_epochs == [fri, tue]
    assert len(trade_log) == 1
    assert trade_log[0]["entry_epoch"] == fri
    assert trade_log[0]["exit_epoch"] == tue


def test_utils_and_scanner_fill_only_trading_days_when_calendar_enabled():
    # Fri 2026-01-23 and Wed 2026-01-28 on NSE (Tue Jan 27 missing; Sat/Sun/Mon Republic Day closed)
    fri = _utc_epoch(2026, 1, 23)
    tue = _utc_epoch(2026, 1, 27)
    wed = _utc_epoch(2026, 1, 28)
    df = pl.DataFrame([
        {"date_epoch": fri, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
         "average_price": 100.0, "volume": 1000.0, "symbol": "TCS", "instrument": "NSE:TCS", "exchange": "NSE"},
        {"date_epoch": wed, "open": 105.0, "high": 106.0, "low": 104.0, "close": 105.0,
         "average_price": 105.0, "volume": 1000.0, "symbol": "TCS", "instrument": "NSE:TCS", "exchange": "NSE"},
    ])

    stats_cal = utils.create_epoch_wise_instrument_stats(df, exchange="NSE")
    assert sorted(stats_cal.keys()) == [fri, tue, wed]
    assert stats_cal[tue]["NSE:TCS"]["close"] == 100.0

    filled_scanner = scanner.fill_missing_dates(df, calendar_only=True)
    assert filled_scanner["date_epoch"].to_list() == [fri, tue, wed]

    filled_base = signals_base.fill_missing_dates(df, calendar_only=True)
    assert filled_base["date_epoch"].to_list() == [fri, tue, wed]


# ── Engine integration: intraday pipelines & simulator v2 ────────────────


def test_intraday_breakout_uses_calendar_session_hours_and_half_day_close():
    # NYSE Black Friday (2025-11-28): open 09:30 (570), close 13:00 (780), square-off 12:55 (775).
    # Bars include a breakout at 580 and stray post-close bars at 800/900 that must be ignored.
    minute_df = pl.DataFrame([
        {"symbol": "AAPL", "bar_minute": 570, "open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0, "volume": 100},
        {"symbol": "AAPL", "bar_minute": 580, "open": 100.0, "high": 102.0, "low": 100.0, "close": 101.5, "volume": 100},
        {"symbol": "AAPL", "bar_minute": 775, "open": 101.5, "high": 102.0, "low": 101.0, "close": 101.8, "volume": 100},
        {"symbol": "AAPL", "bar_minute": 900, "open": 150.0, "high": 150.0, "low": 150.0, "close": 150.0, "volume": 100},
    ])
    cfg = {"target_pct": 50.0, "stop_pct": 50.0, "max_entry_bar": 60, "max_positions": 1}
    trades, _ = IBP.simulate_intraday_day(
        minute_df, ["NYSE:AAPL"], {"NYSE:AAPL": 101.0}, cfg, margin=100_000,
        trade_date="2025-11-28", exchange="NYSE",
    )
    assert len(trades) == 1
    assert trades[0]["exit_type"] == "eod_close"
    assert trades[0]["exit_price"] == 101.8  # closed at 12:55 half-day square-off, not stray 15:00 bar

    # Holiday (NYSE MLK Day 2026-01-19): no trades executed
    hol_trades, hol_pnl = IBP.simulate_intraday_day(
        minute_df, ["NYSE:AAPL"], {"NYSE:AAPL": 101.0}, cfg, margin=100_000,
        trade_date="2026-01-19", exchange="NYSE",
    )
    assert hol_trades == []
    assert hol_pnl == 0.0


def test_intraday_breakout_batch_sql_and_next_trading_day_follow_calendar():
    mock_client = MagicMock()
    mock_client.query.return_value = []
    IBP.fetch_minute_bars_batch(
        mock_client, {_utc_epoch(2026, 1, 15): ["LSE:HSBA"]}, "2026-01-01", "2026-01-31", exchange="LSE"
    )
    sql = mock_client.query.call_args.args[0]
    # LSE regular session: 08:00 (480) to 16:30 (990), symbol HSBA.L
    assert "BETWEEN 480 AND 990" in sql
    assert "'HSBA.L'" in sql

    # _next_trading_day skips NSE Republic Day (2026-01-26) even if a phantom row exists in df_daily
    df_daily = pl.DataFrame([
        {"date_epoch": _utc_epoch(2026, 1, 23), "instrument": "NSE:TCS"},
        {"date_epoch": _utc_epoch(2026, 1, 26), "instrument": "NSE:TCS"},  # Republic Day holiday
        {"date_epoch": _utc_epoch(2026, 1, 27), "instrument": "NSE:TCS"},
    ])
    assert IBP._next_trading_day(df_daily, _utc_epoch(2026, 1, 23), ["NSE:TCS"], exchange="NSE") == "2026-01-27"


def test_intraday_simulator_v2_session_epochs_holidays_and_half_day_bar_cap():
    # DST-aware session open/close epochs
    assert ISIM._date_to_epoch("2026-01-15", exchange="NYSE", event="open") == _utc_epoch(2026, 1, 15, 14, 30)
    assert ISIM._date_to_epoch("2026-07-15", exchange="NYSE", event="open") == _utc_epoch(2026, 7, 15, 13, 30)
    with pytest.raises(ValueError, match="not a trading day"):
        ISIM._date_to_epoch("2026-01-19", exchange="NYSE", event="open")

    # Holiday entries are skipped; half-day entries cap bars at session duration (210 for US Black Friday)
    hol_bars = make_bars(16, [100.0, 101.0, 102.0])
    # Black Friday bars: bar 205 (close 101.0) is in-session, bar 250 (close 150.0) is past 13:00 early close
    bf_bars = [
        {"bar_num": 16, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0},
        {"bar_num": 205, "open": 101.0, "high": 101.0, "low": 101.0, "close": 101.0},
        {"bar_num": 250, "open": 150.0, "high": 150.0, "low": 150.0, "close": 150.0},
    ]
    matrix = (
        make_signal_matrix_from_bars("AAPL", "2025-11-27", 16, 100.0, hol_bars)  # Thanksgiving holiday
        + make_signal_matrix_from_bars("AAPL", "2025-11-28", 16, 100.0, bf_bars)  # Black Friday half day
    )
    res = ISIM.simulate_intraday_v2(
        matrix,
        {
            "initial_capital": 500_000,
            "max_positions": 5,
            "order_value": 50_000,
            "exchange": "NYSE",
            "target_pct": 1.0,
            "stop_pct": 0.9,
            "max_hold_bars": 400,
            "eod_buffer_bars": 0,
        },
    )
    assert res["trade_count"] == 1
    assert res["trade_log"][0]["trade_date"] == "2025-11-28"
    assert res["trade_log"][0]["exit_price"] == 101.0  # capped before post-close bar 250


def test_intraday_sql_builder_optional_session_hours_filter():
    cfg = {
        "start_date": "2026-01-01",
        "end_date": "2026-01-31",
        "min_volume": 1_000_000,
        "min_price": 50,
        "min_range_pct": 0.01,
        "or_window": 15,
        "max_entry_bar": 120,
        "exchange": "NYSE",
        "filter_session_hours": True,
    }
    sql = ISQL.build_orb_signal_sql(cfg)
    assert ">= 570" in sql
    assert "< 960" in sql


# ── NSE 2027, and a session whose hours aren't published yet ─────────────

NSE_2027_CLOSURES = ["2027-01-26", "2027-03-10", "2027-03-22", "2027-03-26", "2027-04-14", "2027-04-15",
                     "2027-04-19", "2027-05-17", "2027-06-16"]
MUHURAT_2027 = "2027-10-29"


@pytest.mark.parametrize("exchange", ["NSE", "BSE"])
def test_nse_2027_closures_match_the_published_list(exchange):
    cal = C.get_calendar(exchange)
    assert cal.has_holiday_coverage(2027)
    assert [h.date.isoformat() for h in cal.holidays(2027)] == NSE_2027_CLOSURES
    weekdays = [d for d in (date(2027, 1, 1) + timedelta(days=i) for i in range(365)) if d.weekday() < 5]
    assert [d.isoformat() for d in weekdays if not cal.is_trading_day(d)] == NSE_2027_CLOSURES
    assert cal.next_trading_day("2026-12-31") == date(2027, 1, 1)
    assert cal.next_trading_day("2027-01-25") == date(2027, 1, 27)
    assert cal.next_trading_day("2027-04-13") == date(2027, 4, 16)


def test_a_session_with_pending_hours_is_open_but_has_no_times():
    nse = C.get_calendar("NSE")
    sess = nse.session_for_date(MUHURAT_2027)
    assert (sess.is_trading_day, sess.is_special, sess.hours_pending, sess.is_holiday) == (True, True, True, False)
    assert sess.open_at is sess.close_at is sess.pre_open is sess.post_close is sess.intraday_square_off_at is None
    assert nse.session_minutes(MUHURAT_2027) is nse.square_off_at(MUHURAT_2027) is None
    assert nse.square_off_minute(MUHURAT_2027) is nse.session_close_epoch(MUHURAT_2027) is None
    assert nse.session_bar_count(MUHURAT_2027) == 0
    day = _utc_epoch(2027, 10, 29)
    assert nse.trading_day_epochs(day, day) == [day]
    assert not any(s.hours_pending for s in nse.sessions_in_range("2025-01-01", "2026-12-31"))


def test_minute_range_leaves_out_a_session_with_pending_hours():
    payload = json.loads(C.DEFAULT_CALENDAR_PATH.read_text())
    payload["holiday_sets"]["IN_EQUITIES"]["special_sessions"].append(
        {"date": "2027-10-30", "open": "18:00", "close": "19:00", "name": "Evening Session"})
    nse = C.load_registry_from_json(payload).get("NSE")
    assert nse.minute_range_for_dates(MUHURAT_2027, MUHURAT_2027) == (555, 930)
    assert nse.minute_range_for_dates(MUHURAT_2027, "2027-10-30") == (1080, 1140)


@pytest.mark.parametrize("start", ["2027-10-25", MUHURAT_2027])
def test_minute_sql_leaves_out_a_session_with_pending_hours(start):
    clause = ISQL._session_minute_filter(
        {"exchange": "NSE", "start_date": start, "end_date": MUHURAT_2027, "filter_session_hours": True})
    assert "None" not in clause
    assert f"NOT IN ('{MUHURAT_2027}')" in clause
    assert "CASE" not in clause and ">= 555" in clause


def test_minute_sql_without_the_hours_filter_still_leaves_out_pending_hours():
    cfg = {"exchange": "NSE", "start_date": "2027-10-25", "end_date": "2027-11-05"}
    clause = ISQL._session_minute_filter(cfg)
    assert f"NOT IN ('{MUHURAT_2027}')" in clause and "555" not in clause
    # Holidays go only with the filter on, as before.
    assert ISQL._session_minute_filter({**cfg, "start_date": "2027-04-01", "end_date": "2027-10-28"}) == ""
    # So do bars outside the regular hours, in a range with a special session too.
    assert ISQL._session_minute_filter({**cfg, "start_date": "2026-11-02", "end_date": "2026-11-13"}) == ""
    # The day's volumes stay out of later days' average too.
    assert f"NOT IN ('{MUHURAT_2027}')" in ISQL.build_rvol_atr_sql(
        ["TCS.NS"], cfg["start_date"], cfg["end_date"], exchange="NSE")


def test_breakout_signal_before_a_session_with_pending_hours_has_no_execution_day():
    args = (pl.DataFrame(), _utc_epoch(2027, 10, 28), ["NSE:TCS"])
    assert IBP._next_trading_day(*args, exchange="NSE") is None
    assert IBP._next_trading_day(args[0], _utc_epoch(2027, 10, 27), args[2], exchange="NSE") == "2027-10-28"


def test_intraday_runs_trade_nothing_in_a_session_with_pending_hours():
    rows = [{**row, "bar_minute": 555 + row["bar_num"]}
            for day in ("2027-10-28", MUHURAT_2027)
            for row in make_signal_matrix_from_bars("TCS.NS", day, 16, 100.0, make_bars(16, [100.0, 102.0]))]
    res = ISIM.simulate_intraday_v2(rows, {
        "initial_capital": 500_000, "max_positions": 5, "order_value": 50_000, "exchange": "NSE",
        "target_pct": 1.0, "stop_pct": 0.9, "max_hold_bars": 400, "eod_buffer_bars": 0})
    assert [t["trade_date"] for t in res["trade_log"]] == ["2027-10-28"]
    assert len(res["day_wise_log"]) == 1

    minutes = pl.DataFrame([
        {"symbol": "TCS.NS", "bar_minute": m, "open": p, "high": p + 1, "low": p - 1, "close": p, "volume": 100}
        for m, p in ((555, 100.0), (565, 103.0), (920, 104.0))])
    cfg = {"target_pct": 50.0, "stop_pct": 50.0, "max_entry_bar": 60, "max_positions": 1}
    for day, count in (("2027-10-28", 1), (MUHURAT_2027, 0)):
        trades, _ = IBP.simulate_intraday_day(minutes, ["NSE:TCS"], {"NSE:TCS": 101.0}, cfg, margin=100_000,
                                              trade_date=day, exchange="NSE")
        assert len(trades) == count

    for event in ("open", "close", "square_off"):
        with pytest.raises(ValueError, match="hours"):
            ISIM._date_to_epoch(MUHURAT_2027, exchange="NSE", event=event)
    assert ISIM._date_to_epoch(MUHURAT_2027, exchange="NSE") == _utc_epoch(2027, 10, 29)
    with pytest.raises(ValueError, match="no market close"):
        evaluate_rule([], exchange="NSE", session_date=MUHURAT_2027, observations=[])


@pytest.mark.parametrize("provider,shift", [("nse_charting", 0), ("bhavcopy", -DAY)])
def test_open_days_reads_the_2027_calendar_in_the_providers_clock(provider, shift):
    # Holi (Monday), a Saturday, Republic Day's eve and the Muhurat Friday.
    closed = [_utc_epoch(2027, 3, 22) + shift, _utc_epoch(2027, 3, 27) + shift]
    opened = [_utc_epoch(2027, 1, 25) + shift, _utc_epoch(2027, 10, 29) + shift]
    assert B.open_days(sorted(closed + opened), provider, "NSE") == opened


# ── Engine integration: benchmark & cloud orchestrator ───────────────────


def test_benchmark_uses_shared_calendar_for_currency_and_holiday_filtering(monkeypatch):
    assert B.EXCHANGE_CURRENCY["LSE"] == "GBP"
    assert B.EXCHANGE_CURRENCY["NSE"] == "INR"
    assert B.EXCHANGE_CURRENCY["NYSE"] == "USD"

    fri = _utc_epoch(2026, 1, 23)
    mon_hol = _utc_epoch(2026, 1, 26)  # NSE Republic Day holiday
    tue = _utc_epoch(2026, 1, 27)
    counts = pl.DataFrame({"epoch": [fri, mon_hol, tue], "n": [2000, 2000, 2000]},
                          schema={"epoch": pl.Int64, "n": pl.Int64})
    stub_queries(monkeypatch, lambda sql, fmt: parquet_bytes(counts))
    assert B.fetch_sessions("cr", "NSE", fri, tue) == [fri, tue]

    # Direct calendar_sessions helper respects provider clock shift (bhavcopy = -1 day)
    assert B.calendar_sessions("NSE", fri, tue, provider="cr") == [fri, tue]
    assert B.calendar_sessions("NSE", fri - DAY, tue - DAY, provider="bhavcopy") == [fri - DAY, tue - DAY]


def test_cloud_orchestrator_uploads_calendar_module_and_data():
    orch = CloudOrchestrator.__new__(CloudOrchestrator)
    for mode in ("eod", "intraday"):
        files = set(orch.discover_files(mode))
        assert "engine/calendar.py" in files
        assert "engine/data/calendars.json" in files


# ── Regression tests from cross-model review ─────────────────────────────


def test_simulator_calendar_sessions_only_skips_closed_entries_and_rolls_closed_exits():
    fri = _utc_epoch(2026, 1, 23)
    sat = _utc_epoch(2026, 1, 24)
    sun = _utc_epoch(2026, 1, 25)
    mon_hol = _utc_epoch(2026, 1, 26)  # NSE Republic Day holiday
    tue = _utc_epoch(2026, 1, 27)

    stats = {
        ep: {
            "NSE:A": {"close": 100.0, "avg_txn": 1e9},
            "NSE:B": {"close": 100.0, "avg_txn": 1e9},
            "NSE:C": {"close": 100.0, "avg_txn": 1e9},
        }
        for ep in [fri, sat, sun, mon_hol, tue]
    }
    # NSE:A enters on closed Saturday, NSE:B enters on closed Republic Day,
    # NSE:C enters on open Friday with exit scheduled on closed Republic Day (rolls to Tue).
    df_orders = pl.DataFrame([
        {"instrument": "NSE:A", "entry_epoch": sat, "exit_epoch": tue, "entry_price": 100.0, "exit_price": 105.0},
        {"instrument": "NSE:B", "entry_epoch": mon_hol, "exit_epoch": tue, "entry_price": 100.0, "exit_price": 105.0},
        {"instrument": "NSE:C", "entry_epoch": fri, "exit_epoch": mon_hol, "entry_price": 100.0, "exit_price": 104.0},
    ])
    sim_cfg = {"max_positions": 5, "max_positions_per_instrument": 1, "order_value": {"type": "fixed", "value": 100_000}}

    # Full span through Tuesday: only NSE:C trades, exiting on Tuesday (rolled from Monday holiday)
    ctx_tue = {
        "exchange": "NSE", "calendar_sessions_only": True,
        "start_margin": 1_000_000, "start_epoch": fri, "end_epoch": tue, "slippage_rate": 0.0,
    }
    _, _, _, _, trade_log = simulator.process(ctx_tue, df_orders, stats, {}, sim_cfg, "closed_orders")
    assert [t["instrument"] for t in trade_log] == ["NSE:C"]
    assert trade_log[0]["entry_epoch"] == fri
    assert trade_log[0]["exit_epoch"] == tue
    assert all(t["exit_epoch"] >= t["entry_epoch"] for t in trade_log)

    # Weekend end_epoch (Sunday): Saturday entry must NOT execute and force-close on preceding Friday
    ctx_sun = {**ctx_tue, "end_epoch": sun}
    _, _, _, _, sun_trades = simulator.process(ctx_sun, df_orders, stats, {}, sim_cfg, "weekend_end")
    assert [t["instrument"] for t in sun_trades] == ["NSE:C"]
    assert all(t["exit_epoch"] >= t["entry_epoch"] for t in sun_trades)


def test_bhavcopy_clock_shift_honored_in_simulator_utils_and_scanner():
    # Trade dates on NSE: Mon Jan 12 (open), Thu Jan 15 (Maharashtra Elections holiday), Fri Jan 16 (open).
    # Bhavcopy stores each session 1 day earlier (-86400s): Jan 11, Jan 14, Jan 15.
    mon_bhav = _utc_epoch(2026, 1, 11)   # trade date 2026-01-12 (open)
    thu_hol_bhav = _utc_epoch(2026, 1, 14)  # trade date 2026-01-15 (holiday)
    fri_bhav = _utc_epoch(2026, 1, 15)   # trade date 2026-01-16 (open)

    expected = B.calendar_sessions("NSE", mon_bhav, fri_bhav, provider="bhavcopy")
    assert mon_bhav in expected and fri_bhav in expected and thu_hol_bhav not in expected

    df = pl.DataFrame([
        {"date_epoch": mon_bhav, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
         "average_price": 100.0, "volume": 1000.0, "symbol": "TCS", "instrument": "NSE:TCS", "exchange": "NSE"},
        {"date_epoch": fri_bhav, "open": 105.0, "high": 106.0, "low": 104.0, "close": 105.0,
         "average_price": 105.0, "volume": 1000.0, "symbol": "TCS", "instrument": "NSE:TCS", "exchange": "NSE"},
    ])
    stats = utils.create_epoch_wise_instrument_stats(df, exchange="NSE", provider="bhavcopy")
    assert sorted(stats.keys()) == expected
    filled = scanner.fill_missing_dates(df, calendar_only=True, provider="bhavcopy")
    assert filled["date_epoch"].to_list() == expected

    # Simulator with bhavcopy + calendar_sessions_only drops Jan 14 (Jan 15 holiday) and keeps Jan 11 & Jan 15
    stats_with_hol = {**stats, thu_hol_bhav: {"NSE:TCS": {"close": 999.0, "avg_txn": 1e9}}}
    ctx = {
        "exchange": "NSE", "data_provider": "bhavcopy", "calendar_sessions_only": True,
        "start_margin": 1_000_000, "start_epoch": mon_bhav, "end_epoch": fri_bhav, "slippage_rate": 0.0,
    }
    day_log, _, _, _, _ = simulator.process(
        ctx, pl.DataFrame(), stats_with_hol, {},
        {"max_positions": 5, "max_positions_per_instrument": 1}, "bhav_sim",
    )
    assert [d["log_date_epoch"] for d in day_log] == expected


def test_mixed_date_sql_filter_per_date_half_days_rvol_and_sparse_bar_minute_cap():
    cfg = {
        "start_date": "2025-11-26",
        "end_date": "2025-11-28",
        "min_volume": 1_000_000,
        "min_price": 50,
        "min_range_pct": 0.01,
        "or_window": 15,
        "max_entry_bar": 120,
        "exchange": "NYSE",
        "filter_session_hours": True,
    }
    for sql in (
        ISQL.build_orb_signal_sql(cfg),
        ISQL.build_vwap_mr_signal_sql(cfg),
        ISQL.build_rvol_atr_sql(["AAPL"], "2025-11-26", "2025-11-28", exchange="NYSE", filter_session_hours=True),
    ):
        assert "NOT IN ('2025-11-27')" in sql
        assert "WHEN '2025-11-28' THEN" in sql
        assert "< 780" in sql
        assert "< 960" in sql

    # Sparse Black Friday bars: bar_num 4 is at 13:20 (bar_minute=800 >= 780) and must be excluded
    sparse_rows = [
        {"symbol": "AAPL", "trade_date": "2025-11-28", "entry_bar": 2, "entry_price": 100.0,
         "or_high": 99.0, "or_low": 98.0, "or_range": 1.0, "signal_strength": 0.05, "bench_ret": 0.0,
         "bar_num": 2, "bar_minute": 580, "bar_open": 100.0, "bar_high": 100.0, "bar_low": 100.0, "bar_close": 100.0},
        {"symbol": "AAPL", "trade_date": "2025-11-28", "entry_bar": 2, "entry_price": 100.0,
         "or_high": 99.0, "or_low": 98.0, "or_range": 1.0, "signal_strength": 0.05, "bench_ret": 0.0,
         "bar_num": 3, "bar_minute": 770, "bar_open": 103.0, "bar_high": 103.0, "bar_low": 103.0, "bar_close": 103.0},
        {"symbol": "AAPL", "trade_date": "2025-11-28", "entry_bar": 2, "entry_price": 100.0,
         "or_high": 99.0, "or_low": 98.0, "or_range": 1.0, "signal_strength": 0.05, "bench_ret": 0.0,
         "bar_num": 4, "bar_minute": 800, "bar_open": 150.0, "bar_high": 150.0, "bar_low": 150.0, "bar_close": 150.0},
    ]
    res = ISIM.simulate_intraday_v2(
        sparse_rows,
        {"initial_capital": 500_000, "max_positions": 5, "order_value": 50_000, "exchange": "NYSE",
         "target_pct": 1.0, "stop_pct": 0.9, "max_hold_bars": 400, "eod_buffer_bars": 0},
    )
    assert res["trade_count"] == 1
    assert res["trade_log"][0]["exit_price"] == 103.0


def test_square_off_resolver_consistency_lse_charges_and_pipeline_rvol_filter(tmp_path, monkeypatch):
    nyse = C.get_calendar("NYSE")
    # NYSE Black Friday: square_off_at, square_off_epoch, square_off_minute, and _date_to_epoch all agree on 12:55 EST
    assert nyse.square_off_minute("2025-11-28") == 12 * 60 + 55
    assert nyse.square_off_epoch("2025-11-28") == _utc_epoch(2025, 11, 28, 17, 55)
    assert ISIM._date_to_epoch("2025-11-28", exchange="NYSE", event="square_off") == _utc_epoch(2025, 11, 28, 17, 55)

    # LSE intraday charges use LSE round-trip schedule (600.0 on 100,000), not NSE (~82.41)
    assert CH.intraday_round_trip_charges("LSE", 100_000) == 600.0
    assert ISIM._get_charges_fn("LSE")(100_000) == 600.0
    assert IBP._intraday_charges_fn("LSE")(100_000) == 600.0

    # Pipeline passes filter_session_hours to RVOL query, applies LSE charges, and uses session open/square_off epochs
    import yaml
    cfg_path = tmp_path / "lse_orb.yaml"
    cfg_path.write_text(yaml.safe_dump({
        "static": {
            "strategy_name": "orb", "start_date": "2026-01-01", "end_date": "2026-01-31",
            "initial_capital": 500_000, "exchange": "LSE", "chunk_months": 12,
        },
        "scanner": {"min_volume": 100_000, "min_price": 50, "min_range_pct": 0.01, "filter_session_hours": [True]},
        "entry": {"or_window": 15, "max_entry_bar": 120},
        "exit": {"target_pct": 1.0, "stop_pct": 0.9, "max_hold_bars": 60},
        "simulation": {"max_positions": 5, "order_value": 100_000, "eod_buffer_bars": 0},
    }))
    rows = (
        make_signal_matrix_from_bars("HSBA.L", "2026-01-15", 16, 100.0, make_bars(16, [100.0, 102.0]))
        + make_signal_matrix_from_bars("HSBA.L", "2026-01-16", 16, 100.0, make_bars(16, [100.0, 101.0]))
    )
    mock_client = MagicMock()
    mock_client.query.side_effect = [rows, []]
    monkeypatch.setattr(IP, "CetaResearch", lambda: mock_client)
    sweep = IP.run_intraday_pipeline(str(cfg_path))
    rvol_sql = mock_client.query.call_args_list[1].args[0]
    assert ">= 480" in rvol_sql and "< 990" in rvol_sql
    trades = sweep.configs[0][1].to_dict()["trades"]
    assert len(trades) == 2
    assert trades[0]["charges"] == 600.0
    assert trades[0]["entry_epoch"] == _utc_epoch(2026, 1, 15, 8, 0)
    assert trades[0]["exit_epoch"] == _utc_epoch(2026, 1, 15, 16, 25)


def test_intraday_breakout_rejects_non_nse_blocks_late_muhurat_entries_and_handles_special_t_plus_1(tmp_path, monkeypatch):
    import yaml
    # Non-NSE rejected before fetching NSE daily data
    bad_cfg = tmp_path / "lse_breakout.yaml"
    bad_cfg.write_text(yaml.safe_dump({
        "static": {"start_date": "2026-01-01", "end_date": "2026-01-31", "exchange": "LSE"},
    }))
    with pytest.raises(ValueError, match="NSE"):
        IBP.run_intraday_breakout_pipeline(str(bad_cfg))

    # Late breakouts after square-off (15:21 on 2026-11-08) and at close (14:45 on 2025-10-21) are rejected
    cfg = {"target_pct": 5.0, "stop_pct": 5.0, "max_entry_bar": 120, "max_positions": 1}
    late_2026 = pl.DataFrame([
        {"symbol": "TCS.NS", "bar_minute": 860, "open": 100.0, "high": 100.0, "low": 99.0, "close": 100.0, "volume": 10},
        {"symbol": "TCS.NS", "bar_minute": 921, "open": 100.0, "high": 105.0, "low": 100.0, "close": 104.0, "volume": 10},
    ])
    t_2026, _ = IBP.simulate_intraday_day(
        late_2026, ["NSE:TCS"], {"NSE:TCS": 101.0}, cfg, margin=100_000, trade_date="2026-11-08", exchange="NSE"
    )
    assert t_2026 == []

    at_close_2025 = pl.DataFrame([
        {"symbol": "TCS.NS", "bar_minute": 825, "open": 100.0, "high": 100.0, "low": 99.0, "close": 100.0, "volume": 10},
        {"symbol": "TCS.NS", "bar_minute": 885, "open": 100.0, "high": 105.0, "low": 100.0, "close": 104.0, "volume": 10},
    ])
    t_2025, _ = IBP.simulate_intraday_day(
        at_close_2025, ["NSE:TCS"], {"NSE:TCS": 101.0}, cfg, margin=100_000, trade_date="2025-10-21", exchange="NSE"
    )
    assert t_2025 == []

    # T+1 resolves directly from calendar: Fri 2026-01-30 -> Sun 2026-02-01 (Budget) even without Feb 1 daily row
    df_no_feb1 = pl.DataFrame([
        {"date_epoch": _utc_epoch(2026, 1, 30), "instrument": "NSE:TCS"},
        {"date_epoch": _utc_epoch(2026, 2, 2), "instrument": "NSE:TCS"},
    ])
    assert IBP._next_trading_day(df_no_feb1, _utc_epoch(2026, 1, 30), ["NSE:TCS"], exchange="NSE") == "2026-02-01"

    # Holiday daily rows are dropped before compute_daily_signals (no double-execution of Jan 27)
    daily_with_hol = pl.DataFrame([
        {"date_epoch": _utc_epoch(2026, 1, 22), "instrument": "NSE:TCS", "open": 98.0, "high": 100.0, "low": 97.0,
         "close": 99.0, "volume": 1e7, "turnover": 1e9},
        {"date_epoch": _utc_epoch(2026, 1, 23), "instrument": "NSE:TCS", "open": 99.0, "high": 102.0, "low": 99.0,
         "close": 101.0, "volume": 1e7, "turnover": 1e9},
        {"date_epoch": _utc_epoch(2026, 1, 26), "instrument": "NSE:TCS", "open": 101.0, "high": 104.0, "low": 101.0,
         "close": 103.0, "volume": 1e7, "turnover": 1e9},  # Republic Day holiday
    ])
    sigs = IBP.compute_daily_signals(
        daily_with_hol, ["NSE:TCS"], _utc_epoch(2026, 1, 22), _utc_epoch(2026, 1, 26),
        n_day_high=2, n_day_ma=2, regime_sma_period=2, regime_entry_threshold=0.0, regime_exit_threshold=0.0,
        exchange="NSE",
    )
    assert _utc_epoch(2026, 1, 26) not in sigs
    assert _utc_epoch(2026, 1, 23) in sigs


def test_simulator_resumed_snapshot_rekeys_rolled_closed_exit():
    from engine.order_key import OrderKey

    fri = _utc_epoch(2026, 1, 23)
    mon_hol = _utc_epoch(2026, 1, 26)  # NSE Republic Day holiday
    tue = _utc_epoch(2026, 1, 27)
    wed = _utc_epoch(2026, 1, 28)

    pos = {
        "instrument": "NSE:TCS",
        "entry_epoch": fri,
        "exit_epoch": mon_hol,
        "entry_price": 100.0,
        "exit_price": 112.0,
        "quantity": 1000,
        "last_close_price": 105.0,
        "entry_charges": 0.0,
        "entry_slippage": 0.0,
        "entry_config_ids": "1",
        "exit_reason": "natural",
        "exit_at_close": False,
    }
    resumed_snapshot = {
        "margin_available": 900_000.0,
        "current_position_value": 105_000.0,
        "simulation_date": fri,
        "current_positions_count": 1,
        "max_account_value": 1_005_000.0,
        "current_positions": {"NSE:TCS": {OrderKey.from_order(pos): pos}},
    }
    stats = {
        ep: {"NSE:TCS": {"close": 105.0 if ep < wed else 90.0, "avg_txn": 1e9}}
        for ep in [fri, mon_hol, tue, wed]
    }
    ctx = {
        "exchange": "NSE", "calendar_sessions_only": True,
        "start_margin": 1_000_000, "start_epoch": fri, "end_epoch": wed, "slippage_rate": 0.0,
    }
    _, _, snapshot, _, trade_log = simulator.process(
        ctx, pl.DataFrame(), stats, resumed_snapshot,
        {"max_positions": 5, "max_positions_per_instrument": 1}, "resumed_roll",
    )
    assert len(trade_log) == 1
    assert trade_log[0]["exit_reason"] == "natural"
    assert trade_log[0]["exit_epoch"] == tue
    assert trade_log[0]["exit_price"] == 112.0
    assert snapshot["current_positions"] == {}


def test_intraday_breakout_month_rollover_and_end_date_cutoff(tmp_path, monkeypatch):
    import yaml

    # Daily bars: Jan 5-23, 2026 (prior 30d turnover window) + Jan 28-30, 2026 (signal on Fri Jan 30)
    daily_rows = []
    for day_offset in range(5, 24):
        ep = _utc_epoch(2026, 1, day_offset)
        daily_rows.append({
            "instrument": "NSE:TCS", "date_epoch": ep,
            "open": 95.0, "high": 98.0, "low": 94.0, "close": 96.0, "volume": 1e7, "turnover": 1e9,
        })
    for d, (o, h, c) in [(28, (96.0, 99.0, 98.0)), (29, (98.0, 101.0, 100.0)), (30, (100.0, 102.0, 101.5))]:
        daily_rows.append({
            "instrument": "NSE:TCS", "date_epoch": _utc_epoch(2026, 1, d),
            "open": o, "high": h, "low": o - 1.0, "close": c, "volume": 1e7, "turnover": 1e9,
        })
    df_daily = pl.DataFrame(daily_rows)
    feb1_bars = pl.DataFrame([
        {"symbol": "TCS.NS", "bar_minute": 555, "open": 101.0, "high": 103.0, "low": 101.0, "close": 102.5, "volume": 100},
        {"symbol": "TCS.NS", "bar_minute": 920, "open": 102.5, "high": 104.0, "low": 102.0, "close": 103.0, "volume": 100},
    ])

    fetched_ranges = []
    monkeypatch.setattr(IBP, "CetaResearch", lambda: MagicMock())
    monkeypatch.setattr(IBP, "fetch_daily_data", lambda *a, **kw: df_daily)

    def fake_batch(client, signals, m_start, m_end, exchange="NSE"):
        fetched_ranges.append((m_start, m_end))
        return {"2026-02-01": feb1_bars}

    monkeypatch.setattr(IBP, "fetch_minute_bars_batch", fake_batch)

    base_yaml = {
        "universe": {"top_n": [10], "min_avg_turnover": [100]},
        "daily_signal": {
            "n_day_high": [2], "n_day_ma": [2],
            "internal_regime_sma_period": [2], "internal_regime_threshold": [0.0], "internal_regime_exit_threshold": [0.0],
        },
        "intraday_entry": {"max_entry_bar": [120]},
        "intraday_exit": {"target_pct": [10.0], "stop_pct": [10.0]},
        "simulation": {"max_positions": [1]},
    }

    # Case 1: end_date="2026-01-30" must NOT fetch or execute Feb 1 past end_date
    cfg_cut = tmp_path / "cut.yaml"
    cfg_cut.write_text(yaml.safe_dump({
        "static": {"start_date": "2026-01-28", "end_date": "2026-01-30", "initial_capital": 1_000_000, "exchange": "NSE"},
        **base_yaml,
    }))
    fetched_ranges.clear()
    sweep_cut = IBP.run_intraday_breakout_pipeline(str(cfg_cut))
    assert all(m_end <= "2026-01-30" for _, m_end in fetched_ranges)
    assert all(t["exit_epoch"] <= _utc_epoch(2026, 1, 30) for t in sweep_cut.configs[0][1].trades)
    assert all(ep <= _utc_epoch(2026, 1, 30) for ep, _ in sweep_cut.configs[0][1].equity_curve)

    # Case 2: end_date="2026-02-05" rolls Jan 30 signal into Feb 1 Union Budget special session
    cfg_roll = tmp_path / "roll.yaml"
    cfg_roll.write_text(yaml.safe_dump({
        "static": {"start_date": "2026-01-28", "end_date": "2026-02-05", "initial_capital": 1_000_000, "exchange": "NSE"},
        **base_yaml,
    }))
    fetched_ranges.clear()
    sweep_roll = IBP.run_intraday_breakout_pipeline(str(cfg_roll))
    assert any(m_end >= "2026-02-01" for _, m_end in fetched_ranges)
    assert any(t["entry_epoch"] == _utc_epoch(2026, 2, 1) for t in sweep_roll.configs[0][1].trades)


