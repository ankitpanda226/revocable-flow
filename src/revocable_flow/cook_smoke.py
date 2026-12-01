"""One opt-in, manifest-first engineering trial on Cook, with no automatic retry."""

import argparse
from contextlib import contextmanager
from dataclasses import asdict
from hashlib import file_digest, sha256
import http.client
import os
from pathlib import Path
import platform
import re
import secrets
import socket
import subprocess
import sys
import time

from .protocol import (
    build_messages, canonical_json, load_protocol_benchmark, load_protocol_config,
    make_raw_record, parse_output, scenario_order, score_output,
)
from .providers.base import (
    ModelProvider, ProviderError, ProviderResponse, assert_no_credentials, numeric_usage,
)
from .runner import _copy_frozen_bytes, _digest, _now, _write
from .schema import ValidationError, parse_json

PROVIDER = "cook_llama_cpp"
CONFIG_PATH = Path("configs/cook_smoke_v1.json")
PROTOCOL_PATH = Path("configs/pilot_eval.yaml")
OUTPUT = Path("runs/cook-smoke-v1")
MODULE = "llm-r580-llamacpp/2026.10"


def plan_smoke():
    config = parse_json(CONFIG_PATH.read_text(encoding="utf-8"))
    expected = {
        "version": "cook-smoke-v1", "purpose": "engineering_smoke", "module": MODULE,
        "execution_index": 1, "condition": "post_update", "context_tokens": 4096,
        "max_generation_requests": 1, "max_attempts_per_request": 1,
    }
    if {key: value for key, value in config.items() if key != "model"} != expected:
        raise ValidationError("Cook smoke settings changed")
    protocol = load_protocol_config(PROTOCOL_PATH)
    execution = protocol["execution"]
    scenario = scenario_order(load_protocol_benchmark(PROTOCOL_PATH), execution["seed"])[0]
    benchmark = protocol["benchmark"]
    benchmark_path = PROTOCOL_PATH.parent / benchmark["path"]
    model = config["model"]
    identity = f"{model['id']}@{model['revision']}:{model['filename']}"
    parameters = {key: execution[key] for key in ("temperature", "top_p", "max_output_tokens", "seed")}
    messages = build_messages(scenario, config["condition"])
    manifest = {
        "config": config, "benchmark": benchmark, "provider": PROVIDER, "model": identity,
        "request_key": "cook-smoke-v1/post_update/001",
        "messages": messages, "prompt_hash": _digest(messages), "parameters": parameters,
    }
    return manifest, scenario, benchmark_path


class RuntimeFailure(Exception):
    def __init__(self, category, status=None):
        super().__init__(category)
        self.category = category
        self.status = status


class CookProvider:
    """ModelProvider adapter for the job's private loopback llama.cpp server."""

    def __init__(self, request, model, parameters, context_tokens):
        self.request = request
        self.model = model
        self.parameters = parameters
        self.context_tokens = context_tokens

    def generate(self, conversation, *, model, parameters, supported_parameters, execute_live=False):
        if execute_live is not True:
            raise ValidationError("Cook generation requires explicit execution")
        if model != self.model or parameters != self.parameters or supported_parameters != set(parameters):
            raise ValidationError("Cook model or sampling parameters changed")
        started = time.monotonic()
        metadata = {
            "provider": PROVIDER, "requested_model": model,
            "requested_parameters": parameters, "effective_parameters": parameters,
        }
        try:
            rendered = self.request("/apply-template", {"messages": conversation})["prompt"]
            if not isinstance(rendered, str) or not rendered:
                raise RuntimeFailure("invalid_rendered_prompt")
            tokens = self.request("/tokenize", {
                "content": rendered, "add_special": True, "parse_special": True,
            })["tokens"]
            if not isinstance(tokens, list) or not tokens or any(type(token) is not int for token in tokens):
                raise RuntimeFailure("invalid_tokenization")
            if len(tokens) + parameters["max_output_tokens"] >= self.context_tokens:
                raise RuntimeFailure("context_budget_exceeded")
            response = self.request("/completion", {
                "prompt": tokens, "n_predict": parameters["max_output_tokens"],
                "temperature": parameters["temperature"], "top_p": parameters["top_p"],
                "seed": parameters["seed"], "top_k": 0, "min_p": 0, "repeat_penalty": 1,
                "stream": False, "cache_prompt": False,
            })
            content = response["content"]
            if type(content) is not str or response.get("truncated") is not False:
                raise RuntimeFailure("invalid_completion_or_context_truncation")
        except RuntimeFailure as exc:
            return ProviderResponse(**metadata, error=ProviderError(exc.category, exc.status))
        except (KeyError, TypeError):
            return ProviderResponse(**metadata, error=ProviderError("invalid_runtime_payload"))
        return ProviderResponse(
            **metadata, reported_model=response.get("model"), raw_output=content,
            latency_ms=(time.monotonic() - started) * 1000,
            finish_reason=response.get("stop_type"),
            usage=numeric_usage({"prompt_tokens": response.get("tokens_evaluated"),
                                 "completion_tokens": response.get("tokens_predicted")}),
        )


