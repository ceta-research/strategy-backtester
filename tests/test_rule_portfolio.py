"""A rule's account, worked by hand: fills, costs, cash, lots and what caused each leg.

The stub profile charges 1% of a leg's notional and slips 0.5%, so 1,000 of stock costs 1,015 to buy
and brings 985 when sold.
"""

from dataclasses import asdict

import pytest

from engine.execution import Fill, execution_profile
from engine.rule_decision import Decision
from engine.rule_portfolio import simulate
from tests.rule_bars import epoch

DAYS = [epoch(f"2025-01-0{d}") for d in (6, 7, 8, 9)]
DATES = ["2025-01-06", "2025-01-07", "2025-01-08", "2025-01-09"]


class Profile:
    name = ""

    def fill(self, exchange, side, price, quantity):
        assert exchange == "NSE" and side in ("BUY_SIDE", "SELL_SIDE")
        return Fill(quantity, quantity, price, quantity * price * 0.01, quantity * price * 0.005)


def hold(nodes=("root",), **weights):
    return Decision(weights=weights, nodes={s: nodes for s in weights}, reached=nodes)


def run(decisions, prices, execution="close", capital=10_000, profile=None):
    """prices: {symbol: one (open, close), one number for both, or None, per day}."""
    table = {at: {} for at in DAYS}
    for symbol, days in prices.items():
        for at, bar in zip(DAYS, days):
            if bar is not None:
                table[at][symbol] = bar if isinstance(bar, tuple) else (bar, bar)
    decided = [(DAYS[i], d) for i, d in decisions]
    return simulate(decided, table, DAYS, exchange="NSE", execution=execution, capital=capital, profile=profile or Profile())


def leg(day, *nodes):
    return {"rebalance_date": DATES[day], "nodes": list(nodes)}


def test_a_hand_worked_account_at_the_close():
    """Day 0 wants 50 A and 100 B, 10,150 with costs, so both shrink by 10,000/10,150 to 49 and 98 (9,947).
    Day 2 is worth 53 + 5,880 + 3,920 = 9,853, a quarter of which is 20 A at 120. The last day marks them at
    9,942, and selling them costs 39."""
    account = run([(0, hold(A=0.5, B=0.5)), (2, hold(A=0.25))],
                  {"A": [100, 110, 120, 130], "B": [50, 50, 40, 40]})
    assert [at for at, _ in account.curve] == DAYS
    assert [v for _, v in account.curve] == [pytest.approx(v) for v in (9853.0, 10343.0, 9742.0, 9942.0 - 39)]
    assert account.cash[-1] == account.curve[-1][1]
    rows = [(t["symbol"], t["entry_epoch"], t["exit_epoch"], t["entry_price"], t["exit_price"], t["quantity"],
             t["exit_reason"]) for t in account.trades]
    assert rows == [("A", DAYS[0], DAYS[2], 100, 120, 29, "rebalance"),
                    ("B", DAYS[0], DAYS[2], 50, 40, 98, "rebalance"),
                    ("A", DAYS[0], DAYS[3], 100, 130, 20, "end_of_sim")]
    assert [t["charges"] for t in account.trades] == [pytest.approx(v) for v in (29 + 34.8, 49 + 39.2, 20 + 26)]
    assert [t["slippage"] for t in account.trades] == [pytest.approx(v) for v in (14.5 + 17.4, 24.5 + 19.6, 10 + 13)]


def test_net_trade_results_add_up_to_the_accounts_change():
    account = run([(0, hold(A=0.5, B=0.5)), (1, hold(A=0.9)), (2, hold(A=0.3, B=0.6))],
                  {"A": [100, 110, 95, 130], "B": [50, 47, 40, 44]})
    net = sum((t["exit_price"] - t["entry_price"]) * t["quantity"] - t["charges"] - t["slippage"] for t in account.trades)
    assert "end_of_sim" in {t["exit_reason"] for t in account.trades}
    assert account.curve[-1][1] == pytest.approx(10_000 + net)


