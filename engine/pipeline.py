"""Pipeline orchestrator: config -> data -> signals -> rank -> simulate -> metrics.

Replaces ATO_Simulator's driver.py + simulator.py + simulate_step_loader.py.
Dispatches to pluggable signal generators based on strategy_type in config.

Multi-exchange limitation: the pipeline does not perform currency conversion.
When a config specifies multiple exchanges (e.g. NSE + LSE), all equity
values are summed as-is in the local currency of each exchange. Results are
meaningful only when all exchanges share a currency (e.g. NSE + BSE, both INR)
or when the user interprets results as "portfolio in mixed local currencies."
"""

import sys
import os
import time
from functools import cache

import polars as pl

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.config_loader import (
    combinations,
    load_config,
    row_values,
    scanner_exchanges,
    sections,
    static_profile,
    sweep_sizes,
    get_scanner_config_iterator,
    get_entry_config_iterator,
    get_exit_config_iterator,
    get_simulation_config_iterator,
)
from engine.constants import SECONDS_IN_ONE_DAY
from engine.data_provider import CRDataProvider, resolve_provider
from engine import run_checks, simulator, walk_forward
from engine.benchmark import Benchmark
from engine.errors import DataFetchError
from engine.execution import DEFAULT_SLIPPAGE_RATE
from engine.ranking import sort_orders
from engine.scanner import fetch_matches_scanner, filter_instruments
from engine.utils import config_masks, create_epoch_wise_instrument_stats
from lib import provenance
from lib.backtest_result import BacktestResult, SweepResult

import engine.signals  # noqa: F401 — registers all signal generators
from engine.signals.base import empty_orders, get_signal_generator, sanitize_orders, validate_orders


def build_context(config):
    """What a generator and the simulator get: the loaded config plus ATO_Simulator's context keys."""
    static = config["static_config"]
    return {
        **config,
        "start_margin": static["start_margin"],
        "start_epoch": static["start_epoch"],
        "end_epoch": static["end_epoch"],
        "prefetch_days": static["prefetch_days"],
        "total_exit_configs": sweep_sizes(config)["exit"],
        "slippage_rate": static.get("slippage_rate", DEFAULT_SLIPPAGE_RATE),
        "execution_profile": static.get("execution_profile", ""),
        "multiprocessing_workers": static.get("multiprocessing_workers", 4),
        "anomalous_drop_threshold_pct": static.get("anomalous_drop_threshold_pct", 20),
    }


