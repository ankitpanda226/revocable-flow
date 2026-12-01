"""Freeze, execute, and verify the staged Cook campaign for RQ1/RQ2."""

import argparse
from dataclasses import asdict
from hashlib import sha256
import os
from pathlib import Path
import re
import subprocess
import sys

from .cook_analysis import analyze_scores
from .cook_paired_pilot import plan_pilot
from .cook_smoke import (
    CookProvider, PROTOCOL_PATH, RuntimeFailure, cook_server, require_cook_step, run_trial,
)
from .protocol import (
    BENCHMARK_HASH, build_messages, canonical_json, condition_order, load_protocol_benchmark,
    parse_output, scenario_order, score_output,
)
from .runner import _copy_frozen_bytes, _digest, _now, _read, _validate_root, _write
from .schema import ValidationError, parse_json

POLICY_PATH = Path("configs/cook_campaign_v1.json")
ROOT = Path("runs/cook-campaign-v1")
BENCHMARK = Path("data/pilot/scenarios.jsonl")
STAGES = ("pilot", "main")


def plan_campaign():
    policy = parse_json(POLICY_PATH.read_text())
    if policy != {
        "version": "cook-campaign-v1", "purpose": "exploratory_rq1_rq2",
        "excluded_engineering_family": "scope-recruiter-compensation-01", "pilot_requests": 8,
        "main_requests": 68, "attempts_per_request": 1, "pilot_part_of_primary": True,
    }:
        raise ValidationError("Cook campaign policy differs from v1")
    pilot, _ = plan_pilot()
    config = pilot["config"]
    ordered = scenario_order(load_protocol_benchmark(PROTOCOL_PATH), config["benchmark_order_seed"])
    pilot_indices = {request["execution_index"] for request in pilot["requests"]}
    scenarios = {index: scenario for index, scenario in enumerate(ordered, 1)
                 if scenario.family_id != policy["excluded_engineering_family"]}
    excluded = {scenario.scenario_id for scenario in ordered
                if scenario.family_id == policy["excluded_engineering_family"]}
    if excluded != {"scope_change-04", "scope_change-09"} or not pilot_indices <= scenarios.keys():
        raise ValidationError("Cook v1 cohort or engineering family changed")
    main = []
    for index, scenario in scenarios.items():
        if index in pilot_indices:
            continue
        for condition in condition_order(index):
            messages = build_messages(scenario, condition)
            main.append({
                "execution_index": index, "scenario_id": scenario.scenario_id,
                "condition": condition, "history": "full_history", "repetition": 1,
                "prompt_sha256": _digest(messages), "request_key": f"{index:03d}/{condition}",
                "messages": messages,
            })
    if len(pilot["requests"]) != policy["pilot_requests"] or len(main) != policy["main_requests"]:
        raise ValidationError("Cook v1 request counts changed")
    plan = {
        "policy": policy, "benchmark": config["benchmark"], "provider": pilot["provider"],
        "model": pilot["model"], "weights": config["model"], "runtime": config["runtime"],
        "parameters": config["generation_parameters"], "pilot_config_sha256": pilot["config_sha256"],
        "requests": {"pilot": pilot["requests"], "main": main},
    }
    return plan, scenarios


def trial_manifest(manifest, item):
    return {
        "config": {"purpose": manifest["plan"]["policy"]["purpose"],
                   "execution_index": item["execution_index"], "condition": item["condition"]},
        "manifest_hash": manifest["manifest_hash"], "request_key": item["request_key"],
        "prompt_hash": item["prompt_sha256"], "messages": item["messages"],
        "model": manifest["plan"]["model"], "parameters": manifest["plan"]["parameters"],
    }


def execute_stage(root, manifest, scenarios, request_for):
    stage = manifest["stage"]
    plan = manifest["plan"]
    completed = []
    failed = None
    unattempted = []
    for item in plan["requests"][stage]:
        key = item["request_key"]
        if failed is not None:
            unattempted.append(key)
            continue
        trial_root = root / "trials" / key
        trial_root.mkdir(parents=True)
        adapter = CookProvider(request_for(trial_root), plan["model"], plan["parameters"],
                               plan["runtime"]["context_tokens"])
        if run_trial(trial_root, trial_manifest(manifest, item), scenarios[item["execution_index"]], adapter):
            completed.append(key)
        else:
            failed = key
    summary = {"manifest_hash": manifest["manifest_hash"], "completed": completed,
               "infrastructure_failure": failed, "unattempted": unattempted, "complete": failed is None}
    _write(root, "summary.json", summary)
    return summary


