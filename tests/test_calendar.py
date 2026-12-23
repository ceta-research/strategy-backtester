"""Tests for engine/calendar.py and shared-calendar integration across the engine."""

from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime, timezone
from unittest.mock import MagicMock

import polars as pl
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import benchmark as B  # noqa: E402
from engine import calendar as C  # noqa: E402
from engine import intraday_breakout_pipeline as IBP  # noqa: E402
from engine import intraday_simulator_v2 as ISIM  # noqa: E402
from engine import intraday_sql_builder as ISQL  # noqa: E402
from engine import scanner, simulator, utils  # noqa: E402
from engine.constants import SECONDS_IN_ONE_DAY as DAY  # noqa: E402
from engine.data_provider import _epoch_to_date_str  # noqa: E402
from engine.signals import base as signals_base  # noqa: E402
from lib.cloud_orchestrator import CloudOrchestrator  # noqa: E402
from tests.api_stub import parquet_bytes, stub_queries  # noqa: E402
from tests.test_intraday_simulator_v2 import make_bars, make_signal_matrix_from_bars  # noqa: E402


def _utc_epoch(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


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
    lambda d: d.update({"exchanges": []}),
    lambda d: d["exchanges"][0].update({"timezone": "Invalid/Timezone"}),
    lambda d: d["exchanges"][0].update({"holiday_set": "MISSING"}),
    lambda d: d["exchanges"][0].update({"regular_session": {"open": "15:30", "close": "09:15"}}),
    lambda d: d["holiday_sets"]["IN_EQUITIES"]["holidays"].append({"date": "2025-10-21", "name": "Clashes Special"}),
    lambda d: d["exchanges"].append({**d["exchanges"][0]}),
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
    assert "BETWEEN 570 AND 960" in sql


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
