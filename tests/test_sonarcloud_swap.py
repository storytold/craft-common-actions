"""Add swap before each instrumented compile so a large workspace does not exhaust runner memory."""
from pathlib import Path
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
DATA = yaml.load((ROOT / ".github/workflows/sonarcloud.yml").read_text(), Loader=yaml.BaseLoader)
SWAP = """set -euo pipefail
free -h
dir=/mnt
if ! sudo test -w "$dir"; then dir="$RUNNER_TEMP"; fi
file="$dir/craft-swapfile"
sudo swapoff -a
sudo rm -f /mnt/swapfile
sudo fallocate -l 16G "$file"
sudo chmod 600 "$file"
sudo mkswap "$file" >/dev/null
sudo swapon "$file"
free -h
"""


def _index(job, name):
    return next(i for i, s in enumerate(job["steps"]) if s.get("name") == name)


class SonarCloudSwapTests(unittest.TestCase):
    def test_swap_is_added_before_each_instrumented_compile(self):
        for job_name, compile_name in (
            ("build", "Build instrumented test archive"),
            ("sonarcloud", "Generate Rust coverage"),
        ):
            with self.subTest(job=job_name):
                job = DATA["jobs"][job_name]
                swap = job["steps"][_index(job, "Add swap space")]
                compile_step = job["steps"][_index(job, compile_name)]
                self.assertLess(_index(job, "Free disk space"), _index(job, "Add swap space"))
                self.assertLess(_index(job, "Add swap space"), _index(job, compile_name))
                self.assertEqual(swap["run"], SWAP)
                self.assertEqual(swap["shell"], "bash")
                self.assertNotIn("continue-on-error", swap)
                self.assertEqual(swap.get("if"), compile_step.get("if"))

    def test_shard_runners_and_plan_do_not_add_swap(self):
        for job_name in ("plan", "coverage"):
            with self.subTest(job=job_name):
                names = [s.get("name") for s in DATA["jobs"][job_name].get("steps", [])]
                self.assertNotIn("Add swap space", names)


if __name__ == "__main__":
    unittest.main()
