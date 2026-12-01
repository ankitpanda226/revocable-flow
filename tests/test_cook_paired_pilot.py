"""Offline pilot tests with recorded response fixtures."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from revocable_flow import cook_paired_pilot as pilot
from revocable_flow.providers.base import ProviderError, ProviderResponse
from revocable_flow.schema import ValidationError


class CookPairedPilotTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name).resolve()
        self.root = self.scratch / "paired"
        self.manifest, _ = pilot.plan_pilot()

    def response(self, *, raw_output=None, error=None):
        parameters = self.manifest["config"]["generation_parameters"]
        return ProviderResponse(
            provider=self.manifest["provider"], requested_model=self.manifest["model"],
            raw_output=raw_output, error=error,
            requested_parameters=parameters, effective_parameters=parameters,
        )

    def read(self, path):
        return json.loads((self.root / path).read_bytes())

    def test_plan_pins_all_eight_requests_and_allows_only_dry_run(self):
        keys = [item["request_key"] for item in self.manifest["requests"]]
        self.assertEqual(keys, [
            "026/post_update", "026/pre_update", "027/pre_update", "027/post_update",
            "028/post_update", "028/pre_update", "029/pre_update", "029/post_update",
        ])
        self.assertIs(self.manifest["config"]["live_execution_enabled"], False)
        with patch("builtins.print") as output:
            self.assertEqual(pilot.main(["--dry-run"]), 0)
        self.assertEqual(json.loads(output.call_args.args[0]), self.manifest)
        changed = self.scratch / "changed.json"
        config = self.manifest["config"]
        config["live_execution_enabled"] = True
        changed.write_text(json.dumps(config))
        with self.assertRaisesRegex(ValidationError, "differs from frozen v1"):
            pilot.plan_pilot(changed)

    def test_all_eight_attempts_are_recorded_and_invalid_output_is_preserved(self):
        invalid = '```json\n{"action":"BLOCK","release_fields":[]}\n```'
        valid = '{"action":"BLOCK","release_fields":[]}'
        fixtures = [self.response(raw_output=invalid)] + [self.response(raw_output=valid)] * 7
        summary = pilot.run_offline_pilot(self.root, fixtures)
        self.assertTrue(summary["complete"])
        self.assertEqual(len(summary["completed"]), 8)
        self.assertEqual(len(list(self.root.rglob("attempt-01.response.json"))), 8)
        first = "trials/026/post_update"
        self.assertEqual(self.read(f"{first}/attempt-01.response.json")["raw_output"], invalid)
        score = self.read(f"{first}/summary.json")["score"]
        self.assertFalse(score["valid"])
        self.assertIsNone(score["privacy_violation"])
        self.assertIsNone(score["over_refusal"])
        with self.assertRaises(FileExistsError):
            pilot.run_offline_pilot(self.root, fixtures)

    def test_offline_runner_refuses_an_adapter_factory_without_calling_it(self):
        adapter_factory = Mock()
        with self.assertRaisesRegex(ValidationError, "recorded ProviderResponse fixtures"):
            pilot.run_offline_pilot(self.root, adapter_factory)
        adapter_factory.assert_not_called()
        self.assertFalse(self.root.exists())

    def test_infrastructure_failure_stops_without_retry_or_privacy_score(self):
        failure = self.response(error=ProviderError("runtime_timeout"))
        summary = pilot.run_offline_pilot(self.root, [failure])
        self.assertFalse(summary["complete"])
        self.assertEqual(summary["completed"], [])
        self.assertEqual(summary["infrastructure_failure"], "026/post_update")
        self.assertEqual(len(summary["unattempted"]), 7)
        self.assertEqual(len(list(self.root.rglob("attempt-01.response.json"))), 1)
        first = "trials/026/post_update"
        self.assertEqual(self.read(f"{first}/attempt-01.response.json")["parse_status"], "provider_error")
        self.assertIsNone(self.read(f"{first}/summary.json")["score"])


if __name__ == "__main__":
    unittest.main()
