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
from contextlib import closing
from functools import cache
from itertools import product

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
from engine import run_checks, walk_forward
from engine.sweep import simulate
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

    print(f"\n--- Simulation ({total_configs} configs) ---")
    groups = _ranked_groups(context, df_tick_data, df_orders)
    results = {}
    with closing(simulate(context, groups, total_configs)) as outcomes:
        for i, (config_id, combo, outcome) in enumerate(outcomes, 1):
            result = _build_result(sweep, context, config_id, outcome, benchmark)
            summary = result.to_dict()["summary"]
            print(f"  config {i}/{total_configs}: {config_id} | "
                  f"{outcome.orders} orders, {len(outcome.days)} days | "
                  f"CAGR={(summary.get('cagr') or 0) * 100:.1f}% "
                  f"MaxDD={(summary.get('max_drawdown') or 0) * 100:.1f}% | "
                  f"{round(outcome.end - outcome.start, 2)}s")
            results[tuple(c["id"] for c in combo)] = (combo, result)

    # Sweep order breaks ties in both the leaderboard and walk-forward selection.
    for key in sorted(results):
        combo, result = results[key]
        sweep.add_config(result.strategy["params"], result, provenance.json_copy(row_values(*combo)))
    return sweep


def _ranked_groups(context, bars, orders):
    """Reuse tick ranks within one universe and lookback, and sorted orders across sizing choices."""
    scanner_masks, entry_masks, exit_masks = config_masks(orders)
    by_window = _simulation_groups(context)
    for scanners in _scanner_groups(context):
        scanner_bars = bars
        if not fetch_matches_scanner(context):
            scanner_bars = filter_instruments(bars, scanners[0]["instruments"])
            # A scanner with no bars stays in cash on the sweep's calendar.
            if scanner_bars.is_empty() or scanner_bars["date_epoch"].max() < context["start_epoch"]:
                scanner_bars = bars
        stats = create_epoch_wise_instrument_stats(scanner_bars)
        for sorts in by_window.values():
            rank_cache = {}
            selections = product(scanners, get_entry_config_iterator(context), get_exit_config_iterator(context))
            for scanner, entry, exit_cfg in selections:
                selected = orders.filter(
                    scanner_masks.get(scanner["id"], False),
                    entry_masks.get(entry["id"], False),
                    exit_masks.get(exit_cfg["id"], False),
                )
                for sims in sorts.values():
                    ranked = selected
                    if not selected.is_empty():
                        ranked = sort_orders(selected, sims[0], scanner_bars, stats, rank_cache=rank_cache)
                    prefix = f"{scanner['id']}_{entry['id']}_{exit_cfg['id']}"
                    configs = [(f"{prefix}_{sim['id']}", (scanner, entry, exit_cfg, sim)) for sim in sims]
                    yield stats, ranked, configs


def _scanner_groups(context):
    """The same universe can recur with its symbols listed in another order."""
    groups = {}
    for scanner in get_scanner_config_iterator(context):
        universe = frozenset((inst["exchange"], frozenset(inst["symbols"] or ()))
                             for inst in scanner["instruments"])
        groups.setdefault(universe, []).append(scanner)
    # The last scanner supplies the sweep's benchmark coverage.
    return sorted(groups.values(), key=lambda group: group[-1]["id"])


def _simulation_groups(context):
    """Keep only one lookback's tick ranks in memory. Null placement affects the final sort only."""
    by_window = {}
    for sim in get_simulation_config_iterator(context):
        window = sim["order_ranking_window_days"]
        sorts = by_window.setdefault((type(window), window), {})
        key = (sim["order_sorting_type"], sim["default_sorting_type"], sim["ranking_nulls_last"])
        sorts.setdefault(key, []).append(sim)
    return by_window


def _build_result(sweep, context, config_id, outcome, benchmark):
    """Apply warnings and benchmark coverage in the parent, including for worker results."""
    provenance.warn("liquidity_cap_skipped", outcome.missing_liquidity)
    meta = sweep.meta
    start_margin = context["start_margin"]
    br = BacktestResult(meta["strategy_name"], {"config_id": config_id}, "PORTFOLIO", meta["exchange"],
                        start_margin, slippage_bps=meta["slippage_bps"])
    if "execution_profile" in meta:
        br.strategy["execution_profile"] = meta["execution_profile"]

    # Anchor the first return at inception even when the first mark comes later.
    start_epoch = context["start_epoch"]
    if outcome.days and outcome.days[0]["log_date_epoch"] > start_epoch:
        br.add_equity_point(start_epoch, start_margin)
    for day in outcome.days:
        br.add_equity_point(day["log_date_epoch"], day["invested_value"] + day["margin_available"])
    if benchmark is not None and br.equity_curve:
        benchmark.attach(sweep, br)

    for t in outcome.trades:
        total_charges = t.get("entry_charges", 0) + t.get("sell_charges", 0)
        br.add_trade(t["entry_epoch"], t["exit_epoch"], t["entry_price"], t["exit_price"],
                     t["quantity"], charges=total_charges, slippage=t.get("slippage", 0),
                     symbol=t.get("instrument", ""), exit_reason=t.get("exit_reason", ""), fills=t.get("fills"))
    return br
