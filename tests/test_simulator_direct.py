"""Direct state-machine tests for engine/simulator.py::process().

Pre-Phase-7 the simulator was exercised only via test_pipeline.py
and test_simulator_end_epoch.py. This file fills the gap with focused
assertions over:

  - Full single-trade cycle (entry → MTM → exit → margin accounting)
  - Multi-position margin accounting (3 concurrent orders)
  - exit_before_entry flag: capital recycling within the same day
  - Snapshot resume: state carried across chunks

Covers audit P7.6a.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import polars as pl

from engine.simulator import process
from engine.constants import SECONDS_IN_ONE_DAY


def _context(start, end, margin=1_000_000):
    return {
        "start_epoch": start,
        "end_epoch": end,
        "start_margin": margin,
        "slippage_rate": 0.0,  # turn off for clean assertions
    }


def _sim_config(max_positions=5, exit_before_entry=False):
    return {
        "max_positions": max_positions,
        "max_positions_per_instrument": 1,
        "exit_before_entry": exit_before_entry,
        "order_value": {"type": "fixed", "value": 100_000},
    }


def _stats(epochs, instrument_closes):
    """Build epoch_wise_instrument_stats where each epoch has a
    {instrument: {close, avg_txn}} dict built from instrument_closes.

    instrument_closes: dict {instrument_name: close_price}.
    """
    return {
        e: {
            inst: {"close": close, "avg_txn": 1_000_000_000}
            for inst, close in instrument_closes.items()
        }
        for e in epochs
    }


class TestFullSingleTradeCycle(unittest.TestCase):
    """Entry → MTM → exit → margin accounting must balance to zero
    drift (ignoring explicit charges/slippage we've set to zero)."""

    def test_single_trade_end_to_end(self):
        start = 1577836800
        end = start + 10 * SECONDS_IN_ONE_DAY
        entry_epoch = start + 2 * SECONDS_IN_ONE_DAY
        exit_epoch = start + 5 * SECONDS_IN_ONE_DAY

        df_orders = pl.DataFrame([{
            "instrument": "NSE:A",
            "entry_epoch": entry_epoch,
            "exit_epoch": exit_epoch,
            "entry_price": 100.0,
            "exit_price": 110.0,
        }])
        mtm = [start + d * SECONDS_IN_ONE_DAY for d in range(11)]
        stats = _stats(mtm, {"NSE:A": 105.0})

        day_log, order_ids, snapshot, _, trade_log = process(
            _context(start, end), df_orders, stats, {},
            _sim_config(), "single_cycle",
        )

        # Exactly one trade closed.
        self.assertEqual(len(trade_log), 1)
        t = trade_log[0]
        self.assertEqual(t["entry_epoch"], entry_epoch)
        self.assertEqual(t["exit_epoch"], exit_epoch)
        self.assertEqual(t["exit_price"], 110.0)

        # No open positions at end.
        self.assertEqual(snapshot["current_positions_count"], 0)
        self.assertEqual(snapshot["current_positions"], {})

        # With slippage=0 and charge-on-both-sides, profit = qty*(exit-entry) - charges.
        # qty = int(100_000 / 100) = 1000; gross PnL = 1000 * 10 = 10_000.
        # Margin_available at end ≈ 1_000_000 + 10_000 - (buy+sell NSE delivery charges).
        # Delivery charges on 100k and 110k notional are small (~1-2k total).
        # We assert margin increased (profit preserved) and within a sane band.
        self.assertGreater(snapshot["margin_available"], 1_000_000 + 10_000 - 3000)
        self.assertLess(snapshot["margin_available"], 1_000_000 + 10_000)


class TestMultiPositionAccounting(unittest.TestCase):
    """Three concurrent entries with mixed win/loss outcomes — verify
    current_positions_count tracks correctly and margin debit/credit
    is consistent."""

    def test_three_concurrent_positions(self):
        start = 1577836800
        end = start + 20 * SECONDS_IN_ONE_DAY

        # All three enter on day 2; exit on different days.
        df_orders = pl.DataFrame([
            {"instrument": "NSE:A", "entry_epoch": start + 2 * SECONDS_IN_ONE_DAY,
             "exit_epoch": start + 8 * SECONDS_IN_ONE_DAY,
             "entry_price": 100.0, "exit_price": 110.0},
            {"instrument": "NSE:B", "entry_epoch": start + 2 * SECONDS_IN_ONE_DAY,
             "exit_epoch": start + 6 * SECONDS_IN_ONE_DAY,
             "entry_price": 200.0, "exit_price": 180.0},
            {"instrument": "NSE:C", "entry_epoch": start + 2 * SECONDS_IN_ONE_DAY,
             "exit_epoch": start + 10 * SECONDS_IN_ONE_DAY,
             "entry_price": 50.0, "exit_price": 55.0},
        ])
        mtm = [start + d * SECONDS_IN_ONE_DAY for d in range(21)]
        stats = _stats(mtm, {"NSE:A": 105, "NSE:B": 190, "NSE:C": 52})

        day_log, order_ids, snapshot, day_positions, trade_log = process(
            _context(start, end), df_orders, stats, {},
            _sim_config(max_positions=5), "multi",
        )

        # All 3 trades closed.
        self.assertEqual(len(trade_log), 3)
        # Each instrument in trade_log exactly once.
        instruments = sorted(t["instrument"] for t in trade_log)
        self.assertEqual(instruments, ["NSE:A", "NSE:B", "NSE:C"])

        # No residual positions.
        self.assertEqual(snapshot["current_positions_count"], 0)


class TestExitBeforeEntryFlag(unittest.TestCase):
    """exit_before_entry=True frees capital from day-T exits BEFORE
    day-T entries are placed. Contrast: default entries-first mode
    sizes new orders on pre-exit margin."""

    def test_exit_before_entry_frees_slot_for_new_entry(self):
        """Setup: max_positions=1. Day 5 has both an exit (of trade 1) and
        an entry (for trade 2). With entries-first, the slot is still
        occupied on day 5 at entry time → trade 2 might be blocked.
        With exit_before_entry=True, trade 1 exits, slot frees, trade 2
        enters same day.

        With no order_value in sim_cfg an order is sized at
        account / max_positions, the whole account here, so a large
        start_margin and a max_order_value cap leave headroom for charges.
        """
        start = 1577836800
        end = start + 15 * SECONDS_IN_ONE_DAY
        exit_day = start + 5 * SECONDS_IN_ONE_DAY

        df_orders = pl.DataFrame([
            {"instrument": "NSE:A", "entry_epoch": start + 1 * SECONDS_IN_ONE_DAY,
             "exit_epoch": exit_day,
             "entry_price": 100.0, "exit_price": 105.0},
            {"instrument": "NSE:B", "entry_epoch": exit_day,
             "exit_epoch": start + 10 * SECONDS_IN_ONE_DAY,
             "entry_price": 200.0, "exit_price": 220.0},
        ])
        mtm = [start + d * SECONDS_IN_ONE_DAY for d in range(16)]
        stats = _stats(mtm, {"NSE:A": 102, "NSE:B": 210})

        # Cap max_order_value so the whole-account order leaves headroom.
        sim_cfg = {
            "max_positions": 1,
            "max_positions_per_instrument": 1,
            "exit_before_entry": True,
            "max_order_value": {"type": "fixed", "value": 100_000},
        }

        day_log, _, snapshot, _, trade_log = process(
            _context(start, end, margin=10_000_000),
            df_orders, stats, {}, sim_cfg, "exit_first",
        )
        self.assertEqual(len(trade_log), 2,
                         f"exit_before_entry=True should allow both trades; "
                         f"got {len(trade_log)}")

    def test_same_day_exit_frees_margin_for_a_percentage_of_margin_entry(self):
        """A takes 40% of the 1M margin. On day 5 A exits as B enters at 40% of available
        margin: about 400k once A's sale settles first, about 240k (40% of the ~600k left)
        when entries go first."""
        start = 1577836800
        end = start + 15 * SECONDS_IN_ONE_DAY
        exit_day = start + 5 * SECONDS_IN_ONE_DAY
        df_orders = pl.DataFrame([
            {"instrument": "NSE:A", "entry_epoch": start + SECONDS_IN_ONE_DAY,
             "exit_epoch": exit_day, "entry_price": 100.0, "exit_price": 100.0},
            {"instrument": "NSE:B", "entry_epoch": exit_day,
             "exit_epoch": start + 10 * SECONDS_IN_ONE_DAY,
             "entry_price": 100.0, "exit_price": 100.0},
        ])
        stats = _stats([start + d * SECONDS_IN_ONE_DAY for d in range(16)],
                       {"NSE:A": 100, "NSE:B": 100})
        qty = {}
        for exits_first in (True, False):
            sim_cfg = {
                "max_positions": 2,
                "max_positions_per_instrument": 1,
                "exit_before_entry": exits_first,
                "order_value": {"type": "percentage_of_available_margin", "value": 40},
            }
            *_, trade_log = process(_context(start, end), df_orders, stats, {}, sim_cfg, "margin")
            qty[exits_first] = {t["instrument"]: t["quantity"] for t in trade_log}["NSE:B"]
        self.assertTrue(3990 <= qty[True] <= 4000, qty)
        self.assertTrue(2390 <= qty[False] <= 2400, qty)

    def test_a_same_day_order_closes_that_day_in_either_order(self):
        """A enters and exits on day 2 at 90; B enters on day 3 into the one slot. Exits first used
        to settle day 2's exits before A's entry added its own, so A held the slot to the end."""
        start = 1577836800
        end = start + 9 * SECONDS_IN_ONE_DAY
        day = lambda d: start + d * SECONDS_IN_ONE_DAY
        df_orders = pl.DataFrame([
            {"instrument": "NSE:A", "entry_epoch": day(2), "exit_epoch": day(2),
             "entry_price": 100.0, "exit_price": 90.0},
            {"instrument": "NSE:B", "entry_epoch": day(3), "exit_epoch": day(6),
             "entry_price": 50.0, "exit_price": 55.0},
        ])
        stats = _stats([day(d) for d in range(10)], {"NSE:A": 109, "NSE:B": 52})
        for exits_first in (True, False):
            *_, snapshot, _, trade_log = process(_context(start, end), df_orders, stats, {},
                                                 _sim_config(max_positions=1, exit_before_entry=exits_first), "same_day")
            trades = {t["instrument"]: t for t in trade_log}
            self.assertEqual((trades["NSE:A"]["exit_epoch"], trades["NSE:A"]["exit_price"]), (day(2), 90.0), exits_first)
            self.assertNotEqual(trades["NSE:A"]["exit_reason"], "end_of_sim", exits_first)
            self.assertEqual(trades["NSE:B"]["exit_epoch"], day(6), exits_first)
            self.assertEqual(snapshot["current_positions_count"], 0)

    def test_close_exit_under_exit_before_entry_does_not_free_slot_or_cash_at_open(self):
        """A close-filled exit (exit_at_close=True) on day j can't free its slot or cash
        for a morning entry on day j, even under exit_before_entry=True. Both slot and cash
        are free by day j+1."""
        start = 1577836800
        day = lambda d: start + d * SECONDS_IN_ONE_DAY
        end = day(12)

        df_orders = pl.DataFrame([
            {"instrument": "NSE:A", "entry_epoch": day(1), "exit_epoch": day(5),
             "entry_price": 100.0, "exit_price": 110.0, "exit_at_close": True},
            {"instrument": "NSE:B", "entry_epoch": day(5), "exit_epoch": day(8),
             "entry_price": 100.0, "exit_price": 120.0, "exit_at_close": False},
            {"instrument": "NSE:C", "entry_epoch": day(6), "exit_epoch": day(9),
             "entry_price": 100.0, "exit_price": 105.0, "exit_at_close": False},
        ])
        stats = _stats([day(d) for d in range(13)], {"NSE:A": 105.0, "NSE:B": 110.0, "NSE:C": 102.0})
        sim_cfg = {
            "max_positions": 1,
            "max_positions_per_instrument": 1,
            "exit_before_entry": True,
            "order_value": {"type": "fixed", "value": 100_000},
        }
        *_, snapshot, _, trade_log = process(
            _context(start, end, margin=120_000), df_orders, stats, {}, sim_cfg, "close_exit_slot"
        )
        self.assertEqual([t["instrument"] for t in trade_log], ["NSE:A", "NSE:C"])
        self.assertEqual(trade_log[0]["exit_epoch"], day(5))
        self.assertEqual(trade_log[0]["exit_price"], 110.0)
        self.assertEqual(trade_log[1]["entry_epoch"], day(6))
        self.assertEqual(snapshot["current_positions_count"], 0)

    def test_open_exit_under_exit_before_entry_still_frees_slot_and_cash_at_open(self):
        """Both explicit exit_at_close=False and an omitted column still settle before
        same-day entries when exit_before_entry=True."""
        start = 1577836800
        day = lambda d: start + d * SECONDS_IN_ONE_DAY
        end = day(12)
        stats = _stats([day(d) for d in range(13)], {"NSE:A": 105.0, "NSE:B": 110.0})
        sim_cfg = {
            "max_positions": 1,
            "max_positions_per_instrument": 1,
            "exit_before_entry": True,
            "order_value": {"type": "fixed", "value": 100_000},
        }
        for include_flag in (False, True):
            rows = [
                {"instrument": "NSE:A", "entry_epoch": day(1), "exit_epoch": day(5),
                 "entry_price": 100.0, "exit_price": 110.0},
                {"instrument": "NSE:B", "entry_epoch": day(5), "exit_epoch": day(8),
                 "entry_price": 100.0, "exit_price": 120.0},
            ]
            if include_flag:
                for r in rows:
                    r["exit_at_close"] = False
            *_, trade_log = process(
                _context(start, end, margin=120_000), pl.DataFrame(rows), stats, {}, sim_cfg, "open_exit"
            )
            self.assertEqual([t["instrument"] for t in trade_log], ["NSE:A", "NSE:B"], include_flag)

    def test_mixed_open_and_close_exits_same_day_under_exit_before_entry(self):
        """With max_positions=2, X exits at open (frees 1 slot + cash) while Y exits at close
        (keeps slot 2 + capital until after entries). Candidate C fits in X's slot and is sized
        without Y's close proceeds; candidate D is rejected."""
        start = 1577836800
        day = lambda d: start + d * SECONDS_IN_ONE_DAY
        end = day(12)

        df_orders = pl.DataFrame([
            {"instrument": "NSE:X", "entry_epoch": day(1), "exit_epoch": day(5),
             "entry_price": 100.0, "exit_price": 100.0, "exit_at_close": False},
            {"instrument": "NSE:Y", "entry_epoch": day(1), "exit_epoch": day(5),
             "entry_price": 100.0, "exit_price": 200.0, "exit_at_close": True},
            {"instrument": "NSE:C", "entry_epoch": day(5), "exit_epoch": day(9),
             "entry_price": 100.0, "exit_price": 105.0, "exit_at_close": False},
            {"instrument": "NSE:D", "entry_epoch": day(5), "exit_epoch": day(9),
             "entry_price": 100.0, "exit_price": 105.0, "exit_at_close": False},
        ])
        stats = _stats([day(d) for d in range(13)],
                       {"NSE:X": 100.0, "NSE:Y": 100.0, "NSE:C": 100.0, "NSE:D": 100.0})
        sim_cfg = {
            "max_positions": 2,
            "max_positions_per_instrument": 1,
            "exit_before_entry": True,
            "order_value": {"type": "percentage_of_available_margin", "value": 40},
        }
        # Start with 1M. Day 1: X takes 400k (4000 qty), Y takes 400k (4000 qty), ~200k cash left.
        # Day 5 open: X exits (+400k -> ~600k cash), Y stays open (does NOT add +800k yet).
        # C sizes at 40% of ~600k (~240k -> ~2400 qty), NOT 40% of ~1.4M (~5600 qty).
        # D is blocked because max_positions=2 is full (Y + C).
        *_, snapshot, _, trade_log = process(
            _context(start, end, margin=1_000_000), df_orders, stats, {}, sim_cfg, "mixed"
        )
        by_inst = {t["instrument"]: t for t in trade_log}
        self.assertEqual(set(by_inst.keys()), {"NSE:X", "NSE:Y", "NSE:C"})
        self.assertTrue(2350 <= by_inst["NSE:C"]["quantity"] <= 2450, by_inst["NSE:C"])
        self.assertEqual(by_inst["NSE:Y"]["exit_epoch"], day(5))
        self.assertEqual(by_inst["NSE:Y"]["exit_price"], 200.0)
        self.assertEqual(snapshot["current_positions_count"], 0)

    def test_close_exit_blocks_same_instrument_reentry_at_same_day_open(self):
        """With max_positions=2 and max_positions_per_instrument=1, A exiting at day j close
        blocks A from re-entering at day j morning open."""
        start = 1577836800
        day = lambda d: start + d * SECONDS_IN_ONE_DAY
        end = day(12)

        df_orders = pl.DataFrame([
            {"instrument": "NSE:A", "entry_epoch": day(1), "exit_epoch": day(5),
             "entry_price": 100.0, "exit_price": 110.0, "exit_at_close": True},
            {"instrument": "NSE:A", "entry_epoch": day(5), "exit_epoch": day(9),
             "entry_price": 105.0, "exit_price": 115.0, "exit_at_close": False},
        ])
        stats = _stats([day(d) for d in range(13)], {"NSE:A": 105.0})
        *_, trade_log = process(
            _context(start, end, margin=1_000_000), df_orders, stats, {},
            _sim_config(max_positions=2, exit_before_entry=True), "same_inst"
        )
        self.assertEqual(len(trade_log), 1)
        self.assertEqual((trade_log[0]["entry_epoch"], trade_log[0]["exit_epoch"]), (day(1), day(5)))

    def test_snapshot_resume_preserves_exit_at_close_flag(self):
        """A resumed snapshot carrying an open position with exit_at_close=True still holds its
        slot during same-day morning entries under exit_before_entry=True."""
        start = 1577836800
        day = lambda d: start + d * SECONDS_IN_ONE_DAY
        mid = day(4)
        end = day(10)

        # Capture the in-flight position snapshot on day 3 (before day 5's close exit).
        chunk1_orders = pl.DataFrame([
            {"instrument": "NSE:A", "entry_epoch": day(1), "exit_epoch": day(5),
             "entry_price": 100.0, "exit_price": 110.0, "exit_at_close": True},
        ])
        stats = _stats([day(d) for d in range(11)], {"NSE:A": 105.0, "NSE:B": 100.0})
        _, _, _, day_positions, _ = process(
            _context(start, day(6), margin=1_000_000), chunk1_orders, stats, {},
            _sim_config(max_positions=1, exit_before_entry=True), "capture"
        )
        carried = day_positions[day(3)]
        pos_a = next(iter(carried["NSE:A"].values()))
        self.assertTrue(pos_a["exit_at_close"])

        resumed_snapshot = {
            "margin_available": 900_000.0,
            "current_position_value": pos_a["quantity"] * pos_a["last_close_price"],
            "simulation_date": mid,
            "current_positions_count": 1,
            "max_account_value": 1_000_000.0,
            "current_positions": carried,
        }
        chunk2_orders = pl.DataFrame([
            {"instrument": "NSE:B", "entry_epoch": day(5), "exit_epoch": day(8),
             "entry_price": 100.0, "exit_price": 115.0, "exit_at_close": False},
        ])
        *_, snap_end, _, trade_log = process(
            _context(mid, end, margin=1_000_000), chunk2_orders, stats, resumed_snapshot,
            _sim_config(max_positions=1, exit_before_entry=True), "resumed"
        )
        self.assertEqual([t["instrument"] for t in trade_log], ["NSE:A"])
        self.assertEqual(trade_log[0]["exit_epoch"], day(5))
        self.assertEqual(snap_end["current_positions_count"], 0)


class TestSnapshotResume(unittest.TestCase):
    """A simulation split into two calls must carry state across the
    boundary. Chunk-end policy is `close_at_mtm` (P0 #6): any
    still-open position at chunk end is force-closed at MTM, so the
    resume behavior is:

      - Trade fully inside chunk 1: snap_mid carries zero open
        positions; chunk 2 has nothing to do. Final state matches
        a single-shot run of the same window.
      - Trade straddling the boundary: chunk 1 force-closes it at
        mid's MTM close; chunk 2 sees an empty state.
    """

    def test_chunk_with_fully_contained_trade(self):
        start = 1577836800
        mid = start + 10 * SECONDS_IN_ONE_DAY
        end = start + 20 * SECONDS_IN_ONE_DAY
        # Trade opens day 3, exits day 7 — fully inside chunk 1.
        entry_epoch = start + 3 * SECONDS_IN_ONE_DAY
        exit_epoch = start + 7 * SECONDS_IN_ONE_DAY

        df_orders = pl.DataFrame([{
            "instrument": "NSE:X",
            "entry_epoch": entry_epoch,
            "exit_epoch": exit_epoch,
            "entry_price": 100.0,
            "exit_price": 120.0,
        }])
        full_mtm = [start + d * SECONDS_IN_ONE_DAY for d in range(21)]
        stats = _stats(full_mtm, {"NSE:X": 110})

        # Chunk 1: start → mid. Trade closes at its planned exit.
        _, _, snap_mid, _, trades_chunk1 = process(
            _context(start, mid), df_orders, stats, {},
            _sim_config(), "chunk1",
        )
        self.assertEqual(len(trades_chunk1), 1)
        self.assertEqual(trades_chunk1[0]["exit_price"], 120.0)
        # No open positions carried into chunk 2.
        self.assertEqual(snap_mid["current_positions_count"], 0)

        # Chunk 2: mid → end, resume from snap_mid. Nothing to process;
        # state is preserved.
        _, _, snap_end, _, trades_chunk2 = process(
            _context(mid, end), df_orders, stats, snap_mid,
            _sim_config(), "chunk2",
        )
        self.assertEqual(len(trades_chunk2), 0)
        # Margin carried forward unchanged across chunk 2.
        self.assertAlmostEqual(snap_end["margin_available"],
                               snap_mid["margin_available"], places=2)

    def test_chunk_boundary_forces_open_position_close(self):
        """An open position at chunk end is force-closed at MTM per
        `close_at_mtm` policy (P0 #6). The trade appears in chunk 1's
        trade_log with exit_reason='end_of_sim'; chunk 2 has nothing."""
        start = 1577836800
        mid = start + 10 * SECONDS_IN_ONE_DAY
        end = start + 20 * SECONDS_IN_ONE_DAY
        entry_epoch = start + 3 * SECONDS_IN_ONE_DAY
        exit_epoch = start + 15 * SECONDS_IN_ONE_DAY  # past mid

        df_orders = pl.DataFrame([{
            "instrument": "NSE:X",
            "entry_epoch": entry_epoch,
            "exit_epoch": exit_epoch,
            "entry_price": 100.0,
            "exit_price": 120.0,
        }])
        full_mtm = [start + d * SECONDS_IN_ONE_DAY for d in range(21)]
        stats = _stats(full_mtm, {"NSE:X": 110})

        _, _, snap_mid, _, trades_chunk1 = process(
            _context(start, mid), df_orders, stats, {},
            _sim_config(), "chunk1",
        )
        # Chunk 1 force-closed the position at MTM (110, the stats close).
        self.assertEqual(len(trades_chunk1), 1)
        self.assertEqual(trades_chunk1[0]["exit_price"], 110.0)
        self.assertEqual(trades_chunk1[0].get("exit_reason"), "end_of_sim")


if __name__ == "__main__":
    unittest.main()
