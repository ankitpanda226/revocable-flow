"""Plan and exercise the disabled Cook paired pilot with recorded fixtures."""

import argparse
from pathlib import Path
import sys

from .cook_smoke import PROVIDER, PROTOCOL_PATH, plan_smoke, record_trial, start_trial
from .protocol import (
    build_messages, canonical_json, condition_order, load_protocol_benchmark, scenario_order,
)
from .providers.base import ProviderResponse
from .runner import _digest, _validate_root, _write
from .schema import ValidationError, parse_json

CONFIG_PATH = Path("configs/cook_paired_pilot_v1.json")
CONFIG_HASH = "e89c0bebf554dd0d3197ac908933add16bd82a0bdab68ab1a088ea2b6a0885f7"


def plan_pilot(config_path=CONFIG_PATH):
    config = parse_json(Path(config_path).read_text(encoding="utf-8"))
    if _digest(config) != CONFIG_HASH:
        raise ValidationError("paired pilot configuration differs from frozen v1")
    smoke, _, _ = plan_smoke()
    if config["model"] != smoke["config"]["model"] or config["generation_parameters"] != smoke["parameters"]:
        raise ValidationError("paired pilot differs from the tested Cook settings")

    ordered = scenario_order(load_protocol_benchmark(PROTOCOL_PATH), config["benchmark_order_seed"])
    scenarios = {}
    requests = []
    for item in config["requests"]:
        index = item["execution_index"]
        condition = item["condition"]
        scenario = ordered[index - 1]
        messages = build_messages(scenario, condition)
        if scenario.scenario_id != item["scenario_id"] or _digest(messages) != item["prompt_sha256"]:
            raise ValidationError("paired pilot scenario or prompt hash mismatch")
        scenarios[index] = scenario
        requests.append({
            **item, "request_key": f"{index:03d}/{condition}", "messages": messages,
        })
    expected_order = [(index, condition) for index in scenarios for condition in condition_order(index)]
    if [(item["execution_index"], item["condition"]) for item in requests] != expected_order:
        raise ValidationError("paired pilot condition order mismatch")
    manifest = {
        "config": config, "config_sha256": CONFIG_HASH, "provider": PROVIDER,
        "model": smoke["model"], "requests": requests, "execution_mode": "offline",
    }
    manifest["manifest_hash"] = _digest(manifest)
    return manifest, scenarios


def run_offline_pilot(output_dir, responses: list[ProviderResponse] | tuple[ProviderResponse, ...]):
    """Exercise the artifact path with a sequence of already available responses."""
    manifest, scenarios = plan_pilot()
    if type(responses) not in (list, tuple) or any(type(item) is not ProviderResponse for item in responses):
        raise ValidationError("offline pilot requires recorded ProviderResponse fixtures")
    request_count = len(manifest["requests"])
    if (not 0 < len(responses) <= request_count
            or any(item.error is not None for item in responses[:-1])
            or (len(responses) < request_count and responses[-1].error is None)):
        raise ValidationError("provide one fixture per request up to and including the first infrastructure failure")
    root = Path(output_dir).absolute()
    _validate_root(root)
    root.mkdir()  # An existing output directory cannot dispatch a second attempt.
    _write(root, "manifest.json", manifest)
    completed = []
    failed = None
    unattempted = []
    for position, request in enumerate(manifest["requests"]):
        index = request["execution_index"]
        key = request["request_key"]
        if failed is not None:
            unattempted.append(key)
            continue
        trial_root = root / "trials" / key
        trial_root.mkdir(parents=True)
        trial = {
            "config": {"purpose": manifest["config"]["purpose"], "execution_index": index,
                       "condition": request["condition"]},
            "manifest_hash": manifest["manifest_hash"], "request_key": key,
            "prompt_hash": request["prompt_sha256"], "model": manifest["model"],
        }
        started = start_trial(trial_root, trial)
        if record_trial(trial_root, trial, scenarios[index], started, responses[position]):
            completed.append(key)
        else:
            failed = key
    summary = {
        "manifest_hash": manifest["manifest_hash"], "execution_mode": "offline",
        "completed": completed, "infrastructure_failure": failed, "unattempted": unattempted,
        "complete": failed is None,
    }
    _write(root, "summary.json", summary)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", required=True)
    parser.parse_args(argv)
    try:
        manifest, _ = plan_pilot()
        print(canonical_json(manifest))
    except (OSError, ValidationError) as exc:
        print(f"Cook paired pilot planning stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
