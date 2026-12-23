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
from dataclasses import asdict

import polars as pl

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine.config_loader import (
    combinations,
    load_config,
    row_values,
    sections,
    sweep_sizes,
    get_scanner_config_iterator,
    get_entry_config_iterator,
    get_exit_config_iterator,
    get_simulation_config_iterator,
)
from engine.data_provider import (CRDataProvider, BhavcopyDataProvider, NseChartingDataProvider,
                                  NseChartingRepairedProvider)
from engine import simulator
from engine.benchmark import Benchmark
from engine.execution import DEFAULT_SLIPPAGE_RATE, execution_profile
from engine.ranking import sort_orders
from engine.utils import create_epoch_wise_instrument_stats, create_config_df_loc_lookup
from lib import provenance
from lib.backtest_result import BacktestResult, SweepResult

import engine.signals  # noqa: F401 — registers all signal generators
from engine.signals.base import DataFetchError, get_signal_generator, sanitize_orders, validate_orders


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


def _no_result(sweep, reason):
    """Return the sweep with no configs, saying why."""
    print(f"No result: {reason}. Aborting.")
    sweep.no_result_reason = reason
    return sweep


@provenance.finishes_run
def run_pipeline(config_path, data_provider=None):
    """Run the full backtesting pipeline.

    Args:
        config_path: path to YAML config file
        data_provider: optional data provider instance (defaults to CRDataProvider)

    Returns:
        SweepResult with BacktestResult per config
    """
    pipeline_start = time.time()
    print(f"Loading config: {config_path}")
    config = load_config(config_path)
    static = config["static_config"]

    strategy_type = static.get("strategy_type", "eod_technical")
    signal_gen = get_signal_generator(strategy_type)
    print(f"Strategy: {strategy_type}")

    sizes, total_configs = sweep_sizes(config), combinations(config)
    print(f"Config combinations: {sizes['scanner']} scanner x {sizes['entry']} entry x "
          f"{sizes['exit']} exit x {sizes['simulation']} sim = {total_configs} total")

    start_margin = static["start_margin"]

    # Join unique exchanges with "+" so multi-exchange sweeps are tagged
    # correctly in SweepResult (e.g. "NSE+JPX").
    exchange_set = set()
    for scanner_cfg in get_scanner_config_iterator(config):
        for inst in scanner_cfg["instruments"]:
            exchange_set.add(inst["exchange"])
    if not exchange_set:
        exchange = "UNKNOWN"
    elif len(exchange_set) == 1:
        exchange = next(iter(exchange_set))
    else:
        exchange = "+".join(sorted(exchange_set))

    sweep = SweepResult(strategy_type, "PORTFOLIO", exchange, start_margin,
                        description=f"EOD {strategy_type} sweep")

    context = build_context(config)
    if context["execution_profile"]:
        profile = execution_profile(context["execution_profile"])
        sweep.meta["execution_profile"] = asdict(profile)
        sweep.meta["slippage_bps"] = profile.slippage_rate * 10_000

    # Fetch data
    print("\n--- Fetching Data ---")
    provider_type = static.get("data_provider", "cr")  # a provider passed in is the one this names
    if data_provider is None:
        if provider_type == "bhavcopy":
            data_provider = BhavcopyDataProvider()
        elif provider_type == "nse_charting":
            data_provider = NseChartingDataProvider()
        elif provider_type == "nse_charting_repaired":
            data_provider = NseChartingRepairedProvider()
        else:
            provider_type = "cr"
            data_provider = CRDataProvider(
                format="parquet",
                timeout=static.get("cr_api_timeout", 600),
                memory_mb=static.get("cr_api_memory_mb", 16384),
                threads=static.get("cr_api_threads", 6),
                disk_mb=static.get("cr_api_disk_mb", 40960),
                spike_threshold=static.get("price_oscillation_spike", 2.0),
                mild_threshold=static.get("price_oscillation_mild", 1.3),
                min_mild_count=static.get("price_oscillation_min_count", 5),
            )

    sweep.provenance = provenance.Run(sections(config), type(data_provider).__name__)

    # Extract exchanges from scanner config
    exchanges = set()
    for scanner_cfg in get_scanner_config_iterator(config):
        for inst in scanner_cfg["instruments"]:
            exchanges.add(inst["exchange"])

    # Collect symbols if specified
    all_symbols = set()
    has_symbol_filter = False
    for scanner_cfg in get_scanner_config_iterator(config):
        for inst in scanner_cfg["instruments"]:
            if inst["symbols"]:
                has_symbol_filter = True
                all_symbols.update(inst["symbols"])

    try:
        df_tick_data = data_provider.fetch_ohlcv(
            exchanges=list(exchanges),
            symbols=list(all_symbols) if has_symbol_filter else None,
            start_epoch=static["start_epoch"],
            end_epoch=static["end_epoch"],
            prefetch_days=static["prefetch_days"],
        )
    except DataFetchError as e:
        return _no_result(sweep, str(e))

    if df_tick_data.is_empty():
        return _no_result(sweep, "no price data for the config's instruments and dates")

    # Signal generation (strategy-specific scanner + order gen)
    try:
        df_orders = signal_gen.generate_orders(context, df_tick_data)
    except DataFetchError as e:
        return _no_result(sweep, str(e))

    if not df_orders.is_empty():
        validate_orders(df_orders, strategy_type)

    if df_orders.is_empty():
        return _no_result(sweep, "the strategy generated no orders for this data and config")

    # Sanitize orders: remove zero-price entries only (no return cap - matches ATO_Simulator)
    df_orders = sanitize_orders(df_orders, max_return_mult=999.0)

    if df_orders.is_empty():
        return _no_result(sweep, "every order had a zero or missing price")

    benchmark = Benchmark.fetch(static["benchmark"], provider_type, data_provider, df_tick_data, exchanges,
                                static["start_epoch"], static["end_epoch"])

    # Build epoch-wise instrument stats (used by simulator + ranking)
    print("\n--- Building Instrument Stats ---")
    stats_start = time.time()
    epoch_wise_instrument_stats = create_epoch_wise_instrument_stats(df_tick_data)
    print(f"  Stats built: {round(time.time() - stats_start, 2)}s")

    # Build config ID lookup for 3-way intersection
    scanner_idx_map, entry_idx_map, exit_idx_map = create_config_df_loc_lookup(df_orders)

    # Simulate each config combination sequentially
    print(f"\n--- Simulation ({total_configs} configs) ---")
    config_num = 0

    for scanner_cfg in get_scanner_config_iterator(config):
        for entry_cfg in get_entry_config_iterator(config):
            for exit_cfg in get_exit_config_iterator(config):
                for sim_cfg in get_simulation_config_iterator(config):
                    config_num += 1
                    config_id = (
                        f"{scanner_cfg['id']}_{entry_cfg['id']}_{exit_cfg['id']}_{sim_cfg['id']}"
                    )

                    # 3-way config ID intersection
                    scanner_set = scanner_idx_map.get(scanner_cfg["id"], set())
                    entry_set = entry_idx_map.get(entry_cfg["id"], set())
                    exit_set = exit_idx_map.get(exit_cfg["id"], set())
                    order_indices = scanner_set & entry_set & exit_set

                    df_config_orders = df_orders[sorted(order_indices)]

                    # Rank/sort orders
                    if len(df_config_orders) > 0:
                        df_config_orders = sort_orders(
                            df_config_orders, sim_cfg, df_tick_data, epoch_wise_instrument_stats
                        )

                    # Run simulator
                    sim_start = time.time()
                    day_wise_log, config_order_ids, snapshot, day_wise_positions, trade_log = simulator.process(
                        context, df_config_orders, epoch_wise_instrument_stats,
                        {}, sim_cfg, config_id
                    )
                    sim_elapsed = round(time.time() - sim_start, 2)

                    # Build BacktestResult
                    params = {"config_id": config_id}
                    br = BacktestResult(strategy_type, params, "PORTFOLIO", exchange, start_margin,
                                        slippage_bps=sweep.meta["slippage_bps"])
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
                        points = [e for e, _ in br.equity_curve]
                        values, meta = benchmark.read(points, start_margin)
                        sweep.meta["benchmark"] = {**meta, "risk_free_rate": br.strategy["risk_free_rate"]}
                        if values is not None:
                            br.set_benchmark_values(points, values)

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

    elapsed = round(time.time() - pipeline_start, 2)
    print(f"\n--- Pipeline Complete: {elapsed}s ---")
    if sweep.configs:
        best_params, best_result = sweep._sorted("calmar_ratio")[0]
        bs = best_result.to_dict()["summary"]
        print(f"  Best config: {best_params.get('config_id', best_params)}")
        print(f"  CAGR: {(bs.get('cagr') or 0) * 100:.2f}%")
        print(f"  Max Drawdown: {(bs.get('max_drawdown') or 0) * 100:.2f}%")
        print(f"  Calmar: {bs.get('calmar_ratio', 'N/A')}")

    return sweep
