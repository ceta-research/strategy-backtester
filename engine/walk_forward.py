"""Select on a rolling training sweep and run its winner on the next unseen sessions."""

import polars as pl

from engine.constants import SECONDS_IN_ONE_DAY as DAY


def _window(config, start, end, choice):
    window = {**config, "static_config": {**config["static_config"], "start_epoch": start, "end_epoch": end}}
    if choice is not None:
        for section, values in choice.items():
            window[f"{section}_config_input"] = {key: [value] for key, value in values.items()}
    return window


def _net_return(result):
    # Include first-session costs even for a one-bar window, which has no annualized metrics.
    return result.equity_curve[-1][1] / result.strategy["capital"] - 1


def run(config, bars, sweep, evaluate):
    """Keep the original grid and provenance on the run, and only the holdouts in its sweep rows."""
    static, spec = config["static_config"], config["walk_forward"]
    train, holdout = spec["train_bars"], spec["holdout_bars"]
    epoch = pl.col("date_epoch")
    dates = (bars.select("date_epoch").filter(epoch.is_between(static["start_epoch"], static["end_epoch"]))
             .unique().sort("date_epoch")["date_epoch"].to_list())
    if len(dates) < train + holdout:
        return sweep.stop("not enough trading sessions for a complete walk-forward fold")

    def simulate(start, end, choice=None):
        window = _window(config, start, end, choice)
        history = start - static["prefetch_days"] * DAY
        frame = bars.filter(epoch.is_between(history, end))
        return evaluate(window, frame, test=choice is not None)

    folds = []
    sweep.meta["description"] = f"EOD {static['strategy_type']} walk-forward holdouts"
    sweep.meta["walk_forward"] = {**spec, "selection_metric": "total_return", "folds": folds}
    for split in range(train, len(dates) - holdout + 1, holdout):
        train_start, train_end = dates[split - train], dates[split - 1]
        test_start, test_end = dates[split], dates[split + holdout - 1]
        training = simulate(train_start, train_end)
        if not training.configs:
            return training

        # max keeps the first row in sweep order on a tie.
        params, winner = max(training.configs, key=lambda row: _net_return(row[1]))
        choice = training.param_values[params["config_id"]]
        train_return = _net_return(winner)
        del training
        test = simulate(test_start, test_end, choice)
        if not test.configs:
            return test

        (test_params, result), = test.configs
        test_params.update(params, fold=len(folds) + 1)
        sweep.add_config(test_params, result, choice)
        fold = {
            **test_params, "param_values": choice,
            "train_start_epoch": train_start, "train_end_epoch": train_end,
            "test_start_epoch": test_start, "test_end_epoch": test_end,
            "train_return": train_return, "test_return": _net_return(result),
        }
        if "benchmark" in test.meta:
            fold["benchmark"] = test.meta["benchmark"]
        folds.append(fold)
        print(f"  Fold {fold['fold']}: {params['config_id']} trained {train_return:.2%}, "
              f"tested {fold['test_return']:.2%}")

    return sweep
