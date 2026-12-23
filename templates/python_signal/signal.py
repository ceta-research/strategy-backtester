from scripts.strategy_artifact import AsOfInputs, TargetWeight


def signal(inputs: AsOfInputs) -> list[TargetWeight]:
    positive = [row.instrument for row in inputs.observations if row.value > 0]
    if not positive:
        return []
    return [TargetWeight(instrument, 1 / len(positive)) for instrument in positive]
