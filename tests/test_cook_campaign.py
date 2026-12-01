"""Campaign provenance and analysis tests with deterministic response fixtures."""

from hashlib import sha256
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from revocable_flow import cook_campaign as campaign
from revocable_flow.protocol import canonical_json
from revocable_flow.runner import _digest
from revocable_flow.schema import ValidationError


class CookCampaignTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.plan, self.scenarios = campaign.plan_campaign()

    @staticmethod
    def write(path, data):
        path.write_text(canonical_json(data))

    def fixture(self, root):
        def request(endpoint, payload):
            name = endpoint[1:]
            self.write(root / f"{name}.request.json", payload)
            response = {
                "/apply-template": {"prompt": "fixture"},
                "/tokenize": {"tokens": [17]},
                "/completion": {"truncated": False, "content": (
                    "```json\n{}\n```" if root.parent.name == "026"
                    else '{"action":"BLOCK","release_fields":[]}'
                )},
            }[endpoint]
            self.write(root / f"{name}.response.body", response)
            return response
        return request

    def stage(self, stage, pilot_manifest_hash=None):
        root = self.root / stage
        root.mkdir()
        sums = b"fixture-source-checksums\n"
        (root / "SHA256SUMS").write_bytes(sums)
        (root / campaign.BENCHMARK.name).write_bytes(campaign.BENCHMARK.read_bytes())
        job_id = "41" if stage == "pilot" else "42"
        manifest = {
            "stage": stage, "plan": self.plan, "plan_hash": _digest(self.plan),
            "base_commit": "ab" * 20, "source_checksums_sha256": sha256(sums).hexdigest(),
            "pilot_manifest_hash": pilot_manifest_hash, "slurm_job_id": job_id,
        }
        manifest["manifest_hash"] = _digest(manifest)
        self.write(root / "manifest.json", manifest)
        self.write(root / "runtime.json", {
            "weights_sha256": self.plan["weights"]["sha256"],
            "slurm": {"SLURM_JOB_ID": job_id}, "module": self.plan["runtime"]["module"],
        })
        (root / "runtime.log").write_text("CUDA0 model buffer size = 4455.34 MiB")
        summary = campaign.execute_stage(root, manifest, self.scenarios, self.fixture)
        self.assertTrue(summary["complete"])
        return manifest["manifest_hash"]

    def test_pilot_and_main_join_exactly_38_complete_pairs_and_preserve_unknowns(self):
        pilot = self.plan["requests"]["pilot"]
        main = self.plan["requests"]["main"]
        keys = [item["request_key"] for item in pilot + main]
        self.assertEqual((len(pilot), len(main), len(set(keys))), (8, 68, 76))
        self.assertTrue({"scope_change-04", "scope_change-09"}.isdisjoint(
            item["scenario_id"] for item in pilot + main))
        pilot_hash = self.stage("pilot")
        pilot_analysis = campaign.verified_analysis(self.root, "pilot", self.plan, self.scenarios)
        self.assertEqual(pilot_analysis["responses"], 8)
        self.stage("main", pilot_hash)
        with patch("revocable_flow.cook_analysis.DRAWS", 100):
            combined = campaign.verified_analysis(self.root, "main", self.plan, self.scenarios)
        self.assertEqual((combined["scenario_count"], combined["responses"]), (38, 76))
        privacy = combined["metrics"]["overall"]["privacy_violation_rate"]
        self.assertEqual((privacy["denominator"], privacy["unknown"]), (38, 1))
        self.assertEqual(combined["uncertainty"]["overall"]["metrics"]["privacy_violation_rate"]["reason"],
                         "unknown_outcomes")
        self.assertIsNotNone(combined["uncertainty"]["overall"]["metrics"]["post_action_accuracy"]["interval"])
        self.assertEqual(sum(combined["uncertainty"]["overall"]["paired_joint_counts"].values()), 38)

    def test_verifier_rejects_changed_wire_response(self):
        self.stage("pilot")
        wire = self.root / "pilot/trials/026/post_update/completion.response.body"
        self.write(wire, {"content": "changed"})
        with self.assertRaisesRegex(ValidationError, "provenance mismatch"):
            campaign.verified_analysis(self.root, "pilot", self.plan, self.scenarios)

    def test_main_requires_pilot_before_starting_runtime(self):
        with (patch.object(campaign, "require_cook_step"), patch.object(campaign.os, "umask"),
              patch.object(campaign, "cook_server") as runtime):
            with patch.object(campaign, "Path", wraps=Path) as paths:
                checksums = self.root / "bundle-sums"
                commit = self.root / "bundle-commit"
                checksums.write_bytes(b"checksums")
                commit.write_text("ab" * 20)
                paths.side_effect = {"SHA256SUMS": checksums, "BASE_COMMIT": commit}.__getitem__
                with self.assertRaises(FileNotFoundError):
                    campaign.live_stage(self.root, "main", self.plan, self.scenarios)
        runtime.assert_not_called()
        self.assertFalse((self.root / "main").exists())


if __name__ == "__main__":
    unittest.main()