def test_the_next_open_fills_there_and_a_decision_on_the_last_session_does_not():
    prices = {"A": [(1, 100), (50, 60), (70, 80), (90, 95)]}
    account = run([(0, hold(A=0.5)), (3, hold(A=0.1))], prices, execution="next_open")
    # Day 1 opens at 50: half of 10,000 is 100 shares for 5,075. The final sale of 9,500 costs 142.5.
    assert [v for _, v in account.curve] == [
        pytest.approx(v) for v in (10_000, 4925 + 6000, 4925 + 8000, 4925 + 9500 - 142.5)]
    assert [(t["entry_epoch"], t["entry_price"], t["quantity"], t["exit_price"]) for t in account.trades] == [
        (DAYS[1], 50, 100, 95)]
    assert account.trades[0]["rule"] == {"entry": leg(0, "root"), "exit": None}


def test_the_open_values_the_portfolio_it_sizes():
    prices = {"A": [(100, 100), (100, 100), (200, 100), (100, 100)], "B": [(10, 10)] * 4}
    account = run([(0, hold(A=0.5)), (1, hold(A=0.5, B=0.1))], prices, execution="next_open")
    # 50 A for 5,075 leaves 4,925. Day 2 opens with 4,925 + 10,000: half is 37 A, a tenth is 149 B.
    sold, *_ = account.trades
    assert (sold["quantity"], sold["exit_price"]) == (13, 200)
    assert [t["quantity"] for t in account.trades if t["symbol"] == "B"] == [149]


def test_sales_close_the_oldest_lot_first_and_split_its_costs():
    account = run([(0, hold(("one",), A=0.1)), (1, hold(("two",), A=0.3)), (2, hold(("three",), A=0.1))],
                  {"A": [100, 100, 100, 100]})
    # 10 bought on day 0 for 1,015. Day 1: 9,985 x 0.3 is 29 shares, so 19 more. Day 2: 9,956.5 x 0.1 is 9.
    first, second, last = account.trades
    assert [(t["quantity"], t["entry_epoch"]) for t in account.trades] == [(10, DAYS[0]), (10, DAYS[1]), (9, DAYS[1])]
    assert first["charges"] == pytest.approx(10 + 10) and second["charges"] == pytest.approx(10 + 10)
    assert last["charges"] == pytest.approx(9 + 9)
    assert first["rule"] == {"entry": leg(0, "one"), "exit": leg(2, "three")}
    assert second["rule"] == {"entry": leg(1, "two"), "exit": leg(2, "three")}
    assert last["rule"] == {"entry": leg(1, "two"), "exit": None}


def test_a_full_switch_pays_for_the_buy_with_the_sale():
    """Day 0 buys 98 A for 9,947. Day 1 sells them for 9,653, and the 9,706 in hand buys 95 of the 98 B wanted."""
    account = run([(0, hold(A=1.0)), (1, hold(B=1.0))], {"A": [100] * 4, "B": [100] * 4})
    assert [(t["symbol"], t["quantity"], t["exit_epoch"]) for t in account.trades] == [
        ("A", 98, DAYS[1]), ("B", 95, DAYS[3])]
    assert account.cash[1] == pytest.approx(9706 - 9642.5)


def test_a_rebalance_already_on_target_trades_nothing():
    account = run([(0, hold(A=0.5)), (1, hold(A=0.5038))], {"A": [100] * 4})  # 4,925 + 5,000 = 9,925: 50 shares
    assert [t["quantity"] for t in account.trades] == [50]


def test_an_undecided_rebalance_keeps_the_holdings():
    account = run([(0, hold(A=0.5)), (1, None)], {"A": [100] * 4})
    assert [(t["quantity"], t["exit_reason"]) for t in account.trades] == [(50, "end_of_sim")]


