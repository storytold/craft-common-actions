"""Shell in the workflows, actions and scripts that works differently with the tools of macOS.

macOS has bash 3.2 and BSD tools. `shellcheck` does not report any of these forms. Use the form
that works on both systems. Add an entry to ALLOWED or ALLOWED_CALLS only for a script that runs on Linux alone or
an array that cannot be empty where it is expanded.
"""
from pathlib import Path
import re
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]

# One argument of a command. Quoted parts can contain a shell separator.
WORD = r'''(?:[^\s;|&<>()'"\\]|'[^'\n]*'|"(?:[^"\\\n]|\\[^\n])*"|\\[^\n])+'''


def before(short="", *long):
    """A pattern for the arguments between a command and one of its options, with the option's opening quote.

    It ends at a comment and at the -- that ends the options. `short` has the letters and `long` the
    names of the options that take the next word as their argument, which can be -- or look like an option.
    """
    names = [rf"-[^\W{short}]*[{short}]"] if short else []
    names += [f"--{name}" for name in long]
    takes = rf"""["']?(?:{"|".join(names) or "(?!)"})["']?[ \t]+"""
    return rf"""[ \t]+(?:(?:{takes}(?!\#)|(?!{takes}|["']?--["']?[ \t]|\#)){WORD}[ \t]+)*["']?"""


# Parts of an array's start value that can give no element: "$@", "${a[@]}", $list and $(command).
NOTHING = r'''"\$(?:@|\{(?:@|\w+\[@\])[^}"]*\})"|\$(?:[@*]|\w+|\{(?!\#)[^}]*\}|\([^()\n]*\))'''

FORMS = {
    # BSD seq also writes the separator after the last number: seq 1 3 | paste -sd, -
    "seq -s": re.compile(rf"\bseq{before('fs', 'format', 'separator')}-(?:\w*s|-separator)"),
    # Bash 4: tr '[:upper:]' '[:lower:]' <<< "$name"
    "case change": re.compile(r"\$\{\w+(?:,,?|\^\^?)[^}]*\}"),
    "mktemp --suffix": re.compile(rf"\bmktemp{before('p', 'suffix')}--suffix"),
    "mv -T": re.compile(rf"\bmv{before('St', 'suffix', 'target-directory')}-(?:\w*T|-no-target-directory)"),
    "realpath option": re.compile(rf"\brealpath{before()}(?:-\w*[ems]|--\w)"),
    # BSD sed reads the next argument as the suffix of a backup.
    "sed -i": re.compile(rf"\bsed{before('efl', 'expression', 'file', 'line-length')}-(?:[a-zA-Z]*i|-in-place)"),
}

LINUX = "runs on Linux only"
FILLED = "has an element where it is expanded"
ALLOWED = {
    (".github/workflows/docker-build.yml", "empty array refs"): LINUX,
    (".github/workflows/nightly-unsigned.yml", "empty array arch_tar_args"): LINUX,
    (".github/workflows/nightly-unsigned.yml", "empty array tarballs"): LINUX,
    ("actions/ast-grep/action.yml", "empty array paths"): LINUX,
    ("actions/freebsd-host-build/action.yml", "empty array packages"): LINUX,
    ("actions/install-riscv64-cross/match-versions.sh", "empty array args"): LINUX,
}
# One call each: the same form in another call is reported.
ALLOWED_CALLS = {
    (".github/workflows/docker-build.yml", 'create "${tag_args[@]}"'): FILLED,
    (".github/workflows/sonarcloud.yml", 'for object in "${objects[@]:1}"; do'): FILLED,
    ("actions/ast-grep/action.yml", 'for name in "${sets[@]}"; do\n    if [[ ! "$name" =~'): FILLED,
    ("actions/ast-grep/action.yml", 'for name in "${sets[@]}"; do\n    echo "  - testDir:'): FILLED,
    ("actions/cli-package-check/action.yml", 'subs+=("${more[@]}")'): FILLED,
    ("actions/configure-apt-mirrors/configure-apt-mirrors.sh", 'for file in "${sources[@]}"; do'): FILLED,
    ("actions/draft-release/sign-linux.sh", '"${rpms[@]}" >/dev/null'): FILLED,
    ("actions/draft-release/sign-linux.sh", 'for f in "${rpms[@]}"; do'): FILLED,
    ("actions/install-riscv64-cross/select-mirrors.sh", 'for p in "${order[@]}"; do'): FILLED,
    ("actions/sign-rpms/action.yml", 'for pkg in "${rpms[@]}"; do'): FILLED,
    ("scripts/scaffold-flatpak-oci.sh", 'for target in "${TARGETS[@]}"; do'): FILLED,
    ("actions/arch-package/arch-package.sh", 'realpath -m -- "\\$lic_dir"'): LINUX,
    ("actions/rust-cache/action.yml", 'realpath -m "$GITHUB_WORKSPACE"'): LINUX,
    ("actions/verified-tool-download/download.sh",
     '$(realpath -ms --relative-to="$GITHUB_WORKSPACE" -- "$HOME/$cache_root" 2>/dev/null) ||'):
        "has another way when realpath refuses it",
}