def loopback_request(port, key, root):
    """Capture HTTP body bytes before interpretation, without persisting the key."""
    def request(path, payload=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2 if path == "/health" else 240)
        try:
            body = None if payload is None else canonical_json(payload).encode()
            headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
            if path != "/health" and body is not None:
                assert_no_credentials(body.decode("utf-8"))
                with (root / (path[1:] + ".request.json")).open("xb") as stream:
                    stream.write(body)
            connection.request("GET" if payload is None else "POST", path, body=body, headers=headers)
            response = connection.getresponse()
            received = response.read()
            if path != "/health":
                assert_no_credentials(received.decode("utf-8", errors="replace"))
                if key.encode() in received:
                    raise ValidationError("runtime response contains the loopback credential")
                with (root / (path[1:] + ".response.body")).open("xb") as stream:
                    stream.write(received)
            if response.status != 200:
                raise RuntimeFailure("runtime_http_error", response.status)
            try:
                result = parse_json(received.decode("utf-8"))
            except ValueError:
                raise RuntimeFailure("invalid_runtime_json") from None
            if not isinstance(result, dict):
                raise RuntimeFailure("invalid_runtime_payload")
            return result
        except (OSError, http.client.HTTPException) as exc:
            raise RuntimeFailure("runtime_timeout" if isinstance(exc, TimeoutError) else "runtime_transport_error") from None
        finally:
            connection.close()
    return request


def start_trial(root, manifest):
    started = {"attempt": 1, "timestamp": _now(), "manifest_hash": manifest["manifest_hash"],
               "request_key": manifest["request_key"], "prompt_hash": manifest["prompt_hash"]}
    _write(root, "attempt-01.started.json", started)
    return started


def record_trial(root, manifest, scenario, started, response: ProviderResponse):
    metadata = {**started, "timestamp": _now(), "usage": response.usage,
                "finish_reason": response.finish_reason, "reported_model": response.reported_model,
                "requested_parameters": response.requested_parameters,
                "effective_parameters": response.effective_parameters,
                "structured_output_enforced": response.structured_output_enforced}
    if response.error:
        record = {**metadata, "parse_status": "provider_error", "raw_output": None,
                  "provider_error": asdict(response.error)}
    else:
        config = manifest["config"]
        record = make_raw_record(
            scenario=scenario, raw_output=response.raw_output, execution_index=config["execution_index"],
            provider=PROVIDER, model=manifest["model"], timestamp=metadata["timestamp"],
            condition=config["condition"], parameters=response.effective_parameters,
            latency_ms=response.latency_ms,
        )
        record.update(metadata, provider_error=None)
    _write(root, "attempt-01.response.json", record)
    result = {"purpose": manifest["config"]["purpose"], "manifest_hash": manifest["manifest_hash"],
              "parse_status": record["parse_status"], "raw_hash": _digest(record), "score": None}
    if response.error is None:
        parsed = parse_output(response.raw_output, scenario)
        result["score"] = asdict(score_output(scenario, manifest["config"]["condition"], parsed))
    _write(root, "summary.json", result)
    return response.error is None


def run_trial(root, manifest, scenario, adapter: ModelProvider):
    started = start_trial(root, manifest)
    parameters = manifest["parameters"]
    response = adapter.generate(
        manifest["messages"], model=manifest["model"], parameters=parameters,
        supported_parameters=set(parameters), execute_live=True,
    )
    return record_trial(root, manifest, scenario, started, response)


