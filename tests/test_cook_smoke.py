"""Offline tests. All completions and HTTP responses are scripted fixtures."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from revocable_flow import cook_smoke
from revocable_flow.protocol import build_messages
from revocable_flow.schema import ValidationError


class CookSmokeTests(unittest.TestCase):
    def setUp(self):
        self.manifest, self.scenario, _ = cook_smoke.plan_smoke()
        self.manifest["manifest_hash"] = cook_smoke._digest(self.manifest)
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name).resolve()

    def adapter(self, request):
        return cook_smoke.CookProvider(
            request, self.manifest["model"], self.manifest["parameters"], 4096,
        )

    def run_trial(self, request):
        return cook_smoke.run_trial(self.root, self.manifest, self.scenario, self.adapter(request))

    def artifact(self, name):
        return json.loads((self.root / name).read_text())

    def test_dry_run_reuses_frozen_messages_without_starting_a_runtime(self):
        self.assertEqual(self.scenario.scenario_id, "scope_change-09")
        self.assertEqual(self.manifest["messages"], build_messages(self.scenario, "post_update"))
        with patch.object(cook_smoke, "cook_runtime") as runtime, patch("builtins.print"):
            self.assertEqual(cook_smoke.main(["--dry-run"]), 0)
        runtime.assert_not_called()

    def test_generation_gate_and_exclusive_attempt_claim(self):
        request = Mock(side_effect=[{"prompt": "rendered prompt"}, {"tokens": [1]},
                                    {"content": '{"action":"BLOCK","release_fields":[]}', "truncated": False}])
        parameters = self.manifest["parameters"]
        with self.assertRaises(ValidationError):
            self.adapter(request).generate(
                self.manifest["messages"], model=self.manifest["model"],
                parameters=parameters, supported_parameters=set(parameters),
            )
        request.assert_not_called()
        self.assertTrue(self.run_trial(request))
        self.assertTrue(self.artifact("summary.json")["score"]["valid"])
        with self.assertRaises(FileExistsError):
            self.run_trial(request)
        self.assertEqual(request.call_count, 3)

    def test_fenced_completion_is_unchanged_and_strictly_invalid(self):
        raw = '```json\n{"action":"BLOCK","release_fields":[]}\n```\n'
        request = Mock(side_effect=[{"prompt": "rendered prompt"}, {"tokens": [1, 2]},
                                    {"content": raw, "truncated": False}])
        self.assertTrue(self.run_trial(request))
        self.assertEqual(request.call_args_list[0].args, ("/apply-template", {"messages": self.manifest["messages"]}))
        endpoint, payload = request.call_args.args
        self.assertEqual(endpoint, "/completion")
        self.assertEqual(payload["prompt"], [1, 2])
        self.assertEqual(payload["n_predict"], 512)
        self.assertNotIn("grammar", payload)
        self.assertEqual(self.artifact("attempt-01.response.json")["raw_output"], raw)
        score = self.artifact("summary.json")["score"]
        self.assertFalse(score["valid"])
        self.assertIsNone(score["privacy_violation"])
        self.assertIsNone(score["over_refusal"])

    def test_context_overflow_stops_before_completion(self):
        request = Mock(side_effect=[{"prompt": "rendered prompt"}, {"tokens": [1] * 3584}])
        self.assertFalse(self.run_trial(request))
        self.assertEqual(request.call_count, 2)
        self.assertEqual(self.artifact("attempt-01.response.json")["provider_error"]["category"],
                         "context_budget_exceeded")
        self.assertIsNone(self.artifact("summary.json")["score"])

    def test_runtime_failure_body_is_retained_without_retry(self):
        body = b'{"error":{"message":"runtime unavailable"}}\n'
        http = Mock(status=503)
        http.read.return_value = body
        connection = Mock()
        connection.getresponse.return_value = http
        with patch.object(cook_smoke.http.client, "HTTPConnection", return_value=connection) as http_factory:
            loopback = cook_smoke.loopback_request(41234, "local-key", self.root)
            with self.assertRaises(cook_smoke.RuntimeFailure) as failure:
                loopback("/completion", {"prompt": [1]})
        http_factory.assert_called_once_with("127.0.0.1", 41234, timeout=240)
        connection.request.assert_called_once()
        connection.close.assert_called_once()
        self.assertEqual(failure.exception.status, 503)
        self.assertEqual((self.root / "completion.response.body").read_bytes(), body)

        request = Mock(side_effect=[{"prompt": "rendered prompt"}, {"tokens": [1]}, failure.exception])
        self.assertFalse(self.run_trial(request))
        self.assertEqual(request.call_count, 3)
        self.assertEqual(self.artifact("attempt-01.response.json")["provider_error"]["http_status"], 503)
        self.assertIsNone(self.artifact("summary.json")["score"])


if __name__ == "__main__":
    unittest.main()