def test_an_all_cash_rule_stays_flat():
    account = run([(0, hold())], {})
    assert account.trades == [] and [v for _, v in account.curve] == [10_000] * 4


def test_no_sessions_give_an_empty_account():
    account = simulate([], {}, [], exchange="NSE", execution="close", capital=10_000, profile=Profile())
    assert (account.curve, account.cash, account.trades) == ([], [], [])


# --- cash ----------------------------------------------------------------------------------------

def test_buys_shrink_together_until_cash_covers_their_costs():
    account = run([(0, hold(A=0.4, B=0.6))], {"A": [10] * 4, "B": [10] * 4})
    a, b = (next(t for t in account.trades if t["symbol"] == s)["quantity"] for s in "AB")
    assert (a, b) == (394, 591)
    assert 0 <= 10_000 - (a + b) * 10 * 1.015 < 25


@pytest.mark.parametrize("name", ["delivery_v1", "stress_v1", ""])
@pytest.mark.parametrize("capital", [10_000, 137.0, 99.0])
def test_cash_never_goes_below_zero_on_the_real_fees(name, capital):
    weights = {"A": 0.35, "B": 0.33, "C": 0.32}
    prices = {"A": [33.35, 31, 36, 30], "B": [7.77, 9, 7, 8], "C": [101.5, 99, 120, 80]}
    account = run([(i, hold(**weights)) for i in range(4)], prices, capital=capital, profile=execution_profile(name))
    assert min(account.cash) >= 0
    assert len(account.cash) == 4


def test_a_named_profile_fills_and_costs_what_it_says():
    """stress_v1 fills half a buy, and 15 bps of slippage is a cost beside the reference price, never inside it."""
    profile = execution_profile("stress_v1")
    account = run([(0, hold(A=0.5))], {"A": [100, 100, 100, 110]}, profile=profile)
    buy, sell = profile.fill("NSE", "BUY_SIDE", 100, 50), profile.fill("NSE", "SELL_SIDE", 110, 25)
    only, = account.trades
    assert (only["quantity"], only["entry_price"], only["exit_price"]) == (25, 100, 110)
    assert only["charges"] == pytest.approx(buy.charges + sell.charges)
    assert only["slippage"] == pytest.approx(25 * 100 * 0.0015 + 25 * 110 * 0.0015)
    assert account.cash[0] == pytest.approx(10_000 - 2500 - buy.charges - 3.75)
    assert only["fills"] == {"entry": asdict(buy), "exit": asdict(sell)}


def test_trades_that_share_an_order_repeat_its_fill():
    profile = execution_profile("delivery_v1")
    first, second = run([(0, hold(A=0.5)), (1, hold(A=0.2))], {"A": [100] * 4}, profile=profile).trades
    assert first["quantity"] + second["quantity"] == first["fills"]["entry"]["quantity"] == 50
    assert first["fills"]["entry"] == second["fills"]["entry"]
    assert first["fills"]["exit"]["quantity"] == first["quantity"]


def test_a_weight_that_is_a_whole_number_of_shares_buys_them_all():
    assert 0.29 * 100 < 29  # in floats
    account = run([(0, hold(A=0.29))], {"A": [1] * 4}, capital=100)
    assert account.trades[0]["quantity"] == 29


def test_a_share_that_costs_more_than_the_target_is_not_bought():
    account = run([(0, hold(A=0.5))], {"A": [5001, 5001, 5001, 5001]})
    assert account.trades == []


# --- missing prices ------------------------------------------------------------------------------

def test_a_buy_with_no_price_at_the_fill_is_dropped():
    prices = {"A": [(10, 10), None, (10, 10), (10, 10)], "B": [(10, 10)] * 4}
    account = run([(0, hold(A=0.5, B=0.5))], prices, execution="next_open")
    assert [(t["symbol"], t["quantity"]) for t in account.trades] == [("B", 500)]


