"""An output that names an artifact is empty unless the upload of that artifact succeeded.

A step often makes the name of an artifact before a later step uploads it. An output that reads only
the first step has the name also when the upload failed, and the job that needs it fails at the
download. Read the result of the upload step first:

    tests: ${{ steps.upload.outputs.artifact-id && steps.archive.outputs.artifact }}
    tests: ${{ steps.upload.outcome == 'success' && steps.archive.outputs.artifact || '' }}

The outcome is enough only for an upload step with `if-no-files-found: error`. Without it, the step
also succeeds when it found no file and stored no artifact.

Only names that contain a step output are checked. A name made of text and of `env`, `github`,
`inputs`, `matrix` or `needs` is not. An output with more text beside the name, such as
`${{ steps.archive.outputs.artifact }}.sha256`, names something else. Names are compared as they are
written: an upload with the name `${{ format('{0}', steps.archive.outputs.artifact) }}` is not
matched with the output `${{ steps.archive.outputs.artifact }}`.
"""
from pathlib import Path
import re
import sys
import tempfile
import unittest

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_nightly_signing_opt_in import top_level

ROOT = Path(__file__).resolve().parents[1]
# Both take the name of the artifact as `name` and have its `artifact-id` as an output.
UPLOAD = re.compile(r"(?:^|/)(upload-artifact(?:/merge)?|build-stage-handover)$")
STEP_OUTPUT = re.compile(r"\bsteps\.[\w-]+\.outputs\.[\w-]+")
EXPRESSION = re.compile(r"\$\{\{((?:'[^']*'|[^'])*?)\}\}")
PLACEHOLDER = re.compile(r"\{\d+\}")
# What can stand beside a whole name in the template of format(): another placeholder, which can be
# empty, a character that no artifact name has, and a separator of a list.
BESIDE_A_NAME = re.compile(r"\{\d+\}|[\":<>|*?\\/\s,;]")
COMPARISONS = (("==", "!="), ("<", "<=", ">", ">="))
PRECEDENCE = {operator: level for level, operators in enumerate((("||",), ("&&",), *COMPARISONS), 1)
              for operator in operators}


def quote(text):
    """A string of an expression as hexadecimal digits, so that no operator is left inside it."""
    return f"'{text.encode().hex()}'"


def normalize(expression):
    """The expression in lowercase, without spaces, with .name for ['name'] and with its strings quoted."""
    expression = re.sub(r"\[\s*'([\w-]+)'\s*\]", r".\1", expression.lower())
    expression = re.sub(r"'((?:[^']|'')*)'", lambda m: quote(m[1].replace("''", "'")), expression)
    return re.sub(r"\s+", "", expression)


def field(text):
    """The value of a field as one expression. Text around `${{ }}` parts makes it a call of format()."""
    literals, parts = EXPRESSION.split(text.strip())[::2], EXPRESSION.findall(text)
    if len(parts) == 1 and literals == ["", ""]:
        return canonical(normalize(parts[0]))
    # In a template of format(), {{ and }} are single braces of the text.
    literals = [literal.lower().replace("{", "{{").replace("}", "}}") for literal in literals]
    template = literals[0] + "".join(f"{{{index}}}{literal}" for index, literal in enumerate(literals[1:]))
    return canonical(f"format({','.join([quote(template), *map(normalize, parts)])})")


def bare(expression):
    """The expression without the parentheses around all of it."""
    while expression.startswith("(") and top_level(expression, ")") == [expression[:-1], ""]:
        expression = expression[1:-1]
    return expression


def split(expression):
    """The operator that joins an expression, and its operands."""
    expression = bare(expression)
    for operator in ("||", "&&"):
        operands = top_level(expression, operator)
        if len(operands) > 1:
            return operator, operands
    for operators in COMPARISONS:
        matches = [(operator, top_level(expression, operator)) for operator in operators]
        # Split at the rightmost comparison of this precedence. The shorter right
        # operand also prefers <= over < and >= over > at the same position.
        operator, operands = min(matches, key=lambda match: len(match[1][-1]))
        if len(operands) > 1:
            return operator, [operator.join(operands[:-1]), operands[-1]]
    return None, [expression]


def arguments(expression):
    """The arguments of a call of format(), and nothing for another expression."""
    if expression.startswith("format(") and top_level(expression, ")") == [expression[:-1], ""]:
        return top_level(expression[7:-1], ",")
    return []