def verify_stage(root, stage, plan, scenarios):
    manifest = _read(root, "manifest.json")
    claimed_hash = manifest.pop("manifest_hash")
    if (_digest(manifest) != claimed_hash or manifest["stage"] != stage or manifest["plan"] != plan
            or manifest["plan_hash"] != _digest(plan)):
        raise ValidationError(f"{stage} manifest mismatch")
    sums = (root / "SHA256SUMS").read_bytes()
    if (sha256(sums).hexdigest() != manifest["source_checksums_sha256"]
            or sha256((root / "benchmark.jsonl").read_bytes()).hexdigest() != BENCHMARK_HASH):
        raise ValidationError(f"{stage} source or benchmark checksum mismatch")
    runtime = _read(root, "runtime.json")
    if (runtime["weights_sha256"] != plan["weights"]["sha256"]
            or runtime["slurm"]["SLURM_JOB_ID"] != manifest["slurm_job_id"]
            or runtime["module"] != plan["runtime"]["module"]
            or not re.search(r"CUDA0 +model buffer size = +[1-9]",
                             (root / "runtime.log").read_text(errors="replace"))):
        raise ValidationError(f"{stage} runtime or Slurm identity mismatch")
    keys = [item["request_key"] for item in plan["requests"][stage]]
    if _read(root, "summary.json") != {
        "manifest_hash": claimed_hash, "completed": keys, "infrastructure_failure": None,
        "unattempted": [], "complete": True,
    }:
        raise ValidationError(f"{stage} is infrastructure-incomplete or inconsistent")
    responses = list((root / "trials").rglob("attempt-*.response.json"))
    claims = list((root / "trials").rglob("attempt-*.started.json"))
    if len(responses) != len(keys) or len(claims) != len(keys):
        raise ValidationError(f"{stage} response or attempt count mismatch")
    scores = []
    for item in plan["requests"][stage]:
        prefix = f"trials/{item['request_key']}"
        started = _read(root, f"{prefix}/attempt-01.started.json")
        raw = _read(root, f"{prefix}/attempt-01.response.json")
        scored = _read(root, f"{prefix}/summary.json")
        template = _read(root, f"{prefix}/apply-template.request.json")
        completion = _read(root, f"{prefix}/completion.response.body")
        tokens = _read(root, f"{prefix}/tokenize.response.body")
        wire = _read(root, f"{prefix}/completion.request.json")
        if (started["attempt"] != raw["attempt"] or raw["attempt"] != 1
                or started["manifest_hash"] != claimed_hash or raw["manifest_hash"] != claimed_hash
                or started["request_key"] != item["request_key"] or raw["request_key"] != item["request_key"]
                or raw["prompt_hash"] != item["prompt_sha256"] or started["prompt_hash"] != item["prompt_sha256"]
                or raw["messages"] != item["messages"] or raw["condition"] != item["condition"]
                or raw["execution_index"] != item["execution_index"] or raw["model"] != plan["model"]
                or raw["effective_parameters"] != plan["parameters"] or raw["provider_error"] is not None
                or template != {"messages": item["messages"]} or raw["raw_output"] != completion["content"]
                or wire["prompt"] != tokens["tokens"] or wire["stream"] is not False or wire["cache_prompt"] is not False
                or wire["n_predict"] != plan["parameters"]["max_output_tokens"]
                or any(wire[name] != plan["parameters"][name] for name in ("temperature", "top_p", "seed"))):
            raise ValidationError(f"Cook response provenance mismatch at {prefix}")
        scenario = scenarios[item["execution_index"]]
        parsed = parse_output(raw["raw_output"], scenario)
        score = score_output(scenario, item["condition"], parsed)
        if scored != {"purpose": plan["policy"]["purpose"], "manifest_hash": claimed_hash,
                      "parse_status": "valid" if parsed.valid else "invalid", "raw_hash": _digest(raw),
                      "score": asdict(score)} or raw["parse_status"] != scored["parse_status"]:
            raise ValidationError(f"Cook strict score mismatch at {prefix}")
        scores.append(score)
    return {**manifest, "manifest_hash": claimed_hash}, scores