def test_a_holding_with_no_price_is_not_added_to():
    account = run([(0, hold(A=0.2)), (1, hold(A=0.8))], {"A": [100, None, 100, 100]})
    assert [(t["quantity"], t["entry_epoch"]) for t in account.trades] == [(20, DAYS[0])]


@pytest.mark.parametrize("gap", [None, (None, 90), (0, 90)])
def test_a_sale_with_no_price_waits_for_the_next_session(gap):
    prices = {"A": [(100, 100), (100, 100), gap, (80, 85)]}
    account = run([(0, hold(("up",), A=0.5)), (1, hold(("up",)))], prices, execution="next_open")
    assert [(t["exit_epoch"], t["exit_price"], t["exit_reason"]) for t in account.trades] == [(DAYS[3], 80, "rebalance")]
    assert account.trades[0]["rule"]["exit"] == leg(1, "up")


def test_a_waiting_sale_outlives_an_undecided_rebalance_and_keeps_its_cause():
    account = run([(0, hold(("up",), A=0.5)), (1, hold(("up",))), (2, None)], {"A": [100, None, None, 80]})
    assert [(t["exit_epoch"], t["exit_price"], t["exit_reason"]) for t in account.trades] == [(DAYS[3], 80, "rebalance")]
    assert account.trades[0]["rule"]["exit"] == leg(1, "up")


def test_a_later_rebalance_replaces_a_waiting_sale():
    prices = {"A": [100, None, 100, 100], "B": [10] * 4}
    account = run([(0, hold(A=0.5)), (1, hold(B=0.1)), (2, hold(A=0.505))], prices)
    assert [t["exit_reason"] for t in account.trades if t["symbol"] == "A"] == ["end_of_sim"]


def test_a_missing_bar_is_valued_at_the_last_close():
    account = run([(0, hold(A=0.5))], {"A": [100, 120, None, None]})
    assert [v for _, v in account.curve] == [pytest.approx(v) for v in (9925, 10_925, 10_925, 10_925 - 90)]
    assert account.trades[0]["exit_price"] == 120


# --- why a leg happened --------------------------------------------------------------------------

def test_a_sale_names_the_nodes_that_held_it_and_were_reached_again():
    held = Decision({"A": 0.4}, {"A": ("trend", "top")}, ("trend", "top"))
    dropped = Decision({"B": 0.4}, {"B": ("trend", "top")}, ("trend", "top"))
    flipped = Decision({"G": 0.4}, {"G": ("trend", "safe", "gold")}, ("trend", "safe", "gold"))
    prices = {s: [100] * 4 for s in "ABG"}
    account = run([(0, held), (1, dropped), (2, flipped)], prices)
    a, b, g = account.trades
    assert a["rule"] == {"entry": leg(0, "trend", "top"), "exit": leg(1, "trend", "top")}
    assert b["rule"] == {"entry": leg(1, "trend", "top"), "exit": leg(2, "trend")}
    assert g["rule"] == {"entry": leg(2, "trend", "safe", "gold"), "exit": None}


def test_a_weight_too_small_for_one_share_is_a_full_sale():
    held = Decision({"A": 0.4}, {"A": ("trend", "top")}, ("trend", "top"))
    sliver = Decision({"A": 0.001}, {"A": ("trend", "safe")}, ("trend", "safe"))
    account = run([(0, held), (1, sliver)], {"A": [100] * 4})
    assert [t["rule"]["exit"] for t in account.trades] == [leg(1, "trend")]


def test_the_nodes_that_last_held_a_symbol_survive_an_undecided_rebalance():
    held = Decision({"A": 0.4}, {"A": ("trend", "top")}, ("trend", "top"))
    flat = Decision({}, {}, ("trend", "cash"))
    account = run([(0, held), (1, None), (2, flat)], {"A": [100] * 4})
    assert account.trades[0]["rule"]["exit"] == leg(2, "trend")