def placed_values(expression, ends):
    """The values that a call of format() puts into its text. Each comes with `ends`: whether a name can begin where the
    value begins, and end where it ends. `ends` of the call itself counts where a value is at an end of the text."""
    template, *values = arguments(expression) or [""]
    if not re.fullmatch(r"'[0-9a-f]*'", template):
        return [(value, (True, True)) for value in values]
    # {{ and }} are single braces of the text.
    parts = ["", *re.findall(r"\{\{|\}\}|\{\d+\}|.", bytes.fromhex(template[1:-1]).decode(), re.DOTALL), ""]
    return [(values[int(part[1:-1])], tuple(bool(BESIDE_A_NAME.fullmatch(text)) if text else end
                                            for text, end in zip((before, after), ends)))
            for before, part, after in zip(parts, parts[1:], parts[2:])
            if PLACEHOLDER.fullmatch(part) and int(part[1:-1]) < len(values)]


def canonical(expression, minimum_precedence=0):
    """The expression without the parentheses that change nothing, also inside operands and format()."""
    operator, operands = split(expression)
    if operator:
        precedence = PRECEDENCE[operator]
        # Comparisons associate to the left, so a comparison on the right at
        # the same precedence still needs its parentheses.
        right_precedence = precedence + (operator not in ("||", "&&"))
        joined = operator.join([canonical(operands[0], precedence),
                                *(canonical(operand, right_precedence) for operand in operands[1:])])
        return f"({joined})" if precedence < minimum_precedence else joined
    values = arguments(operands[0])
    return f"format({','.join(map(canonical, values))})" if values else operands[0]


def artifact_names(expression):
    """The values read from a step that the expression can give: itself and the operands it can select."""
    operator, operands = split(expression)
    names = {bare(expression)} if STEP_OUTPUT.search(expression) else set()
    # a && b gives a only when a is empty or false, which names no artifact.
    selected = {"||": operands, "&&": operands[-1:]}.get(operator, [])
    return names.union(*map(artifact_names, selected))


def needs_upload(expression, proofs):
    """Whether the expression is true only when one of `proofs` is."""
    expression = bare(expression)
    operator, operands = split(expression)
    if operator in ("||", "&&"):
        return (all if operator == "||" else any)(needs_upload(operand, proofs) for operand in operands)
    return expression in proofs or expression in ("''", "false")


def exposes(expression, uploads, conditions=(), ends=(True, True)):
    """Whether the value of the expression can hold a name of `uploads` while none of its proofs is true.

    `uploads` has the proofs of each name. `conditions` are true whenever the expression is selected. `ends`
    tells for the start and the end of the value that no more text of a name stands beside it.
    """
    expression = bare(expression)
    operator, operands = split(expression)
    if operator == "&&":
        # Every suffix gives the same name when the conjunction is truthy.
        # Any matching suffix can prove the upload using its preceding operands.
        matched = False
        for index in range(len(operands)):
            name = bare("&&".join(operands[index:]))
            if all(ends) and name in uploads:
                matched = True
                if any(needs_upload(condition, uploads[name]) for condition in (*conditions, *operands[:index])):
                    return False
        return matched or exposes(operands[-1], uploads, (*conditions, *operands[:-1]), ends)
    if all(ends) and expression in uploads:
        return not any(needs_upload(condition, uploads[expression]) for condition in conditions)
    if operator == "||":
        return any(exposes(operand, uploads, conditions, ends) for operand in operands)
    # A comparison or another function gives no name.
    return any(exposes(value, uploads, conditions, placed) for value, placed in placed_values(expression, ends))


def findings(steps, outputs):
    """The outputs that have the name of an artifact also when its upload failed."""
    uploads = {}
    for step in steps:
        uses = step.get("uses", "")
        if uses.startswith("docker://"):
            continue
        # Local paths can contain @. Only remote actions have a separate ref and owner.
        path = uses[2:] if uses.startswith("./") else uses.partition("@")[0].partition("/")[2]
        action = UPLOAD.search(path.rstrip("/"))
        if not action:
            continue
        values = step.get("with", {})
        name = field(values.get("name", ""))
        for value in artifact_names(name):
            proofs = uploads.setdefault(value, set())
            # The upload of `a || b` does not show which of the two it stored.
            if "id" in step and value == name:
                upload = f"steps.{step['id'].lower()}"
                checks = [(f"{upload}.outputs.artifact-id", "!=", quote(""))]
                # build-stage-handover uploads with `if-no-files-found: error`, and only in the mode save.
                handover = action[1] == "build-stage-handover"
                if values.get("mode" if handover else "if-no-files-found") == ("save" if handover else "error"):
                    checks.append((f"{upload}.outcome", "==", quote("success")))
                proofs.add(f"{upload}.outputs.artifact-id")
                proofs.update(text for left, sign, right in checks for text in (left + sign + right, right + sign + left))
    return {key for key, value in outputs.items() if exposes(field(value), uploads)}


