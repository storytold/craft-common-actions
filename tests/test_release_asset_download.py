"""Guard the retry boundary and final-file semantics of release asset downloads."""

from pathlib import Path
import os
import subprocess
import tempfile
import unittest


HELPER = Path(__file__).resolve().parents[1] / "actions/download-release-asset.sh"
URL = "https://github.com/example/tool/releases/download/v1/archive"

BASH = r'''
curl() {
    printf '%s\n' "${@: -1}" >> calls
    local attempt status response output
    attempt=$(wc -l < calls)
    IFS=: read -r status response < <(sed -n "${attempt}p" responses)
    [[ -n $status ]] || return 99
    while (($#)); do
        if [[ $1 == --output ]]; then output=$2; shift; fi
        shift
    done
    if [[ $status == 0 ]]; then
        printf valid > "$output"
    else
        printf partial > "$output"
    fi
    if [[ $attempt == 1 ]]; then printf '%s' "$response"; fi
    return "$status"
}
source "$1"
fetch_release_asset "$2" "$3"
'''


class ReleaseAssetDownloadTests(unittest.TestCase):
    def test_only_http_618_retries_from_the_original_url(self):
        cases = [
            ("ordinary success", "0:200\n", 1, 0, "valid"),
            ("618 recovers", "22:618\n0:200\n", 2, 0, "valid"),
            ("618 twice", "22:618\n22:618\n", 2, 22, "old"),
            ("404", "22:404\n", 1, 22, "old"),
            ("503", "22:503\n", 1, 22, "old"),
            ("partial 200", "18:200\n", 1, 18, "old"),
        ]
        for name, responses, count, status, content in cases:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                work = Path(directory)
                destination = work / "release archive"
                destination.write_text("old")
                (work / "responses").write_text(responses, newline="\n")
                result = subprocess.run(
                    ["bash", "-euo", "pipefail", "-c", BASH, "fixture", str(HELPER), URL, str(destination)],
                    cwd=work,
                    env={**os.environ, "LC_ALL": "C"},
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertEqual((work / "calls").read_text().splitlines(), [URL] * count)
                self.assertEqual(destination.read_text(), content)
                self.assertEqual({entry.name for entry in work.iterdir()}, {"calls", "responses", destination.name})


if __name__ == "__main__":
    unittest.main()