@provenance.finishes_run
def run_pipeline(config_path, data_provider=None):
    """Run the full backtesting pipeline.

    Args:
        config_path: path to YAML config file
        data_provider: optional data provider instance (defaults to CRDataProvider)

    Returns:
        SweepResult with one BacktestResult per config or walk-forward holdout
    """
    pipeline_start = time.time()
    print(f"Loading config: {config_path}")
    config = load_config(config_path)
    static = config["static_config"]

    strategy_type = static.get("strategy_type", "eod_technical")
    print(f"Strategy: {strategy_type}")

    sizes, total_configs = sweep_sizes(config), combinations(config)
    print(f"Config combinations: {sizes['scanner']} scanner x {sizes['entry']} entry x "
          f"{sizes['exit']} exit x {sizes['simulation']} sim = {total_configs} total")

    # Join unique exchanges with "+" so multi-exchange sweeps are tagged
    # correctly in SweepResult (e.g. "NSE+JPX").
    scanner = config["scanner_config_input"]
    exchange_set = scanner_exchanges(scanner)
    instruments = [inst for group in scanner["instruments"] for inst in group]
    symbols = {s for inst in instruments for s in inst["symbols"] or ()}
    # A single unrestricted scanner needs the whole exchange, including for the session count.
    fetch_symbols = sorted(symbols) if all(inst["symbols"] for inst in instruments) else None
    if not exchange_set:
        exchange = "UNKNOWN"
    elif len(exchange_set) == 1:
        exchange = next(iter(exchange_set))
    else:
        exchange = "+".join(sorted(exchange_set))

    def new_sweep():
        result = SweepResult(strategy_type, "PORTFOLIO", exchange, static["start_margin"],
                             description=f"EOD {strategy_type} sweep")
        result.record_profile(static_profile(static))
        return result

    sweep = new_sweep()

    # Fetch data
    print("\n--- Fetching Data ---")
    provider_type, data_provider = resolve_provider(static, data_provider)

    sweep.provenance = provenance.Run(sections(config), type(data_provider).__name__)

    exchanges = list(exchange_set)
    rolling = "walk_forward" in config
    # This filter checks later closes. Defer it until the bars end at the window boundary.
    filter_bars = getattr(data_provider, "filter_oscillations", None) if rolling else None
    df_tick_data = data_provider.fetch_ohlcv(
        exchanges=exchanges,
        symbols=fetch_symbols,
        **({"by_venue": True} if isinstance(data_provider, CRDataProvider) and
           exchange_set & (CRDataProvider.US_EXCHANGES - {"US"}) else {}),
        start_epoch=static["start_epoch"],
        end_epoch=static["end_epoch"],
        prefetch_days=static["prefetch_days"],
        **({"drop_bad_bars": False} if filter_bars else {}),
    )
    if not df_tick_data.is_empty():
        start = static["start_epoch"] - static["prefetch_days"] * SECONDS_IN_ONE_DAY
        df_tick_data = run_checks.keep_sessions(df_tick_data, provider_type, data_provider, fetch_symbols, start,
                                                static["end_epoch"], centered=not rolling)
    if df_tick_data.is_empty():
        return sweep.stop("no price data for the config's instruments and dates")

    run_checks.check_prices(df_tick_data, provider_type, exchanges, symbols, static["start_epoch"], static["end_epoch"])

    @cache
    def benchmark():
        return Benchmark.fetch(static["benchmark"], provider_type, data_provider, df_tick_data, exchanges,
                               static["start_epoch"], static["end_epoch"])

    if rolling:
        def evaluate(window, bars, *, test):
            if filter_bars:
                bars = filter_bars(bars)
            part = new_sweep()
            part.provenance = sweep.provenance
            return _run_window(window, bars, part, benchmark if test else None)

        sweep = walk_forward.run(config, df_tick_data, sweep, evaluate)
    else:
        sweep = _run_window(config, df_tick_data, sweep, benchmark)

    if not sweep.configs:
        return sweep

    elapsed = round(time.time() - pipeline_start, 2)
    print(f"\n--- Pipeline Complete: {elapsed}s ---")
    if not rolling:
        best_params, best_result = sweep._sorted("calmar_ratio")[0]
        bs = best_result.to_dict()["summary"]
        print(f"  Best config: {best_params.get('config_id', best_params)}")
        print(f"  CAGR: {(bs.get('cagr') or 0) * 100:.2f}%")
        print(f"  Max Drawdown: {(bs.get('max_drawdown') or 0) * 100:.2f}%")
        print(f"  Calmar: {bs.get('calmar_ratio', 'N/A')}")

    return sweep


