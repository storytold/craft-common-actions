"""The turn and the cache replace jobs inherit the caller ceiling without widening other gate jobs."""
from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]


def workflow(name):
    return yaml.load((ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)


class TurnPermissions(unittest.TestCase):
    def test_gate_turn_inherits_and_other_jobs_keep_contents_read(self):
        gate = workflow("gate.yml")
        self.assertNotIn("permissions", gate)
        inheriting = ("main-ci-turn", "cache-replace", "cache-replace-gate")
        for name in inheriting:
            with self.subTest(job=name):
                self.assertNotIn("permissions", gate["jobs"][name])
        other_jobs = {name: job for name, job in gate["jobs"].items() if name not in inheriting}
        self.assertTrue(other_jobs)
        for name, job in other_jobs.items():
            with self.subTest(job=name):
                self.assertEqual(job.get("permissions"), {"contents": "read"})

    def test_standalone_turn_inherits_caller_ceiling(self):
        turn = workflow("main-ci-turn.yml")
        self.assertNotIn("permissions", turn)
        self.assertEqual(set(turn["jobs"]), {"turn"})
        self.assertNotIn("permissions", turn["jobs"]["turn"])


if __name__ == "__main__":
    unittest.main()