def findings(script, shell="bash"):
    """The forms in `script` that macOS runs differently."""
    lines = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
    # A command that goes on after a backslash is one line.
    lines = re.sub(r"(?<!\\)((?:\\\\)*)\\\n", r"\1", "\n".join(lines)).splitlines()
    found = {name for name, form in FORMS.items() if any(form.search(line) for line in lines)}
    # With set -u, bash before 4.4 ends at a plain "${name[@]}" when the array is empty.
    if re.search(r"(?:^|[;&|])\s*set\s+(?:[-+](?:\w*o[ \t]+\w+|\w+)[ \t]+)*-(?:\w*u|\w*o\s+nounset)|^bash\b.*\s-\w*u", "\n".join([shell, *lines]), re.M):
        text = "\n".join(lines)
        # An array can start empty as name=() or name=("$@"), and with nullglob also as name=(*.txt).
        start = rf"(?:(?:{NOTHING})\s*)*\)"
        if "nullglob" in text:
            start += r"|[^()\n]*\*[^()\n]*\)"
        names = re.findall(rf"(?:^|[\s;(])(\w+)=\(\s*(?:{start})", text)
        # read -a leaves an empty array after a blank line.
        names += re.findall(rf"\bread{before('adinNptu')}-[^\WadinNptu]*a[ \t]+(\w+)", text)
        for name in set(names):
            array = rf"\$\{{{name}\[[@*]\]"
            rest = re.sub(rf'{array}(?:\+"?{array}[^}}]*\}}"?|-)\}}', "", text)
            if re.search(rf"(?<!\\){array}", rest):
                found.add(f"empty array {name}")
    return found


def scripts(root=ROOT):
    """(path, shell, text) of each bash script in the workflows, the actions and the scripts folder."""
    for path in sorted(path for pattern in (".github/workflows/*", "actions/**/action")
                       for suffix in (".yml", ".yaml") for path in root.glob(pattern + suffix)):
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
        jobs = [data["runs"]] if "runs" in data else data["jobs"].values()
        for step in (step for job in jobs for step in job.get("steps", []) if "run" in step):
            shell = step.get("shell", "bash")
            if shell.startswith("bash"):
                yield path.relative_to(root).as_posix(), shell, step["run"]
    for path in sorted([*root.glob("actions/**/*.sh"), *root.glob("scripts/**/*.sh")]):
        yield path.relative_to(root).as_posix(), "bash", path.read_text(encoding="utf-8")


