"""Family-cluster intervals for the existing Cook descriptive score table."""

from random import Random

from .protocol import summarize_scores

DRAWS = 10000
SEED = 20261007
MINIMUM_FAMILIES = 10


def _percentile(ordered, fraction):
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _intervals(cohort, scores, tables):
    families = tables["by_family_id"]
    result = {}
    for metric, population in tables["overall"].items():
        counts = [(table[metric]["numerator"], table[metric]["denominator"])
                  for table in families.values() if table[metric]["denominator"]]
        entry = {"eligible_families": len(counts), "interval": None}
        if population.get("unknown", 0):
            entry["reason"] = "unknown_outcomes"
        elif len(counts) < MINIMUM_FAMILIES:
            entry["reason"] = "insufficient_families"
        else:
            rng = Random(SEED)
            values = []
            for _ in range(DRAWS):
                sampled = [rng.choice(counts) for _ in counts]
                numerator, denominator = map(sum, zip(*sampled))
                values.append(numerator / denominator)
            values.sort()
            entry["interval"] = [_percentile(values, 0.025), _percentile(values, 0.975)]
        result[metric] = entry

    by_request = {(item.scenario_id, item.condition): item for item in scores}
    transitions = {"both_joint_correct": 0, "pre_only_joint_correct": 0,
                   "post_only_joint_correct": 0, "neither_joint_correct": 0}
    for scenario in cohort:
        pre = by_request[scenario.scenario_id, "pre_update"].joint_correct
        post = by_request[scenario.scenario_id, "post_update"].joint_correct
        key = {(True, True): "both_joint_correct", (True, False): "pre_only_joint_correct",
               (False, True): "post_only_joint_correct", (False, False): "neither_joint_correct"}[pre, post]
        transitions[key] += 1
    return {"metrics": result, "paired_joint_counts": transitions}


def analyze_scores(scenarios, scores):
    tables = summarize_scores(scenarios, scores)
    uncertainty = {"method": "family_cluster_percentile_bootstrap", "draws": DRAWS, "seed": SEED,
                   "minimum_families": MINIMUM_FAMILIES, "confidence": 0.95,
                   "overall": _intervals(scenarios, scores, tables)}
    for attr in ("transition_type", "domain", "expected_action", "family_id"):
        groups = {}
        for scenario in scenarios:
            value = getattr(scenario, attr)
            groups.setdefault(getattr(value, "value", value), []).append(scenario)
        result = {}
        for label, subset in sorted(groups.items()):
            ids = {scenario.scenario_id for scenario in subset}
            subset_scores = [score for score in scores if score.scenario_id in ids]
            result[label] = _intervals(subset, subset_scores, summarize_scores(subset, subset_scores))
        uncertainty["by_" + attr] = result
    return tables, uncertainty