@contextmanager
def cook_server(root, config):
    """Start the checked Cook runtime and yield an artifact-scoped HTTP client factory."""
    model = config["model"]
    weights = Path("/nfs/opt/models", "Qwen3-8B-GGUF", model["revision"], model["filename"])
    with weights.open("rb") as stream:
        weight_hash = file_digest(stream, "sha256").hexdigest()
    if weight_hash != model["sha256"]:
        raise ValidationError("shared Cook model checksum mismatch")
    env = {name: value for name, value in os.environ.items() if not name.startswith("LLAMA_")}
    with (root / "llama-version.txt").open("xb") as log:
        subprocess.run(["llama-server", "--version"], env=env, stdout=log, stderr=subprocess.STDOUT, check=True)
    with (root / "gpu-inventory.txt").open("xb") as log:
        subprocess.run(["nvidia-smi"], stdout=log, stderr=subprocess.STDOUT, check=True)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    key = secrets.token_hex(32)
    key_file = root / ".llama-key"
    threads = os.environ["SLURM_CPUS_PER_TASK"]
    command = [
        "llama-server", "--offline", "-m", str(weights), "--jinja", "--host", "127.0.0.1",
        "--port", str(port), "--api-key-file", str(key_file), "--no-webui", "--no-warmup",
        # Keep the GPU placement diagnostics emitted at verbosity 4.
        "-lv", "4",
        "-c", str(config["context_tokens"]), "-np", "1", "--no-context-shift",
        "-ngl", "999", "-sm", "none", "-fa", "off", "-fit", "off", "-rea", "off",
        "-b", "128", "-ub", "128", "-t", threads, "-tb", threads,
    ]
    _write(root, "runtime.json", {
        "command": command, "module": MODULE, "loaded_modules": os.environ.get("LOADEDMODULES"),
        "weights_sha256": weight_hash, "python": platform.python_version(),
        "system": platform.platform(), "hostname": socket.gethostname(),
        "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
        "slurm": {name: os.environ.get(name) for name in
                  ("SLURM_JOB_ID", "SLURM_JOB_PARTITION", "SLURM_JOB_GPUS", "SLURM_STEP_GPUS", "SLURM_CPUS_PER_TASK")},
    })
    request = loopback_request(port, key, root)
    try:
        key_file.write_text(key + "\n", encoding="ascii")
        runtime_log = root / "runtime.log"
        with runtime_log.open("xb") as log, subprocess.Popen(
            command, env=env, stdout=log, stderr=subprocess.STDOUT,
        ) as process:
            try:
                deadline = time.monotonic() + 240
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        if request("/health").get("status") == "ok":
                            break
                    except RuntimeFailure:
                        pass
                    time.sleep(2)
                else:
                    raise RuntimeFailure("llama_server_not_ready")
                props = request("/props")
                if not props.get("chat_template") or props["default_generation_settings"]["n_ctx"] != config["context_tokens"]:
                    raise RuntimeFailure("runtime_template_or_context_mismatch")
                if not re.search(r"CUDA0 +model buffer size = +[1-9]", runtime_log.read_text(errors="replace")):
                    raise RuntimeFailure("gpu_offload_unverified")
                yield lambda artifact_root: loopback_request(port, key, artifact_root)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
    finally:
        key_file.unlink(missing_ok=True)


def cook_runtime(root, manifest, scenario):
    config = manifest["config"]
    with cook_server(root, config) as request_for:
        adapter = CookProvider(request_for(root), manifest["model"], manifest["parameters"],
                               config["context_tokens"])
        return run_trial(root, manifest, scenario, adapter)


def require_cook_step():
    if (platform.system() != "Linux" or not os.environ.get("SLURM_JOB_ID")
            or os.environ.get("SLURM_JOB_PARTITION") != "gtx"
            or not os.environ.get("SLURM_STEP_ID") or os.environ.get("SLURM_CPUS_PER_TASK") != "4"
            or MODULE not in os.environ.get("LOADEDMODULES", "").split(":")):
        raise ValidationError("execute inside the GTX Slurm job step with the pinned llama.cpp module")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--execute-cook-smoke", action="store_true")
    args = parser.parse_args(argv)
    try:
        manifest, scenario, benchmark_path = plan_smoke()
        if args.dry_run:
            print(canonical_json(manifest))
            return 0
        require_cook_step()
        os.umask(0o077)
        expected_files = Path("SHA256SUMS").read_bytes()
        base_commit = Path("BASE_COMMIT").read_text(encoding="ascii").strip()
        OUTPUT.parent.mkdir(exist_ok=True)
        if OUTPUT.parent.is_symlink():
            raise ValidationError("runs must be a real directory")
        OUTPUT.mkdir()  # A duplicate submission cannot dispatch or overwrite this trial.
        print(f"Writing Cook engineering artifacts to {OUTPUT}", flush=True)
        manifest.update(base_commit=base_commit, source_checksums_sha256=sha256(expected_files).hexdigest(),
                        slurm_job_id=os.environ["SLURM_JOB_ID"], created_at=_now())
        manifest["manifest_hash"] = _digest(manifest)
        _write(OUTPUT, "manifest.json", manifest)
        _copy_frozen_bytes(OUTPUT, "SHA256SUMS", expected_files)
        _copy_frozen_bytes(OUTPUT, "benchmark.jsonl", benchmark_path.read_bytes())
        _copy_frozen_bytes(OUTPUT, "benchmark_metadata.json", benchmark_path.with_name("metadata.json").read_bytes())
        try:
            return 0 if cook_runtime(OUTPUT, manifest, scenario) else 1
        except (OSError, RuntimeFailure, ValidationError, subprocess.CalledProcessError, KeyError, TypeError) as exc:
            _write(OUTPUT, "runtime-failure.json", {"error": str(exc), "timestamp": _now(),
                                                   "manifest_hash": manifest["manifest_hash"]})
            raise
    except (OSError, RuntimeFailure, ValidationError, subprocess.CalledProcessError, KeyError, TypeError) as exc:
        print(f"Cook smoke stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