class ShellPortabilityTests(unittest.TestCase):
    def test_each_form_is_found_and_its_replacement_is_not(self):
        strict = "set -euo pipefail\n"
        for script, expected in (
            ('seq -s, 1 "$n"', {"seq -s"}),
            ("seq -w -s ' ' 1 3", {"seq -s"}),
            ("seq 1 3 | paste -sd, -", set()),
            ("# seq -s, 1 3", set()),
            ('x="${NAME,,}"', {"case change"}),
            ('x="${NAME^}"', {"case change"}),
            ('x="${NAME%,}" y="${NAME/,/^}"', set()),
            ("mktemp --suffix=.list", {"mktemp --suffix"}),
            ("mktemp -d", set()),
            ('mv -f -T -- "$a" "$b"', {"mv -T"}),
            ('mv -f -- "$a" "$b"', set()),
            ('realpath -ms --relative-to=/ x', {"realpath option"}),
            ("realpath -q -m x", {"realpath option"}),
            ("realpath -q --relative-to=/ x", {"realpath option"}),
            ("realpath -q x", set()),
            ('realpath -- "$1"', set()),
            ('mv --force --no-target-directory "$a" "$b"', {"mv -T"}),
            ('mv --force "$a" "$b"', set()),
            ("seq --equal-width --separator=, 1 3", {"seq -s"}),
            ("seq --equal-width 1 3", set()),
            ("seq -f %g -s, 1 3", {"seq -s"}),
            ("mv --backup=none -T a b", {"mv -T"}),
            ('mv -t "$(dirname "$a")" -T "$b"', {"mv -T"}),
            ("mv a b; test -T", set()),
            ("mv -- -T b", set()),
            ('mv "--" -T b', set()),
            ("mv '--' -T b", set()),
            ("mv a b # -T is an option of GNU", set()),
            ('seq -f "#" -s, 1 3', {"seq -s"}),
            ('mktemp "--suffix=.list"', {"mktemp --suffix"}),
            ("sed '-i' 's/a/b/' file", {"sed -i"}),
            ("mktemp -d # not --suffix", set()),
            ("mktemp -d --suffix=.list", {"mktemp --suffix"}),
            (strict + 'b=(x)\na=(${#b[@]})\nrun "${a[@]}"', set()),
            ("sed -e 's/;/|/' -i file", {"sed -i"}),
            ("sed -e 's/ -i / /' file", set()),
            (strict + 'a=("$@")\nrun "${a[@]}"', {"empty array a"}),
            (strict + 'a=("${@:2}")\nrun "${a[@]}"', {"empty array a"}),
            (strict + 'b=(x)\na=("${b[@]}" $list $(find .))\nrun "${a[@]}"', {"empty array a"}),
            (strict + 'a=("$1")\nrun "${a[@]}"', set()),
            (strict + 'a=("$*" "$@")\nrun "${a[@]}"', set()),
            (strict + 'a=(run "$@")\n"${a[@]}"', set()),
            ("sed -E -i 's/a/b/' file", {"sed -i"}),
            ("sed -Ei 's/a/b/' file", {"sed -i"}),
            ("sed --in-place 's/a/b/' file", {"sed -i"}),
            ("sed -E 's/a/b/' file", set()),
            (strict + 'read -r -a a <<< "$list"\nrun "${a[@]}"', {"empty array a"}),
            (strict + "read -r -d '' -a a < file\nrun \"${a[@]}\"", {"empty array a"}),
            (strict + 'read -r \\\n  -a a <<< "$list"\nrun "${a[@]}"', {"empty array a"}),
            ("mktemp \\\n  --suffix=.list", {"mktemp --suffix"}),
            ("mktemp -d && \\\n  printf '%s' --suffix", set()),
            ('printf a\\\\\nset -u\na=()\nrun "${a[@]}"', {"empty array a"}),
            ('true; \\\nset -u\na=()\nrun "${a[@]}"', {"empty array a"}),
            (strict + 'read -r -d \';\' -a fields <<< ";"\nrun "${fields[@]}"', {"empty array fields"}),
            # The word after an option that takes an argument is that argument, also when it is -- or an option.
            ('set -u; read -r -d "--" -a a < file\nrun "${a[@]}"', {"empty array a"}),
            (strict + 'read -rd -- -a a < file\nrun "${a[@]}"', {"empty array a"}),
            (strict + 'read -p -- -- -a a\nrun "${a[@]}"', set()),
            (strict + 'read -d -a a < file\nrun "${a[@]}"', set()),
            (strict + 'read -dx -- -a a < file\nrun "${a[@]}"', set()),
            (strict + 'read x -d # -a a\nrun "${a[@]}"', set()),
            ('seq -f "--" -s, 1 3', {"seq -s"}),
            ("mktemp -p -- --suffix=.list", {"mktemp --suffix"}),
            ("mv -t '--' -T b", {"mv -T"}),
            ("mv --target-directory -- -T b", {"mv -T"}),
            ("mv -S -T a b", set()),
            ("sed -e -- -i file", {"sed -i"}),
            ("sed -n -e -i file", set()),
            (strict + 'IFS=, read -ra a <<< "$list"\nrun ${a[@]+"${a[@]}"}', set()),
            (strict + 'a=()\nrun "${a[@]}"', {"empty array a"}),
            (strict + 'local b=1 a=()\necho "${a[*]}"', {"empty array a"}),
            (strict + 'a=()\nrun ${a[@]+"${a[@]}"}', set()),
            (strict + 'a=()\nrun ${a[@]+"${a[@]}"}\nrun "${a[@]}"', {"empty array a"}),
            (strict + 'a=()\necho "${#a[@]}"', set()),
            (strict + 'a=(x)\nrun "${a[@]}"', set()),
            (strict + 'a=()\ncat <<EOF\n"\\${a[@]}"\nEOF', set()),
            (strict + 'a=()\necho "found: ${a[*]-}"', set()),
            (strict + 'shopt -s nullglob\na=(dist/*.tar)\necho "${a[*]}"', {"empty array a"}),
            (strict + 'a=(dist/*.tar)\necho "${a[*]}"', set()),
            ('a=()\nrun "${a[@]}"', set()),
            ('set -e -u\na=()\nrun "${a[@]}"', {"empty array a"}),
            ('set -e -o pipefail -o nounset\na=()\nrun "${a[@]}"', {"empty array a"}),
            ('set -e -o pipefail\na=()\nrun "${a[@]}"', set()),
            ('set -e +x -u\na=()\nrun "${a[@]}"', {"empty array a"}),
            # After the first argument that is no option, -u is an argument too.
            ('set -e value -u\na=()\nrun "${a[@]}"', set()),
            ('set -- -u\na=()\nrun "${a[@]}"', set()),
        ):
            with self.subTest(script=script):
                self.assertEqual(findings(script), expected)
        self.assertEqual(findings('a=()\nrun "${a[@]}"', "bash -euo pipefail {0}"), {"empty array a"})

    def test_both_extensions_of_workflows_and_actions_are_read(self):
        files = {".github/workflows/a.yml": "jobs: {j: {steps: [{run: one}]}}",
                 ".github/workflows/b.yaml": "jobs: {j: {steps: [{run: two}]}}",
                 "actions/c/action.yml": "runs: {steps: [{run: three, shell: bash}]}",
                 "actions/d/action.yaml": "runs: {steps: [{run: four, shell: bash}]}"}
        with tempfile.TemporaryDirectory() as directory:
            for name, text in files.items():
                path = Path(directory) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            self.assertEqual({path: text for path, _, text in scripts(Path(directory))},
                             dict(zip(files, ("one", "two", "three", "four"))))

    def test_the_scripts_use_the_forms_that_work_on_macos(self):
        found, calls = set(), set()
        for path, shell, text in scripts():
            for key in ALLOWED_CALLS:
                if key not in calls and key[0] == path and key[1] in text:
                    text = text.replace(key[1], "", 1)
                    calls.add(key)
            found |= {(path, name) for name in findings(text, shell)}
        self.assertEqual(found - ALLOWED.keys(), set(), "see the comments in FORMS for the form to use")
        self.assertEqual(ALLOWED.keys() - found, set(), "these entries of ALLOWED are no longer needed")
        self.assertEqual(ALLOWED_CALLS.keys() - calls, set(), "these entries of ALLOWED_CALLS are no longer needed")


if __name__ == "__main__":
    unittest.main()