def units(root=ROOT):
    """(path, job, steps, outputs) of each job of the workflows and of each composite action."""
    for suffix in (".yml", ".yaml"):
        for path in sorted([*root.glob(f".github/workflows/*{suffix}"), *root.glob(f"actions/**/action{suffix}")]):
            data = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
            where = path.relative_to(root).as_posix()
            if "runs" in data:
                outputs = {key: output.get("value", "") for key, output in (data.get("outputs") or {}).items()}
                yield where, None, data["runs"].get("steps", []), outputs
            for job_id, job in data.get("jobs", {}).items():
                yield where, job_id, job.get("steps", []), job.get("outputs") or {}


def scan(root=ROOT):
    return {(path, job, output) for path, job, steps, outputs in units(root) for output in findings(steps, outputs)}


class ArtifactOutputTests(unittest.TestCase):
    def test_an_output_reads_the_upload_before_it_gives_the_name(self):
        name = "steps.archive.outputs.artifact"
        steps = [{"id": "archive", "run": "pack"},
                 {"id": "Up", "uses": "actions/upload-artifact@v7",
                  "with": {"name": f"${{{{ {name} }}}}", "if-no-files-found": "error"}},
                 {"id": "other", "uses": "actions/upload-artifact@v7", "with": {"name": "report"}}]
        for value, found in (
            (name, True),
            (f"steps.up.outputs.artifact-id && {name}", False),
            (f"steps.Up.outputs['artifact-id'] != '' && {name} || ''", False),
            (f"steps.up.outcome == 'success' && {name} || ''", False),
            (f"'' != steps.up.outputs.artifact-id && {name}", False),
            (f"'success' == steps.up.outcome && {name} || ''", False),
            (f"format('{{0}}', steps.up.outputs.artifact-id && {name})", False),
            # These tell whether there is a name and do not give it.
            (f"{name} != ''", False),
            (f"{name} && 'yes' || 'no'", False),
            (f"matrix.arch == 'x86_64' && (steps.up.outputs.artifact-id && {name}) || ''", False),
            (f"(steps.up.outputs.artifact-id || '') && ({name})", False),
            ("steps['archive'].outputs['artifact']", True),
            (f"matrix.arch == 'x86_64' && {name} || ''", True),
            (f"format('{{0}}', {name})", True),
            # These read the upload step and have the name also after a failed upload.
            (f"steps.up.outputs.artifact-id || {name}", True),
            (f"steps.up.outputs.artifact-id && {name} || {name}", True),
            (f"(steps.up.outputs.artifact-id || inputs.keep) && {name}", True),
            (f"steps.up.outcome != 'success' && {name}", True),
            (f"steps.up.outcome == 'failure' && {name}", True),
            # With continue-on-error, the conclusion of a failed step is success.
            (f"steps.up.conclusion == 'success' && {name}", True),
            (f"steps.other.outputs.artifact-id && {name}", True),
            (f"inputs.text == 'a && steps.up.outputs.artifact-id && b' && {name}", True),
            # Other outputs of the same step, and names that only begin alike.
            ("steps.archive.outputs.version", False),
            (f"{name}-sha256", False),
            ("steps.up.outputs.artifact-id", False),
        ):
            with self.subTest(value=value):
                self.assertEqual(findings(steps, {"tests": f"${{{{ {value} }}}}"}), {"tests"} if found else set())
        split_value = f"${{{{ steps.up.outputs.artifact-id }}}}/${{{{ {name} }}}}"
        self.assertEqual(findings(steps, {"tests": split_value}), {"tests"})

    def test_the_name_is_found_in_each_upload_that_takes_it(self):
        output = {"tests": "${{ steps.a.outputs.name }}"}
        guarded = {"tests": "${{ steps.up.outputs.artifact-id && steps.a.outputs.name }}"}
        for uses, name, found in (
            ("actions/upload-artifact@v7", "${{ steps.a.outputs.name }}", True),
            ("actions/upload-artifact/merge@v7", "${{ steps.a.outputs.name }}", True),
            ("storytold/craft-common-actions/actions/build-stage-handover@main", "${{ steps.a.outputs.name }}", True),
            ("./actions/build-stage-handover", "${{ steps.a.outputs.name }}", True),
            ("actions/download-artifact@v8", "${{ steps.a.outputs.name }}", False),
            # The output is a part of these names, such as a version.
            ("actions/upload-artifact@v7", "app-${{ steps.a.outputs.name }}", False),
            ("actions/upload-artifact@v7", "${{ steps.a.outputs.name }}-${{ matrix.arch }}", False),
            ("actions/upload-artifact@v7", "${{ format('app-{0}', steps.a.outputs.name) }}", False),
            # The output only selects the name here.
            ("actions/upload-artifact@v7", "${{ steps.a.outputs.name && 'report' }}", False),
        ):
            with self.subTest(uses=uses, name=name):
                step = {"uses": uses, "with": {"name": name}}
                self.assertEqual(findings([step], output), {"tests"} if found else set())
                self.assertEqual(findings([{**step, "id": "up"}], guarded), set())
        # An upload without an id cannot show that it succeeded.
        step = {"uses": "actions/upload-artifact@v7", "with": {"name": "${{ steps.a.outputs.name }}"}}
        self.assertEqual(findings([step], guarded), {"tests"})
        # Either of two uploads can store the artifact.
        either = {"tests": "${{ (steps.one.outputs.artifact-id || steps.two.outputs.artifact-id) && steps.a.outputs.name }}"}
        self.assertEqual(findings([{**step, "id": "one"}, {**step, "id": "two"}], either), set())

    def test_a_computed_name_is_compared_as_a_whole(self):
        version, computed = "steps.a.outputs.version", "format('app-{0}', steps.a.outputs.version)"
        either = f"inputs.name || {version}"
        for name, output, found in (
            (f"${{{{ {computed} }}}}", f"${{{{ {computed} }}}}", True),
            (f"${{{{ {computed} }}}}", f"app-${{{{ {version} }}}}", True),
            (f"app-${{{{ {version} }}}}", f"${{{{ {computed} }}}}", True),
            (f"${{{{ {computed} }}}}", f"${{{{ steps.up.outputs.artifact-id && {computed} }}}}", False),
            (f"${{{{ {computed} }}}}", f"${{{{ format('web-{{0}}', {version}) }}}}", False),
            (f"${{{{ {computed} }}}}", f"${{{{ format('app-{{0}}', ({version})) }}}}", True),
            (f"${{{{ {either} }}}}", f"${{{{ steps.up.outputs.artifact-id && (inputs.name || ({version})) }}}}", False),
            # Braces in the text are no placeholder, so the two names differ.
            (f"app-{{0}}-${{{{ {version} }}}}", f"${{{{ steps.up.outputs.artifact-id && format('app-{{0}}-{{0}}', {version}) }}}}", False),
            (f"app-{{0}}-${{{{ {version} }}}}", f"${{{{ format('app-{{0}}-{{0}}', {version}) }}}}", False),
            (f"app-{{0}}-${{{{ {version} }}}}", f"${{{{ format('app-{{{{0}}}}-{{0}}', {version}) }}}}", True),
            # After the upload of `a || b`, only the same choice is the name of the artifact.
            (f"${{{{ {either} }}}}", f"${{{{ {either} }}}}", True),
            (f"${{{{ {either} }}}}", f"${{{{ steps.up.outputs.artifact-id && ({either}) }}}}", False),
            (f"${{{{ {either} }}}}", f"${{{{ steps.up.outputs.artifact-id && {version} }}}}", True),
        ):
            with self.subTest(name=name, output=output):
                step = {"id": "up", "uses": "actions/upload-artifact@v7", "with": {"name": name}}
                self.assertEqual(findings([step], {"o": output}), {"o"} if found else set())

    def test_an_output_with_text_beside_the_name_names_something_else(self):
        name = "${{ steps.a.outputs.name }}"
        step = {"id": "up", "uses": "actions/upload-artifact@v7", "with": {"name": name}}
        for output, found in (
            (f"{name}-sha256", False),
            (f"{name}.zip", False),
            (f"web-{name}", False),
            (f"{{{name}}}", False),
            ("${{ format('{0}.zip', steps.a.outputs.name) }}", False),
            (f"{name}.zip/web-{name}", False),
            # The whole name is in these, alone or in a list.
            (f"dist/{name}", True),
            (f"{name}.zip/{name}", True),
            (f"{name}, report", True),
            (f'["{name}", "report"]', True),
            (f"report\n{name}\n", True),
            # A value beside the name can be empty, and a text that is not known can be the name alone.
            (f"${{{{ inputs.prefix }}}}{name}", True),
            ("${{ format(inputs.text, steps.a.outputs.name) }}", True),
            # One text inside another: what stands beside the inner text counts only at its ends.
            ("${{ format('{0}.zip', format('{0}', steps.a.outputs.name)) }}", False),
            ("${{ format('{0}.zip', format('dist/{0}', steps.a.outputs.name)) }}", False),
            ("${{ format('web-{0}', inputs.keep && steps.a.outputs.name || 'x') }}", False),
            ("${{ format('{0}', format('{0}.zip', steps.a.outputs.name)) }}", False),
            ("${{ format('{0}.zip', format('dist/{0}/', steps.a.outputs.name)) }}", True),
            ("${{ format('{0}.zip', inputs.keep && format('dist/{0}/', steps.a.outputs.name) || 'x') }}", True),
            ("${{ format('{0}/', format('dist/{0}', steps.a.outputs.name)) }}", True),
            ("${{ format('{0}.zip', format('dist/{0}/', steps.up.outputs.artifact-id && steps.a.outputs.name)) }}", False),
        ):
            with self.subTest(output=output):
                self.assertEqual(findings([step], {"o": output}), {"o"} if found else set())

    def test_upload_guard_applies_to_a_conjunction_used_as_the_name(self):
        name = "inputs.enabled && steps.archive.outputs.name"
        step = {"id": "up", "uses": "actions/upload-artifact@v7", "with": {"name": f"${{{{ {name} }}}}"}}
        guard = "steps.up.outputs.artifact-id"
        for value, found in (
            (f"{guard} && ({name})", False),
            (f"inputs.keep && {guard} && {name}", False),
            (f"format('{{0}}', {guard} && ({name}))", False),
            (f"steps.other.outputs.artifact-id && ({name})", True),
            (f"{guard} && ({name}) || ({name})", True),
            (f"{guard} && steps.archive.outputs.name", True),
        ):
            with self.subTest(value=value):
                self.assertEqual(findings([step], {"o": f"${{{{ {value} }}}}"}), {"o"} if found else set())

    def test_any_matching_conjunction_suffix_can_prove_the_upload(self):
        name = "steps.pack.outputs.name"
        steps = [{"id": step_id, "uses": "actions/upload-artifact@v7",
                  "with": {"name": f"${{{{ {expression} }}}}"}}
                 for step_id, expression in (("long", f"inputs.ready && inputs.enabled && {name}"),
                                             ("middle", f"inputs.enabled && {name}"),
                                             ("short", name))]
        for step_id, expected in (("long", set()), ("middle", set()), ("short", set()), ("other", {"o"})):
            with self.subTest(step_id=step_id):
                output = f"${{{{ steps.{step_id}.outputs.artifact-id && inputs.ready && inputs.enabled && {name} }}}}"
                self.assertEqual(findings(steps, {"o": output}), expected)

    def test_comparison_operands_can_be_grouped_in_computed_names_and_guards(self):
        profile = "steps.build.outputs.profile"
        grouped = f"format('app-debug-{{0}}', ({profile}) == ('debug'))"
        for comparison, value, found in (
            (f"{profile} == 'debug'", grouped, True),
            (f"{profile} == 'debug'", f"(steps.up.outcome) == ('success') && {grouped}", False),
            (f"{profile} == 'debug'", f"format('app-debug-{{0}}', ({profile} || 'debug') == 'debug')", False),
            (f"{profile} >= 2 != false", f"format('app-debug-{{0}}', (({profile}) >= (2)) != false)", True),
            (f"{profile} >= 2 != false", f"format('app-debug-{{0}}', {profile} >= (2 != false))", False),
        ):
            with self.subTest(value=value):
                name = f"format('app-debug-{{0}}', {comparison})"
                step = {"id": "up", "uses": "actions/upload-artifact@v7",
                        "with": {"name": f"${{{{ {name} }}}}", "if-no-files-found": "error"}}
                self.assertEqual(findings([step], {"o": f"${{{{ {value} }}}}"}), {"o"} if found else set())

    def test_upload_kind_depends_on_the_action_path(self):
        output = {"o": "${{ steps.up.outcome == 'success' && steps.a.outputs.name }}"}
        name = "${{ steps.a.outputs.name }}"
        for uses, options, found in (
            ("fork/upload-artifact@fix/build-stage-handover", {"if-no-files-found": "error"}, False),
            ("fork/upload-artifact@fix/build-stage-handover", {"mode": "save"}, True),
            ("build-stage-handover/upload-artifact@v7", {"if-no-files-found": "error"}, False),
            ("fork/actions/build-stage-handover@fix/upload-artifact", {"mode": "save"}, False),
            ("fork/download-artifact@fix/upload-artifact", {}, False),
        ):
            with self.subTest(uses=uses, options=options):
                step = {"id": "up", "uses": uses, "with": {"name": name, **options}}
                self.assertEqual(findings([step], output), {"o"} if found else set())

    def test_local_action_paths_can_contain_at_signs(self):
        name = "${{ steps.pack.outputs.name }}"
        for action in ("build-stage-handover", "upload-artifact"):
            with self.subTest(action=action):
                step = {"uses": f"./vendor@v1/actions/{action}", "with": {"name": name, "mode": "save"}}
                self.assertEqual(findings([step], {"o": name}), {"o"})

    def test_checkout_directories_do_not_determine_the_upload_kind(self):
        name = "${{ steps.pack.outputs.name }}"
        guarded = "${{ steps.up.outcome == 'success' && steps.pack.outputs.name }}"
        for path, options, uploads in (
            ("upload-artifact/actions/build-stage-handover", {"mode": "save"}, True),
            ("build-stage-handover/actions/upload-artifact", {"if-no-files-found": "error"}, True),
            ("upload-artifact/actions/download-artifact", {}, False),
        ):
            for uses in (f"./{path}", f"owner/{path}@main"):
                with self.subTest(uses=uses):
                    step = {"id": "up", "uses": uses, "with": {"name": name, **options}}
                    self.assertEqual(findings([step], {"raw": name, "guarded": guarded}), {"raw"} if uploads else set())

    def test_the_outcome_is_enough_only_when_a_missing_file_is_an_error(self):
        output = {"o": "${{ steps.up.outcome == 'success' && steps.a.outputs.name }}"}
        for option, found in (({}, True), ({"if-no-files-found": "warn"}, True),
                              ({"if-no-files-found": "ignore"}, True), ({"if-no-files-found": "error"}, False)):
            with self.subTest(option=option):
                step = {"id": "up", "uses": "actions/upload-artifact@v7",
                        "with": {"name": "${{ steps.a.outputs.name }}", **option}}
                self.assertEqual(findings([step], output), {"o"} if found else set())
        for mode, found in (("save", False), ("restore", True)):
            with self.subTest(mode=mode):
                step = {"id": "up", "uses": "./actions/build-stage-handover",
                        "with": {"mode": mode, "name": "${{ steps.a.outputs.name }}"}}
                self.assertEqual(findings([step], output), {"o"} if found else set())

    def test_workflows_and_actions_with_both_extensions_are_read(self):
        steps = "steps: [{id: a, run: x}, {uses: actions/upload-artifact@v7, with: {name: '${{ steps.a.outputs.n }}'}}]"
        workflow = f"jobs: {{call: {{uses: ./x.yml}}, j: {{outputs: {{o: '${{{{ steps.a.outputs.n }}}}'}}, {steps}}}}}"
        action = f"outputs: {{o: {{value: '${{{{ steps.a.outputs.n }}}}'}}}}\nruns: {{using: composite, {steps}}}"
        files = {".github/workflows/a.yml": workflow, ".github/workflows/b.yaml": workflow,
                 "actions/c/action.yml": action, "actions/d/action.yaml": action}
        with tempfile.TemporaryDirectory() as directory:
            for name, text in files.items():
                path = Path(directory, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            self.assertEqual(scan(Path(directory)),
                             {(name, "j" if "workflows" in name else None, "o") for name in files})

    def test_no_output_names_an_artifact_before_its_upload_succeeded(self):
        self.assertEqual(scan(), set(), "read the upload step's artifact-id or outcome first, as the top of this file shows")


if __name__ == "__main__":
    unittest.main()