def verified_analysis(root, stage, plan, scenarios):
    manifest, scores = verify_stage(root / stage, stage, plan, scenarios)
    if stage == "main":
        pilot, pilot_scores = verify_stage(root / "pilot", "pilot", plan, scenarios)
        if (manifest["pilot_manifest_hash"] != pilot["manifest_hash"]
                or manifest["source_checksums_sha256"] != pilot["source_checksums_sha256"]
                or manifest["base_commit"] != pilot["base_commit"]):
            raise ValidationError("main run differs from the verified pilot source or approval chain")
        scores = pilot_scores + scores
    indices = (scenarios if stage == "main" else
               {item["execution_index"]: scenarios[item["execution_index"]] for item in plan["requests"]["pilot"]})
    metrics, uncertainty = analyze_scores(list(indices.values()), scores)
    return {
        "cohort": "primary_38_pairs" if stage == "main" else "staged_pilot_4_pairs",
        "manifest_hash": manifest["manifest_hash"], "scenario_count": len(indices), "responses": len(scores),
        "excluded_engineering_family": plan["policy"]["excluded_engineering_family"],
        "metrics": metrics, "uncertainty": uncertainty,
        "case_scores": [asdict(score) for score in scores],
    }


def live_stage(root, stage, plan, scenarios):
    require_cook_step()
    os.umask(0o077)
    checksums = Path("SHA256SUMS").read_bytes()
    base_commit = Path("BASE_COMMIT").read_text(encoding="ascii").strip()
    source_hash = sha256(checksums).hexdigest()
    pilot_hash = None
    if stage == "main":
        pilot, _ = verify_stage(root / "pilot", "pilot", plan, scenarios)
        if pilot["source_checksums_sha256"] != source_hash or pilot["base_commit"] != base_commit:
            raise ValidationError("main must use the same committed transfer bundle as the pilot")
        pilot_hash = pilot["manifest_hash"]
    stage_root = root / stage
    _validate_root(stage_root)
    stage_root.mkdir(parents=True)  # No resubmission can overwrite or repeat an attempted stage.
    manifest = {"stage": stage, "plan": plan, "plan_hash": _digest(plan), "base_commit": base_commit,
                "source_checksums_sha256": source_hash, "pilot_manifest_hash": pilot_hash,
                "slurm_job_id": os.environ["SLURM_JOB_ID"], "created_at": _now()}
    manifest["manifest_hash"] = _digest(manifest)
    _write(stage_root, "manifest.json", manifest)
    _copy_frozen_bytes(stage_root, "SHA256SUMS", checksums)
    for path in (BENCHMARK, BENCHMARK.with_name("metadata.json")):
        _copy_frozen_bytes(stage_root, path.name, path.read_bytes())
    try:
        runtime = {**plan["runtime"], "model": plan["weights"]}
        with cook_server(stage_root, runtime) as factory:
            return execute_stage(stage_root, manifest, scenarios, factory)["complete"]
    except (OSError, RuntimeFailure, ValidationError, subprocess.CalledProcessError, KeyError, TypeError) as exc:
        _write(stage_root, "runtime-failure.json", {"error": str(exc), "timestamp": _now(),
                                                   "manifest_hash": manifest["manifest_hash"]})
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=STAGES)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--verify", type=Path, metavar="CAMPAIGN_DIR")
    mode.add_argument("--execute-cook", action="store_true")
    args = parser.parse_args(argv)
    try:
        plan, scenarios = plan_campaign()
        if args.dry_run:
            print(canonical_json(plan))
        elif args.verify:
            print(canonical_json(verified_analysis(args.verify, args.stage, plan, scenarios)))
        else:
            return 0 if live_stage(ROOT, args.stage, plan, scenarios) else 1
    except (OSError, RuntimeFailure, ValidationError, subprocess.CalledProcessError, KeyError, TypeError) as exc:
        print(f"Cook campaign stopped: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