def _run_window(config, df_tick_data, sweep, get_benchmark):
    """Generate orders and simulate one date range, starting each config in cash."""
    context = build_context(config)
    strategy_type = sweep.meta["strategy_name"]
    exchange = sweep.meta["exchange"]
    start_margin = context["start_margin"]
    total_configs = combinations(config)
    signal_gen = get_signal_generator(strategy_type)
    try:
        df_orders = signal_gen.generate_orders(context, df_tick_data)
    except DataFetchError as e:
        return sweep.stop(str(e), "DataFetchError")

    if df_orders.is_empty():
        if "walk_forward" not in config:
            return sweep.stop("the strategy generated no orders for this data and config")
        # A window with no signals stays in cash. Dropping it would bias the list of holdouts.
        df_orders = empty_orders()
    else:
        validate_orders(df_orders, strategy_type)
        df_orders = sanitize_orders(df_orders, max_return_mult=999.0)
        if df_orders.is_empty():
            return sweep.stop("every order had a zero or missing price")

    benchmark = get_benchmark() if get_benchmark else None

    # Build config ID lookup for 3-way intersection
    scanner_masks, entry_masks, exit_masks = config_masks(df_orders)

    # Simulate each config combination sequentially
    print(f"\n--- Simulation ({total_configs} configs) ---")
    config_num = 0

    # Stats also define the portfolio's valuation dates. Reuse them only for the same universe.
    previous_instruments = None
    for scanner_cfg in get_scanner_config_iterator(config):
        instruments = scanner_cfg["instruments"]
        if instruments != previous_instruments:
            scanner_bars = df_tick_data
            if not fetch_matches_scanner(config):
                scanner_bars = filter_instruments(df_tick_data, instruments)
                # A scanner with no bars stays in cash on the sweep's calendar.
                if scanner_bars.is_empty() or scanner_bars["date_epoch"].max() < context["start_epoch"]:
                    scanner_bars = df_tick_data
            epoch_wise_instrument_stats = create_epoch_wise_instrument_stats(scanner_bars)
            previous_instruments = instruments

        for entry_cfg in get_entry_config_iterator(config):
            for exit_cfg in get_exit_config_iterator(config):
                for sim_cfg in get_simulation_config_iterator(config):
                    config_num += 1
                    config_id = (
                        f"{scanner_cfg['id']}_{entry_cfg['id']}_{exit_cfg['id']}_{sim_cfg['id']}"
                    )

                    df_config_orders = df_orders.filter(
                        scanner_masks.get(scanner_cfg["id"], False),
                        entry_masks.get(entry_cfg["id"], False),
                        exit_masks.get(exit_cfg["id"], False),
                    )

                    # Rank/sort orders
                    if len(df_config_orders) > 0:
                        df_config_orders = sort_orders(
                            df_config_orders, sim_cfg, scanner_bars, epoch_wise_instrument_stats
                        )

                    # Run simulator
                    sim_start = time.time()
                    day_wise_log, config_order_ids, snapshot, day_wise_positions, trade_log = simulator.process(
                        context, df_config_orders, epoch_wise_instrument_stats,
                        {}, sim_cfg, config_id
                    )
                    provenance.warn("liquidity_cap_skipped", len(snapshot.get("missing_avg_txn_events", ())))
                    sim_elapsed = round(time.time() - sim_start, 2)

                    # Build BacktestResult
                    params = {"config_id": config_id}
                    br = BacktestResult(strategy_type, params, "PORTFOLIO", exchange, start_margin,
                                        slippage_bps=sweep.meta["slippage_bps"],
                                        risk_free_rate=config["static_config"]["risk_free_rate"])
                    if "execution_profile" in sweep.meta:
                        br.strategy["execution_profile"] = sweep.meta["execution_profile"]

                    # Anchor equity curve at simulation start so the first
                    # period return captures inception-to-first-MTM-day.
                    start_epoch = context["start_epoch"]
                    if day_wise_log and day_wise_log[0]["log_date_epoch"] > start_epoch:
                        br.add_equity_point(start_epoch, start_margin)

                    for day in day_wise_log:
                        br.add_equity_point(day["log_date_epoch"],
                                            day["invested_value"] + day["margin_available"])

                    if benchmark is not None and br.equity_curve:
                        benchmark.attach(sweep, br)

                    for t in trade_log:
                        total_charges = t.get("entry_charges", 0) + t.get("sell_charges", 0)
                        br.add_trade(t["entry_epoch"], t["exit_epoch"],
                                     t["entry_price"], t["exit_price"],
                                     t["quantity"], charges=total_charges,
                                     slippage=t.get("slippage", 0),
                                     symbol=t.get("instrument", ""),
                                     exit_reason=t.get("exit_reason", ""),
                                     fills=t.get("fills"))

                    values = row_values(scanner_cfg, entry_cfg, exit_cfg, sim_cfg)
                    sweep.add_config(params, br, provenance.json_copy(values))

                    s = br.to_dict().get("summary", {})
                    cagr_pct = (s.get("cagr") or 0) * 100
                    max_dd_pct = (s.get("max_drawdown") or 0) * 100
                    print(
                        f"  config {config_num}/{total_configs}: {config_id} | "
                        f"{len(df_config_orders)} orders, {len(day_wise_log)} days | "
                        f"CAGR={cagr_pct:.1f}% MaxDD={max_dd_pct:.1f}% | {sim_elapsed}s"
                    )

    return sweep
