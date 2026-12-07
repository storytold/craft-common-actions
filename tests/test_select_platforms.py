"""The platform-leg selector, run on a small git repository with a stand-in cargo."""
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

ROOT = Path(__file__).resolve().parents[1]
ACTION_DIR = ROOT / 'actions/select-platforms'
SCRIPT = ACTION_DIR / 'select_platforms.py'
GATE = yaml.load((ROOT / '.github/workflows/gate.yml').read_text(), Loader=yaml.BaseLoader)

sys.path.insert(0, str(ACTION_DIR))
from select_platforms import (  # noqa: E402
    Workspace, blank_literals, has_platform_cfg, include_paths, module_paths, path_literal, relative_paths,
    platform_change, test_selection as choose_tests,
)
from rust_parser import Analysis, Value, field

EVERY = '["ubuntu-24.04","windows-latest","macos-latest"]'
SELECT = '["windows-latest","macos-latest"]'
LINUX = ['ubuntu-24.04']
ALL = json.loads(EVERY)

READ = 'crates/leaf/tests/fixtures'
CRATES = {
    # name: (source, dependencies as (name, kind, optional), declared reads)
    'leaf': ('pub fn f() {}\n// An OOXML target, not a path: "../geom/media/image1.png"\n', [], []),
    'plat': ('#[cfg(windows)]\npub fn f() {}\n', [], []),
    'user': ('pub fn g() {}\n', [('plat', None, False)], []),
    'web': ('#[cfg(not(target_family = "wasm"))]\npub fn f() {}\n', [('leaf', None, False)], []),
    'geom': ('pub fn f() {}\n', [], []),
    'shape': ('pub fn f() {}\n', [('geom', None, False)], []),
    'checker': ('pub fn f() {}\n', [('leaf', 'dev', False)], []),
    'opt': ('#[cfg(feature = "leaf")]\npub use leaf::f;\n', [('leaf', None, True)], []),
    'reader': ('#[cfg(test)]\nconst X: &[u8] = include_bytes!("../../leaf/tests/fixtures/x.bin");\n'
               'const Y: &str = "../../../../etc/passwd";\n', [], [READ]),
    'old': ('pub fn f() {}\n', [], []),
}
EVERY_MEMBER = sorted(CRATES)


class SelectPlatformsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name, 'repo')
        self.repo.mkdir()
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.email', 'test@example.com')
        self.git('config', 'user.name', 'test')
        self.write('Cargo.toml', '[workspace]\nmembers = ["crates/*"]\n')
        self.write('Cargo.lock', 'version = 4\n')
        self.write(f'{READ}/x.bin', 'fixture\n')
        self.crates = {name: (deps, reads) for name, (_, deps, reads) in CRATES.items()}
        # Members with [package.metadata.craft] reads-every-member, and the value to write.
        self.every = {}
        self.target_paths = {}
        for name, (source, _, _) in CRATES.items():
            self.write(f'crates/{name}/Cargo.toml', f'[package]\nname = "{name}"\n')
            self.write(f'crates/{name}/src/lib.rs', source)
        self.write_metadata()
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'base')

    def write_metadata(self):
        packages = []
        for name, (deps, reads) in self.crates.items():
            craft = {'reads': reads} if reads else {}
            if name in self.every:
                craft['reads-every-member'] = self.every[name]
            packages.append({'name': name, 'id': f'path+file://{name}',
                             'manifest_path': str(self.repo / f'crates/{name}/Cargo.toml'),
                             'targets': [{'kind': ['lib'], 'name': name,
                                          'src_path': str(self.repo / f'crates/{name}' /
                                                          self.target_paths.get(name, 'src/lib.rs'))}],
                             'metadata': {'craft': craft} if craft else None,
                             'dependencies': [{'name': d, 'kind': kind, 'optional': optional,
                                               'path': str(self.repo / f'crates/{d}')}
                                              for d, kind, optional in deps]})
        metadata = {'packages': packages, 'workspace_members': [p['id'] for p in packages]}
        Path(self.temp.name, 'metadata.json').write_text(json.dumps(metadata))

    def git(self, *args):
        subprocess.run(['git', *args], cwd=self.repo, check=True, capture_output=True)

    def write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def change(self, path):
        initial = '' if path.endswith('.rs') else 'new\n'
        self.write(path, (self.repo / path).read_text() + '// changed\n' if (self.repo / path).exists() else initial)
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'change')

    def invoke(self, event='pull_request', labels=(), crates='', paths='', docs='', select=SELECT,
               select_tests='true', shard_members=''):
        output = Path(self.temp.name, 'output')
        output.write_text('')
        launcher = '''
import pathlib
import subprocess
import sys
sys.path.insert(0, sys.argv[1])
import select_platforms
metadata = pathlib.Path(sys.argv[2])
original_run = subprocess.run
def run(command, **kwargs):
    if command[0] == 'cargo':
        assert command == ['cargo', 'metadata', '--no-deps', '--format-version', '1', '--offline']
        return subprocess.CompletedProcess(command, 0, stdout=metadata.read_bytes())
    return original_run(command, **kwargs)
subprocess.run = run
raise SystemExit(select_platforms.main(sys.argv[3:]))
'''
        result = subprocess.run(
            [sys.executable, '-c', launcher, str(ACTION_DIR), str(Path(self.temp.name, 'metadata.json')),
             '--os', EVERY, '--select-os', select, '--label', 'full-ci',
             '--crates', crates, '--paths', paths, '--docs', docs, '--select-tests', select_tests,
             '--shard-members', shard_members],
            cwd=self.repo, capture_output=True, text=True,
            env={**os.environ, 'EVENT': event, 'LABELS': json.dumps(list(labels)),
                 'GITHUB_OUTPUT': str(output)})
        return result, output

    def run_select(self, **kwargs):
        result, output = self.invoke(**kwargs)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        fields = dict(line.split('=', 1) for line in output.read_text().splitlines())
        fields['os'] = json.loads(fields['os'])
        return fields

    def select(self, **kwargs):
        return self.run_select(select_tests='false', **kwargs)['os']

    def selection(self, **kwargs):
        """(tests, the selected members or 'all()'/'none()', skip) for the current change."""
        fields = self.run_select(**kwargs)
        selected = fields['filter']
        if selected not in ('all()', 'none()'):
            selected = [term.removeprefix('package(=').removesuffix(')') for term in selected.split(' | ')]
        return fields['tests'], selected, fields['skip'].split()

    def test_a_crate_without_platform_code_runs_linux_only(self):
        self.change('crates/leaf/src/lib.rs')
        self.assertEqual(self.select(), LINUX)

    def test_a_wasm_only_cfg_is_not_platform_code(self):
        self.change('crates/web/src/lib.rs')
        self.assertEqual(self.select(), LINUX)

    def test_a_commented_out_platform_cfg_runs_linux_only(self):
        self.write('crates/leaf/src/lib.rs', '// #[cfg(windows)]\n/* #[cfg(unix)] */\npub fn f() {}\n')
        self.write('crates/leaf/Cargo.toml', '[package]\nname = "leaf"\n# [target.\'cfg(windows)\'.dependencies]\n')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'comments')
        self.change('crates/leaf/src/lib.rs')
        self.assertEqual(self.select(), LINUX)

    def test_a_crate_with_platform_code_runs_every_leg(self):
        self.change('crates/plat/src/lib.rs')
        self.assertEqual(self.select(), ALL)

    def test_a_crate_that_depends_on_platform_code_runs_every_leg(self):
        self.change('crates/user/src/lib.rs')
        self.assertEqual(self.select(), ALL)

    def test_the_build_setup_runs_every_leg(self):
        for path in ('Cargo.lock', 'Cargo.toml', '.github/workflows/workspace.yml', '.config/nextest.toml'):
            with self.subTest(path=path):
                self.change(path)
                self.assertEqual(self.select(), ALL)

    def test_a_file_outside_every_crate_runs_every_leg_unless_it_is_documentation(self):
        self.change('vendor/lib/src/lib.rs')
        self.assertEqual(self.select(), ALL)
        self.change('docs/guide.md')
        self.assertEqual(self.select(), LINUX)

    def test_extra_paths_and_crates_count(self):
        self.change('crates/leaf/src/lib.rs')
        self.assertEqual(self.select(crates='leaf'), ALL)
        self.assertEqual(self.select(crates='web'), LINUX)
        self.assertEqual(self.select(paths='crates/leaf/*'), ALL)

    def test_the_label_and_other_events_run_every_leg(self):
        self.change('crates/leaf/src/lib.rs')
        self.assertEqual(self.select(labels=['full-ci']), ALL)
        self.assertEqual(self.select(event='push'), ALL)
        self.assertEqual(self.select(event='schedule'), ALL)

    def test_select_os_must_leave_a_leg_and_name_known_legs(self):
        for select in (EVERY, '["freebsd"]'):
            with self.subTest(select=select):
                result = subprocess.run([sys.executable, str(SCRIPT), '--os', EVERY, '--select-os', select],
                                        cwd=self.repo, capture_output=True, text=True,
                                        env={**os.environ, 'EVENT': 'pull_request'})
                self.assertNotEqual(result.returncode, 0)


    # Test selection (--select-tests).

    def test_a_changed_leaf_crate_runs_its_tests_and_its_dependents(self):
        self.change('crates/leaf/src/lib.rs')
        tests, selected, skip = self.selection()
        # web depends on it, checker as a dev-dependency only, opt through an optional dependency.
        self.assertEqual((tests, selected), ('some', ['checker', 'leaf', 'opt', 'web']))
        self.assertEqual(skip, [m for m in EVERY_MEMBER if m not in selected])

    def test_a_changed_shared_crate_runs_every_crate_that_depends_on_it(self):
        self.change('crates/geom/src/lib.rs')
        self.assertEqual(self.selection()[:2], ('some', ['geom', 'shape']))

    def test_a_selection_of_every_member_is_all(self):
        for name in ('leaf', 'plat', 'geom', 'reader', 'old'):
            self.write(f'crates/{name}/src/lib.rs', (self.repo / f'crates/{name}/src/lib.rs').read_text() + '// changed\n')
        self.git('commit', '-q', '-am', 'change')
        self.assertEqual(self.selection(), ('all', 'all()', []))

    def test_a_fixture_selects_its_crate_and_the_crates_that_declare_reading_it(self):
        self.change(f'{READ}/x.bin')
        self.assertEqual(self.selection()[:2], ('some', ['checker', 'leaf', 'opt', 'reader', 'web']))
        self.change('crates/leaf/tests/other.rs')
        self.assertEqual(self.selection()[:2], ('some', ['checker', 'leaf', 'opt', 'web']))

    def test_a_member_manifest_runs_every_test_but_not_every_leg(self):
        self.change('crates/leaf/Cargo.toml')
        fields = self.run_select()
        self.assertEqual((fields['tests'], fields['filter'], fields['os']), ('all', 'all()', LINUX))
        self.assertIn('member manifest', fields['tests-reason'])

    def test_the_build_setup_and_files_outside_the_crates_run_every_test(self):
        for path in ('Cargo.lock', 'Cargo.toml', '.github/workflows/workspace.yml', '.config/nextest.toml',
                     'scripts/ci.sh', 'vendor/lib/src/lib.rs'):
            with self.subTest(path=path):
                self.change(path)
                self.assertEqual(self.selection(), ('all', 'all()', []))

    def test_documentation_only_runs_no_test(self):
        self.change('docs/guide.md')
        self.change('README.md')
        self.assertEqual(self.selection(), ('none', 'none()', EVERY_MEMBER))

    def test_extra_docs_globs_count_as_documentation_for_legs_and_tests(self):
        self.change('log/2026-11-20.txt')
        self.assertEqual(self.selection()[0], 'all')
        self.assertEqual(self.select(), ALL)
        self.assertEqual(self.selection(docs='log/*\nscorecard/*')[0], 'none')
        self.assertEqual(self.select(docs='log/*'), LINUX)

    def test_a_deleted_or_renamed_crate_runs_every_test(self):
        for rename in (False, True):
            with self.subTest(rename=rename):
                self.setUp()
                deps, reads = self.crates.pop('old')
                if rename:
                    self.git('mv', 'crates/old', 'crates/new')
                    self.crates['new'] = (deps, reads)
                else:
                    self.git('rm', '-q', '-r', 'crates/old')
                self.write_metadata()
                self.git('commit', '-q', '-m', 'move')
                fields = self.run_select()
                # A rename meets the new manifest first, a deletion the old crate's files.
                self.assertEqual(fields['tests'], 'all')
                self.assertIn('crates/new/Cargo.toml' if rename else 'crates/old/', fields['tests-reason'])

    def test_the_label_and_other_events_run_every_test(self):
        self.change('crates/leaf/src/lib.rs')
        self.assertEqual(self.selection(labels=['full-ci']), ('all', 'all()', []))
        for event in ('push', 'schedule', 'workflow_dispatch'):
            with self.subTest(event=event):
                self.assertEqual(self.selection(event=event), ('all', 'all()', []))

    def test_without_select_tests_every_test_runs(self):
        self.change('docs/guide.md')
        fields = self.run_select(select_tests='false')
        self.assertEqual((fields['tests'], fields['filter'], fields['skip']), ('all', 'all()', ''))

    def test_an_undeclared_or_stale_read_fails(self):
        self.change('crates/leaf/src/lib.rs')
        cases = {
            'undeclared include': ('reader', CRATES['reader'][0], []),
            'undeclared manifest join': (
                'geom', 'fn p() -> std::path::PathBuf {\n    std::path::Path::new(env!("CARGO_MANIFEST_DIR"))\n'
                '        .join("../shape/data")\n}\n', []),
            'stale declaration': ('geom', 'pub fn f() {}\n', ['crates/leaf/tests/missing']),
        }
        for case, (name, source, reads) in cases.items():
            with self.subTest(case=case):
                self.setUp()
                self.write(f'crates/{name}/src/lib.rs', source)
                self.write('crates/shape/data/x.txt', 'x\n')
                self.crates[name] = (self.crates[name][0], reads)
                self.write_metadata()
                self.git('add', '-A')
                self.git('commit', '-q', '-m', 'read')
                result, _ = self.invoke()
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn('[package.metadata.craft] reads', result.stdout + result.stderr)
                # Without test selection the leg selection does not check reads.
                self.assertEqual(self.invoke(select_tests='false')[0].returncode, 0)

    def commit_reads(self, sources, reads=None, every=None):
        """Write `sources` ({path: text}), set members' declared reads ({name: [paths]}) and
        reads-every-member values ({name: value}), and commit."""
        for path, text in sources.items():
            self.write(path, text)
        for name, declared in (reads or {}).items():
            self.crates[name] = (self.crates[name][0], declared)
        self.every.update(every or {})
        self.write_metadata()
        self.git('add', '-A')
        # The stand-in metadata is outside the repository, so a change of reads alone commits nothing.
        self.git('commit', '-q', '--allow-empty', '-m', 'reads')

    def test_a_path_module_in_another_member_is_a_read(self):
        sources = {'crates/geom/src/lib.rs': '#[path = "../../shape/src/extra.rs"]\nmod extra;\n',
                   'crates/shape/src/extra.rs': 'pub fn e() {}\n'}
        self.commit_reads(sources)
        result, _ = self.invoke()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('crates/geom/src/lib.rs: crates/shape/src/extra.rs is not declared in crates/geom/Cargo.toml',
                      result.stdout)
        self.commit_reads({}, reads={'geom': ['crates/shape/src/extra.rs']})
        self.change('crates/shape/src/extra.rs')
        # shape owns the file and depends on geom; geom compiles it.
        self.assertEqual(self.selection()[:2], ('some', ['geom', 'shape']))

    def test_a_custom_lib_root_resolves_inline_module_paths_from_its_directory(self):
        self.target_paths['geom'] = 'src/entry.rs'
        sources = {'crates/geom/Cargo.toml': '[package]\nname = "geom"\n[lib]\npath = "src/entry.rs"\n',
                   'crates/geom/src/entry.rs': 'mod inline { #[path = "../../../shape/src/extra.rs"] mod extra; }\n',
                   'crates/shape/src/extra.rs': 'pub fn e() {}\n'}
        self.commit_reads(sources)
        result, _ = self.invoke()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('crates/geom/src/entry.rs: crates/shape/src/extra.rs is not declared in crates/geom/Cargo.toml',
                      result.stdout)
        self.commit_reads({}, reads={'geom': ['crates/shape/src/extra.rs']})
        self.change('crates/shape/src/extra.rs')
        self.assertEqual(self.selection()[:2], ('some', ['geom', 'shape']))

    def test_a_path_module_in_a_file_that_uses_the_manifest_dir_is_relative_to_the_file(self):
        # From crates/shape/src the literal names shape's own crates/shape/geom/x.rs; from crates/shape
        # it would name geom's crates/geom/x.rs.
        sources = {'crates/shape/src/lib.rs': 'const D: &str = env!("CARGO_MANIFEST_DIR");\n'
                                              '#[path = "../geom/x.rs"]\nmod x;\n',
                   'crates/shape/geom/x.rs': 'pub fn x() {}\n',
                   'crates/geom/x.rs': 'pub fn x() {}\n'}
        self.commit_reads(sources)
        result, _ = self.invoke()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_member_reads_what_its_path_modules_name(self):
        # old compiles leaf's shared.rs, which compiles leaf's inner.rs and includes leaf's
        # fixture.txt: old reads all three.
        sources = {'crates/old/src/lib.rs': '#[path = "../../leaf/src/shared.rs"]\nmod shared;\n',
                   'crates/leaf/src/shared.rs': '#[path = "inner.rs"]\nmod inner;\n'
                                                'const F: &str = include_str!("fixture.txt");\n',
                   'crates/leaf/src/inner.rs': 'pub fn i() {}\n',
                   'crates/leaf/src/fixture.txt': 'fixture\n'}
        self.commit_reads(sources, reads={'old': ['crates/leaf/src/shared.rs']})
        result, _ = self.invoke()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        for read in ('crates/leaf/src/inner.rs', 'crates/leaf/src/fixture.txt'):
            self.assertIn(f'crates/leaf/src/shared.rs: {read} is not declared in crates/old/Cargo.toml', result.stdout)
        self.commit_reads({}, reads={'old': ['crates/leaf/src/shared.rs', 'crates/leaf/src/inner.rs',
                                             'crates/leaf/src/fixture.txt']})
        for changed in ('crates/leaf/src/inner.rs', 'crates/leaf/src/fixture.txt'):
            with self.subTest(changed=changed):
                self.change(changed)
                self.assertEqual(self.selection()[:2], ('some', ['checker', 'leaf', 'old', 'opt', 'web']))

    def test_a_member_that_reads_every_member_runs_for_any_member_change(self):
        # plat's tests walk the source tree (no literal names another member). Its code does not
        # change with what it reads, so user, which depends on it, is not selected for it.
        self.commit_reads({}, every={'plat': True})
        self.change('crates/geom/src/lib.rs')
        self.assertEqual(self.selection()[:2], ('some', ['geom', 'plat', 'shape']))
        # Documentation outside every member is not a member's file.
        self.change('docs/guide.md')
        self.assertEqual(self.selection()[:2], ('none', 'none()'))
        # It also covers reads into other members for the check.
        self.commit_reads({'crates/plat/src/lib.rs': 'const X: &str = include_str!("../../geom/src/lib.rs");\n'})
        self.assertEqual(self.invoke()[0].returncode, 0)

    def test_reads_every_member_must_be_true_or_false(self):
        self.commit_reads({}, every={'old': 'yes'})
        result, _ = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('crates/old/Cargo.toml: [package.metadata.craft] reads-every-member must be true or false',
                      result.stderr)

    def test_a_declared_read_of_documentation_runs_its_reader(self):
        self.commit_reads({'docs/commands.md': '# Commands\n'}, reads={'geom': ['docs/commands.md']})
        self.change('docs/commands.md')
        self.assertEqual(self.selection()[:2], ('some', ['geom', 'shape']))
        self.change('docs/guide.md')
        self.assertEqual(self.selection()[:2], ('none', 'none()'))

    def test_the_log_lists_the_skipped_members_and_why(self):
        self.change('crates/geom/src/lib.rs')
        result, _ = self.invoke()
        skipped = [m for m in EVERY_MEMBER if m not in ('geom', 'shape')]
        self.assertIn(f'tests skipped for {len(skipped)} of {len(EVERY_MEMBER)} members (2 of {len(EVERY_MEMBER)} '
                      f'members: geom and the members that depend on or read them): {" ".join(skipped)}\n',
                      result.stdout)
        self.change('Cargo.lock')
        self.assertNotIn('tests skipped', self.invoke()[0].stdout)

    # Shard selection (--shard-members).

    SHARDS = 'leaf web\ngeom shape\n(rest)\n(always)'

    def shards(self, members=SHARDS, **kwargs):
        return json.loads(self.run_select(shard_members=members, **kwargs)['shards'])

    def test_a_shard_runs_when_it_tests_a_selected_member(self):
        # leaf selects checker, leaf, opt and web: shard 1 for leaf and web, (rest) for checker and opt.
        self.change('crates/leaf/src/lib.rs')
        self.assertEqual(self.shards(), [1, 3, 4])
        self.assertIn('test shards: 1 3 4 of 4 run\ntest shards skipped: 2 (none of geom shape selected)\n',
                      self.invoke(shard_members=self.SHARDS)[0].stdout)
        self.change('crates/geom/src/lib.rs')
        self.assertEqual(self.shards(), [2, 4])
        self.assertIn('3 (no selected member outside the other shards)',
                      self.invoke(shard_members=self.SHARDS)[0].stdout)
        self.change('crates/old/src/lib.rs')
        self.assertEqual(self.shards(), [3, 4])

    def test_a_repeated_line_splits_its_members_across_shards(self):
        split = 'web leaf\nleaf web\ngeom shape\n(rest)'
        self.change('crates/web/src/lib.rs')
        self.assertEqual(self.shards(split), [1, 2])
        self.change('crates/geom/src/lib.rs')
        self.assertEqual(self.shards(split), [3])

    def test_documentation_runs_only_the_always_shards(self):
        self.change('docs/guide.md')
        self.assertEqual(self.shards(), [4])
        self.assertEqual(self.shards('leaf web\n(rest)'), [])
        self.assertIn('test shards: none of 2 run', self.invoke(shard_members='leaf web\n(rest)')[0].stdout)

    def test_every_shard_runs_when_every_test_does(self):
        self.change('Cargo.lock')
        self.assertEqual(self.shards(), [1, 2, 3, 4])
        self.change('crates/leaf/src/lib.rs')
        self.assertEqual(self.shards(labels=['full-ci']), [1, 2, 3, 4])
        # Other events read no workspace, so the names are not checked there.
        self.assertEqual(self.shards('nope\n(always)', event='push'), [1, 2])

    def test_without_shard_members_there_is_no_shards_output(self):
        self.change('crates/leaf/src/lib.rs')
        self.assertEqual(self.run_select()['shards'], '')
        self.assertNotIn('test shards', self.invoke()[0].stdout)

    def test_bad_shard_members_fail(self):
        self.change('crates/leaf/src/lib.rs')
        for members, message in (
                ('leaf web nope\n(rest)', 'not workspace members: nope'),
                ('leaf web\nweb geom\n(rest)', 'names web on lines 1 and 2; shards that split the same members '
                                               'repeat the whole line'),
                ('leaf web\nleaf\n(rest)', 'names leaf on lines 1 and 2'),
                ('(rest)\n(rest)', 'more than one (rest) line'),
                ('leaf (rest)', '(rest) must be alone on its line'),
                ('(other)', '(other) must be alone on its line'),
                ('leaf web geom shape\nchecker opt plat user\n(always)',
                 'puts these members in no shard; add them to a line or add a (rest) line: old, reader')):
            with self.subTest(members=members):
                result, _ = self.invoke(shard_members=members)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
        result, _ = self.invoke(shard_members='leaf web\n(rest)', select_tests='false')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('shard-members needs select-tests: true', result.stderr)


class PlatformCfgTests(unittest.TestCase):
    def test_consecutive_doc_comments_preserve_multiline_cfg(self):
        for marker in ('///', '//!'):
            with self.subTest(marker=marker):
                text = '\n'.join(marker + line for line in (
                    ' ```rust', ' #[cfg(', '     windows', ' )]', ' fn example() {}', ' ```'))
                self.assertTrue(has_platform_cfg(text))

    def test_predicates(self):
        cases = {
            '#[cfg(windows)]': True,
            '#[cfg(all(feature = "x", not(unix)))]': True,
            'if cfg!(target_os = "macos") {}': True,
            '#[cfg_attr(target_vendor = "apple", path = "mac.rs")]': True,
            "[target.'cfg(windows)'.dependencies]": True,
            '#[cfg(target_family = "unix")]': True,
            '#[cfg(not(target_family = "wasm"))]': False,
            '#[cfg(target_arch = "wasm32")]': False,
            '#[cfg(feature = "egui")]\nfn windows() {}': False,
            'my_cfg(windows)': False,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(has_platform_cfg(text), expected)

    def test_comments_are_not_platform_code(self):
        cases = {
            '// #[cfg(windows)]\npub fn f() {}': False,
            '//// #[cfg(windows)]': False,
            '/* #[cfg(unix)] */': False,
            '/* outer /* #[cfg(unix)] */ cfg(windows) */': False,
            '/**/ #[cfg(feature = "x")]': False,
            '/*** cfg!(target_os = "macos") */': False,
            '#[cfg(feature = "x")] // not(windows)\nfn f() {}': False,
            '#[cfg(windows)] // the Windows path': True,
            '/// ```\n/// #[cfg(windows)]\n/// ```': True,
            '//! cfg!(unix)': True,
            '/** #[cfg(windows)] */': True,
            '/*! #[cfg(windows)] */': True,
            '#[cfg/* x */(windows)]\nfn f() {}': True,
            '#[cfg_attr /* x */ (unix, path = "u.rs")]\nmod m;': True,
            'if cfg!/* x */(target_os = "macos") {}': True,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(has_platform_cfg(text), expected)

    def test_manifest_comments_are_not_platform_code(self):
        cases = {
            "# [target.'cfg(windows)'.dependencies]\n": False,
            "[dependencies] # [target.'cfg(windows)'.dependencies]\n": False,
            "[target.'cfg(windows)'.dependencies] # Windows only\n": True,
            '[target."cfg(unix)".dependencies]\n': True,
            'description = "a # b"\n[target."cfg(unix)".dependencies]\n': True,
            "description = 'a # b'\n[target.'cfg(windows)'.dependencies]\n": True,
            'description = """\n# b\n"""\n[target."cfg(unix)".dependencies]\n': True,
            'a = """word"""" # "cfg(windows)"\n': False,
            'a = """word""""" # "cfg(windows)"\n': False,
            "a = '''word'''' # 'cfg(windows)'\n": False,
            "a = '''word''''' # 'cfg(windows)'\n": False,
            'a = """word""""\n[target."cfg(unix)".dependencies]\n': True,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(has_platform_cfg(text, manifest=True), expected)


class PlatformCrateTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)

    def workspace(self, sources, roots):
        for path, text in sources.items():
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        packages = [{'name': name, 'id': name, 'manifest_path': str(self.root / name / 'Cargo.toml'),
                     'dependencies': [], 'targets': [{'src_path': str(self.root / root)}]}
                    for name, root in roots.items()]
        return Workspace(self.root, {'packages': packages, 'workspace_members': list(roots)})

    def test_non_rs_crate_roots_are_checked(self):
        sources = {'a/src/entry.inc': '#[cfg(windows)]\nfn f() {}\n', 'b/src/lib.rs': ''}
        workspace = self.workspace(sources, {'a': 'a/src/entry.inc', 'b': 'b/src/lib.rs'})
        self.assertEqual(workspace.platform_crates(sources), {'a'})

    def test_path_modules_without_rs_extensions_are_checked(self):
        sources = {'a/src/lib.rs': '#[path = "sys.inc"] mod sys;', 'a/src/sys.inc': '#[cfg(unix)]\nfn f() {}\n',
                   'b/src/lib.rs': '', 'b/src/unused.inc': '#[cfg(unix)]\nfn f() {}\n'}
        workspace = self.workspace(sources, {'a': 'a/src/lib.rs', 'b': 'b/src/lib.rs'})
        self.assertEqual(workspace.platform_crates(sources), {'a'})

    def test_cfg_attr_path_modules_are_checked(self):
        sources = {'a/src/lib.rs': '#[cfg_attr(all(), path = "sys.inc")]\nmod sys;',
                   'a/src/sys.inc': '#[cfg(unix)]\nfn f() {}\n', 'a/src/sys.rs': '',
                   'b/src/lib.rs': '#[cfg_attr(feature = "x", path = "alt.rs")]\nmod sys;',
                   'b/src/sys.rs': '#[cfg(windows)]\nfn f() {}\n', 'b/src/alt.rs': '',
                   'c/src/lib.rs': ''}
        workspace = self.workspace(sources, {'a': 'a/src/lib.rs', 'b': 'b/src/lib.rs', 'c': 'c/src/lib.rs'})
        self.assertEqual(workspace.platform_crates(sources), {'a', 'b'})

    def test_every_cfg_attr_path_on_a_module_is_checked(self):
        cases = {
            'two attributes': '#[cfg_attr(feature = "a", path = "one.inc")]\n'
                              '#[cfg_attr(feature = "b", path = "two.inc")]\nmod sys;',
            'nested predicate': '#[cfg_attr(all(any(not(feature = "a"), feature = "b"), feature = "c"), '
                                'path = "two.inc")]\nmod sys;',
            'inline module': '#[cfg_attr(feature = "a", path = "alt")]\nmod outer { #[path = "two.inc"] mod sys; }',
            'nested attribute': '#[cfg_attr(feature = "a", cfg_attr(feature = "b", path = "two.inc"))]\nmod sys;',
        }
        for name, root in cases.items():
            with self.subTest(name=name):
                sources = {'a/src/lib.rs': root, 'a/src/one.inc': '', 'a/src/alt/two.inc': '#[cfg(unix)]\nfn f() {}\n',
                           'a/src/two.inc': '#[cfg(unix)]\nfn f() {}\n', 'b/src/lib.rs': ''}
                workspace = self.workspace(sources, {'a': 'a/src/lib.rs', 'b': 'b/src/lib.rs'})
                self.assertEqual(workspace.platform_crates(sources), {'a'})

    def test_an_earlier_path_attribute_shadows_a_cfg_attr_path(self):
        sources = {'a/src/lib.rs': '#[path = "one.inc"]\n#[cfg_attr(feature = "a", path = "two.inc")]\nmod sys;',
                   'a/src/one.inc': '', 'a/src/two.inc': '#[cfg(unix)]\nfn f() {}\n', 'b/src/lib.rs': ''}
        workspace = self.workspace(sources, {'a': 'a/src/lib.rs', 'b': 'b/src/lib.rs'})
        self.assertEqual(workspace.platform_crates(sources), set())

    def test_a_shared_file_marks_every_member_that_compiles_it(self):
        sources = {'a/src/lib.rs': '#[path = "../../b/src/sys.rs"] mod sys;',
                   'b/src/lib.rs': 'mod sys;', 'b/src/sys.rs': '#[cfg(windows)]\nfn f() {}\n',
                   'c/src/lib.rs': ''}
        workspace = self.workspace(sources, {'a': 'a/src/lib.rs', 'b': 'b/src/lib.rs', 'c': 'c/src/lib.rs'})
        self.assertEqual(workspace.platform_crates(sources), {'a', 'b'})

    def test_each_member_follows_only_the_module_context_it_compiles_a_shared_file_in(self):
        # a compiles shared.rs as a #[path] module, so its `mod inner;` is b/src/inner.rs; b compiles
        # it as an ordinary module, so the same declaration is b/src/shared/inner.rs.
        sources = {'a/src/lib.rs': '#[path = "../../b/src/shared.rs"] mod shared;',
                   'b/src/lib.rs': 'mod shared;', 'b/src/shared.rs': 'mod inner;',
                   'b/src/inner.rs': '', 'b/src/shared/inner.rs': '#[cfg(windows)]\nfn f() {}\n'}
        workspace = self.workspace(sources, {'a': 'a/src/lib.rs', 'b': 'b/src/lib.rs'})
        self.assertEqual(workspace.platform_crates(sources), {'b'})
        workspace.reads['a'] = ['b/src/shared.rs', 'b/src/inner.rs']
        self.assertEqual(workspace.undeclared_reads(sources), [])
        self.assertEqual(workspace.compilers(sources)['b/src/shared/inner.rs'], {'b'})
        self.assertEqual(workspace.compilers(sources)['b/src/inner.rs'], {'a', 'b'})

    def test_one_file_naming_a_module_both_ways_keeps_both_contexts(self):
        # lib.rs names x.rs as an ordinary module and as a #[path] module. As a #[path] module its
        # `mod inner;` is b/src/inner.rs, so a, which compiles lib.rs through #[path], reaches it.
        sources = {'a/src/lib.rs': '#[path = "../../b/src/wrap.rs"] mod wrap;',
                   'b/src/lib.rs': '', 'b/src/wrap.rs': 'mod x;\n#[path = "x.rs"] mod alias;',
                   'b/src/wrap/x.rs': '', 'b/src/x.rs': 'mod inner;',
                   'b/src/inner.rs': '#[cfg(windows)]\nfn f() {}\n', 'b/src/x/inner.rs': ''}
        workspace = self.workspace(sources, {'a': 'a/src/lib.rs', 'b': 'b/src/lib.rs'})
        self.assertEqual(workspace.compilers(sources)['b/src/inner.rs'], {'a', 'b'})
        self.assertEqual(workspace.platform_crates(sources), {'a', 'b'})

    def test_a_changed_target_root_in_another_member_selects_the_member_that_declares_it(self):
        sources = {'a/Cargo.toml': '[lib]\npath = "../b/src/shared.rs"\n', 'b/src/lib.rs': '',
                   'b/src/shared.rs': '', 'c/src/lib.rs': ''}
        workspace = self.workspace(sources, {'a': 'b/src/shared.rs', 'b': 'b/src/lib.rs', 'c': 'c/src/lib.rs'})
        tests, _, selected = choose_tests(['b/src/shared.rs'], (), (), workspace)
        self.assertEqual((tests, selected), ('some', {'a', 'b'}))

    def test_a_crate_root_named_as_an_ordinary_module_resolves_as_one(self):
        # a's crate root is b/src/shared.rs; c compiles the same file as the ordinary module `shared`,
        # whose `mod nested;` is b/src/shared/nested.rs.
        sources = {'b/src/lib.rs': '', 'b/src/shared.rs': 'mod nested;', 'b/src/nested.rs': '',
                   'b/src/shared/nested.rs': '', 'b/src/wrap.rs': 'mod shared;',
                   'c/src/lib.rs': '#[path = "../../b/src/wrap.rs"] mod wrap;'}
        workspace = self.workspace(sources, {'a': 'b/src/shared.rs', 'b': 'b/src/lib.rs', 'c': 'c/src/lib.rs'})
        compilers = workspace.compilers(sources)
        self.assertEqual(compilers['b/src/shared/nested.rs'], {'b', 'c'})
        self.assertEqual(compilers['b/src/nested.rs'], {'a', 'b'})

    def test_a_changed_crate_root_under_a_documentation_path_selects_its_member(self):
        sources = {'a/Cargo.toml': '[lib]\npath = "../docs/entry.rs"\n', 'docs/entry.rs': '', 'b/src/lib.rs': ''}
        workspace = self.workspace(sources, {'a': 'docs/entry.rs', 'b': 'b/src/lib.rs'})
        tests, _, selected = choose_tests(['docs/entry.rs'], (), (), workspace)
        self.assertEqual((tests, selected), ('some', {'a'}))

    def test_every_member_that_compiles_a_changed_file_is_selected(self):
        sources = {'a/src/lib.rs': '#[path = "../../docs/root.rs"] mod root;', 'docs/root.rs': '',
                   'b/Cargo.toml': '[lib]\npath = "../docs/root.rs"\n', 'c/src/lib.rs': '',
                   'shared/root.rs': '', 'c/src/main.rs': 'include!("../../shared/root.rs");'}
        workspace = self.workspace(sources, {'a': 'a/src/lib.rs', 'b': 'docs/root.rs', 'c': 'c/src/lib.rs'})
        compilers = workspace.compiled_sources(sources)['compilers']
        tests, _, selected = choose_tests(['docs/root.rs'], (), (), workspace, compilers)
        self.assertEqual((tests, selected), ('some', {'a', 'b'}))
        # Outside documentation, a file outside every member still runs every test: another member
        # can read it as data without declaring it.
        self.assertEqual(choose_tests(['shared/root.rs'], (), (), workspace, compilers)[0], 'all')

    def test_a_changed_file_that_a_platform_member_includes_runs_every_leg(self):
        sources = {'a/src/lib.rs': 'include!("../../docs/helper.rs");',
                   'docs/helper.rs': '#[cfg(windows)]\nfn f() {}\n', 'b/src/lib.rs': ''}
        workspace = self.workspace(sources, {'a': 'a/src/lib.rs', 'b': 'b/src/lib.rs'})
        repo = SimpleNamespace(workspace=workspace, tracked=list(sources),
                               compiled=workspace.compiled_sources(sources))
        self.assertEqual(platform_change(['docs/helper.rs'], (), (), (), repo),
                         (True, 'docs/helper.rs compiles in a, which has platform code or depends on a crate that does'))

    def test_module_files_are_loaded_from_every_context(self):
        # b/src/shared.rs is a's crate root and b's ordinary module `shared`; its inline module's
        # #[path] names b/src/inline/stuff.inc for a and b/src/shared/inline/stuff.inc for b.
        sources = {'b/src/lib.rs': 'mod shared;', 'b/src/shared.rs': 'mod inline { #[path = "stuff.inc"] mod stuff; }',
                   'b/src/inline/stuff.inc': '', 'b/src/shared/inline/stuff.inc': '#[cfg(windows)]\nfn f() {}\n',
                   'c/src/lib.rs': ''}
        workspace = self.workspace(sources, {'a': 'b/src/shared.rs', 'b': 'b/src/lib.rs', 'c': 'c/src/lib.rs'})
        compilers = workspace.compiled_sources(sources)['compilers']
        self.assertEqual(compilers['b/src/shared/inline/stuff.inc'], {'b'})
        self.assertEqual(compilers['b/src/inline/stuff.inc'], {'a', 'b'})
        self.assertEqual(workspace.platform_crates(sources), {'b'})

    def test_a_file_loaded_only_through_path_is_not_followed_as_an_ordinary_module(self):
        # Nothing declares `mod shared;`, so only a's #[path] context compiles shared.rs, and its
        # `mod inner;` is b/src/inner.rs. b/src/shared/inner.rs belongs to the nested member n.
        sources = {'a/src/lib.rs': '#[path = "../../b/src/shared.rs"] mod shared;', 'b/src/lib.rs': '',
                   'b/src/shared.rs': 'mod inner;', 'b/src/inner.rs': '', 'b/src/shared/inner.rs': ''}
        workspace = self.workspace(sources, {'a': 'a/src/lib.rs', 'b': 'b/src/lib.rs', 'n': 'b/src/shared/inner.rs'})
        workspace.dirs['n'] = 'b/src/shared'
        workspace.reads['a'] = ['b/src/shared.rs', 'b/src/inner.rs']
        self.assertEqual(workspace.undeclared_reads(sources), [])
        self.assertEqual(workspace.compilers(sources)['b/src/inner.rs'], {'a', 'b'})

    def test_a_declared_mod_rs_crate_root_is_followed_before_other_files(self):
        # z's crate root is a/src/z/mod.rs, which loads a.rs through #[path], so a.rs's inline
        # module resolves from a/src/inner. Nothing compiles a.rs as an ordinary module, so
        # a/src/a/inner/child is not compiled.
        sources = {'a/src/z/mod.rs': '#[path = "../a.rs"] mod a;',
                   'a/src/a.rs': 'mod inner { #[path = "child"] mod child; }',
                   'a/src/inner/child': '', 'a/src/a/inner/child': '#[cfg(windows)]\nfn f() {}\n'}
        workspace = self.workspace(sources, {'z': 'a/src/z/mod.rs'})
        workspace.dirs['z'] = 'a'
        compilers = workspace.compiled_sources(sources)['compilers']
        self.assertEqual(compilers.get('a/src/inner/child'), {'z'})
        self.assertNotIn('a/src/a/inner/child', compilers)
        self.assertEqual(workspace.platform_crates(sources), set())

    def test_an_all_cfg_attr_path_replaces_the_default_module_file(self):
        # The default file a/src/child/mod.rs belongs to the nested member n, but `all()` always
        # applies the path, so a never compiles or reads it.
        sources = {'a/src/lib.rs': '#[cfg_attr(all(), path = "x.inc")] mod child;', 'a/src/x.inc': '',
                   'a/src/child/mod.rs': ''}
        workspace = self.workspace(sources, {'a': 'a/src/lib.rs', 'n': 'a/src/child/mod.rs'})
        workspace.dirs['n'] = 'a/src/child'
        self.assertEqual(workspace.undeclared_reads(sources), [])
        self.assertEqual(workspace.compilers(sources)['a/src/child/mod.rs'], {'n'})

    def test_a_target_root_outside_every_member_marks_the_member_that_declares_it(self):
        sources = {'a/Cargo.toml': '[lib]\npath = "../shared/lib.rs"\n',
                   'shared/lib.rs': '#[cfg(windows)]\nfn f() {}\n', 'b/src/lib.rs': ''}
        workspace = self.workspace(sources, {'a': 'shared/lib.rs', 'b': 'b/src/lib.rs'})
        self.assertEqual(workspace.platform_crates(sources), {'a'})

    def test_the_reason_names_whole_tree_readers_apart_from_dependency_seeds(self):
        packages = [{'name': name, 'id': name, 'manifest_path': str(self.root / name / 'Cargo.toml'),
                     'dependencies': [{'name': d} for d in deps],
                     'metadata': {'craft': {'reads-every-member': True}} if name == 'audit' else None}
                    for name, deps in (('a', []), ('b', ['a']), ('audit', []), ('c', []))]
        workspace = Workspace(self.root, {'packages': packages, 'workspace_members': ['a', 'b', 'audit', 'c']})
        tests, reason, selected = choose_tests(['a/src/lib.rs'], (), (), workspace)
        self.assertEqual((tests, selected), ('some', {'a', 'b', 'audit'}))
        self.assertEqual(reason, '3 of 4 members: a and the members that depend on or read them; '
                                 'audit, which reads every member')
        tests, reason, selected = choose_tests(['c/src/lib.rs'], (), (), workspace)
        self.assertEqual((tests, selected), ('some', {'c', 'audit'}))
        tests, reason, selected = choose_tests(['a/src/lib.rs', 'c/src/lib.rs'], (), (), workspace)
        self.assertEqual((tests, selected), ('all', None))
        self.assertEqual(reason, 'every member depends on a, c; audit reads every member')
        plain = self.workspace({'a/src/lib.rs': ''}, {'a': 'a/src/lib.rs', 'b': 'b/src/lib.rs'})
        self.assertEqual(choose_tests(['a/src/lib.rs'], (), (), plain)[1],
                         '1 of 2 members: a and the members that depend on or read them')

    def test_manifests_with_platform_dependencies_are_checked(self):
        sources = {'a/src/lib.rs': '', 'a/Cargo.toml': "[target.'cfg(windows)'.dependencies]\n",
                   'b/src/lib.rs': '', 'b/Cargo.toml': "# [target.'cfg(windows)'.dependencies]\n"}
        workspace = self.workspace(sources, {'a': 'a/src/lib.rs', 'b': 'b/src/lib.rs'})
        self.assertEqual(workspace.platform_crates(sources), {'a'})


class ReadPathTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        previous = Path.cwd()
        os.chdir(root)
        self.addCleanup(os.chdir, previous)
        packages = [{'name': name, 'id': name, 'manifest_path': str(root / name / 'Cargo.toml'),
                     'dependencies': [], 'metadata': {'craft': {'reads': reads}}}
                    for name, reads in (('a', ['b/src/shared.rs']), ('b', []))]
        self.workspace = Workspace(root, {'packages': packages, 'workspace_members': ['a', 'b']})
        self.sources = {'a/src/lib.rs': '#[path = "../../b/src/shared.rs"] mod shared;',
                        'b/src/shared.rs': ''}
        for path, text in self.sources.items():
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)

    def test_runtime_reads_with_control_characters_are_not_dropped(self):
        for spelling in (r'line\rbreak', r'line\nbreak', r'null\0byte'):
            with self.subTest(spelling=spelling):
                text = '#[test] fn t() { std::fs::read("../b/' + spelling + '.txt"); }'
                selected = list(relative_paths('a/tests/t.rs', text, 'a', cwd_relative=True))
                analysis = Analysis('a/tests/t.rs', text, 'a', cwd_relative=True).run()
                self.assertTrue(selected or analysis.uncertainties)

    def test_custom_query_results_passed_to_readers_are_not_dropped(self):
        for reader in ('std::fs::read', 'std::fs::File::open'):
            with self.subTest(reader=reader):
                text = ('struct Fixture { path: &\'static str } '
                        'impl Fixture { fn count(&self) -> &str { self.path } } '
                        '#[test] fn t() { let p = "../b/fixture.txt"; p.len(); '
                        'let fixture = Fixture { path: p }; ' + reader + '(fixture.count()); }')
                selected = list(relative_paths('a/tests/t.rs', text, 'a', cwd_relative=True))
                analysis = Analysis('a/tests/t.rs', text, 'a', cwd_relative=True).run()
                self.assertTrue(selected or analysis.uncertainties)

    def test_escaped_path_literals_are_decoded(self):
        cases = (
            (r'\x66ixture', 'fixture'),
            (r'\u{000066}ixture', 'fixture'),
            (r'\u{1_f980}', '🦀'),
            (r'back\\slash', 'back\\slash'),
            (r'quote\"', 'quote"'),
            (r"quote\'", "quote'"),
            (r'line\nbreak', 'line\nbreak'),
            (r'carriage\rreturn', 'carriage\rreturn'),
            (r'tab\tstop', 'tab\tstop'),
            ('fixtu\\\n \t\n  re', 'fixture'),
            ('fixtu\\\r\n \t\n  re', 'fixture'),
        )
        self.assertEqual(path_literal(r'"null\0byte"'), 'null\0byte')
        for spelling, decoded in cases:
            for template, parse in (('include_str!({});', include_paths),
                                    ('include_bytes!({});', include_paths),
                                    ('#[path = {}] mod shared;', module_paths)):
                with self.subTest(spelling=spelling, template=template):
                    token = f'"../../b/{spelling}.txt"'
                    self.assertEqual(list(parse('a/src/lib.rs', template.format(token))),
                                     [f'b/{decoded}.txt'])
                    for hashes in ('', '#', '##'):
                        if not hashes and '"' in spelling:
                            continue
                        token = f'r{hashes}"../../b/{spelling}.txt"{hashes}'
                        self.assertEqual(list(parse('a/src/lib.rs', template.format(token))),
                                         [f'b/{spelling}.txt'])

    def test_unknown_path_escapes_are_left_out(self):
        for escape in (r'\q', r'\xFF', r'\x6', r'\u{}', r'\u{_66}', r'\u{D800}',
                       r'\u{110000}', r'\u{0000066}'):
            with self.subTest(escape=escape):
                self.assertEqual(list(include_paths('a/src/lib.rs',
                                                    f'include_str!("../../b/{escape}");')), [])
                source = f'#[path = "../../b/{escape}"] mod shared;'
                self.assertEqual(list(module_paths('a/src/lib.rs', source)), [])
                self.assertEqual(list(module_paths('a/src/lib.rs', source,
                                                   sources={'a/src/shared.rs': ''})), [])
                source = f'#[path = "{escape}"] mod inline {{ #[path = "x.rs"] mod x; }}'
                self.assertEqual(list(module_paths('a/src/lib.rs', source)), [])

    def test_inline_module_directories_decode_escapes(self):
        source = r'#[path = "\x66iles"] mod inline { #[path = "shared.rs"] mod shared; }'
        self.assertEqual(list(module_paths('a/src/lib.rs', source)), ['a/src/files/shared.rs'])

    def test_decoded_reads_match_tracked_files_and_declarations(self):
        sources = {**self.sources, 'b/fixture.txt': 'fixture'}
        Path('b/fixture.txt').write_text('fixture')
        for template in ('include_str!("../../b/\\x66ixture.txt");',
                         '#[path = "../../b/\\u{66}ixture.txt"] mod shared;'):
            with self.subTest(template=template):
                Path('a/src/lib.rs').write_text(template)
                self.workspace.reads['a'] = []
                self.assertEqual(self.workspace.undeclared_reads(sources),
                                 [('a/src/lib.rs', 'b/fixture.txt', 'a')])
                self.workspace.reads['a'] = ['b/fixture.txt']
                self.assertEqual(self.workspace.undeclared_reads(sources), [])

    def test_blanked_sources_are_reused_only_within_one_read_check(self):
        import select_platforms

        source = 'include_str!("fixture.txt");'
        Path('b/src/shared.rs').write_text(source)
        with patch('select_platforms.blank_literals', wraps=select_platforms.blank_literals) as blank:
            self.assertEqual(self.workspace.undeclared_reads(self.sources),
                             [('b/src/shared.rs', 'b/src/fixture.txt', 'a')])
            for text in (self.sources['a/src/lib.rs'], source):
                self.assertEqual([call.args[0] for call in blank.call_args_list].count(text), 1)
        Path('b/src/shared.rs').write_text('')
        self.assertEqual(self.workspace.undeclared_reads(self.sources), [])

    def test_path_modules_without_rs_extensions_are_followed_to_any_depth(self):
        sources = {
            'a/src/lib.rs': '#[path = "../../b/src/shared.inc"] mod shared;',
            'b/src/shared.inc': '#[path = "inner"] mod inner;'
                                'include_str!("../../c/fixture.txt");',
            'b/src/inner': '#[path = "leaf.inc"] mod leaf;',
            'b/src/leaf.inc': 'include_bytes!("../../c/fixture.txt");',
            'c/fixture.txt': 'fixture',
            'b/src/unused.inc': 'include_str!("../../c/unused.txt");',
        }
        self.workspace.dirs['c'] = 'c'
        self.workspace.reads.update({'a': ['b/src'], 'b': ['c'], 'c': []})
        for path, source in sources.items():
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source)
        self.assertEqual(sorted(self.workspace.undeclared_reads(sources)),
                         [('b/src/leaf.inc', 'c/fixture.txt', 'a'),
                          ('b/src/shared.inc', 'c/fixture.txt', 'a')])
        self.workspace.reads['a'].append('c/fixture.txt')
        self.assertEqual(self.workspace.undeclared_reads(sources), [])

    def test_a_file_only_a_provisional_context_names_is_not_compiled(self):
        # inner.rs compiles only as bridge.inc's #[path] module, so its child is a/src/m/child.inc.
        # Read as an ordinary module before bridge.inc loads, it names a/src/inner/m/child.inc.
        sources = {
            'a/src/lib.rs': '#[path = "bridge.inc"] mod bridge;',
            'a/src/bridge.inc': '#[path = "inner.rs"] mod inner;',
            'a/src/inner.rs': 'mod m { #[path = "child.inc"] mod c; }',
            'a/src/m/child.inc': '',
            'a/src/inner/m/child.inc': 'include_str!("../../../../c/fixture.txt");',
            'c/fixture.txt': 'fixture',
        }
        self.workspace.dirs['c'] = 'c'
        self.workspace.reads.update({'a': [], 'b': [], 'c': []})
        for path, source in sources.items():
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source)
        compiled = self.workspace.compiled_sources(sources)
        self.assertNotIn('a/src/inner/m/child.inc', compiled['sources'])
        self.assertEqual(self.workspace.undeclared_reads(sources, compiled), [])
        # A provisional file that names itself still compiles nowhere.
        sources['a/src/inner/m/child.inc'] += '#[path = "child.inc"] mod again;'
        Path('a/src/inner/m/child.inc').write_text(sources['a/src/inner/m/child.inc'])
        compiled = self.workspace.compiled_sources(sources)
        self.assertNotIn('a/src/inner/m/child.inc', compiled['sources'])
        self.assertEqual(self.workspace.undeclared_reads(sources, compiled), [])

    def test_include_text_in_comments_and_strings_is_not_a_read(self):
        cases = (
            '// include_str!("unused.txt")\n',
            '/* include_bytes!("unused.txt") /* nested */ */',
            r'const S: &str = "include_str!(\"unused.txt\")";',
            'const S: &str = r#"include_str!("unused.txt")"#;',
            'const S: &str = r##"include_bytes!(r#"unused.txt"#)"##;',
        )
        for source in cases:
            with self.subTest(source=source):
                Path('b/src/shared.rs').write_text(source)
                self.assertEqual(self.workspace.undeclared_reads(self.sources), [])

    def test_non_rs_metadata_crate_roots_are_checked(self):
        root = Path.cwd()
        packages = [{'name': name, 'id': name, 'manifest_path': str(root / name / 'Cargo.toml'),
                     'dependencies': [], 'targets': [{'src_path': str(root / source)}]}
                    for name, source in (('a', 'a/src/entry.inc'), ('b', 'b/src/lib.rs'))]
        workspace = Workspace(root, {'packages': packages, 'workspace_members': ['a', 'b']})
        sources = {'a/src/entry.inc': 'mod inner;',
                   'a/src/inner.rs': 'include_str!("../../b/fixture.txt");',
                   'b/src/lib.rs': '', 'b/fixture.txt': 'fixture',
                   'a/src/unused.inc': 'include_str!("../../b/unused.txt");'}
        for path, source in sources.items():
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source)
        self.assertEqual(workspace.undeclared_reads(sources),
                         [('a/src/inner.rs', 'b/fixture.txt', 'a')])
        Path('a/src/entry.inc').write_text('include_str!("../../b/fixture.txt");')
        self.assertIn(('a/src/entry.inc', 'b/fixture.txt', 'a'),
                      workspace.undeclared_reads(sources))
        workspace.reads['a'] = ['b/fixture.txt']
        self.assertEqual(workspace.undeclared_reads(sources), [])
        self.assertEqual(workspace.undeclared_reads(set(sources) - {'a/src/entry.inc'}), [])

    def test_relative_literals_in_comments_and_strings_are_not_reads(self):
        for source in (
                '// include_str!("../../b/unused.txt")\n',
                '/* "../b/unused.txt" /* nested */ */',
                'const S: &str = r#"include_str!("../../b/unused.txt")"#;',
                'const S: &str = r#""../b/unused.txt""#;'):
            with self.subTest(source=source):
                source = 'const D: &str = env!("CARGO_MANIFEST_DIR");\n' + source
                self.assertEqual(list(relative_paths('a/src/lib.rs', source, 'a')), [])
        self.assertEqual(list(relative_paths('a/src/lib.rs', 'include_str!("../../b/used.txt")', 'a')),
                         ['b/used.txt'])
        self.assertEqual(list(relative_paths('a/src/lib.rs',
                                            'env!("CARGO_MANIFEST_DIR"); "../b/used.txt"', 'a')),
                         ['b/used.txt'])

    def test_shared_path_modules_follow_ordinary_modules(self):
        for shared in ('shared.rs', 'mod.rs'):
            for inner in ('inner.rs', 'inner/mod.rs'):
                with self.subTest(shared=shared, inner=inner):
                    shared_path = 'b/src/' + shared
                    inner_path = 'b/src/' + inner
                    child_path = 'b/src/inner/child.rs'
                    sources = {
                        'a/src/lib.rs': f'#[path = "../../b/src/{shared}"] mod shared;',
                        shared_path: 'mod inner; mod inline { mod nested; }'
                                     ' // mod ignored;\nconst S: &str = "mod ignored;";',
                        inner_path: 'pub(crate) mod child;',
                        child_path: '',
                        'b/src/inline/nested.rs': '',
                        'b/src/ignored.rs': '',
                        'b/src/shared/inner.rs': '',
                    }
                    self.workspace.reads['a'] = [shared_path]
                    for path, source in sources.items():
                        target = Path(path)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(source)
                    compiled = self.workspace.compilers(sources)
                    for path in (shared_path, inner_path, child_path, 'b/src/inline/nested.rs'):
                        self.assertEqual(compiled[path], {'a', 'b'})
                    for path in ('b/src/ignored.rs', 'b/src/shared/inner.rs'):
                        self.assertEqual(compiled[path], {'b'})
                    problems = self.workspace.undeclared_reads(sources)
                    self.assertIn((shared_path, inner_path, 'a'), problems)
                    self.assertIn((inner_path, child_path, 'a'), problems)
                    self.workspace.reads['a'] = ['b/src']
                    self.assertEqual(self.workspace.undeclared_reads(sources), [])

    def test_shared_inline_path_targets_use_tracked_module_contexts(self):
        sources = {
            **self.sources,
            'b/src/shared.rs': 'mod inline { #[path="../../../c/x.rs"] mod x; }',
            'c/x.rs': '',
        }
        self.workspace.dirs['c'] = 'c'
        self.workspace.reads['c'] = []
        self.workspace.reads['a'] = ['b/src/shared.rs', 'c/x.rs']
        self.workspace.reads['b'] = ['c/x.rs']
        for path, source in sources.items():
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source)
        self.assertEqual(self.workspace.undeclared_reads(sources), [])
        self.workspace.reads['a'].remove('c/x.rs')
        self.assertIn(('b/src/shared.rs', 'c/x.rs', 'a'),
                      self.workspace.undeclared_reads(sources))
        self.workspace.reads['a'].append('c/x.rs')
        sources['b/c/x.rs'] = ''
        Path('b/c').mkdir(parents=True)
        Path('b/c/x.rs').write_text('')
        targets = self.workspace.module_targets(sources)
        self.assertEqual(set(targets['b/src/shared.rs']), {'c/x.rs', 'b/c/x.rs'})
        # a compiles shared.rs only as a #[path] module, so only b's ordinary context names b/c/x.rs.
        self.assertEqual(self.workspace.undeclared_reads(sources), [])
        self.assertEqual(self.workspace.compilers(sources)['b/c/x.rs'], {'b'})

    def test_a_file_only_path_loads_has_no_ordinary_module_targets(self):
        sources = {'a/src/lib.rs': '#[path = "shared.rs"] mod shared;', 'a/src/shared.rs': 'mod inner;',
                   'a/src/inner.rs': '', 'a/src/shared/inner.rs': ''}
        for path, source in sources.items():
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(source)
        graph = self.workspace.module_graph(sources)
        self.assertEqual(graph[('a/src/shared.rs', True)], [('a/src/inner.rs', False)])
        self.assertNotIn(('a/src/shared.rs', False), graph)

    def test_a_custom_include_macro_is_not_file_relative(self):
        for open_, close in (('(', ')'), ('[', ']'), ('{', '}')):
            with self.subTest(delimiter=open_):
                source = f'const D: &str = env!("CARGO_MANIFEST_DIR");\ncustom_include_str!{open_}"../b/x.txt"{close};'
                self.assertEqual(list(relative_paths('a/src/lib.rs', source, 'a')), ['b/x.txt'])

    def test_shared_sources_keep_ordinary_module_targets(self):
        sources = {
            **self.sources,
            'b/src/shared.rs': 'mod inner;',
            'b/src/inner.rs': '',
            'b/src/shared/inner.rs': '',
            'b/src/wrapper.rs': 'mod shared;',
            'c/src/lib.rs': '#[path = "../../b/src/wrapper.rs"] mod wrapper;',
        }
        self.workspace.dirs['c'] = 'c'
        # C compiles shared.rs as an ordinary module, so its `mod inner;` is b/src/shared/inner.rs
        # alone; A loads shared.rs through #[path] and reads b/src/inner.rs.
        self.workspace.reads['c'] = ['b/src/wrapper.rs', 'b/src/shared.rs']
        self.workspace.reads['a'] = ['b/src']
        for path, source in sources.items():
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source)
        targets = self.workspace.module_targets(sources)
        self.assertEqual(set(targets['b/src/shared.rs']),
                         {'b/src/inner.rs', 'b/src/shared/inner.rs'})
        self.assertEqual(self.workspace.undeclared_reads(sources),
                         [('b/src/shared.rs', 'b/src/shared/inner.rs', 'c')])
        self.workspace.reads['c'].append('b/src/shared/inner.rs')
        self.assertEqual(self.workspace.undeclared_reads(sources), [])

    def test_escaped_manifest_relative_literals_are_reads(self):
        manifest = 'const D: &str = env!("CARGO_MANIFEST_DIR");\n'
        for literal in (r'"/../b/\x66ixture.txt"', r'"/\x2e./b/fixture.txt"', r'"/..\u{2f}b/fixture.txt"',
                        r'"/.\u{0_02_E}/b/fixture.txt"', r'"\u{2e}\x2E\u{002F}b/fixture.txt"',
                        '"/../b/\\\n    fixture.txt"', '"/.\\\n    ./b/fixture.txt"', r'"../b/fi\x78ture.txt"',
                        r'"../b/\u{66}ixture.txt"', r'b"/../b/\x66ixture.txt"', r'c"/../b/\x66ixture.txt"',
                        '"/../b/fixture.txt"', 'b"/../b/fixture.txt"', 'c"/../b/fixture.txt"',
                        'r"/../b/fixture.txt"', 'br#"/../b/fixture.txt"#', 'cr##"/../b/fixture.txt"##'):
            with self.subTest(literal=literal):
                source = f'{manifest}const P: &str = concat!(env!("CARGO_MANIFEST_DIR"), {literal});\n'
                self.assertEqual(list(relative_paths('crates/a/src/lib.rs', source, 'crates/a')),
                                 ['crates/b/fixture.txt'])
        for literal in (r'"/..\q/b/fixture.txt"', r'"\x2e/b/fixture.txt"', r'"../b/\nfixture.txt"'):
            with self.subTest(literal=literal):
                self.assertEqual(list(relative_paths('crates/a/src/lib.rs', manifest + literal, 'crates/a')), [])

    def test_escaped_manifest_relative_reads_must_be_declared(self):
        Path('b/fixture.txt').write_text('fixture')
        sources = {**self.sources, 'b/fixture.txt': 'fixture',
                   'a/src/lib.rs': 'const P: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/../b/\\x66ixture.txt");'}
        Path('a/src/lib.rs').write_text(sources['a/src/lib.rs'])
        self.assertEqual(self.workspace.undeclared_reads(sources), [('a/src/lib.rs', 'b/fixture.txt', 'a')])
        self.workspace.reads['a'] = ['b/fixture.txt']
        self.assertEqual(self.workspace.undeclared_reads(sources), [])

    def test_raw_include_paths_in_shared_sources_are_reads(self):
        for macro in ('include_str', 'include_bytes'):
            for hashes in ('', '#', '##'):
                with self.subTest(macro=macro, hashes=hashes):
                    Path('b/src/shared.rs').write_text(f'{macro}!(r{hashes}"fixture.txt"{hashes});')
                    self.assertEqual(self.workspace.undeclared_reads(self.sources),
                                     [('b/src/shared.rs', 'b/src/fixture.txt', 'a')])

    def test_raw_include_paths_are_relative_to_the_file_beside_the_manifest_dir(self):
        for macro in ('include_str', 'include_bytes'):
            for hashes in ('', '#', '##'):
                with self.subTest(macro=macro, hashes=hashes):
                    source = ('const D: &str = env!("CARGO_MANIFEST_DIR");\n'
                              f'{macro}!(r{hashes}"../b/x.txt"{hashes});')
                    self.assertEqual(list(relative_paths('crates/a/src/lib.rs', source, 'crates/a')),
                                     ['crates/a/b/x.txt'])

    def test_blanked_comments_and_byte_strings_keep_only_string_delimiters(self):
        self.assertEqual(blank_literals('a // the "x"\nb'), 'a ' + ' ' * 10 + '\nb')
        self.assertEqual(blank_literals('b"xy" "z"'), 'b"  " " "')
        source = 'include_str!( // note "x"\n"../b/x.txt")'
        self.assertEqual(list(include_paths('a/src/lib.rs', source)), ['a/b/x.txt'])

    def test_include_macros_take_every_delimiter(self):
        for macro in ('include_str', 'include_bytes'):
            for open_, close in (('(', ')'), ('[', ']'), ('{', '}')):
                with self.subTest(macro=macro, delimiter=open_):
                    source = f'{macro}!{open_}"../../b/readme.txt"{close};'
                    self.assertEqual(list(include_paths('a/src/lib.rs', source)), ['b/readme.txt'])
                    source = 'const D: &str = env!("CARGO_MANIFEST_DIR");\n' + source
                    self.assertEqual(list(relative_paths('a/src/lib.rs', source, 'a')), ['b/readme.txt'])

    def test_a_comment_before_an_include_literal_keeps_it_relative_to_the_file(self):
        source = 'const D: &str = env!("CARGO_MANIFEST_DIR");\ninclude_str!(/* fixture */ "../b/x.txt");'
        self.assertEqual(list(relative_paths('a/src/lib.rs', source, 'a')), ['a/b/x.txt'])
        source = 'const D: &str = env!("CARGO_MANIFEST_DIR");\n#[path = /* shared */ "../b/x.rs"] mod x;'
        self.assertEqual(list(relative_paths('a/src/lib.rs', source, 'a')), [])

    def test_include_paths_accept_every_macro_delimiter(self):
        for macro in ('include_str', 'include_bytes'):
            for opening, closing in (('(', ')'), ('[', ']'), ('{', '}')):
                with self.subTest(macro=macro, opening=opening):
                    source = f'const X: &[u8] = {macro}!{opening} "../b/x.txt" {closing};'
                    self.assertEqual(list(include_paths('a/src/lib.rs', source)), ['a/b/x.txt'])
                    manifest = 'const D: &str = env!("CARGO_MANIFEST_DIR");\n' + source
                    self.assertEqual(list(relative_paths('a/src/lib.rs', manifest, 'a')), ['a/b/x.txt'])

    def test_include_literals_after_comments_are_relative_to_the_file(self):
        source = ('const D: &str = env!("CARGO_MANIFEST_DIR");\n'
                  'const X: &str = include_str!(/* note */ "../b/x.txt");\n'
                  'const Y: &str = include_str!(\n    // a comment longer than forty characters in all\n'
                  '    "../b/y.txt");\n')
        self.assertEqual(sorted(include_paths('crates/a/src/lib.rs', source)),
                         ['crates/a/b/x.txt', 'crates/a/b/y.txt'])
        self.assertEqual(sorted(relative_paths('crates/a/src/lib.rs', source, 'crates/a')),
                         ['crates/a/b/x.txt', 'crates/a/b/y.txt'])

    def test_literal_include_files_are_compiled_sources(self):
        sources = {'a/src/lib.rs': 'include!("../../b/src/gen.rs");',
                   'b/src/lib.rs': '', 'b/src/gen.rs': 'const T: &str = include_str!("table.txt");',
                   'b/src/table.txt': 'x'}
        for path, text in sources.items():
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        self.workspace.reads['a'] = []
        problems = self.workspace.undeclared_reads(sources)
        self.assertIn(('a/src/lib.rs', 'b/src/gen.rs', 'a'), problems)
        self.assertIn(('b/src/gen.rs', 'b/src/table.txt', 'a'), problems)
        self.assertEqual(self.workspace.compiled_sources(sources)['compilers']['b/src/gen.rs'], {'a', 'b'})
        self.workspace.reads['a'] = ['b/src']
        self.assertEqual(self.workspace.undeclared_reads(sources), [])

    def test_include_macros_allow_space_and_comments_before_the_bang(self):
        for call in ('include !("../b/x.rs")', 'include/* note */!("../b/x.rs")', 'include\n!["../b/x.rs"]'):
            with self.subTest(call=call):
                self.assertEqual(list(include_paths('a/src/lib.rs', call + ';', sources=True)), ['a/b/x.rs'])
        for call in ('include_str !("../b/x.txt")', 'include_bytes/* note */!("../b/x.txt")'):
            with self.subTest(call=call):
                self.assertEqual(list(include_paths('a/src/lib.rs', call + ';')), ['a/b/x.txt'])
        self.assertEqual(list(include_paths('a/src/lib.rs', 'my_include!("../b/x.rs");', sources=True)), [])
        for call in ('std::include!("../b/x.rs")', '::core :: include!("../b/x.rs")', 'if !include!("../b/x.rs")',
                     'return ::std::include!("../b/x.rs")', "break 'done ::std::include!(\"../b/x.rs\")"):
            with self.subTest(call=call):
                self.assertEqual(list(include_paths('a/src/lib.rs', call + ';', sources=True)), ['a/b/x.rs'])
        for call in ('fixtures::include!("../b/x.rs")', 'self::include!("../b/x.rs")', 'a::std::include!("../b/x.rs")',
                     'fixtures :: include!("../b/x.rs")', 'fixtures :: std :: include!("../b/x.rs")'):
            with self.subTest(call=call):
                self.assertEqual(list(include_paths('a/src/lib.rs', call + ';', sources=True)), [])

    def test_literal_include_paths_are_not_manifest_relative_reads(self):
        source = 'const D: &str = env!("CARGO_MANIFEST_DIR");\ninclude!("../b/src/gen.rs");\n'
        self.assertEqual(list(relative_paths('crates/a/src/entry.inc', source, 'crates/a')), [])
        self.assertEqual(list(include_paths('crates/a/src/entry.inc', source, sources=True)), ['crates/a/b/src/gen.rs'])

    def test_raw_path_attributes_are_not_manifest_relative_reads(self):
        for hashes in ('', '#', '##'):
            with self.subTest(hashes=hashes):
                source = ('const D: &str = env!("CARGO_MANIFEST_DIR");\n'
                          f'#[path = r{hashes}"../b/x.rs"{hashes}] mod x;')
                self.assertEqual(list(relative_paths('a/src/lib.rs', source, 'a')), [])
                self.assertEqual(list(module_paths('a/src/lib.rs', source)), ['a/b/x.rs'])


class ModulePathTests(unittest.TestCase):
    def bounded_module_paths(self, source):
        previous = sys.gettrace()
        steps = 0

        def trace(frame, event, arg):
            nonlocal steps
            if frame.f_code.co_filename in (str(SCRIPT), str(ACTION_DIR / 'rust_parser.py')) and event == 'line':
                steps += 1
                # 25 alternatives take about 124,000 lines across both modules; trying every
                # combination of them would take millions.
                if steps > 250000:
                    raise AssertionError('Module path selection exceeded the work budget')
            return trace

        try:
            sys.settrace(trace)
            paths = list(module_paths('a/src/lib.rs', source))
        finally:
            sys.settrace(previous)
        return paths

    def test_many_cfg_attr_paths_have_bounded_work(self):
        source = ''.join(f'#[cfg_attr(feature = "p{i}", path = "alt{i}")]\n' for i in range(25))
        source += 'mod outer { #[path = "child.rs"] mod child; }'
        paths = self.bounded_module_paths(source)
        expected = {'a/src/outer/child.rs'} | {f'a/src/alt{i}/child.rs' for i in range(25)}
        self.assertEqual(set(paths), expected)
        self.assertEqual(len(paths), len(expected))

    def test_nested_cfg_attr_paths_have_bounded_work(self):
        depth = 24
        source = ''.join(f'#[cfg_attr(feature = "p{i}", path = "alt{i}")] mod m{i} {{ '
                         for i in range(depth))
        source += 'mod child;' + ' }' * depth
        uncertainties = set()
        previous = sys.gettrace()
        steps = 0

        def trace(frame, event, arg):
            nonlocal steps
            if frame.f_code.co_filename in (str(SCRIPT), str(ACTION_DIR / 'rust_parser.py')) and event == 'line':
                steps += 1
                if steps > 2000000:
                    raise AssertionError('Module path selection exceeded the work budget')
            return trace

        try:
            sys.settrace(trace)
            list(module_paths('a/src/lib.rs', source, sources={}, uncertainties=uncertainties))
        finally:
            sys.settrace(previous)
        self.assertIn('Rust path analysis exceeded its work budget', uncertainties)

    def test_literal_module_paths_resolve_after_many_inline_modules(self):
        source = ''.join(f'mod inline{i} {{}}\n' for i in range(5000))
        source += '#[path = "../../b/x.rs"] mod x;'
        self.assertEqual(list(module_paths('a/src/lib.rs', source)), ['b/x.rs'])
        source = ''.join(f'#[path = "p{i}.rs"] mod m{i};\n' for i in range(5000))
        source += '#[path = "../../b/x.rs"] mod x;'
        self.assertIn('b/x.rs', list(module_paths('a/src/lib.rs', source)))

    def test_module_path_work_budget_catches_excessive_enumeration(self):
        from itertools import repeat

        choices = repeat(('outer', ('path', 'child.rs')), 100001)
        with patch('rust_parser.module_choices', return_value=choices):
            with self.assertRaisesRegex(AssertionError, 'exceeded the work budget'):
                self.bounded_module_paths('mod outer { #[path = "child.rs"] mod child; }')

    def test_outline_cfg_attr_paths_share_parent_predicate_choices(self):
        for predicate, directories in (
                ('feature = "alt"', {'outer/child.rs', 'alternate/x.inc'}),
                ('feature = "other"', {'outer/child.rs', 'outer/x.inc',
                                        'alternate/child.rs', 'alternate/x.inc'})):
            with self.subTest(predicate=predicate):
                source = ('#[cfg_attr(feature = "alt", path = "alternate")] mod outer { '
                          f'#[cfg_attr({predicate}, path = "x.inc")] mod child; }}')
                sources = {f'a/src/{directory}/child.rs': '' for directory in ('outer', 'alternate')}
                self.assertEqual(set(module_paths('a/src/lib.rs', source, sources=sources)),
                                 {'a/src/' + name for name in directories})
                self.assertEqual(set(module_paths('a/src/lib.rs', source)),
                                 {'a/src/' + name for name in directories if name.endswith('.inc')})

    def test_raw_cfg_attr_names(self):
        for outer, inner in (('r#cfg_attr', 'cfg_attr'), ('cfg_attr', 'r#cfg_attr'),
                             ('r#cfg_attr', 'r#cfg_attr')):
            with self.subTest(outer=outer, inner=inner):
                source = (f'#[{outer}(feature = "a", {inner}(feature = "b", path = "x.inc"))] '
                          'mod child;')
                self.assertEqual(list(module_paths('a/src/lib.rs', source)), ['a/src/x.inc'])

    def test_restricted_visibility_can_touch_mod(self):
        for visibility in ('pub(crate)', 'pub(self)', 'pub(super)', 'pub(in crate::outer)'):
            for attribute in ('path = "x.inc"', 'cfg_attr(feature = "alt", path = "x.inc")'):
                with self.subTest(visibility=visibility, attribute=attribute):
                    source = f'#[{attribute}] {visibility}mod child;'
                    self.assertEqual(list(module_paths('a/src/lib.rs', source)), ['a/src/x.inc'])

    def test_deeply_nested_blocks_resolve_paths(self):
        source = 'fn f() ' + '{ ' * 2000 + '#[path = "x.inc"] mod child;' + ' }' * 2000
        self.assertEqual(list(module_paths('a/src/lib.rs', source)), ['a/src/x.inc'])

    def test_equivalent_cfg_attr_directories_do_not_multiply_choices(self):
        source = ''.join(f'#[cfg_attr(feature = "p{i}", path = "./m{i}")] mod m{i} {{ ' for i in range(30))
        source += '#[path = "x.inc"] mod child;' + ' }' * 30
        expected = 'a/src/' + '/'.join(f'm{i}' for i in range(30)) + '/x.inc'
        self.assertEqual(list(module_paths('a/src/lib.rs', source)), [expected])

    def test_any_with_no_predicates_never_applies_a_path(self):
        source = '#[cfg_attr(any(), path = "../../b/src/stub.inc")] mod child;'
        self.assertEqual(list(module_paths('a/src/lib.rs', source)), [])
        self.assertEqual(list(module_paths('a/src/lib.rs', source, sources={'a/src/child.rs': ''})),
                         ['a/src/child.rs'])

    def test_all_with_no_predicates_always_applies_a_path(self):
        source = '#[cfg_attr(all(), path = "x.inc")] mod child;'
        self.assertEqual(list(module_paths('a/src/lib.rs', source)), ['a/src/x.inc'])
        self.assertEqual(list(module_paths('a/src/lib.rs', source, sources={'a/src/child.rs': ''})),
                         ['a/src/x.inc'])
        source = '#[cfg_attr(all(), cfg_attr(feature = "b", path = "x.inc"))] mod child;'
        self.assertEqual(set(module_paths('a/src/lib.rs', source, sources={'a/src/child.rs': ''})),
                         {'a/src/x.inc', 'a/src/child.rs'})

    def test_an_explicit_inline_directory_in_a_module_file_is_relative_to_the_file(self):
        # rustc uses an inline module's #[path] as its directory, without the file's own name.
        source = ('#[cfg_attr(feature = "alt", path = "alternate")] mod inner { '
                  '#[path = "child.inc"] mod child; mod plain; }')
        sources = {'a/src/outer/inner/plain.rs': '', 'a/src/alternate/plain.rs': ''}
        self.assertEqual(set(module_paths('a/src/outer.rs', source)),
                         {'a/src/outer/inner/child.inc', 'a/src/alternate/child.inc'})
        self.assertEqual(set(module_paths('a/src/outer.rs', source, sources=sources)),
                         {'a/src/outer/inner/child.inc', 'a/src/alternate/child.inc',
                          'a/src/outer/inner/plain.rs', 'a/src/alternate/plain.rs'})
        source = '#[path = "alternate"] mod inner { #[path = "child.inc"] mod child; mod plain; }'
        self.assertEqual(set(module_paths('a/src/outer.rs', source, sources=sources)),
                         {'a/src/alternate/child.inc', 'a/src/alternate/plain.rs'})
        source = 'mod inner { #[path = "alternate"] mod deeper { #[path = "child.inc"] mod child; } }'
        self.assertEqual(list(module_paths('a/src/outer.rs', source)),
                         ['a/src/outer/inner/alternate/child.inc'])

    def test_an_earlier_path_shadows_cfg_attr_across_nested_brackets(self):
        for kind in ('outline', 'inline'):
            with self.subTest(kind=kind):
                source = ('#[path = "first"]\n'
                          '#[cfg_attr(feature = "alt", doc = include_str!["doc.txt"], path = "second")]\n')
                source += ('mod outer;' if kind == 'outline' else
                           'mod outer { #[path = "child.rs"] mod child; }')
                expected = 'a/src/first' + ('/child.rs' if kind == 'inline' else '')
                self.assertEqual(list(module_paths('a/src/lib.rs', source)), [expected])

    def test_nested_cfg_attr_paths_share_predicate_choices(self):
        for inner_predicate, expected in (
                ('feature /* note */ = "alt"', {'outer/inner', 'alternate/replaced'}),
                ('feature = "other"', {'outer/inner', 'outer/replaced',
                                        'alternate/inner', 'alternate/replaced'})):
            with self.subTest(predicate=inner_predicate):
                source = ('#[cfg_attr(feature="alt", path = "alternate")] mod outer { '
                          f'#[cfg_attr({inner_predicate}, path = "replaced")] mod inner {{ '
                          '#[path = "child.rs"] mod child; } }')
                self.assertEqual(set(module_paths('a/src/lib.rs', source)),
                                 {'a/src/' + directory + '/child.rs' for directory in expected})

    def test_cfg_attr_raw_path_and_spaced_attribute_brackets(self):
        for marker in ('#', '# ', '# /* note */ '):
            for name in ('path', 'r#path'):
                with self.subTest(marker=marker, name=name):
                    source = (f'{marker}[cfg_attr(feature = "alt", {name} = "alternate.rs")]\n'
                              f'{marker}[doc = include_str!["doc.txt"]]\nmod child;')
                    self.assertEqual(list(module_paths('a/src/lib.rs', source)), ['a/src/alternate.rs'])

    def test_targets_outside_the_repository_are_left_out(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'repo'
            inside = root / 'custom/src/entry.rs'
            outside = Path(directory) / 'external.rs'
            package = {'name': 'custom', 'id': 'custom',
                       'manifest_path': str(root / 'custom/Cargo.toml'), 'dependencies': [],
                       'targets': [{'src_path': str(path)} for path in (outside, inside)]}
            workspace = Workspace(root, {'packages': [package], 'workspace_members': ['custom']})
            self.assertEqual(workspace.crate_roots, {'custom/src/entry.rs'})
            source = 'mod inline { #[path = "shared.rs"] mod shared; }'
            self.assertEqual(list(workspace.module_paths('custom/src/entry.rs', source)),
                             ['custom/src/inline/shared.rs'])

    def test_target_metadata_and_missing_targets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            packages = [{'name': name, 'id': name, 'manifest_path': str(root / name / 'Cargo.toml'),
                         'dependencies': []} for name in ('custom', 'legacy')]
            packages[0]['targets'] = [{'src_path': str(root / 'custom/src/entry.rs')}]
            workspace = Workspace(root, {'packages': packages, 'workspace_members': ['custom', 'legacy']})
            source = 'mod inline { #[path = "shared.rs"] mod shared; }'
            for path, expected in (
                    ('custom/src/entry.rs', 'custom/src/inline/shared.rs'),
                    ('custom/src/lib.rs', 'custom/src/lib/inline/shared.rs'),
                    ('custom/src/mod.rs', 'custom/src/inline/shared.rs'),
                    ('legacy/src/lib.rs', 'legacy/src/inline/shared.rs'),
                    ('legacy/src/entry.rs', 'legacy/src/entry/inline/shared.rs')):
                with self.subTest(path=path):
                    self.assertEqual(list(workspace.module_paths(path, source)), [expected])

    def test_raw_string_path_attributes(self):
        for hashes in ('', '#', '##'):
            with self.subTest(hashes=hashes):
                source = f'#[path = r{hashes}"../../b/shared.rs"{hashes}] mod shared;'
                self.assertEqual(list(module_paths('a/src/lib.rs', source)), ['b/shared.rs'])
                source = (f'#[path = r{hashes}"files"{hashes}] mod inline {{ '
                          f'#[path = r{hashes}"shared.rs"{hashes}] mod shared; }}')
                self.assertEqual(list(module_paths('a/src/lib.rs', source)), ['a/src/files/shared.rs'])

    def test_paths_resolve_as_rustc_resolves_them(self):
        cases = {
            # (file, source): the files its #[path] attributes compile in.
            ('a/src/lib.rs', '#[path = "../../b/x.rs"]\nmod x;\n'): ['b/x.rs'],
            ('a/src/m.rs', '#[path = "y.rs"]\npub(crate) mod y;\n'): ['a/src/y.rs'],
            # Inside an inline module of a crate root or mod.rs, the module's name is a directory.
            ('a/src/lib.rs', 'mod tests {\n    #[path = "../../b/src/shared.rs"]\n    mod shared;\n}\n'):
                ['a/b/src/shared.rs'],
            ('a/tests/it.rs', 'mod t { #[path = "x.rs"] mod x; }\n'): ['a/tests/t/x.rs'],
            # In any other file the file's name comes first.
            ('a/src/m.rs', 'mod inner {\n    #[path = "z.rs"]\n    mod z;\n}\n'): ['a/src/m/inner/z.rs'],
            # Unless the outermost inline module has its own #[path], which is relative to the file's
            # directory.
            ('a/src/outer.rs', '#[path = "../../b"]\nmod inline {\n    #[path = "x.rs"]\n    mod x;\n}\n'):
                ['b/x.rs'],
            ('a/src/outer.rs', '#[path = "d"]\nmod inline {\n    mod deep { #[path = "x.rs"] mod x; }\n}\n'):
                ['a/src/d/deep/x.rs'],
            ('a/src/outer.rs', 'mod inline {\n    #[path = "d"]\n    mod deep { #[path = "x.rs"] mod x; }\n}\n'):
                ['a/src/outer/inline/d/x.rs'],
            # An inline module's own #[path] replaces its name, and nesting adds up.
            ('a/src/lib.rs', '#[path = "files"]\nmod thread {\n    mod deep { #[path = "tls.rs"] mod tls; }\n}\n'):
                ['a/src/files/deep/tls.rs'],
            # After the inline module closes, the file's directory again.
            ('a/src/lib.rs', 'mod t { fn f() {} }\n#[path = "w.rs"]\nmod w;\n'): ['a/src/w.rs'],
            # Comments, strings and characters do not count, braces in them included.
            ('a/src/lib.rs', '// #[path = "c.rs"] mod c;\n/* mod q { /* */ } */\nconst S: &str = "mod s {";\n'
                             "const C: char = '{';\nconst R: &str = r#\"}\"#;\n#[path = \"v.rs\"]\nmod v;\n"):
                ['a/src/v.rs'],
            # A path that leaves the repository is not a read.
            ('a/src/lib.rs', '#[path = "../../../x.rs"]\nmod x;\n'): [],
        }
        for (path, text), expected in cases.items():
            with self.subTest(path=path, text=text):
                self.assertEqual(list(module_paths(path, text)), expected)


class RunFromMemberReadTests(unittest.TestCase):
    """Build scripts and tests run from their member's directory, the root package, and reads of
    documentation outside every member."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)

    def workspace(self, sources, members, reads=None):
        """`members`: {name: (directory, [(kind, root)])}."""
        for path, text in sources.items():
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding='utf-8')
        reads = reads or {}
        packages = [{'name': name, 'id': name, 'manifest_path': str(self.root / directory / 'Cargo.toml'),
                     'dependencies': [],
                     'targets': [{'kind': [kind], 'src_path': str(self.root / root)} for kind, root in targets],
                     'metadata': {'craft': {'reads': reads[name]}} if name in reads else None}
                    for name, (directory, targets) in members.items()]
        return Workspace(self.root, {'packages': packages, 'workspace_members': list(members)})

    def two_members(self, path, text, reads=None, kind='lib'):
        sources = {'a/src/lib.rs': '', 'b/src/lib.rs': '', 'b/data/x.txt': 'x\n', 'docs/guide.md': 'g\n',
                   path: text}
        targets = [('lib', 'a/src/lib.rs')] + ([(kind, path)] if path != 'a/src/lib.rs' else [])
        members = {'a': ('a', targets), 'b': ('b', [('lib', 'b/src/lib.rs')])}
        return self.workspace(sources, members, reads), sources

    def test_parent_include_str_macro_does_not_fail_child_reads(self):
        sources = {'a/src/lib.rs': 'macro_rules! include_str { ($e:expr) => { "" }; }\nmod child;\n',
                   'a/src/child.rs': 'const X: &str = include_str!(concat!("../../b/", "data/x.txt"));\n',
                   'b/src/lib.rs': '', 'b/data/x.txt': 'x\n'}
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')]),
                                             'b': ('b', [('lib', 'b/src/lib.rs')])})
        compiled = workspace.compiled_sources(sources)
        self.assertEqual(workspace.undeclared_reads(sources, compiled), [])

    def test_long_use_alias_chain_falls_back_without_crashing(self):
        count = sys.getrecursionlimit() + 100
        text = 'use std::include_str as alias0;\n' + ''.join(
            f'use alias{i} as alias{i + 1};\n' for i in range(count))
        text += f'const X: &str = alias{count}!("../../b/data/x.txt");\n'
        workspace, sources = self.two_members('a/src/lib.rs', text)
        compiled = workspace.compiled_sources(sources)
        workspace.undeclared_reads(sources, compiled)
        self.assertTrue(workspace.uncertainties)

    def two_member_reads(self, sources):
        sources = dict(sources, **{'b/src/lib.rs': '', 'b/data/x.txt': 'x\n'})
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')]),
                                             'b': ('b', [('lib', 'b/src/lib.rs')])})
        compiled = workspace.compiled_sources(sources)
        problems = workspace.undeclared_reads(sources, compiled)
        if workspace.uncertainties:
            # The gate keeps only resolved reads once the analysis is uncertain.
            problems = [(where, read, member) for where, read, member in problems
                        if read in workspace.resolved_reads.get((where, member), ())]
        return problems

    def test_alias_budget_does_not_hide_shorter_aliases(self):
        text = ('use std::include_str as alias0;\n'
                + ''.join(f'use alias{i} as alias{i + 1};\n' for i in range(135))
                + 'const LONG: &str = alias135!("../../b/data/x.txt");\n'
                + 'const SHORT: &str = alias12!("../../b/data/x.txt");\n')
        self.assertIn(('a/src/lib.rs', 'b/data/x.txt', 'a'), self.two_member_reads({'a/src/lib.rs': text}))

    def test_parent_work_budget_keeps_independent_child_reads(self):
        parent = (''.join(f'fn h{i}() {{ h{i + 1}(); }}\n' for i in range(3000))
                  + 'fn h3000() {}\nmod child;\n')
        child = '#[test]\nfn reads_data() {\n    super::h0();\n    ::std::fs::read("../b/data/x.txt");\n}\n'
        self.assertIn(('a/src/child.rs', 'b/data/x.txt', 'a'),
                      self.two_member_reads({'a/src/lib.rs': parent, 'a/src/child.rs': child}))

    def test_fallback_bindings_map_past_expanded_modules(self):
        parent = (''.join(f'fn h{i}() {{ h{i + 1}(); }}\n' for i in range(3000))
                  + 'fn h3000() {}\nmod child;\n')
        child = ('mod leaf;\n#[test]\nfn reads_data() {\n    super::h0();\n'
                 '    std::fs::read("../b/data/x.txt");\n}\n')
        leaf = 'use core as std;\nconst PAD: &str = "' + 'x' * 256 + '";\n'
        self.assertIn(('a/src/child.rs', 'b/data/x.txt', 'a'), self.two_member_reads(
            {'a/src/lib.rs': parent, 'a/src/child.rs': child, 'a/src/child/leaf.rs': leaf}))

    def test_equal_source_layouts_share_one_region_index(self):
        from rust_parser import RustUnit

        parsed = RustUnit('fn a() {}\nfn b() {}\n')
        for _ in range(3):
            parsed.source_regions(tuple([(0, 10, 'a.rs'), (10, 20, 'b.rs')]))
        self.assertLessEqual(len(parsed.region_indexes), 1)

        class CountedSpans(tuple):
            iterations = 0

            def __iter__(self):
                CountedSpans.iterations += 1
                return super().__iter__()

        spans = CountedSpans([(0, 10, 'a.rs'), (10, 20, 'b.rs')])
        parsed.source_regions(spans)
        before = CountedSpans.iterations
        for _ in range(5):
            parsed.source_regions(spans)
        self.assertEqual(CountedSpans.iterations, before)

    def test_module_macro_scan_requires_linear_work(self):
        counts = {}
        for count in (50, 100):
            sources = {'a/src/lib.rs': ''.join(f'mod m{i};\n' for i in range(count)),
                       'b/src/lib.rs': ''}
            sources.update({f'a/src/m{i}.rs': f'#[test] fn t{i}() {{ assert!(true); }}\n'
                            for i in range(count)})
            workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')]),
                                                 'b': ('b', [('lib', 'b/src/lib.rs')])})
            visits = 0
            import rust_parser
            original_tokens = rust_parser.tokens

            def counted_tokens(*args, **kwargs):
                nonlocal visits
                visits += 1
                return original_tokens(*args, **kwargs)

            with patch('rust_parser.tokens', new=counted_tokens):
                workspace.compiled_sources(sources)
            counts[count] = visits
        self.assertLessEqual(counts[100], 3 * counts[50])

    def test_out_of_line_parent_imports_keep_selective_runs(self):
        for declaration, child, prefix in (
                ('mod tests;', 'a/src/tests.rs', ''),
                ('#[cfg(test)] mod tests;', 'a/src/tests.rs', ''),
                ('mod outer { use super::*; mod tests; }', 'a/src/outer/tests.rs', ''),
                ('#[path = "checks.inc"] mod tests;', 'a/src/checks.inc', ''),
                ('mod outer;', 'a/src/outer/tests.rs', 'mod tests;')):
            with self.subTest(declaration=declaration, child=child):
                sources = {'a/src/lib.rs': 'use std::mem::size_of; fn helper() { std::cmp::min(1, 2); } ' + declaration,
                           child: 'use super::*; #[test] fn f() { size_of::<u8>(); helper(); }',
                           'b/src/lib.rs': '', 'b/data/x.txt': ''}
                if prefix:
                    sources['a/src/outer.rs'] = 'use super::*; ' + prefix
                workspace = self.workspace(sources, {
                    'a': ('a', [('lib', 'a/src/lib.rs')]),
                    'b': ('b', [('lib', 'b/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertFalse(platform_change(['b/data/x.txt'], (), (), (), repo)[0])
                self.assertFalse(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[2], {'b'})

    def test_out_of_line_standard_path_constructors_preserve_verified_reads(self):
        for imports, constructor in (
                ('', '::std::path::Path::new'),
                ('use std as standard;', 'standard::path::Path::new'),
                ('use std::path::Path as Location;', 'Location::new'),
                ('', '::std::path::PathBuf::from')):
            with self.subTest(constructor=constructor):
                sources = {'a/src/lib.rs': 'mod reader;',
                           'a/src/reader.rs': imports + ' fn read() { ::std::fs::read('
                           + constructor + '(::std::env!("CARGO_MANIFEST_DIR"))'
                           '.join("../b/data/x.txt")); }',
                           'b/src/lib.rs': '', 'b/data/x.txt': ''}
                workspace = self.workspace(sources, {
                    'a': ('a', [('lib', 'a/src/lib.rs')]),
                    'b': ('b', [('lib', 'b/src/lib.rs')])})
                self.assertIn(('a/src/reader.rs', 'b/data/x.txt', 'a'),
                              workspace.undeclared_reads(sources))
                self.assertFalse(workspace.uncertainties)

    def test_standard_include_aliases_preserve_reads_and_source_edges(self):
        for macro in ('include_str', 'include_bytes', 'include'):
            for binding, invocation in (
                    ('use std as standard;', 'standard::' + macro),
                    ('use core as standard;', 'standard::' + macro),
                    ('use std::' + macro + ' as load;', 'load')):
                with self.subTest(macro=macro, invocation=invocation):
                    sources = macro == 'include'
                    target = 'b/src/lib.rs' if sources else 'b/data/x.txt'
                    text = binding + ' fn f() { ' + invocation + '!("../../' + target + '"); }'
                    self.assertEqual(list(include_paths('a/src/lib.rs', text, sources=sources)), [target])
                    workspace, files = self.two_members('a/src/lib.rs', text)
                    if sources:
                        compiled = workspace.compiled_sources(files)
                        self.assertIn('a', compiled['compilers'][target])
                    else:
                        self.assertIn(('a/src/lib.rs', target, 'a'), workspace.undeclared_reads(files))
                        self.assertFalse(workspace.uncertainties)
        for binding in ('mod custom { macro_rules! include_str { ($p:expr) => { "" }; } } '
                        'use custom as standard;',
                        'macro_rules! load { ($p:expr) => { "" }; }'):
            invocation = 'standard::include_str' if 'standard' in binding else 'load'
            text = binding + ' fn f() { ' + invocation + '!("../../b/data/x.txt"); }'
            self.assertEqual(list(include_paths('a/src/lib.rs', text)), [])
            workspace, files = self.two_members('a/src/lib.rs', text)
            workspace.undeclared_reads(files)
            self.assertTrue(workspace.uncertainties)
            self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')

    def test_parent_imported_include_macros_add_compilation_edges(self):
        for parent, child, invocation in (
                ('use std::include;', 'use super::include;', 'include'),
                ('use core::include;', 'use crate::include as load;', 'load'),
                ('mod macros { pub use std::include as load; }',
                 'use crate::macros::load;', 'load'),
                ('use std::include as load;', 'use super::*;', 'load'),
                ('mod macros { pub use std::include; }',
                 'use crate::macros::*;', 'include')):
            for argument in ('"generated.inc"',
                             'concat!(env!("CARGO_MANIFEST_DIR"), "/src/generated.inc")'):
                with self.subTest(parent=parent, child=child, argument=argument):
                    sources = {'a/src/lib.rs': parent + ' mod reader;',
                               'a/src/reader.rs': child + ' ' + invocation + '!(' + argument + ');',
                               'a/src/generated.inc': '#[cfg(windows)] pub fn platform() {}',
                               'b/src/lib.rs': ''}
                    workspace = self.workspace(sources, {
                        'a': ('a', [('lib', 'a/src/lib.rs')]),
                        'b': ('b', [('lib', 'b/src/lib.rs')])})
                    compiled = workspace.compiled_sources(sources)
                    self.assertEqual(compiled['compilers']['a/src/generated.inc'], {'a'})
                    self.assertIn(('a/src/generated.inc', True),
                                  compiled['graph']['a/src/reader.rs', False])
                    self.assertFalse(workspace.uncertainties)
                    repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                    self.assertTrue(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])

    def test_parent_include_with_unresolved_target_selects_all_checks(self):
        for macro in ('include', 'include_str', 'include_bytes'):
            for argument in ('unknown_path()', '"/outside/source.inc"', '"../../../../outside.inc"'):
                with self.subTest(macro=macro, argument=argument):
                    sources = {'a/src/lib.rs': 'use std::' + macro + ' as load; mod reader;',
                               'a/src/reader.rs': 'use super::load; fn f() { load!(' + argument + '); }',
                               'b/src/lib.rs': ''}
                    workspace = self.workspace(sources, {
                        'a': ('a', [('lib', 'a/src/lib.rs')]),
                        'b': ('b', [('lib', 'b/src/lib.rs')])})
                    compiled = workspace.compiled_sources(sources)
                    workspace.undeclared_reads(sources, compiled)
                    self.assertTrue(workspace.uncertainties)
                    self.assertEqual(choose_tests(['b/src/lib.rs'], (), (), workspace)[0], 'all')
                    repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                    self.assertTrue(platform_change(['b/src/lib.rs'], (), (), (), repo)[0])

    def test_converged_graph_discards_provisional_missing_module_uncertainty(self):
        sources = {'a/src/lib.rs': '#[path = "bridge.inc"] mod bridge;',
                   'a/src/bridge.inc': '#[path = "inner.rs"] mod inner;',
                   'a/src/inner.rs': 'mod child;',
                   'a/src/child.rs': 'pub fn f() {}',
                   'b/src/lib.rs': ''}
        workspace = self.workspace(sources, {
            'a': ('a', [('lib', 'a/src/lib.rs')]),
            'b': ('b', [('lib', 'b/src/lib.rs')])})
        compiled = workspace.compiled_sources(sources)
        self.assertIn(('a/src/child.rs', False), compiled['graph']['a/src/inner.rs', True])
        self.assertFalse(workspace.uncertainties)
        workspace.undeclared_reads(sources, compiled)
        self.assertFalse(workspace.uncertainties)
        self.assertEqual(choose_tests(['b/src/lib.rs'], (), (), workspace)[2], {'b'})
        repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
        self.assertFalse(platform_change(['b/src/lib.rs'], (), (), (), repo)[0])

    def test_converged_graph_keeps_real_missing_module_uncertainty(self):
        workspace, sources = self.two_members('a/src/lib.rs', 'mod missing;')
        workspace.compiled_sources(sources)
        self.assertIn('A module file is unavailable for analysis', workspace.uncertainties)
        self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')

    def test_builtin_crate_attributes_keep_core_and_alloc_calls_selective(self):
        for attribute in ('no_std', 'no_main', 'crate_type = "lib"', 'crate_name = "sample"',
                          'recursion_limit = "256"', 'feature(test)', 'deny(dead_code)',
                          'allow(dead_code)', 'warn(dead_code)', 'windows_subsystem = "windows"',
                          'type_length_limit = "1000000"'):
            with self.subTest(attribute=attribute):
                source = ('#![' + attribute + ']\nextern crate alloc;\n'
                          'pub fn helper() { core::hint::spin_loop(); alloc::rc::Rc::new(1); }')
                workspace, sources = self.two_members('a/src/lib.rs', source)
                compiled = workspace.compiled_sources(sources)
                self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                self.assertFalse(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[2], {'b'})
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertFalse(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_unknown_crate_attributes_keep_generated_item_uncertainty(self):
        workspace, sources = self.two_members('a/src/lib.rs', '#![custom::generate]\npub fn f() {}')
        workspace.undeclared_reads(sources)
        self.assertIn('An attribute may generate items or read paths', workspace.uncertainties)

    def test_primitive_unary_operations_keep_all_loop_forms_selective(self):
        for parameters, expression in (
                ('flag: bool', '!flag'), ('n: i32', '-n'), ('n: u64', '!n'),
                ('n: f64', '-n'), ('flag: bool', '!!flag'),
                ('flag: &bool', '!flag'), ('n: i32', '-(n as i64)'),
                ('n: i32', '!(n > 0)'), ('', '-1.5f64'),
                ('', '{ let n: i32 = std::cmp::min(1, 2); -n }'),
                ('flag: bool', '!std::hint::black_box(flag)'),
                ('n: i32', '-core::hint::black_box(n)'),
                ('', '{ core::mem::drop(1); !true }'),
                ('n: i32', '-(n + 1)'), ('', '!std::mem::size_of::<u8>()'),
                ('', '!core::mem::align_of_val(&1)'), ('', '!std::mem::needs_drop::<String>()'),
                ('n: i32', '-std::cmp::min(n, 2)')):
            for body in ('BODY;', 'for _ in 0..2 { BODY; }', 'while false { BODY; }',
                         'while let Some(_) = Some(0) { BODY; break; }', 'loop { BODY; break; }'):
                with self.subTest(parameters=parameters, expression=expression, body=body):
                    workspace, files = self.two_members('a/src/lib.rs',
                        'fn f(' + parameters + ') { ' + body.replace('BODY', expression) + ' }')
                    compiled = workspace.compiled_sources(files)
                    self.assertEqual(workspace.undeclared_reads(files, compiled), [])
                    self.assertFalse(workspace.uncertainties)
                    repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(files))
                    self.assertFalse(platform_change(['b/data/x.txt'], (), (), (), repo)[0])
                    self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[2], {'b'})

    def test_unresolved_unary_operands_and_scalar_paths_fail_safe(self):
        for text in ('fn f(value: Custom) { !value; }', 'fn f<T>(value: T) { -value; }',
                     'fn f(n: i32) { std::fs::read(format!("../b/{}.txt", -n)); }',
                     'fn f() { !std::path::Path::new("../b/data/x.txt"); }'):
            with self.subTest(text=text):
                workspace, files = self.two_members('a/src/lib.rs', text)
                compiled = workspace.compiled_sources(files)
                workspace.undeclared_reads(files, compiled)
                self.assertTrue(workspace.uncertainties)
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(files))
                self.assertTrue(platform_change(['b/data/x.txt'], (), (), (), repo)[0])
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')

    def test_sibling_modules_share_parent_parses_and_edge_index(self):
        import rust_parser
        import select_platforms
        for count in (40, 80):
            with self.subTest(count=count):
                sources = {'a/src/lib.rs': 'fn helper() { std::mem::size_of::<u8>(); } '
                           + ''.join('mod child' + str(i) + ';' for i in range(count)),
                           'b/src/lib.rs': ''}
                sources.update({'a/src/child' + str(i) + '.rs':
                                'use super::helper; pub fn f' + str(i) + '() { helper(); }'
                                for i in range(count)})
                workspace = self.workspace(sources, {
                    'a': ('a', [('lib', 'a/src/lib.rs')]),
                    'b': ('b', [('lib', 'b/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                class Edges(dict):
                    visits = 0

                    def items(self):
                        for item in super().items():
                            self.visits += 1
                            yield item

                workspace.member_edges = Edges(workspace.member_edges)
                with patch('rust_parser.RustUnit', wraps=rust_parser.RustUnit) as parses, \
                        patch('select_platforms.module_paths', wraps=select_platforms.module_paths) as declarations:
                    self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                self.assertFalse(workspace.uncertainties)
                synthetic = [call for call in parses.call_args_list
                             if 'fn helper()' in call.args[0] and '{\n' in call.args[0]]
                self.assertLessEqual(len(synthetic), 1)
                self.assertLessEqual(declarations.call_count, count + 1)
                self.assertLessEqual(workspace.member_edges.visits, len(workspace.member_edges))
                contexts = [context for (path, member, root), context in compiled['scope_contexts'].items()
                            if member == 'a' and not root]
                self.assertEqual(len(contexts), count)
                self.assertTrue(all(context is not None for context in contexts))
                self.assertTrue(all(context[0] is contexts[0][0] for context in contexts))

    def test_shared_parent_contexts_keep_nested_and_sibling_reads_separate(self):
        sources = {'a/src/lib.rs': 'use std::mem::size_of; mod left; mod right;',
                   'a/src/left.rs': 'use super::*; mod nested; fn f() { size_of::<u8>(); }',
                   'a/src/left/nested.rs': 'use super::*; fn f() { size_of::<u8>(); '
                   '::std::fs::read(::std::path::Path::new(::std::env!("CARGO_MANIFEST_DIR"))'
                   '.join("../b/data/x.txt")); }',
                   'a/src/right.rs': 'use super::*; fn f() { size_of::<u16>(); }',
                   'b/src/lib.rs': '', 'b/data/x.txt': ''}
        workspace = self.workspace(sources, {
            'a': ('a', [('lib', 'a/src/lib.rs')]),
            'b': ('b', [('lib', 'b/src/lib.rs')])})
        compiled = workspace.compiled_sources(sources)
        self.assertEqual(workspace.undeclared_reads(sources, compiled),
                         [('a/src/left/nested.rs', 'b/data/x.txt', 'a')])
        self.assertFalse(workspace.uncertainties)

    def test_cfg_gated_mutations_preserve_executed_and_skipped_paths(self):
        import rust_parser
        for statement in ('path = std::path::PathBuf::from("../c/second");',
                          '{ path = std::path::PathBuf::from("../c/second"); }',
                          'for _ in [0] { path = std::path::PathBuf::from("../c/second"); }',
                          'while flag { path = std::path::PathBuf::from("../c/second"); break; }',
                          'loop { path = std::path::PathBuf::from("../c/second"); break; }',
                          'path.push("extra");'):
            with self.subTest(statement=statement):
                text = ('fn main() { let mut path = std::path::PathBuf::from("../b/first"); '
                        '#[cfg(unix)] ' + statement + ' std::fs::read(path).ok(); }')
                analysis = rust_parser.analyze('a/build.rs', text, 'a', cwd_relative=True)
                self.assertIn('b/first', analysis.reads)
                if 'c/second' in statement:
                    self.assertIn('c/second', analysis.reads)
                self.assertTrue(analysis.uncertainties)

    def test_argument_test_attributes_validate_member_relative_reads(self):
        for attribute in ('tokio::test(flavor = "current_thread")',
                          'some::nested::test(timeout = 10)', 'test'):
            with self.subTest(attribute=attribute):
                text = '#[' + attribute + '] async fn reads() { std::fs::read("../b/data/x.txt"); }'
                workspace, sources = self.two_members('a/src/lib.rs', text)
                self.assertIn(('a/src/lib.rs', 'b/data/x.txt', 'a'),
                              workspace.undeclared_reads(sources))

    def test_path_free_formatting_keeps_platform_and_test_selection(self):
        for body in ('format!("{:02}", 1)', 'format_args!("{:?}", 1)',
                     'std::fmt::format(format_args!("{:02}", 1))',
                     'std::any::type_name::<u32>()',
                     'core::any::type_name_of_val(&1)',
                     '{ let mut label = String::new(); std::write!(&mut label, "{:02}", 1); label }',
                     '{ let mut label = String::new(); std::writeln!(&mut label, "{:?}", 1); label }'):
            with self.subTest(body=body):
                workspace, sources = self.two_members('a/src/lib.rs', 'fn label() { ' + body + '; }')
                compiled = workspace.compiled_sources(sources)
                self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                self.assertFalse(workspace.uncertainties)
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertFalse(platform_change(['b/data/x.txt'], (), (), (), repo)[0])
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[2], {'b'})

    def test_unsupported_formatting_still_analyzes_argument_reads(self):
        text = ('fn main() { let _ = format!("{:?}", '
                'std::fs::read("../b/data/x.txt")); }')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertIn(('a/build.rs', 'b/data/x.txt', 'a'), workspace.undeclared_reads(sources))

    def test_standard_format_function_defers_unresolved_path_fallback(self):
        text = 'fn main() { std::fs::read(std::fmt::format(format_args!("../b/{:02}", 1))); }'
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        compiled = workspace.compiled_sources(sources)
        workspace.undeclared_reads(sources, compiled)
        self.assertTrue(workspace.uncertainties)
        self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')
        repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
        self.assertTrue(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_complementary_module_paths_exclude_missing_default(self):
        for predicate in ('unix', 'all(unix, feature = "special")', 'not(windows)'):
            with self.subTest(predicate=predicate):
                sources = {'a/src/lib.rs': '#[cfg_attr(' + predicate + ', path = "u.rs")] '
                           '#[cfg_attr(not(' + predicate + '), path = "w.rs")] mod platform;',
                           'a/src/u.rs': 'pub fn f() {}', 'a/src/w.rs': 'pub fn f() {}',
                           'b/src/lib.rs': '', 'b/data/x.txt': ''}
                workspace = self.workspace(sources, {
                    'a': ('a', [('lib', 'a/src/lib.rs')]),
                    'b': ('b', [('lib', 'b/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                self.assertEqual(set(module_paths('a/src/lib.rs', sources['a/src/lib.rs'],
                                                 sources=sources)), {'a/src/u.rs', 'a/src/w.rs'})
                self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                self.assertFalse(workspace.uncertainties)
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertFalse(platform_change(['b/data/x.txt'], (), (), (), repo)[0])
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[2], {'b'})

    def test_trivial_sibling_modules_do_not_reparse_parent_contexts(self):
        import rust_parser
        count = 220
        sources = {'a/src/lib.rs': ''.join('mod child' + str(i) + ';' for i in range(count)),
                   'b/src/lib.rs': ''}
        sources.update({'a/src/child' + str(i) + '.rs': 'pub fn f' + str(i) + '() { '
                        + ('let value = 1; let other = value;' if i % 2 else '') + ' }'
                        for i in range(count)})
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')]),
                                             'b': ('b', [('lib', 'b/src/lib.rs')])})
        with patch('rust_parser.RustUnit', wraps=rust_parser.RustUnit) as parses:
            compiled = workspace.compiled_sources(sources)
            self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
            self.assertFalse(workspace.uncertainties)
            self.assertEqual(choose_tests(['b/src/lib.rs'], (), (), workspace)[2], {'b'})
        synthetic = [call for call in parses.call_args_list if 'mod child0;' in call.args[0]
                     and '{\n' in call.args[0]]
        self.assertEqual(len(synthetic), 0)

    def test_out_of_line_parent_imports_preserve_reads_and_shadowing(self):
        for parent in ('use std::fs::read;', 'fn read(p: &str) { std::fs::read(p); }',
                       'fn read(_: &str) { include_str!("../../b/data/x.txt"); }', 'use external::*;',
                       'fn read(p: &str) { external(p); }'):
            with self.subTest(parent=parent):
                sources = {'a/src/lib.rs': parent + ' mod tests;',
                           'a/src/tests.rs': 'use super::*; #[test] fn f() { read("../b/data/x.txt"); }',
                           'b/src/lib.rs': '', 'b/data/x.txt': ''}
                workspace = self.workspace(sources, {
                    'a': ('a', [('lib', 'a/src/lib.rs')]),
                    'b': ('b', [('lib', 'b/src/lib.rs')])})
                problems = workspace.undeclared_reads(sources)
                if parent in ('use std::fs::read;', 'fn read(p: &str) { std::fs::read(p); }',
                               'fn read(_: &str) { include_str!("../../b/data/x.txt"); }'):
                    self.assertIn(('a/src/tests.rs', 'b/data/x.txt', 'a'), problems)
                    if parent == 'fn read(p: &str) { std::fs::read(p); }':
                        self.assertTrue(workspace.uncertainties)
                    else:
                        self.assertFalse(workspace.uncertainties)
                else:
                    self.assertTrue(workspace.uncertainties)
                    self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')

    def test_string_path_transformations_preserve_reads(self):
        for expression in ('"../b/data/x.txt".strip_prefix("").unwrap()',
                           '"../b/data/x.txt!".strip_suffix("!").unwrap()',
                           '"!../b/data/x.txt".trim_start_matches(\'!\')',
                           '"../b/data/x.txt!".trim_end_matches(\'!\')',
                           '" ../b/data/x.txt ".trim()',
                           '" ../b/data/x.txt".trim_start()',
                           '"../b/data/x.txt ".trim_end()'):
            for loop in ('BODY', 'for _ in 0..2 { BODY }', 'while false { BODY }',
                         'while let Some(_) = Some(0) { BODY break; }', 'loop { BODY break; }'):
                with self.subTest(expression=expression, loop=loop):
                    workspace, sources = self.two_members('a/tests/read.rs',
                        '#[test] fn f() { ' + loop.replace('BODY', 'std::fs::read(' + expression + ');')
                        + ' }', kind='test')
                    self.assertIn(('a/tests/read.rs', 'b/data/x.txt', 'a'),
                                  workspace.undeclared_reads(sources))
                    self.assertFalse(workspace.uncertainties)
                    workspace, sources = self.two_members('a/src/lib.rs',
                        'fn f() { ' + loop.replace('BODY', expression + '; std::cmp::max(1, 2);') + ' }')
                    compiled = workspace.compiled_sources(sources)
                    self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                    self.assertFalse(workspace.uncertainties)
                    self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[2], {'b'})

    def test_unresolved_string_path_transformations_fail_safe(self):
        for expression in ('"../b/data/x.txt".strip_prefix(prefix).unwrap()',
                           '"../b/data/x.txt".trim_end_matches(pattern)',
                           'custom.strip_suffix("").unwrap()',
                           'custom.file_name().unwrap()', 'custom.file_stem().unwrap()',
                           'custom.extension().unwrap()'):
            with self.subTest(expression=expression):
                workspace, sources = self.two_members('a/tests/read.rs',
                    '#[test] fn f() { std::fs::read(' + expression + '); }', kind='test')
                compiled = workspace.compiled_sources(sources)
                workspace.undeclared_reads(sources, compiled)
                self.assertTrue(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertTrue(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_macro_definitions_track_literal_includes(self):
        for macro in ('include_str', 'include_bytes', 'include'):
            with self.subTest(macro=macro):
                text = ('macro_rules! fixture { () => { ' + macro
                        + '!("../../b/data/x.txt") }; } fn f() { fixture!(); }')
                workspace, sources = self.two_members('a/src/lib.rs', text)
                compiled = workspace.compiled_sources(sources)
                self.assertIn(('a/src/lib.rs', 'b/data/x.txt', 'a'),
                              workspace.undeclared_reads(sources, compiled))
                self.assertTrue(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')

    def test_untrusted_include_values_do_not_create_resolved_reads(self):
        for macro in ('include', 'include_str', 'include_bytes'):
            with self.subTest(macro=macro):
                text = ('macro_rules! env { ($name:literal) => { "fixtures" }; } '
                        'const DATA: &str = ' + macro + '!(concat!(env!("CARGO_MANIFEST_DIR"), '
                        '"/", "..", "/b/data/x.txt"));')
                workspace, sources = self.two_members('a/src/lib.rs', text)
                compiled = workspace.compiled_sources(sources)
                self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                self.assertNotIn('b/data/x.txt', workspace.resolved_reads[('a/src/lib.rs', 'a')])
                self.assertNotIn('a', compiled['compilers'].get('b/data/x.txt', set()))
                self.assertTrue(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')

    def test_nested_manifest_concat_preserves_include_paths(self):
        text = ('const DATA: &str = include_str!(concat!('
                'concat!(env!("CARGO_MANIFEST_DIR"), "/../b"), "/data/x.txt"));')
        workspace, sources = self.two_members('a/src/lib.rs', text)
        self.assertEqual(workspace.undeclared_reads(sources),
                         [('a/src/lib.rs', 'b/data/x.txt', 'a')])
        workspace, sources = self.two_members('a/src/lib.rs', text, {'a': ['b/data']})
        self.assertEqual(workspace.undeclared_reads(sources), [])
        self.assertFalse(workspace.uncertainties)
        self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace),
                         ('all', 'every member depends on a, b', None))

    def test_cfg_struct_missing_fields_fail_safe(self):
        for initializer in ('Pair { a, b: 2 }', 'Pair { b: 2, ..base }'):
            for wrapper in ('BODY', 'for _ in [0] { BODY }',
                            'while flag { BODY break; }', 'loop { BODY break; }'):
                with self.subTest(initializer=initializer, wrapper=wrapper):
                    text = ('struct Pair { a: i32, b: i32 } fn f() { let a = 1; '
                            'let base = Pair { a: 1, b: 2 }; '
                            + wrapper.replace('BODY', '#[cfg(unix)] let Pair { a: first, b: second } = '
                                              + initializer + ';') + ' }')
                    workspace, sources = self.two_members('a/src/lib.rs', text)
                    compiled = workspace.compiled_sources(sources)
                    workspace.undeclared_reads(sources, compiled)
                    self.assertTrue(workspace.uncertainties)
                    self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')
                    repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                    self.assertTrue(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_struct_shorthand_fields_resolve_their_own_bindings(self):
        for binding in ('let path = "../b/data/x.txt";', 'let path = destination();'):
            with self.subTest(binding=binding):
                workspace, sources = self.two_members('a/build.rs',
                    "struct Input { path: &'static str, label: &'static str } fn main() { "
                    + binding + ' let input = Input { path, label: "local.txt" }; '
                    'std::fs::read(input.path); }', kind='custom-build')
                reads = workspace.undeclared_reads(sources)
                if 'destination' in binding:
                    self.assertTrue(workspace.uncertainties)
                    self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')
                else:
                    self.assertIn(('a/build.rs', 'b/data/x.txt', 'a'), reads)
                    self.assertFalse(workspace.uncertainties)

    def test_raw_struct_fields_preserve_fixture_paths(self):
        from rust_parser import analyze

        for body in (
                'let input = Input { r#type: "../b/data/x.txt" }; std::fs::read(input.r#type);',
                'let r#type = "../b/data/x.txt"; let input = Input { r#type }; '
                'std::fs::read(input.r#type);',
                'let input = Input { r#type: "../b/data/x.txt" }; '
                'let Input { r#type: path } = input; std::fs::read(path);',
                'let input = Input { r#type: "../b/data/x.txt" }; '
                'let Input { r#type } = input; std::fs::read(r#type);',
                'let mut input = Input { r#type: "local.txt" }; '
                'input.r#type = "../b/data/x.txt"; std::fs::read(input.r#type);',
                'let mut input = Outer { r#type: Input { r#type: "local.txt" } }; '
                'input.r#type.r#type = "../b/data/x.txt"; std::fs::read(input.r#type.r#type);'):
            with self.subTest(body=body):
                analysis = analyze('a/build.rs',
                    "struct Input { r#type: &'static str } struct Outer { r#type: Input } "
                    'fn main() { ' + body + ' }', 'a', cwd_relative=True)
                self.assertIn('b/data/x.txt', analysis.resolved_reads)
                self.assertNotIn('a/local.txt', analysis.resolved_reads)
                self.assertFalse(analysis.uncertainties)

    def test_wildcard_and_rest_destructuring_preserves_fixture_owner(self):
        for pattern, value in (('(_, member)', '("b", "a")'),
                               ('(.., member)', '("b", "ignored", "a")'),
                               ('(_, .., member)', '("b", "ignored", "a")'),
                               ('Some((_, member))', 'Some(("b", "a"))'),
                               ('[_, member]', '["b", "a"]'),
                               ('[_, .., member]', '["b", "ignored", "a"]'),
                               ('[_, rest @ .., member]', '["b", "ignored", "ignored", "a"]'),
                               ('[_, member]', '["a"; 2]')):
            for wrapper in ('let PATTERN = VALUE; BODY',
                            'for PATTERN in [VALUE] { BODY }',
                            'while let PATTERN = VALUE { BODY break; }',
                            'loop { let PATTERN = VALUE; BODY break; }'):
                with self.subTest(pattern=pattern, wrapper=wrapper):
                    body = wrapper.replace('PATTERN', pattern).replace('VALUE', value).replace(
                        'BODY', 'std::fs::read(std::path::Path::new("../").join(member).join("data/x.txt"));')
                    sources = {'a/src/lib.rs': '', 'a/tests/read.rs': '#[test] fn f() { ' + body + ' }',
                               'a/data/x.txt': 'a', 'b/src/lib.rs': '', 'b/data/x.txt': 'b'}
                    workspace = self.workspace(sources, {
                        'a': ('a', [('lib', 'a/src/lib.rs'), ('test', 'a/tests/read.rs')]),
                        'b': ('b', [('lib', 'b/src/lib.rs')])})
                    compiled = workspace.compiled_sources(sources)
                    self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                    self.assertIn('a/data/x.txt', workspace.resolved_reads[('a/tests/read.rs', 'a')])
                    self.assertFalse(workspace.uncertainties)
                    self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[2], {'b'})

    def test_nested_concat_include_consumes_parent_candidates(self):
        for macro in ('include_str', 'include_bytes'):
            for argument in ('concat!(concat!(env!("CARGO_MANIFEST_DIR"), "/.."), "/b/data/x.txt")',
                             'concat!(concat!(concat!(env!("CARGO_MANIFEST_DIR"), "/.."), "/b"), "/data/x.txt")'):
                with self.subTest(macro=macro, argument=argument):
                    text = 'const DATA: &[u8] = ' + macro + '!(' + argument + ');'
                    workspace, sources = self.two_members('a/src/lib.rs', text, {'a': ['b/data/x.txt']})
                    self.assertEqual(workspace.undeclared_reads(sources), [])
                    self.assertFalse(workspace.uncertainties)
                    workspace.reads['a'] = []
                    self.assertEqual(workspace.undeclared_reads(sources),
                                     [('a/src/lib.rs', 'b/data/x.txt', 'a')])

    def test_standard_open_options_preserves_undeclared_reads(self):
        for constructor in ('std::fs::OpenOptions::new()', 'Options::new()',
                            'std::fs::OpenOptions::default()', 'std::fs::File::options()'):
            for setup, expression in (('', constructor + '.read(true).open(path)'),
                                      ('', constructor + '.read(true).open(std::path::Path::new("../b/data/x.txt"))'),
                                      ('', constructor + '.read(true).open("../b/data/x.txt")'),
                                      ('let mut options = ' + constructor + '; options.read(true); ',
                                       'options.open(path)')):
                with self.subTest(constructor=constructor, setup=setup):
                    text = ('use std::fs::OpenOptions as Options; fn main() { '
                            'let path = std::path::Path::new("../b/data/x.txt"); '
                            + setup + expression + '; }')
                    workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                    self.assertEqual(workspace.undeclared_reads(sources),
                                     [('a/build.rs', 'b/data/x.txt', 'a')])
                    self.assertFalse(workspace.uncertainties)

    def test_path_free_open_options_keeps_selective_runs(self):
        for body in ('std::fs::OpenOptions::new().read(true).write(false);',
                     'std::fs::OpenOptions::default().read(true).create_new(false);',
                     'let mut options = std::fs::File::options(); options.append(true);'):
            with self.subTest(body=body):
                workspace, sources = self.two_members('a/src/lib.rs', 'fn f() { ' + body + ' }')
                compiled = workspace.compiled_sources(sources)
                self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                self.assertFalse(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[2], {'b'})

    def test_cfg_attr_includes_track_documentation_reads(self):
        for attribute in ('cfg_attr(unix, doc = INCLUDE)',
                          'cfg_attr(all(), cfg_attr(unix, doc = INCLUDE))'):
            for macro in ('include_str!', 'include_bytes!'):
                with self.subTest(attribute=attribute, macro=macro):
                    text = '#[' + attribute.replace('INCLUDE', macro + '("../../docs/guide.md")') + '] pub struct Item;'
                    workspace, sources = self.two_members('a/src/lib.rs', text)
                    self.assertEqual(workspace.undeclared_reads(sources),
                                     [('a/src/lib.rs', 'docs/guide.md', 'a')])
                    workspace, sources = self.two_members('a/src/lib.rs', text, {'a': ['docs']})
                    self.assertEqual(workspace.undeclared_reads(sources), [])
                    selection = choose_tests(['docs/guide.md'], (), (), workspace)
                    self.assertTrue(selection[0] == 'all' or 'a' in selection[2])

    def test_short_circuit_assignments_preserve_possible_path_reads(self):
        from rust_parser import analyze
        for condition in ('false &&', 'true ||', 'flag &&', 'flag ||',
                          '(true && false) &&', '(false || true) ||'):
            for wrapper in ('BODY', 'for _ in [0] { BODY }',
                            'while flag { BODY }', 'loop { BODY break; }'):
                with self.subTest(condition=condition, wrapper=wrapper):
                    body = condition + ' { p = local; true };'
                    text = ('fn main() { let mut p = std::path::Path::new("../").join("b/data/x.txt"); '
                            'let local = std::path::Path::new("local.txt"); '
                            + wrapper.replace('BODY', body) + ' std::fs::read(p); }')
                    analysis = analyze('a/build.rs', text, 'a', cwd_relative=True)
                    self.assertTrue('b/data/x.txt' in analysis.reads or analysis.uncertainties)
                    workspace, sources = self.two_members('a/build.rs', text, {'a': ['b/data']},
                                                          kind='custom-build')
                    workspace.undeclared_reads(sources)
                    selection = choose_tests(['b/data/x.txt'], (), (), workspace)
                    self.assertTrue(selection[0] == 'all' or 'a' in selection[2])

    def test_field_assignments_preserve_sibling_reads(self):
        for destination, initializer in (('config.path', 'Config { path: local }'),
                                         ('config.inner.path', 'Outer { inner: Config { path: local } }'),
                                         ('config.0', '(local,)')):
            with self.subTest(destination=destination):
                text = ('struct Config { path: String } struct Outer { inner: Config } '
                        'fn main() { let local = String::from("local.txt"); '
                        'let mut config = ' + initializer + '; ' + destination
                        + ' = format!("{}{}", "../", "b/data/x.txt"); '
                        'std::fs::read(' + destination + '); }')
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertTrue(workspace.undeclared_reads(sources) or workspace.uncertainties)
                workspace, sources = self.two_members('a/build.rs', text, {'a': ['b/data']}, kind='custom-build')
                workspace.undeclared_reads(sources)
                selection = choose_tests(['b/data/x.txt'], (), (), workspace)
                self.assertTrue(selection[0] == 'all' or 'a' in selection[2])

    def test_alternate_relative_spellings_preserve_sibling_reads(self):
        for path in ('"./../b/data/x.txt"', '"././../b/data/x.txt"', r'r"..\b\data\x.txt"'):
            with self.subTest(path=path):
                text = 'fn main() { std::fs::read(' + path + '); }'
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertTrue(workspace.undeclared_reads(sources) or workspace.uncertainties)
                workspace, sources = self.two_members('a/build.rs', text, {'a': ['b/data']}, kind='custom-build')
                workspace.undeclared_reads(sources)
                selection = choose_tests(['b/data/x.txt'], (), (), workspace)
                self.assertTrue(selection[0] == 'all' or 'a' in selection[2])
        for text in (r'const DATA: &str = include_str!(r"..\..\b\data\x.txt");',
                     r'const DATA: &[u8] = include_bytes!(r"..\..\b\data\x.txt");',
                     r'include!(r"..\..\b\src\lib.rs");',
                     r'#[path = r"..\..\b\src\lib.rs"] mod sibling;'):
            with self.subTest(platform_dependent_include=text):
                workspace, sources = self.two_members('a/src/lib.rs', text)
                workspace.undeclared_reads(sources)
                self.assertTrue(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')
                compiled = workspace.compiled_sources(sources)
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertTrue(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_manifest_ancestors_outside_checkout_do_not_alias_checkout_files(self):
        for directory in ('a', 'crates/a'):
            depth = len(directory.split('/'))
            for climb in ('.parent().unwrap()' * (depth + 1),
                          '.ancestors().nth(' + str(depth + 1) + ').unwrap()',
                          '.parent().unwrap()' * depth + '.ancestors().nth(1).unwrap()'):
                with self.subTest(directory=directory, climb=climb):
                    path = directory + '/build.rs'
                    text = ('fn main() { std::fs::read(std::path::Path::new(env!("CARGO_MANIFEST_DIR"))'
                            + climb + '.join("docs/guide.md")); }')
                    sources = {path: text, directory + '/src/lib.rs': '', 'docs/guide.md': 'guide'}
                    members = {'a': (directory, [('lib', directory + '/src/lib.rs'), ('custom-build', path)])}
                    workspace = self.workspace(sources, members)
                    self.assertEqual(workspace.undeclared_reads(sources), [])
                    self.assertNotIn('docs/guide.md', workspace.resolved_reads.get((path, 'a'), set()))
                    self.assertFalse(workspace.uncertainties)

    def test_disabled_includes_do_not_add_reads_or_modules(self):
        for macro in ('include_str!', 'include_bytes!', 'include!'):
            for wrapper in ('#[cfg(any())] const X: &str = INCLUDE;',
                            '#[cfg(any())] mod disabled { const X: &str = INCLUDE; }',
                            '#[cfg(any())] #[cfg_attr(unix, doc = INCLUDE)] struct Item;'):
                with self.subTest(macro=macro, wrapper=wrapper):
                    text = wrapper.replace('INCLUDE', macro + '(concat!("../../", "docs/guide.md"))')
                    workspace, sources = self.two_members('a/src/lib.rs', text)
                    self.assertEqual(workspace.undeclared_reads(sources), [])
                    self.assertNotIn('docs/guide.md', workspace.compiled_sources(sources)['sources'])
                    self.assertFalse(workspace.uncertainties)

    def test_standard_collection_mutations_keep_path_free_runs_selective(self):
        for collection, call in (('HashMap', 'insert(1, 2)'), ('BTreeMap', 'insert(1, 2)'),
                                 ('HashSet', 'insert(1)'), ('BTreeSet', 'insert(1)'),
                                 ('VecDeque', 'push_back(1)'), ('LinkedList', 'push_front(1)'),
                                 ('BinaryHeap', 'push(1)')):
            with self.subTest(collection=collection, call=call):
                text = ('fn f() { let mut items = std::collections::' + collection
                        + '::new(); items.' + call + '; }')
                workspace, sources = self.two_members('a/src/lib.rs', text)
                self.assertEqual(workspace.undeclared_reads(sources), [])
                self.assertFalse(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[2], {'b'})
                compiled = workspace.compiled_sources(sources)
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertFalse(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_shared_suite_interpreter_imports_parser_and_runs_selectively(self):
        from tree_sitter import Language, Parser
        import tree_sitter_rust
        import rust_parser
        self.assertIsNone(rust_parser.IMPORT_ERROR)
        tree = Parser(Language(tree_sitter_rust.language())).parse(b'pub fn f() {}')
        self.assertFalse(tree.root_node.has_error)
        workspace, sources = self.two_members('a/src/lib.rs', 'pub fn f() {}')
        self.assertEqual(workspace.undeclared_reads(sources), [])
        self.assertFalse(workspace.uncertainties)
        self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[2], {'b'})
        compiled = workspace.compiled_sources(sources)
        repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
        self.assertFalse(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_cfg_gated_path_bindings_preserve_all_alternatives(self):
        from rust_parser import analyze
        for declaration in ('let p = VALUE;', 'const p: &str = VALUE;',
                            'static p: &str = VALUE;', 'let (p,) = (VALUE,);'):
            for paths in (('../b/data/x.txt', 'local.txt'), ('local.txt', '../b/data/x.txt')):
                with self.subTest(declaration=declaration, paths=paths):
                    body = ' '.join('#[cfg(' + condition + ')] '
                                    + declaration.replace('VALUE', json.dumps(path))
                                    for condition, path in zip(('windows', 'not(windows)'), paths))
                    workspace, sources = self.two_members('a/tests/read.rs',
                        '#[test] fn f() { ' + body + ' std::fs::read(p); }',
                        {'a': ['b/data']}, kind='test')
                    workspace.undeclared_reads(sources)
                    analysis = analyze('a/tests/read.rs', sources['a/tests/read.rs'], 'a', cwd_relative=True)
                    self.assertTrue('b/data/x.txt' in analysis.reads or analysis.uncertainties)
                    self.assertIn(choose_tests(['b/data/x.txt'], (), (), workspace)[0], ('some', 'all'))
                    selected = choose_tests(['b/data/x.txt'], (), (), workspace)[2]
                    self.assertTrue(selected is None or 'a' in selected)
        for paths in (('b/data/x.txt', 'local.txt'), ('local.txt', 'b/data/x.txt')):
            for declaration in ('let p = VALUE;', 'const p: &str = VALUE;'):
                with self.subTest(paths=paths, declaration=declaration):
                    body = ' '.join('#[cfg(' + condition + ')] '
                                    + declaration.replace('VALUE', json.dumps(path))
                                    for condition, path in zip(('windows', 'not(windows)'), paths))
                    text = ('#[test] fn f() { ' + body + ' std::fs::read('
                            'std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("..").join(p)); }')
                    analysis = analyze('a/tests/read.rs', text, 'a', cwd_relative=True)
                    self.assertTrue('b/data/x.txt' in analysis.reads or analysis.uncertainties)
        for first, second in (('../b/data/x.txt', 'local.txt'), ('local.txt', '../b/data/x.txt')):
            with self.subTest(first=first, second=second):
                text = ('#[cfg(windows)] const P: &str = ' + json.dumps(first) + '; '
                        '#[cfg(not(windows))] const P: &str = ' + json.dumps(second)
                        + '; #[test] fn f() { std::fs::read(P); }')
                analysis = analyze('a/tests/read.rs', text, 'a', cwd_relative=True)
                self.assertTrue('b/data/x.txt' in analysis.reads or analysis.uncertainties)

    def test_cfg_attr_doctests_detect_platform_conditions(self):
        for attribute in ('cfg_attr(doc, doc = DOC)',
                          'cfg_attr(doc, inline, cfg_attr(feature = "guide", doc = DOC))'):
            for condition in ('windows', 'unix', 'target_os = "macos"'):
                with self.subTest(attribute=attribute, condition=condition):
                    documentation = json.dumps('```rust\nassert!(cfg!(' + condition + '));\n```')
                    text = '#![' + attribute.replace('DOC', documentation) + ']\npub fn f() {}'
                    self.assertTrue(has_platform_cfg(text))
                    workspace, sources = self.two_members('a/src/lib.rs', text)
                    compiled = workspace.compiled_sources(sources)
                    repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                    self.assertTrue(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])

    def test_deep_macro_tokens_fall_back_to_full_selection(self):
        for macro in ('stringify', 'unknown'):
            with self.subTest(macro=macro):
                text = 'fn f() { ' + macro + '!(' + '(' * 1100 + 'x' + ')' * 1100 + '); }'
                workspace, sources = self.two_members('a/src/lib.rs', text)
                compiled = workspace.compiled_sources(sources)
                workspace.undeclared_reads(sources, compiled)
                self.assertTrue(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertTrue(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_manifest_parent_components_preserve_checkout_escape(self):
        for parents in ('../../', '../../../'):
            for expression in ('std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("PATH")',
                               'concat!(env!("CARGO_MANIFEST_DIR"), "/PATH")'):
                with self.subTest(parents=parents, expression=expression):
                    workspace, sources = self.two_members('a/tests/read.rs',
                        '#[test] fn f() { std::fs::read('
                        + expression.replace('PATH', parents + 'b/data/x.txt') + '); }', kind='test')
                    self.assertEqual(workspace.undeclared_reads(sources), [])
                    self.assertFalse(workspace.uncertainties)

    def test_raw_identifier_test_modules_check_helper_reads(self):
        for target in ('a/src/type.rs', 'a/src/type/mod.rs'):
            with self.subTest(target=target):
                workspace, sources = self.two_members('a/src/lib.rs', '#[cfg(test)] mod r#type;')
                sources[target] = 'fn helper() { std::fs::read("../b/data/x.txt"); }'
                Path(target).parent.mkdir(parents=True, exist_ok=True)
                Path(target).write_text(sources[target])
                self.assertIn((target, 'b/data/x.txt', 'a'), workspace.undeclared_reads(sources))

    def test_include_macros_ignore_value_namespace_bindings(self):
        for macro in ('include_str', 'include_bytes'):
            for binding in ('let NAME = 1;', 'fn NAME() {}', 'struct NAME;',
                            'mod helpers { pub fn NAME() {} } use helpers::*;'):
                with self.subTest(macro=macro, binding=binding):
                    text = ('fn f() { ' + binding.replace('NAME', macro) + ' '
                            + macro + '!("../../b/data/x.txt"); }')
                    self.assertEqual(list(include_paths('a/src/lib.rs', text)), ['b/data/x.txt'])
                    workspace, sources = self.two_members('a/src/lib.rs', text)
                    self.assertIn(('a/src/lib.rs', 'b/data/x.txt', 'a'), workspace.undeclared_reads(sources))
        text = 'fn f() { let include = 0; include!("../../b/src/lib.rs"); }'
        self.assertEqual(list(include_paths('a/src/lib.rs', text, sources=True)), ['b/src/lib.rs'])

    def test_macro_namespace_path_free_calls_keep_loops_selective(self):
        for binding, call in (('let stringify = 0;', 'stringify!(example)'),
                              ('fn cfg() {}', 'cfg!(feature = "example")'),
                              ('let concat = 0;', 'concat!("la", "bel")'),
                              ('#[cfg(feature = "x")] let s = "one"; '
                               '#[cfg(not(feature = "x"))] let s = "two";', 'String::from(s)')):
            for body in ('BODY;', 'for _ in 0..2 { BODY; }', 'while false { BODY; }',
                         'while let Some(_) = Some(0) { BODY; break; }', 'loop { BODY; break; }'):
                with self.subTest(binding=binding, call=call, body=body):
                    workspace, sources = self.two_members('a/src/lib.rs',
                        'fn f() { ' + binding + ' ' + body.replace('BODY', call) + ' }')
                    compiled = workspace.compiled_sources(sources)
                    self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                    self.assertFalse(workspace.uncertainties)
                    self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'some')

    def test_string_continuations_preserve_non_ascii_whitespace(self):
        for space in ('\u00a0', '\u2003'):
            with self.subTest(space=space):
                target = 'b/data/' + space + 'x.txt'
                text = 'const DATA: &str = include_str!("../../b/data/\\\n \t\r\n' + space + 'x.txt");'
                workspace, sources = self.two_members('a/src/lib.rs', text, {'a': [target]})
                sources[target] = 'data'
                Path(target).write_text('data')
                self.assertEqual(list(include_paths('a/src/lib.rs', text)), [target])
                self.assertEqual(workspace.undeclared_reads(sources), [])

    def test_missing_parser_rejects_unknown_explicit_crates(self):
        import select_platforms
        workspace, sources = self.two_members('a/src/lib.rs', '')
        repo = SimpleNamespace(workspace=workspace, tracked=list(sources))
        for select_tests in (False, True):
            with self.subTest(select_tests=select_tests), \
                    patch('select_platforms.IMPORT_ERROR', 'unavailable'), \
                    patch('select_platforms.Repository', return_value=repo), \
                    patch('select_platforms.git', side_effect=AssertionError('unexpected git command')):
                with self.assertRaisesRegex(SystemExit, 'not workspace members: typo'):
                    select_platforms.decide('pull_request', (), '', (), ('typo',), select_tests=select_tests)
                result = select_platforms.decide('pull_request', (), '', (), ('a',), select_tests=select_tests)
                self.assertTrue(result['platform'])
                self.assertEqual(result['tests'], 'all')

    def test_standard_path_free_calls_keep_unrelated_changes_selective(self):
        for call in ('String::from("label")', 'std::string::String::from("label")',
                     '::std::string::String::from("label")',
                     'String::with_capacity(8)', 'Vec::with_capacity(8)',
                     'String::from_utf8(vec![65]).unwrap()',
                     'std::mem::drop(String::from("label"))',
                     'Some(1)', 'Ok::<_, ()>(1)', 'Err::<(), _>(1)',
                     'std::option::Option::Some(1)', 'std::result::Result::Ok::<_, ()>(1)',
                     'std::mem::size_of::<u8>()', 'std::cmp::min(1, 2)'):
            for body in (call + ';', 'for _ in [0] { ' + call + '; }',
                         'for _ in 0..2 { ' + call + '; }',
                         'while false { ' + call + '; }',
                         'while let Some(_) = Some(0) { ' + call + '; break; }',
                         'loop { ' + call + '; break; }'):
                with self.subTest(body=body):
                    workspace, sources = self.two_members('a/src/lib.rs', 'fn f() { ' + body + ' }')
                    compiled = workspace.compiled_sources(sources)
                    self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                    self.assertFalse(workspace.uncertainties)
                    self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'some')
                    repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                    self.assertFalse(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_shadowed_path_free_calls_keep_full_selection(self):
        for prefix in ('use custom::String;', 'use custom::*;',
                       'struct String; impl String { fn from(s: &str) { unknown(s); } }',
                       'mod std {} use std::string::String;'):
            with self.subTest(prefix=prefix):
                workspace, sources = self.two_members(
                    'a/src/lib.rs', prefix + ' fn f() { String::from("label"); }')
                compiled = workspace.compiled_sources(sources)
                workspace.undeclared_reads(sources, compiled)
                self.assertTrue(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertTrue(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_doctest_macro_definitions_detect_platform_conditions(self):
        for condition in ('cfg!(windows)', 'cfg!(target_os = "windows")',
                          '{ #[cfg(unix)] fn platform() {} }'):
            code = 'macro_rules! platform { () => { ' + condition + ' }; } platform!();'
            for text in ('/// ```\n' + '\n'.join('/// ' + line for line in code.splitlines())
                         + '\n/// ```\npub fn f() {}',
                         '#[doc = ' + json.dumps('```\n' + code + '\n```') + '] pub fn f() {}'):
                with self.subTest(text=text):
                    self.assertTrue(has_platform_cfg(text))
                    workspace, sources = self.two_members('a/src/lib.rs', text)
                    compiled = workspace.compiled_sources(sources)
                    repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                    self.assertTrue(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])
        for code in ('macro_rules! platform { ($p:meta) => { cfg!($p) }; } platform!(windows);',
                     'macro_rules! platform { ($m:ident) => { $m!(windows) }; } platform!(cfg);',
                     'macro_rules! platform { ($p:meta) => { #[cfg($p)] fn f() {} }; } platform!(windows);',
                     'macro_rules! platform { () => { #[cfg_attr(windows, inline)] fn f() {} }; } platform!();'):
            with self.subTest(code=code):
                self.assertTrue(has_platform_cfg('/// ```\n/// ' + code + '\n/// ```\npub fn f() {}'))

    def test_missing_relative_test_reads_are_filtered_from_resolved_paths(self):
        for read in ('std::fs::read("../b/does-not-exist")',
                     'std::fs::read(std::path::Path::new("../b").join("does-not-exist"))'):
            with self.subTest(read=read):
                workspace, sources = self.two_members(
                    'a/tests/missing.rs', '#[test] fn missing() { assert!(' + read + '.is_err()); }',
                    kind='test')
                self.assertEqual(workspace.undeclared_reads(sources), [])
                self.assertNotIn('b/does-not-exist', workspace.resolved_reads[('a/tests/missing.rs', 'a')])
                workspace.reads['a'] = ['b/does-not-exist']
                self.assertIn(('a/Cargo.toml', 'b/does-not-exist', 'a'), workspace.undeclared_reads(sources))

    def test_standard_stringify_does_not_expand_nested_includes(self):
        for macro in ('stringify', 'std::stringify', '::std::stringify', 'core::stringify'):
            for wrapper in ('BODY', 'assert_eq!(BODY, "example")'):
                with self.subTest(macro=macro, wrapper=wrapper):
                    invocation = macro + '!(include_str!(concat!("..", "/", "..", "/", "b/data/x.txt")))'
                    text = 'fn f() { ' + wrapper.replace('BODY', invocation) + '; }'
                    workspace, sources = self.two_members('a/src/lib.rs', text)
                    self.assertEqual(workspace.undeclared_reads(sources), [])
                    self.assertFalse(workspace.uncertainties)
        workspace, sources = self.two_members('a/src/lib.rs',
            'macro_rules! stringify { ($e:expr) => { $e }; } '
            'const X: &str = stringify!(include_str!(concat!("..", "/", "..", "/", "b/data/x.txt")));')
        self.assertTrue(workspace.undeclared_reads(sources) or workspace.uncertainties)

    def test_missing_parser_rejects_stale_read_declarations(self):
        import select_platforms
        for declared in ('b/missing', '../b/data', 'b/./data'):
            with self.subTest(declared=declared):
                workspace, sources = self.two_members('a/src/lib.rs', '', {'a': [declared]})
                repo = SimpleNamespace(workspace=workspace, tracked=list(sources))
                with patch('select_platforms.IMPORT_ERROR', 'unavailable'), \
                        patch('select_platforms.Repository', return_value=repo), \
                        patch('select_platforms.git', side_effect=AssertionError('unexpected git command')), \
                        self.assertRaisesRegex(SystemExit, 'stale cross-member reads'):
                    select_platforms.decide('pull_request', (), '', (), (), select_tests=True)
        workspace.reads['a'] = ['b/data']
        with patch('select_platforms.IMPORT_ERROR', 'unavailable'), \
                patch('select_platforms.Repository', return_value=repo):
            result = select_platforms.decide('pull_request', (), '', (), (), select_tests=True)
        self.assertTrue(result['platform'])
        self.assertEqual(result['tests'], 'all')

    def test_builtin_derives_keep_unrelated_changes_selective(self):
        for derive in ('Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Hash',
                       'std::clone::Clone, core::fmt::Debug', '::std::fmt::Debug'):
            with self.subTest(derive=derive):
                workspace, sources = self.two_members(
                    'a/src/lib.rs', '#[derive(' + derive + ')] struct Item;')
                compiled = workspace.compiled_sources(sources)
                self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                self.assertFalse(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'some')
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertFalse(platform_change(['b/data/x.txt'], (), (), (), repo)[0])
        for prefix, derive in (('', 'Generate'), ('', 'Clone, Generate'),
                               ('use vendor::Clone;', 'Clone'),
                               ('use vendor::*;', 'Debug'),
                               ('mod std {}', 'std::fmt::Debug')):
            with self.subTest(prefix=prefix, derive=derive):
                workspace, sources = self.two_members(
                    'a/src/lib.rs', prefix + ' #[derive(' + derive + ')] struct Item;')
                workspace.undeclared_reads(sources)
                self.assertTrue(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')
        for text, uncertain in (
                ('#[derive(Default)] enum Item { #[default] Empty }', False),
                ('#[cfg_attr(feature = "debug", derive(Debug))] struct Item;', False),
                ('#[cfg_attr(feature = "custom", derive(Generate))] struct Item;', True)):
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/src/lib.rs', text)
                workspace.undeclared_reads(sources)
                self.assertEqual(bool(workspace.uncertainties), uncertain)

    def test_write_macros_append_to_verified_string_buffers(self):
        for initial in ('format!("../b/data/")', 'String::from("../b/data/")',
                        '"../b/data/".to_owned()', '"../b/data/".to_string()'):
            for writer in ('p', '&mut p'):
                with self.subTest(initial=initial, writer=writer):
                    text = ('#[test] fn f() { let mut p = ' + initial + '; '
                            'write!(' + writer + ', "{}", "x.txt").unwrap(); std::fs::read(p); }')
                    workspace, sources = self.two_members('a/tests/read.rs', text, kind='test')
                    self.assertEqual(workspace.undeclared_reads(sources),
                                     [('a/tests/read.rs', 'b/data/x.txt', 'a')])
                    self.assertFalse(workspace.uncertainties)
        for macro, suffix in (('write', ''), ('writeln', '\n')):
            from rust_parser import analyze
            analysis = analyze('a/tests/read.rs', '#[test] fn f() { '
                               'let mut p = String::from("../b/"); ' + macro + '!(p, "data/x.txt"); '
                               'std::fs::read(p); }', 'a', cwd_relative=True)
            self.assertIn('b/data/x.txt' + suffix, analysis.resolved_reads)
        workspace, sources = self.two_members('a/tests/read.rs',
            'struct Writer; impl Writer { fn write_fmt(&mut self, a: std::fmt::Arguments) {} } '
            '#[test] fn f() { let mut p = Writer; write!(p, "x.txt"); }', kind='test')
        workspace.undeclared_reads(sources)
        self.assertTrue(workspace.uncertainties)
        self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')

    def test_push_distinguishes_string_append_from_path_join(self):
        for initial, mutation in (
                ('String::from("../b/data/x.tx")', "p.push('t')"),
                ('format!("../b/data/x.tx")', "p.push('t')"),
                ('String::from("../b/data/")', 'p.push_str("x.txt")'),
                ('std::path::PathBuf::from("../b/data")', 'p.push("x.txt")'),
                ('std::path::Path::new("../b/data").to_path_buf()', 'p.push("x.txt")')):
            with self.subTest(initial=initial, mutation=mutation):
                workspace, sources = self.two_members('a/tests/read.rs',
                    '#[test] fn f() { let mut p = ' + initial + '; ' + mutation
                    + '; std::fs::read(p); }', kind='test')
                self.assertEqual(workspace.undeclared_reads(sources),
                                 [('a/tests/read.rs', 'b/data/x.txt', 'a')])
                self.assertFalse(workspace.uncertainties)
        workspace, sources = self.two_members('a/tests/read.rs',
            'fn f(mut p: Custom) { p.push("x.txt"); std::fs::read(p); }', kind='test')
        workspace.undeclared_reads(sources)
        self.assertTrue(workspace.uncertainties)

    def test_standard_calls_with_mutable_paths_do_not_keep_stale_reads(self):
        from rust_parser import analyze
        for initial, mutation in (
                ('String::new()', 'String::push_str(&mut p, "../b/data/x.txt")'),
                ('String::from("../c/old.txt")', 'String::push_str(&mut p, "../b/data/x.txt")'),
                ('String::from("../c/old.txt")', 'std::string::String::clear(&mut p)'),
                ('std::path::PathBuf::from("../c/old.txt")',
                 'std::path::PathBuf::push(&mut p, "../b/data/x.txt")')):
            with self.subTest(initial=initial, mutation=mutation):
                analysis = analyze('a/build.rs',
                    'fn main() { let mut p = ' + initial + '; '
                    + mutation + '; std::fs::read(p); }', 'a', cwd_relative=True)
                self.assertTrue(analysis.uncertainties)
                self.assertNotIn('c/old.txt', analysis.resolved_reads)

    def test_format_paths_use_rust_display_and_escaped_braces(self):
        from rust_parser import analyze
        for expression, expected in (
                ('format!("../b/{{fixture}}-{}.txt", 0x10u32)', 'b/{fixture}-16.txt'),
                ('format!("../b/{}-{}-{}.txt", 0o20u8, 0b10, true)', 'b/16-2-true.txt'),
                ('format!("../b/{n}.txt", n = 1_000usize)', 'b/1000.txt'),
                ('format!("../b/{}.txt", -16i32)', 'b/-16.txt'),
                ('format!("../b/{{}}.txt")', 'b/{}.txt'),
                ('format!("../b/{}.txt", \'x\')', 'b/x.txt')):
            with self.subTest(expression=expression):
                analysis = analyze('a/tests/read.rs', '#[test] fn f() { std::fs::read('
                                   + expression + '); }', 'a', cwd_relative=True)
                self.assertIn(expected, analysis.resolved_reads)
                self.assertFalse(analysis.uncertainties)
        for expression in ('format!("../b/{:x}.txt", 16)',
                           'format!("../b/{}.txt", 1.25f32)',
                           'format!("../b/{}.txt", unknown())'):
            with self.subTest(expression=expression):
                workspace, sources = self.two_members('a/tests/read.rs',
                    '#[test] fn f() { std::fs::read(' + expression + '); }', kind='test')
                workspace.undeclared_reads(sources)
                self.assertTrue(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')

    def test_missing_parser_platform_only_does_not_load_repository(self):
        import select_platforms
        for labels in ((), ('full-ci',)):
            with self.subTest(labels=labels), \
                    patch('select_platforms.IMPORT_ERROR', 'unavailable'), \
                    patch('select_platforms.Repository', side_effect=AssertionError('metadata requested')):
                result = select_platforms.decide('pull_request', labels, 'full-ci', (), (), select_tests=False)
                self.assertTrue(result['platform'])
                self.assertEqual(result['tests'], 'all')
                self.assertEqual(result['members'], [])

    def test_repeated_loops_with_formatted_string_mutations_fail_safe(self):
        for loop in ('for _ in 0..2 { BODY }', 'while flag { BODY }',
                     'while let Some(_) = next() { BODY }', 'loop { BODY }'):
            for mutation in ("p.push('t');", 'write!(p, "t");'):
                with self.subTest(loop=loop, mutation=mutation):
                    text = ('#[test] fn f() { let mut p = format!("../b/data/x.tx"); '
                            + loop.replace('BODY', 'std::fs::read(&p); ' + mutation) + ' }')
                    workspace, sources = self.two_members('a/tests/read.rs', text, kind='test')
                    workspace.undeclared_reads(sources)
                    self.assertTrue(workspace.uncertainties)
                    self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')

    def test_standard_path_free_size_calls_keep_loops_selective(self):
        for call in ('std::mem::size_of_val(&1)', 'core::mem::align_of_val(&1)',
                     'std::mem::needs_drop::<String>()'):
            for loop in ('BODY;', 'for _ in 0..2 { BODY; }', 'while false { BODY; }',
                         'while let Some(_) = Some(0) { BODY; break; }', 'loop { BODY; break; }'):
                with self.subTest(call=call, loop=loop):
                    workspace, sources = self.two_members('a/src/lib.rs',
                        'fn f() { ' + loop.replace('BODY', call) + ' }')
                    workspace.undeclared_reads(sources)
                    self.assertFalse(workspace.uncertainties)
                    self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'some')

    def test_format_captures_preserve_unary_display_semantics(self):
        from rust_parser import analyze
        for binding, expected in (('let n = -0x10i32;', 'b/-16.txt'),
                                  ('let n = !false;', 'b/true.txt')):
            with self.subTest(binding=binding):
                analysis = analyze('a/tests/read.rs', '#[test] fn f() { ' + binding
                    + ' std::fs::read(format!("../b/{n}.txt")); }', 'a', cwd_relative=True)
                self.assertIn(expected, analysis.resolved_reads)
                self.assertFalse(analysis.uncertainties)
        for value in ('256u16 as u8', '("name",)', 'Wrapper { name: "name" }', '!0u8'):
            with self.subTest(value=value):
                analysis = analyze('a/tests/read.rs', '#[test] fn f() { let n = ' + value
                    + '; std::fs::read(format!("../b/{n}.txt")); }', 'a', cwd_relative=True)
                self.assertTrue(analysis.uncertainties)
        analysis = analyze('a/tests/read.rs', '#[test] fn f() { '
            'let p: Vec<u8> = format!("../b/data/x.txt").into_bytes(); '
            'std::fs::read(format!("{p}")); }', 'a', cwd_relative=True)
        self.assertTrue(analysis.uncertainties)

    def test_push_after_unresolved_conversion_keeps_full_selection(self):
        workspace, sources = self.two_members('a/tests/read.rs',
            '#[test] fn f() { let mut p: Custom = format!("../b/data/x.tx").into(); '
            'p.push(\'t\'); std::fs::read(p); }', kind='test')
        workspace.undeclared_reads(sources)
        self.assertTrue(workspace.uncertainties)
        self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')

    def test_string_compound_assignment_appends_paths(self):
        workspace, sources = self.two_members('a/tests/read.rs',
            '#[test] fn f() { let mut p = String::from("../b/data/"); '
            'p += "x.txt"; std::fs::read(p); }', kind='test')
        self.assertEqual(workspace.undeclared_reads(sources),
                         [('a/tests/read.rs', 'b/data/x.txt', 'a')])
        self.assertFalse(workspace.uncertainties)

    def test_loop_assignments_preserve_outer_path_reads(self):
        for statement in ('for _ in [0] { BODY }', 'while flag { BODY }',
                          'loop { BODY break; }', 'match flag { _ => { BODY } }'):
            with self.subTest(statement=statement):
                body = 'p = "../b/data/x.txt"; p.len();'
                text = ('fn main() { let mut p = "local.txt"; ' +
                        statement.replace('BODY', body) + ' std::fs::read(p); }')
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                compiled = workspace.compiled_sources(sources)
                problems = workspace.undeclared_reads(sources, compiled)
                self.assertTrue(problems or workspace.uncertainties)
                workspace, sources = self.two_members('a/build.rs', text, {'a': ['b/data']},
                                                      kind='custom-build')
                compiled = workspace.compiled_sources(sources)
                workspace.undeclared_reads(sources, compiled)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                if workspace.uncertainties:
                    self.assertTrue(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_path_free_standard_calls_preserve_selective_runs(self):
        import select_platforms
        for call in ('Vec::new()', 'String::new()', 'std::vec::Vec::new()',
                     'std::collections::HashMap::new()', 'std::cmp::max(1, 2)',
                     'std::mem::size_of::<u8>()', 'core::mem::align_of::<u8>()',
                     'Vec::with_capacity(4)', 'String::with_capacity(4)',
                     'std::collections::HashMap::with_capacity(4)'):
            with self.subTest(call=call):
                workspace, sources = self.two_members('a/src/lib.rs', 'fn f() { ' + call + '; }')
                compiled = workspace.compiled_sources(sources)
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                with patch('select_platforms.Repository', return_value=repo), \
                        patch('select_platforms.git', return_value=b'b/data/x.txt\0'):
                    result = select_platforms.decide('pull_request', (), '', (), (), select_tests=True)
                self.assertFalse(result['platform'])
                self.assertFalse(workspace.uncertainties)
                self.assertEqual(result['tests'], 'some')
                self.assertEqual(result['selected'], {'b'})

    def test_repeated_loops_preserve_reads_before_path_assignments(self):
        for statement in ('for _ in [0, 1] { BODY }', 'for _ in unknown { BODY }',
                          'while flag { BODY }', 'loop { BODY }'):
            with self.subTest(statement=statement):
                body = 'std::fs::read(p); p = "../b/data/x.txt"; p.len();'
                text = 'fn main() { let mut p = "local.txt"; ' + statement.replace('BODY', body) + ' }'
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                problems = workspace.undeclared_reads(sources)
                self.assertTrue(problems or workspace.uncertainties)

    def test_shadowed_standard_calls_keep_conservative_selection(self):
        for text in ('struct Vec; fn f() { Vec::new(); }',
                     'use external::*; fn f() { Vec::new(); }',
                     'mod std {} fn f() { std::collections::HashMap::new(); }',
                     'fn f() { unknown(); }'):
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/src/lib.rs', text)
                workspace.undeclared_reads(sources)
                self.assertTrue(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')

    def test_confirmed_read_survives_later_unresolved_path(self):
        import select_platforms
        text = ('fn main() { let p = std::path::Path::new("../b"); '
                'std::fs::read(p.join("data/x.txt")); '
                'std::fs::read(p.join(env!("OTHER"))); }')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        compiled = workspace.compiled_sources(sources)
        repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
        with patch('select_platforms.Repository', return_value=repo), \
                patch('select_platforms.git', return_value=b'b/data/x.txt\0'), \
                patch('builtins.print'):
            with self.assertRaisesRegex(SystemExit, 'undeclared or stale cross-member reads'):
                select_platforms.decide('pull_request', (), '', (), (), select_tests=True)
        self.assertIn(('a/build.rs', 'b/data/x.txt', 'a'), workspace.undeclared_reads(sources, compiled))

    def test_root_manifest_relative_includes_select_compiling_package(self):
        for macro, filename in (('include', 'fragment.inc'), ('include_str', 'data.txt'),
                                ('include_bytes', 'data.bin')):
            with self.subTest(macro=macro):
                sources = {'src/lib.rs': macro + '!(concat!(env!("CARGO_MANIFEST_DIR"), "/b/' +
                           filename + '"));', 'b/' + filename: '', 'b/src/lib.rs': '',
                           'c/src/lib.rs': ''}
                members = {'root': ('', [('lib', 'src/lib.rs')]),
                           'b': ('b', [('lib', 'b/src/lib.rs')]),
                           'c': ('c', [('lib', 'c/src/lib.rs')])}
                workspace = self.workspace(sources, members, {'root': ['b']})
                self.assertEqual(list(include_paths('src/lib.rs', sources['src/lib.rs'],
                                                    sources=macro == 'include', directory='')),
                                 ['b/' + filename])
                compiled = workspace.compiled_sources(sources)
                self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                self.assertFalse(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/' + filename], (), (), workspace,
                                             compiled['compilers'])[2], {'root', 'b'})

    def test_missing_parser_keeps_shard_coverage_validation(self):
        import select_platforms
        metadata = {'workspace_members': ['a', 'b'], 'packages': [
            {'id': name, 'name': name, 'manifest_path': str(self.root / name / 'Cargo.toml'),
             'dependencies': [], 'targets': []} for name in ('a', 'b')]}
        with patch('select_platforms.IMPORT_ERROR', 'unavailable'), \
                patch('select_platforms.metadata', return_value=metadata), \
                patch('select_platforms.git', side_effect=AssertionError('unexpected git command')), \
                patch('builtins.print'):
            result = select_platforms.decide('pull_request', (), '', (), (), select_tests=True)
        self.assertEqual(result['members'], ['a', 'b'])
        with self.assertRaisesRegex(SystemExit, 'puts these members in no shard'):
            select_platforms.shard_selection(['a'], result)
        self.assertEqual(select_platforms.shard_selection(['a', '(rest)'], result)[0], [1, 2])

    def test_character_literals_preserve_selective_outputs(self):
        for literal in ("'/'", r"'\n'", r"'\''", r"'\x2f'", r"'\u{1f600}'", "'\u00e9'", "'\"'"):
            with self.subTest(literal=literal):
                text = 'pub const SEPARATOR: char = ' + literal + ';'
                workspace, sources = self.two_members('a/src/lib.rs', text)
                compiled = workspace.compiled_sources(sources)
                self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                self.assertFalse(workspace.uncertainties)
                self.assertEqual(choose_tests(['a/src/lib.rs'], (), (), workspace)[2], {'a'})
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertFalse(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])

    def test_format_template_paths_reach_filesystem_readers(self):
        for template in ('"../b/data/x.txt"', '"../b/data/{}", "x.txt"',
                         '"../b/data/{file}", file = "x.txt"'):
            with self.subTest(template=template):
                text = 'fn main() { std::fs::read(format!(' + template + ')).ok(); }'
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources),
                                 [('a/build.rs', 'b/data/x.txt', 'a')])
                workspace, sources = self.two_members('a/build.rs', text, {'a': ['b/data']},
                                                      kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [])
                self.assertFalse(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace),
                                 ('all', 'every member depends on a, b', None))

    def test_unresolved_format_paths_select_every_platform_and_test(self):
        for template in ('"../b/{missing}"', '"../b/{:>12}", "data/x.txt"'):
            with self.subTest(template=template):
                text = 'fn main() { std::fs::read(format!(' + template + ')).ok(); }'
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                compiled = workspace.compiled_sources(sources)
                workspace.undeclared_reads(sources, compiled)
                self.assertTrue(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertTrue(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_zero_padded_decimal_format_indices_resolve_paths(self):
        for capture, arguments in (('0000000', '"data/x.txt"'),
                                   ('0' * 5000, '"data/x.txt"'),
                                   ('0000001', '"unused", "data/x.txt"')):
            with self.subTest(digits=len(capture), arguments=arguments):
                text = ('fn main() { std::fs::read(format!("../b/{'
                        + capture + '}", ' + arguments + ')).ok(); }')
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources),
                                 [('a/build.rs', 'b/data/x.txt', 'a')])
                self.assertFalse(workspace.uncertainties)

    def test_oversized_decimal_format_index_is_unresolved(self):
        text = ('fn main() { std::fs::read(format!("../b/{'
                + '9' * 5000 + '}", "data/x.txt")).ok(); }')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        compiled = workspace.compiled_sources(sources)
        workspace.undeclared_reads(sources, compiled)
        self.assertTrue(workspace.uncertainties)
        self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')
        repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
        self.assertTrue(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_chained_repeats_stop_before_allocating_over_budget(self):
        import rust_parser

        class GuardedString(str):
            def __mul__(self, count):
                if len(self) * count > 1024 * 1024:
                    raise AssertionError('Repeat allocated beyond the analysis budget')
                return GuardedString(super().__mul__(count))

        decode = rust_parser.decode_literal

        def guarded_decode(token):
            text = decode(token)
            return GuardedString(text) if text is not None else None

        text = 'fn unused() { let text = "x".repeat(10000).repeat(10000).repeat(10000); }'
        with patch('rust_parser.decode_literal', side_effect=guarded_decode):
            workspace, sources = self.two_members('a/src/lib.rs', text)
            compiled = workspace.compiled_sources(sources)
            workspace.undeclared_reads(sources, compiled)
            self.assertTrue(workspace.uncertainties)
            self.assertEqual(choose_tests(['a/src/lib.rs'], (), (), workspace)[0], 'all')
            repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
            self.assertTrue(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])

    def test_string_growth_checks_the_budget_before_concatenating(self):
        import rust_parser

        class GuardedString(str):
            def __add__(self, other):
                if len(self.encode('utf-8')) + len(other.encode('utf-8')) > 32:
                    raise AssertionError('Concatenation exceeded the analysis budget')
                return GuardedString(super().__add__(other))

        decode = rust_parser.decode_literal

        def guarded_decode(token):
            value = decode(token)
            return GuardedString(value) if value is not None else None

        for body in ('format!("{0}{0}{0}", "abcdefghijklmnop")',
                     'concat!("abcdefghijklmnop", "abcdefghijklmnop", "abcdefghijklmnop")',
                     '{ let mut s = String::from("abcdefghijklmnop"); s.push_str("abcdefghijklmnopq"); s }',
                     'String::from("abcdefghijklmnop") + "abcdefghijklmnopq"',
                     '{ let mut s = String::from("abcdefghijklmnop"); s += "abcdefghijklmnopq"; s }',
                     '"é".repeat(17)'):
            with self.subTest(body=body), patch('rust_parser.MAX_STRING_LENGTH', 32), \
                    patch('rust_parser.decode_literal', side_effect=guarded_decode):
                analysis = rust_parser.analyze('a/build.rs',
                    'fn main() { std::fs::read(' + body + '); }', 'a', cwd_relative=True)
                self.assertIn('Rust path analysis exceeded its work budget', analysis.uncertainties)

    def test_a_build_script_reads_relative_to_its_member(self):
        text = 'fn main() { std::fs::read("../b/data/x.txt").ok(); }\n'
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', 'b/data/x.txt', 'a')])
        workspace, sources = self.two_members('a/build.rs', text, {'a': ['b/data']}, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [])

    def test_target_roots_also_use_their_module_compilation_context(self):
        text = ('#[test] fn reads() { use crate::*; '
                'let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
                'std::fs::read(&root.join("crates/b")); }')
        sources = {
            'crates/a/src/lib.rs': ('mod std { pub mod fs { '
                                    'pub fn read(p: &::std::path::Path) { '
                                    '::std::fs::read(p.parent().unwrap().join("c/data/x.txt")); } } } '
                                    '#[path = "../tests/x.rs"] mod x;'),
            'crates/a/tests/x.rs': text,
            'crates/b/src/lib.rs': '',
            'crates/c/data/x.txt': 'x',
        }
        members = {
            'a': ('crates/a', [('lib', 'crates/a/src/lib.rs'), ('test', 'crates/a/tests/x.rs')]),
            'b': ('crates/b', [('lib', 'crates/b/src/lib.rs')]),
            'c': ('crates/c', []),
        }
        workspace = self.workspace(sources, members, {'a': ['crates/b']})
        compiled = workspace.compiled_sources(sources)
        self.assertIn(('crates/a/tests/x.rs', 'a', True), compiled['contexts'])
        self.assertIn(('crates/a/tests/x.rs', 'a', False), compiled['contexts'])
        problems = workspace.undeclared_reads(sources, compiled)
        self.assertTrue(problems or workspace.uncertainties)
        self.assertEqual(choose_tests(['crates/c/data/x.txt'], (), (), workspace),
                         ('all', 'Rust analysis is uncertain; every test is selected', None))
        self.assertIn(('crates/a/tests/x.rs', '.', 'a'), problems)

    def test_parent_join_read_preserves_path_conversions(self):
        for conversion in ('as_os_str', 'as_path', 'to_path_buf', 'as_ref', 'to_owned', 'clone', 'into'):
            with self.subTest(conversion=conversion):
                text = ('use std::path::Path; fn main() { '
                        'std::fs::read(Path::new("../").join("b/data/x.txt")'
                        '.parent().unwrap().join("x.txt").' + conversion + '()); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt'])
                workspace, sources = self.two_members('a/build.rs', text, {'a': ['b/data']},
                                                      kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [])

    def test_path_components_normalize_dots_without_resolving_parent_components(self):
        from rust_parser import analyze
        for expression, expected in (
                ('std::path::Path::new("../b/.").parent().unwrap().join("b/data/x.txt")', 'b/data/x.txt'),
                ('std::path::Path::new("..//b/./data//x.txt/.").parent().unwrap().join("x.txt")', 'b/data/x.txt'),
                ('std::path::Path::new("../").join(std::path::Path::new("../b/.").file_name().unwrap()).join("data/x.txt")', 'b/data/x.txt'),
                ('std::path::Path::new("../b/.").ancestors().nth(1).unwrap().join("b/data/x.txt")', 'b/data/x.txt')):
            with self.subTest(expression=expression):
                analysis = analyze('a/build.rs', 'fn main() { std::fs::read(' + expression + '); }',
                                   'a', cwd_relative=True)
                self.assertIn(expected, analysis.resolved_reads)
        from rust_parser import path_parent
        for path, expected in (('../b/../data', '../b/..'), ('./a/.', '.'),
                               ('/', None), ('', None), ('a', ''), ('a/./b//.', 'a')):
            with self.subTest(path=path):
                self.assertEqual(path_parent(path), expected)

    def test_manifest_join_parent_components_do_not_resolve_a_second_ascent(self):
        from rust_parser import analyze
        for ascent in ('.parent().unwrap()', '.ancestors().nth(1).unwrap()'):
            with self.subTest(ascent=ascent):
                analysis = analyze('a/build.rs',
                    'fn main() { std::fs::read(std::path::Path::new('
                    'env!("CARGO_MANIFEST_DIR")).join("..")' + ascent
                    + '.join("data.txt")); }', 'a', cwd_relative=True)
                self.assertTrue('a/data.txt' in analysis.resolved_reads or analysis.uncertainties)
                self.assertFalse(analysis.resolved_reads - {'a/data.txt'})

    def test_collection_outputs_charge_the_work_budget(self):
        from rust_parser import analyze

        for expression in ('["../b/data/x.txt"; 128]',):
            with self.subTest(expression=expression), patch('rust_parser.MAX_WORK_STEPS', 100):
                analysis = analyze('a/build.rs',
                    'fn main() { for path in ' + expression + ' { std::fs::read(path); } }',
                    'a', cwd_relative=True)
                self.assertIn('Rust path analysis exceeded its work budget', analysis.uncertainties)
                self.assertNotIn('b/data/x.txt', analysis.resolved_reads)

        with patch('rust_parser.MAX_WORK_STEPS', 100):
            analysis = analyze('a/build.rs',
                'fn main() { for path in ["local.txt"; 2].into_iter()'
                '.flat_map(|_| ["../b/data/x.txt"; 2]) { std::fs::read(path); } }',
                'a', cwd_relative=True)
            self.assertFalse(analysis.resolved_reads)
            self.assertIn('A filesystem path argument cannot be evaluated', analysis.uncertainties)
            self.assertIn('b/data/x.txt', analysis.used)

    def test_flat_map_does_not_evaluate_concrete_outputs(self):
        from rust_parser import Analysis, Expr, Value

        analysis = Analysis('a/build.rs', 'fn main() { let expand = |_: &str| ["x"]; }', 'a')
        closure = analysis.unit.by_kind['closure_expression'][0]
        receiver = Value(items=(Value(text='input'),), text_kind='iterator')
        with patch.object(analysis, 'invoke', wraps=analysis.invoke) as invoke:
            result = analysis._evaluate(Expr('method', 'flat_map',
                                            (Expr('name', 'input'), analysis.unit.expr(closure))),
                                        {'input': receiver})
        self.assertFalse(result.items)
        self.assertIsNone(result.text)
        self.assertEqual(result.text_kind, 'iterator')
        self.assertEqual(invoke.call_count, 1)
        self.assertEqual(invoke.call_args.args[1], ())
        self.assertEqual(analysis.uncertainties,
                         {'An iterator callback may read a path lazily'})
        self.assertFalse(analysis.resolved_reads)

    def test_iterator_adapters_read_unknown_items_instead_of_source_values(self):
        from rust_parser import analyze
        for adapter in ('map(|_| "../b/data/x.txt")',
                        'filter_map(|_| Some("../b/data/x.txt"))',
                        'flat_map(|_| ["../b/data/x.txt"])'):
            with self.subTest(adapter=adapter):
                analysis = analyze('a/build.rs',
                    'fn main() { for path in ["local.txt"].into_iter().' + adapter
                    + ' { std::fs::read(path); } }', 'a', cwd_relative=True)
                self.assertFalse(analysis.resolved_reads)
                self.assertIn('A filesystem path argument cannot be evaluated', analysis.uncertainties)
        analysis = analyze('a/build.rs',
            'fn main() { for path in ["local.txt"].into_iter().filter_map(|_| None) '
            '{ std::fs::read(path); } }', 'a', cwd_relative=True)
        self.assertFalse(analysis.resolved_reads)
        self.assertIn('A filesystem path argument cannot be evaluated', analysis.uncertainties)
        for adapter in ('filter_map(|p| decide(p))',
                        'flatten()', 'enumerate()', 'filter(|_| decide())'):
            with self.subTest(adapter=adapter):
                analysis = analyze('a/build.rs',
                    'fn main() { for path in ["local.txt"].into_iter().' + adapter
                    + ' { std::fs::read(path); } }', 'a', cwd_relative=True)
                self.assertNotIn('a/local.txt', analysis.resolved_reads)
                self.assertTrue(analysis.uncertainties)

    def test_directory_adapters_do_not_preserve_transformed_entries(self):
        from rust_parser import analyze

        for adapter in ('map(|_| "../b/data/x.txt")',
                        'filter_map(|_| Some("../b/data/x.txt"))',
                        'flat_map(|_| ["../b/data/x.txt"])'):
            with self.subTest(adapter=adapter):
                iterator = 'std::fs::read_dir(".").unwrap().' + adapter
                text = ('fn main() { for path in ' + iterator
                        + ' { std::fs::read(path); } }')
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                workspace.undeclared_reads(sources)
                selection = choose_tests(['b/data/x.txt'], (), (), workspace)
                self.assertTrue(selection[0] == 'all' or 'a' in selection[2])
                unused = analyze('a/build.rs', 'fn main() { let unused = ' + iterator + '; }',
                                 'a', cwd_relative=True)
                self.assertEqual(unused.uncertainties,
                                 {'An iterator callback may read a path lazily'})
                self.assertIn('b/data/x.txt', unused.used)
                self.assertNotIn('b/data/x.txt', unused.resolved_reads)

    def test_merged_iterators_with_different_lengths_still_evaluate_loop_body(self):
        from rust_parser import analyze

        for alternative in ('["local.txt", "other.txt"].into_iter().map(|p| p)',
                            '["local.txt"].into_iter().filter_map(|_| None)'):
            with self.subTest(alternative=alternative):
                analysis = analyze('a/build.rs',
                    'fn main() { let paths = if flag { ["local.txt"].into_iter().map(|p| p) } '
                    'else { ' + alternative + ' }; for path in paths { std::fs::read(path); } }',
                    'a', cwd_relative=True)
                self.assertIn('A filesystem path argument cannot be evaluated', analysis.uncertainties)
        for iterator in ('[]', '["local.txt"].into_iter().filter_map(|_| None)'):
            with self.subTest(empty=iterator):
                analysis = analyze('a/build.rs', 'fn main() { for path in ' + iterator
                                   + ' { std::fs::read(path); } }', 'a', cwd_relative=True)
                self.assertFalse(analysis.resolved_reads)
                self.assertIn('A filesystem path argument cannot be evaluated', analysis.uncertainties)

    def test_symbolic_field_projection_is_uncertain_only_when_read(self):
        from rust_parser import analyze

        for body, consumed in (('pair.0', False), ('std::fs::read(pair.0);', True)):
            with self.subTest(body=body):
                analysis = analyze('a/build.rs', 'fn first(pair: (&str, &str)) { ' + body + ' }',
                                   'a', cwd_relative=True)
                self.assertEqual(bool(analysis.uncertainties), consumed)

    def test_filter_map_does_not_bind_concrete_inputs(self):
        from rust_parser import Analysis, Expr, Value

        analysis = Analysis('a/build.rs', 'fn main() { let discard = |_: &str| None::<u8>; }', 'a')
        closure = analysis.unit.by_kind['closure_expression'][0]
        receiver = Value(items=(Value(text='input'),) * 64, text_kind='iterator')
        with patch.object(analysis, 'invoke', wraps=analysis.invoke) as invoke:
            analysis._evaluate(Expr('method', 'filter_map',
                                    (Expr('name', 'input'), analysis.unit.expr(closure))),
                               {'input': receiver})
        self.assertEqual(invoke.call_count, 1)
        self.assertEqual(invoke.call_args.args[1], ())
        self.assertEqual(analysis.uncertainties,
                         {'An iterator callback may read a path lazily'})
        self.assertFalse(analysis.resolved_reads)

    def test_adapter_metadata_does_not_merge_nested_output_items(self):
        from rust_parser import Analysis, Expr, Value

        class GuardedItems(tuple):
            def __getitem__(self, index):
                raise AssertionError('Adapter metadata recursively merged output items')

        analysis = Analysis('a/build.rs',
                            'fn main() { let nested = ["x"]; let duplicate = |_: &str| nested; }', 'a')
        closure = analysis.unit.by_kind['closure_expression'][0]
        leaf = Value(text='../b/data/x.txt', origins=frozenset(('b/data/x.txt',)))
        nested = Value(items=GuardedItems((leaf, leaf)), origins=leaf.origins)
        receiver = Value(items=(nested,) * 2, origins=leaf.origins, text_kind='iterator')
        argument = Value(function=closure, origins=frozenset(('c/data/y.txt',)))
        with patch.object(analysis, 'evaluate', side_effect=(receiver, argument)) as evaluate, \
                patch.object(analysis, 'invoke', return_value=nested):
            result = analysis._evaluate(Expr('method', 'map',
                                            (Expr('name', 'input'), Expr('name', 'duplicate'))))
        self.assertFalse(result.items)
        self.assertEqual(result.origins, frozenset(('b/data/x.txt', 'c/data/y.txt')))
        self.assertEqual(result.text_kind, 'iterator')
        self.assertEqual(evaluate.call_count, 2)
        self.assertEqual(analysis.uncertainties,
                         {'An iterator callback may read a path lazily'})
        self.assertEqual(analysis.used, set(result.origins))
        self.assertFalse(analysis.resolved_reads)

    def test_unresolved_reads_select_every_test(self):
        cases = (
            'fn main() { std::fs::read(destination()); }',
            'fn main() { custom_reader!("../b/data/x.txt"); }',
            'use external::*; fn main() { std::fs::read(path); }',
            'fn main() { std::fs::read("../b/data/x.txt";',
        )
        for text in cases:
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                compiled = workspace.compiled_sources(sources)
                workspace.undeclared_reads(sources, compiled)
                self.assertTrue(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertTrue(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_missing_parser_selects_everything_without_reading_the_repository(self):
        import select_platforms
        with patch('select_platforms.IMPORT_ERROR', 'parser is unavailable'), \
                patch('select_platforms.metadata', return_value={'packages': [], 'workspace_members': []}), \
                patch('select_platforms.git', side_effect=AssertionError('unexpected git command')), \
                patch('builtins.print') as warning:
            result = select_platforms.decide('pull_request', (), '', (), (), select_tests=True)
        self.assertTrue(result['platform'])
        self.assertEqual(result['tests'], 'all')
        self.assertIsNone(result['selected'])
        self.assertTrue(any('::warning::' in str(call) for call in warning.call_args_list))

    def test_incompatible_parser_construction_still_writes_full_selection_outputs(self):
        import importlib.util
        import io
        import select_platforms

        spec = importlib.util.spec_from_file_location('incompatible_rust_parser', ACTION_DIR / 'rust_parser.py')
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: module}), \
                patch('tree_sitter.Parser', side_effect=ValueError('incompatible language ABI')):
            spec.loader.exec_module(module)
        self.assertIsNone(module.LANGUAGE)
        self.assertIn('incompatible language ABI', module.IMPORT_ERROR)
        output = io.StringIO()
        output.close = lambda: None
        with patch('select_platforms.IMPORT_ERROR', module.IMPORT_ERROR), \
                patch('select_platforms.metadata', return_value={'packages': [], 'workspace_members': []}), \
                patch('select_platforms.git', side_effect=AssertionError('unexpected git command')), \
                patch.dict(os.environ, {'GITHUB_OUTPUT': 'output', 'GITHUB_STEP_SUMMARY': ''}), \
                patch('builtins.open', return_value=output), patch('builtins.print'):
            self.assertEqual(select_platforms.main([
                '--os', EVERY, '--select-os', SELECT, '--select-tests', 'true']), 0)
        self.assertIn('os=' + EVERY, output.getvalue())
        self.assertIn('platform=true\n', output.getvalue())
        self.assertIn('tests=all\n', output.getvalue())

    def test_syntax_trees_are_cached_by_original_content(self):
        import rust_parser
        rust_parser._unit.cache_clear()
        first = 'fn f() { let p = "../b/data/x.txt"; }'
        second = 'fn f() { let p = "../c/data/x.txt"; }'
        with patch('rust_parser.Parser', wraps=rust_parser.Parser) as parser:
            first_tree = rust_parser.unit(first).tree
            self.assertIs(rust_parser.unit(blank_literals(first)).tree, first_tree)
            second_tree = rust_parser.unit(second).tree
            self.assertIs(rust_parser.unit(blank_literals(second)).tree, second_tree)
            self.assertIsNot(first_tree, second_tree)
            self.assertEqual(parser.call_count, 2)

    def test_parse_cache_evicts_old_trees_without_changing_analysis(self):
        import rust_parser
        rust_parser._unit.cache_clear()
        source = 'fn f() { println!("{}", cfg!(windows)); }'
        first = rust_parser.unit(source)
        limit = rust_parser._unit.cache_info().maxsize
        self.assertIsNotNone(limit)
        for index in range(limit + 1):
            rust_parser.unit(f'fn f{index}() {{}}')
        self.assertLessEqual(rust_parser._unit.cache_info().currsize, limit)
        self.assertIsNot(rust_parser.unit(source), first)
        self.assertTrue(has_platform_cfg(source))

    def test_nested_token_tree_cfg_predicates_select_platforms(self):
        for predicate in ('windows', 'all(unix, target_os = "linux")',
                          'target_os = "macos"'):
            with self.subTest(predicate=predicate):
                self.assertTrue(has_platform_cfg('fn f() { println!("{}", wrap!({ cfg!('
                                                 + predicate + ') })); }'))
        self.assertFalse(has_platform_cfg('fn f() { println!("cfg!(windows)"); }'))

    def test_parse_cache_eviction_preserves_unresolved_include_fallback(self):
        import rust_parser
        sources = {'a/src/lib.rs': 'fn f() { assert_eq!(include!(unknown!()), 42); }'}
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')])})
        original = workspace.compilation_contexts
        def evict_after_contexts(*args):
            contexts = original(*args)
            for index in range(rust_parser._unit.cache_info().maxsize + 1):
                rust_parser.unit(f'fn evict{index}() {{}}')
            return contexts
        with patch.object(workspace, 'compilation_contexts', side_effect=evict_after_contexts):
            compiled = workspace.compiled_sources(sources)
        self.assertTrue(workspace.uncertainties)
        self.assertEqual(choose_tests(['a/src/lib.rs'], (), (), workspace)[0], 'all')
        repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
        self.assertTrue(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])

    def test_nested_includes_track_sources_reads_and_unknown_paths(self):
        for macro in ('include', 'include_str', 'include_bytes'):
            with self.subTest(macro=macro):
                source = 'fn f() { assert_eq!(wrap!(' + macro + '!("../../b/answer.expr")), 42); }'
                self.assertEqual(list(include_paths('a/src/lib.rs', source,
                                                   sources=macro == 'include', directory='a')),
                                 ['b/answer.expr'])
                workspace, sources = self.two_members('a/src/lib.rs', source)
                sources['b/answer.expr'] = '42'
                Path('b/answer.expr').write_text('42')
                compiled = workspace.compiled_sources(sources)
                if macro == 'include':
                    self.assertIn('a', compiled['compilers']['b/answer.expr'])
                else:
                    self.assertIn(('a/src/lib.rs', 'b/answer.expr', 'a'),
                                  workspace.undeclared_reads(sources, compiled))
                unknown = 'fn f() { assert_eq!(' + macro + '!(unknown!()), 42); }'
                workspace, sources = self.two_members('a/src/lib.rs', unknown)
                compiled = workspace.compiled_sources(sources)
                workspace.undeclared_reads(sources, compiled)
                self.assertTrue(workspace.uncertainties)
                self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertTrue(platform_change(['b/data/x.txt'], (), (), (), repo)[0])

    def test_shared_module_manifest_includes_keep_member_edges_separate(self):
        sources = {'a/src/lib.rs': 'mod shared;',
                   'a/src/shared.rs': 'include!(concat!(env!("CARGO_MANIFEST_DIR"), "/data/entry.expr"));',
                   'b/src/lib.rs': '#[path = "../../a/src/shared.rs"] mod shared;',
                   'b/build.rs': '#[path = "../a/src/shared.rs"] mod shared;',
                   'a/data/entry.expr': 'mod inner;', 'a/data/inner.rs': '',
                   'b/data/entry.expr': '#[cfg(windows)] fn f() {}'}
        members = {'a': ('a', [('lib', 'a/src/lib.rs')]),
                   'b': ('b', [('lib', 'b/src/lib.rs'), ('custom-build', 'b/build.rs')])}
        workspace = self.workspace(sources, members, {'b': ['a/src/shared.rs']})
        compiled = workspace.compiled_sources(sources)
        self.assertEqual(compiled['compilers']['a/data/entry.expr'], {'a'})
        self.assertEqual(compiled['compilers']['b/data/entry.expr'], {'b'})
        self.assertEqual(compiled['compilers']['a/data/inner.rs'], {'a'})
        self.assertEqual(workspace.platform_crates(sources, compiled), {'b'})
        self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
        self.assertIn(('a/src/shared.rs', 'b', False), compiled['contexts'])
        runs = workspace.run_sources(compiled['graph'], compiled['nodes'], compiled['codes'])
        self.assertIn(('b/data/entry.expr', 'b'), runs)
        self.assertNotIn(('a/data/entry.expr', 'b'), runs)

    def test_read_analysis_uses_contexts_indexed_by_source_and_member(self):
        workspace, sources = self.two_members('a/src/lib.rs', 'pub fn f() {}')
        compiled = workspace.compiled_sources(sources)
        self.assertEqual(compiled['context_index'][('a/src/lib.rs', 'a')], {True})
        class UnscannableContexts(set):
            def __iter__(self):
                raise AssertionError('read analysis scanned every compilation context')
        compiled['contexts'] = UnscannableContexts(compiled['contexts'])
        self.assertEqual(workspace.undeclared_reads(sources, compiled), [])

    def test_a_module_named_lib_rs_is_not_a_crate_root_when_the_target_names_another(self):
        # `[lib] path = "src/entry.rs"`: a `crate::*` glob in the module `lib.rs` can bring in the
        # root's items, so its `std::fs::read` keeps the wider read.
        text = ('#[test] fn t() { use crate::*; let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
                'std::fs::read(root.join("crates/b")); }\n')
        sources = {'crates/a/src/entry.rs': 'mod lib;\n', 'crates/a/src/lib.rs': text,
                   'crates/b/src/lib.rs': '', 'crates/b/data/x.txt': 'x\n'}
        members = {'a': ('crates/a', [('lib', 'crates/a/src/entry.rs')]),
                   'b': ('crates/b', [('lib', 'crates/b/src/lib.rs')])}
        workspace = self.workspace(sources, members)
        self.assertEqual(workspace.undeclared_reads(sources), [('crates/a/src/lib.rs', '.', 'a')])

    def test_a_module_of_a_build_script_reads_relative_to_its_member(self):
        workspace, sources = self.two_members('a/build.rs', 'mod helper;\nfn main() { helper::run(); }\n',
                                              kind='custom-build')
        sources['a/helper.rs'] = 'pub fn run() { std::fs::read("../b/data/x.txt").ok(); }\n'
        Path('a/helper.rs').write_text(sources['a/helper.rs'])
        self.assertEqual(workspace.undeclared_reads(sources), [('a/helper.rs', 'b/data/x.txt', 'a')])

    def test_a_file_shared_with_a_build_script_is_run_code_only_for_the_build_scripts_member(self):
        sources = {'a/src/lib.rs': '', 'a/build.rs': '#[path = "../b/src/shared.rs"]\nmod shared;\nfn main() {}\n',
                   'a/data.txt': 'x\n', 'b/src/lib.rs': 'mod shared;\n',
                   'b/src/shared.rs': 'pub const P: &str = "../a/data.txt";\n'}
        members = {'a': ('a', [('lib', 'a/src/lib.rs'), ('custom-build', 'a/build.rs')]),
                   'b': ('b', [('lib', 'b/src/lib.rs')])}
        workspace = self.workspace(sources, members, {'a': ['b/src']})
        # For b the literal is library data; for a's build script it names a's own file.
        self.assertEqual(workspace.undeclared_reads(sources), [])

    def test_a_cfg_test_module_reads_relative_to_its_member(self):
        workspace, sources = self.two_members('a/src/lib.rs', '#[cfg(test)]\nmod support;\nmod plain;\n')
        for name in ('support', 'plain'):
            sources[f'a/src/{name}.rs'] = 'pub fn f() { std::fs::read("../b/data/x.txt").ok(); }\n'
            Path(f'a/src/{name}.rs').write_text(sources[f'a/src/{name}.rs'])
        self.assertEqual(workspace.undeclared_reads(sources), [('a/src/support.rs', 'b/data/x.txt', 'a')])

    def test_a_path_qualified_test_attribute_marks_test_code(self):
        text = '#[tokio::test]\nasync fn t() { std::fs::read("../b/data/x.txt").ok(); }\n'
        workspace, sources = self.two_members('a/src/lib.rs', text)
        self.assertEqual(workspace.undeclared_reads(sources), [('a/src/lib.rs', 'b/data/x.txt', 'a')])

    def test_a_read_of_the_repository_root_must_be_declared_as_a_dot(self):
        text = '#[test]\nfn t() { std::fs::read_dir("../").ok(); }\n'
        workspace, sources = self.two_members('a/tests/root.rs', text, kind='test')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/tests/root.rs', '.', 'a')])
        workspace, sources = self.two_members('a/tests/root.rs', text, {'a': ['.']}, kind='test')
        self.assertEqual(workspace.undeclared_reads(sources), [])
        # The declaration selects a, so a change to b selects both members.
        self.assertEqual(choose_tests(['b/data/x.txt'], (), (), workspace)[0], 'all')

    def test_a_test_reads_relative_to_its_member_without_the_manifest_dir(self):
        cases = (('a/tests/read.rs', 'test', '#[test]\nfn t() { std::fs::read_dir("../b/data").ok(); }\n', 'b/data'),
                 ('a/src/lib.rs', 'lib', '#[cfg(test)]\nmod t { const P: &str = "../b/data/x.txt"; }\n',
                  'b/data/x.txt'))
        for path, kind, text, read in cases:
            with self.subTest(path=path):
                workspace, sources = self.two_members(path, text, kind=kind)
                self.assertEqual(workspace.undeclared_reads(sources), [(path, read, 'a')])

    def test_test_data_literals_that_name_no_tracked_file_are_not_reads(self):
        workspace, sources = self.two_members(
            'a/tests/parse.rs', '#[test]\nfn t() { parse("../b/media/image1.png"); }\n', kind='test')
        self.assertEqual(workspace.undeclared_reads(sources), [])
        # Outside build scripts and tests, a literal is data unless the file uses CARGO_MANIFEST_DIR.
        workspace, sources = self.two_members('a/src/lib.rs', 'pub const P: &str = "../b/data/x.txt";\n')
        self.assertEqual(workspace.undeclared_reads(sources), [])

    def test_literals_of_parent_steps_alone_are_not_reads(self):
        # Bare parent paths can cover every member's files.
        cases = (('a/tests/parse.rs', 'test', '#[test]\nfn t() { assert!(specifier.starts_with("../")); }\n'),
                 ('a/tests/names.rs', 'test', '#[test]\nfn t() { for (n, w) in [("a", "a"), ("../.", "x")] { assert_eq!(check(n), w); } }\n'),
                 ('a/tests/list.rs', 'test', '#[test]\nfn t() { assert!(["./", "../"].iter().any(|p| s.starts_with(p))); }\n'),
                 ('a/tests/list.rs', 'test',
                  r'#[test] fn t() { ["~/", "./", "../", "..\\"].iter().any(|p| t.starts_with(p)); }'),
                 ('a/tests/names.rs', 'test',
                  '#[test] fn t() { for (n, w) in [("Poster", "Poster"), ("../..", "Untitled"), ("..", "Untitled")] { assert_ne!(check(n), w); } }'),
                 ('a/tests/names.rs', 'test',
                  '#[test] fn t() { for (title, name) in [("Poster", "Poster"), ("../..", "Untitled"), ("..", "Untitled")] { assert_eq!(preview(title), name, "{title}"); } }'),
                 ('a/tests/names.rs', 'test',
                  '#[test] fn t() { for (title, p) in [("../", "local")] { std::fs::read(p); assert_eq!(preview(title), "x"); } }'),
                 ('a/build.rs', 'custom-build',
                  'fn main() { let root = "../".repeat(2); assert_eq!(root.len(), 6); std::fs::read(config.root()).ok(); }\n'),
                 ('a/tests/names.rs', 'test',
                  'use crate::normalize as check; #[test] fn t() { for (p, expected) in [("../", "x")] { assert_eq!(check(p), expected); } }'),
                 ('a/tests/names.rs', 'test',
                  '#[test] fn t() { for (p, expected) in [("../", "x")] { let template = "{p}"; assert_eq!(check(p), expected); } }'),
                 ('a/tests/names.rs', 'test',
                  'fn check(p: &str) -> String { let mut result = String::new(); for c in p.chars() { result.push(c); } result } '
                  '#[test] fn t() { for (p, expected) in [("../", "x")] { assert_eq!(check(p), expected); } }'),
                 ('a/build.rs', 'custom-build', 'fn main() { let up = "../".repeat(2); }\n'),
                 ('a/build.rs', 'custom-build', 'fn main() { let up = "../".repeat(n); }\n'),
                 ('a/build.rs', 'custom-build',
                  'fn main() { let scan = |p: &str| std::fs::read_dir(p).is_ok(); '
                  'let up = "../".repeat(2); assert_eq!(up.len(), 6); }\n'),
                 ('a/tests/names.rs', 'test',
                  '#[test] fn t() { for (p, label) in [("../", "root")] { assert_eq!(check(p), label, "{p}"); } }'),
                 ('a/tests/names.rs', 'test',
                  'fn other() { let scan = |p| std::fs::read_dir(p); } '
                  '#[test] fn t() { let scan = |p: &str| p.len(); '
                  'for (p, label) in [("../", "root")] { assert_eq!(scan(p), 3); } }'),
                 ('a/tests/names.rs', 'test',
                  '#[test] fn t() { for (p, label) in [("../", "root")] { assert_eq!(scan(p), 3); } '
                  'let scan = |p| std::fs::read_dir(p); }'),
                 ('a/tests/names.rs', 'test',
                  '#[test] fn t() { { let scan = |p| std::fs::read_dir(p); } '
                  'let scan = |p: &str| p.len(); '
                  'for (p, label) in [("../", "root")] { assert_eq!(scan(p), 3); } }'),
                 ('a/tests/names.rs', 'test',
                  '#[test] fn t() { let scan = |p: &str| { std::fs::read_dir(".").ok(); p.len() }; '
                  'for (p, label) in [("../", "root")] { assert_eq!(scan(p), 3); } }'),
                 ('a/tests/names.rs', 'test',
                  '#[test] fn t() { let scan = |p| std::fs::read_dir(p); let scan = str::len; '
                  'for (p, label) in [("../", "root")] { assert_eq!(scan(p), 3); } }'),
                 ('a/tests/names.rs', 'test',
                  'mod labels { pub fn scan(p: &str) -> usize { p.len() } } '
                  '#[test] fn t() { let scan = |p| std::fs::read_dir(p); '
                  'for (p, label) in [("../", "root")] { assert_eq!(labels::scan(p), 3); } }'))
        for path, kind, text in cases:
            with self.subTest(path=path):
                workspace, sources = self.two_members(path, text, kind=kind)
                self.assertEqual(workspace.undeclared_reads(sources), [])
                self.assertEqual(list(relative_paths(path, text, 'crates/a', cwd_relative=True)), [])
        # A literal that names a file, or ends the path of a path call, is still a read.
        workspace, sources = self.two_members('a/tests/parse.rs', '#[test]\nfn t() { read("../b/data/x.txt"); }\n',
                                              kind='test')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/tests/parse.rs', 'b/data/x.txt', 'a')])
        for text in ('fn main() { std::fs::read_dir("../",).ok(); }\n',
                     'fn main() { for (p, label) in [("../", "root")] { std::fs::read_dir(format!("{p}")).unwrap(); } }',
                     'fn main() { let root = "../".repeat(1); let p = root; let q = &p; '
                     'let r = q.clone(); let s = r.as_str(); std::fs::read_dir(s).unwrap(); }',
                     'fn outer(p: &str) -> bool { inner(p) } '
                     'fn inner(p: &str) -> bool { std::fs::read_dir(p).is_ok() } '
                     'fn main() { for (p, label) in [("../", "root")] { assert_eq!(outer(p), true); } }',
                     'mod helper { pub fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } } '
                     'fn main() { for (p, label) in [("../", "root")] { assert_eq!(helper::scan(p), true); } }',
                     '#[cfg(unix)] fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } '
                     '#[cfg(windows)] fn scan(p: &str) -> bool { p.is_empty() } '
                     'fn main() { for (p, label) in [("../", "root")] { assert_eq!(scan(p), true); } }',
                     'fn main() { for (p, l) in [("../", "w")] { std::fs::read_to_string(format!("{}b/x", p)).ok(); } }\n',
                     'fn main() { for p in ["../"] { std::fs::read_dir(p).unwrap(); } }\n',
                     'fn main() { for p in ["../", "./"] { std::fs::read_dir(p).unwrap(); } }\n',
                     'fn main() { crate_dir.join("../") }\n',
                     'fn main() { std::fs::read_dir(&"../").ok(); }\n',
                     'fn main() { std::fs::read_dir("../".repeat(1)).unwrap(); }\n',
                     'fn main() { for (p, label) in [("../", "workspace")] { let root = p; std::fs::read_dir(root).unwrap(); } }\n',
                     'fn main() { std::fs::read_dir("../".to_owned()).ok(); }\n',
                     # An unknown function outside a data macro may read the path.
                     'fn main() { for (p, label) in [("../", "workspace")] { scan(p).unwrap(); } }\n',
                     'use std::fs::read_dir as scan; fn main() { for (p, label) in [("../", "workspace")] { assert_eq!(scan(p).unwrap().count(), 2); } }\n',
                     'use std::fs::read_dir as scan; fn check(p: &str) -> bool { scan(p).is_ok() } '
                     'fn main() { for (p, label) in [("../", "workspace")] { assert_eq!(check(p), true); } }\n',
                     'fn scan(p: &str) -> usize { std::fs::read_dir(p).unwrap().count() }\n'
                     'fn main() { for (p, label) in [("../", "workspace")] { assert_eq!(scan(p), 2); } }\n',
                     # A repeat passed to a path call through a name or parentheses.
                     'fn main() { let root = "../".repeat(1); std::fs::read_dir(root).unwrap(); }\n',
                     'use std::fs::read_dir as scan; fn main() { let root = "../".repeat(1); scan(root).unwrap(); }\n',
                     'fn main() { let root = "../".repeat(1); std::fs::read_dir(root.as_str()).unwrap(); }\n',
                     'fn main() { std::fs::read_dir(("../".repeat(1))).unwrap(); }\n',
                     'fn main() { consume("../".repeat(1)); }\n',
                     # A capture inside a data macro that is also inside a path call reads.
                     'fn main() { for (p, label) in [("../", "root")] { '
                     'assert_eq!(std::fs::read_dir(format!("{p}")).is_ok(), true); } }\n',
                     # A closure that reads a path is a reader.
                     'fn main() { let scan = |p: &str| std::fs::read_dir(p).is_ok(); '
                     'let root = "../".repeat(1); assert!(scan(&root)); }\n',
                     'fn main() { let scan = |p| std::fs::read_dir(p); '
                     'for (p, label) in [("../", "root")] { assert_eq!(scan(p).is_ok(), true); } }\n',
                     'mod helper { pub fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } } '
                     'fn main() { let scan = |p: &str| p.len(); '
                     'for (p, label) in [("../", "root")] { assert_eq!(helper::scan(p), true); } }\n',
                     # A function whose body reads the path, called inside a data macro.
                     'fn inspect(p: &str, label: &str) -> bool { std::fs::read_dir(p).is_ok() && !label.is_empty() } '
                     'fn main() { for (p, label) in [("../", "root")] { assert_eq!(inspect(p, label), true); } }\n',
                     'fn main() { std::fs::read_dir(concat!(env!("CARGO_MANIFEST_DIR"), "/../")).ok(); }\n',
                     # A join with anything but a literal leaves the base a read.
                     'fn main() { let p = Path::new("../").join(&n); std::fs::read_dir(p).unwrap(); }\n',
                     'fn main() { let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("../").join(&n); '
                     'std::fs::read_dir(p).unwrap(); }\n',
                     'fn main() { walk(Path::new("../").join("b").join(name())); }\n',
                     'fn main() { walk(PathBuf::from("../").join(member)); }\n',
                     'fn main() { crate_dir.join("../").join(dir); }\n',
                     'fn main() { let d = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../").join(dir()); }\n',
                     # A repeat that reaches a read through format! or `+`.
                     'fn main() { let up = "../".repeat(1); let path = format!("{up}b/data"); '
                     'std::fs::read_dir(&path).unwrap(); }\n',
                     'fn main() { let up = "../".repeat(1); std::fs::read(up + "b/data/x.txt").unwrap(); }\n',
                     'fn main() { let up = "../".repeat(depth()); let relative = format!("{up}x"); open(&relative); }\n',
                     'fn main() { let up = "../".repeat(1); assert_eq!(std::fs::read_dir(format!("{up}")).is_ok(), true); }\n'):
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        for call, argument, names, row in (('std::fs::read_dir', 'p', 'p, label', '"../", "workspace"'),
                                           ('crate_dir.join', '&p', 'label, p', '"workspace", "../"')):
            text = f'fn main() {{ for ({names}) in [({row})] {{ if ready() {{ {call}({argument}); }} }} }}'
            with self.subTest(call=call):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        # Tuple arrays outside a recognized loop still count as reads.
        text = 'fn main() { let paths = [("../", "workspace")]; consume(paths); }'
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        for expression in ('Path::new("../").join("b/data/x.txt")',
                           'crate_dir.join("../").join("b/data/x.txt")',
                           'Path::new("../").join("b").join("data/x.txt")',
                           'Path::new("../",).join("b",).join("data/x.txt",)',
                           'Path::new("../").join("b/data/x.txt").into_os_string().into_string().unwrap()',
                           'Path::new(r"../").join(r#"b/data/x.txt"#)'):
            with self.subTest(expression=expression):
                text = f'fn main() {{ std::fs::read({expression}).unwrap(); }}\n'
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt'])
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', 'b/data/x.txt', 'a')])

    def test_let_else_string_conversion_preserves_an_unchanged_read_destination(self):
        for conversion in ('into_os_string().into_string()', 'into_os_string().into_string().ok()'):
            with self.subTest(conversion=conversion):
                pattern = 'Some(path)' if conversion.endswith('.ok()') else 'Ok(path)'
                text = ('use std::path::Path; fn main() { let ' + pattern + ' = '
                        'Path::new("../").join("b/data/x.txt").' + conversion
                        + ' else { return }; std::fs::read(path); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt'])
                workspace, sources = self.two_members('a/build.rs', text, {'a': ['b/data']},
                                                      kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [])
                for read in ('std::fs::read(path.replace("b", "../other"));',
                             'std::fs::read(path + suffix);', 'consume(path);'):
                    with self.subTest(read=read):
                        edited = text.replace('std::fs::read(path);', read)
                        self.assertIn('.', relative_paths('a/build.rs', edited, 'a', cwd_relative=True))

    def test_let_else_reads_bindings_after_initializer_before_pattern(self):
        for initial, initializer in (
                ('../b/fixture.txt', '(true, "local.txt")'),
                ('local.txt', '({ p = "../b/fixture.txt"; (true, "local.txt") })')):
            with self.subTest(initializer=initializer):
                source = ('fn example() { let mut p = "' + initial + '"; p.len(); '
                          'let (false, p) = ' + initializer
                          + ' else { std::fs::read(p); return }; }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertIn('b/fixture.txt', analysis.resolved_reads)

    def test_a_bound_parent_path_reads_only_the_directories_it_is_joined_with(self):
        loop = ('fn sources(path: &Path, files: &mut Vec<PathBuf>) { '
                'for entry in read_dir(path).unwrap() { let path = entry.unwrap().path(); '
                'if path.is_dir() { sources(&path, files); } else { files.push(path); } } } '
                '#[test] fn t() { let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); let mut files = Vec::new(); '
                'for top in ["crates", "apps"] { sources(&root.join(top), &mut files); } '
                'assert!(files.len() > 1, "{}", root.display()); '
                'for file in &files { file.strip_prefix(&root).unwrap(); } }\n')
        literal = '#[test] fn t() { let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); read(root.join("b/x")); }\n'
        other = '#[test] fn t() { let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); consume(&root); }\n'
        prefix = '#[test] fn t() { let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
        # Uses that may leave the joined directory keep the parent read.
        kept = [prefix + body + ' }\n' for body in (
            'read_dir(root.join("b".replace("b", "c")));',
            'read_dir(root.join("b").with_file_name("c"));',
            'read_dir(root.display().to_string()); read_dir(root.join("b"));',
            'for top in [OTHER, "b"] { read_dir(root.join(top)); }',
            'for top in ["b"] { let top = other(); read_dir(root.join(top)); }',
            'read_dir((root.join("crates")).with_file_name("apps"));',
            'read_dir((false, root.join("crates/a")).1.with_file_name("b"));',
            'helper::read(root.join("crates/a"));',
            'for entry in read_dir(root.join("crates/a")).unwrap() { '
            'read_dir(entry.unwrap().path().parent().unwrap()); }',
            'for entry in read_dir(root.join("crates/a")).unwrap() { '
            'read_dir(entry.unwrap().path().join("..")); }',
            'for entry in read_dir(root.join("crates/a")).unwrap() { '
            'read_dir(entry.unwrap().path().join("nested")); }',
            'read_dir(PathBuf::from(root.join("crates/a")).with_file_name("b"));',
            'let path = format!("{}", root.display()); read_dir(path); read_dir(root.join("crates/a"));',
            'let p = root.join("b"); read_dir(p.with_file_name("c"));',
            'unknown(root.join("crates/a"));',
            'for top in ["crates"] { let (top, _) = other(); read_dir(root.join(top)); }',
            'for top in ["crates"] { let top; top = other(); read_dir(root.join(top)); }',
            'for top in ["crates"] { let Some(top) = other() else { return }; read_dir(root.join(top)); }',
            'for top in ["crates"] { if let Some(top) = other() { read_dir(root.join(top)); } }',
            'for top in ["crates"] { match other() { Some(top) => read_dir(root.join(top)), _ => () } }',
            'for top in ["crates"] { let scan = |top| read_dir(root.join(top)); }',
            r'read_dir(root.join(r"crates\..\apps"));',
            r'for top in [r"crates\..\apps"] { read_dir(root.join(top)); }',
            'read_dir(root.join("crates")); strip_prefix(&root);',
            'read_dir(root.join("crates")); consume(format!("{root}"));',
            'read_dir(root.join("crates")); let path = format!("{root:?}"); consume(path);',
            'read_dir(root.join("crates")); custom!("{root:?}");',
            'read_dir(root.join("crates")); assert!(consume(format!("{root}")));',
            'assert!(read_dir(format!("{}", root.display())).is_ok()); read_dir(root.join("b"));')]
        for body in ('read_dir(path.parent().unwrap());',
                     'read_dir(Path::parent(path).unwrap());',
                     'for p in path.ancestors() { read_dir(p); }',
                     'path.pop(); read_dir(path);',
                     'path.push(part); read_dir(path);',
                     'read_dir(path.join(".."));'):
            kept.append('fn scan(path: &Path) { ' + body + ' } '
                        + prefix + 'scan(root.join("crates/a")); }')
            kept.append(prefix + 'let scan = |path: &Path| { ' + body
                        + ' }; scan(root.join("crates/a")); }')
        kept.append('fn read(path: &Path) { read_dir(path.parent().unwrap()); } '
                    + prefix + 'read(root.join("crates/a")); }')
        kept.append('mod helper { pub fn read(path: PathBuf) { read_dir(path.parent().unwrap()); } } '
                    + prefix + 'helper::read(root.join("crates/a")); }')
        kept.append('fn scan(path: &Path) { for entry in read_dir(path).unwrap() { '
                    'read_dir(entry.unwrap().path().join("..")); } } '
                    + prefix + 'scan(root.join("crates/a")); }')
        kept.append('fn scan(path: &Path) { for entry in read_dir(path).unwrap() { '
                    'read_dir(entry.unwrap().path().join("nested")); } } '
                    + prefix + 'scan(root.join("crates/a")); }')
        kept.append('fn scan(path: &Path) { for entry in read_dir(path).unwrap() { '
                    'consume(entry.unwrap().path()); } } '
                    + prefix + 'scan(root.join("crates/a")); }')
        kept.append('fn scan(path: &Path) { let entries = read_dir(path); consume(entries); } '
                    + prefix + 'scan(root.join("crates/a")); }')
        kept.append('fn scan(path: &Path) { for entry in read_dir(path).unwrap() { '
                    'read_dir(entry.unwrap().path().ancestors().last().unwrap()); } } '
                    + prefix + 'scan(root.join("crates/a")); }')
        kept.append('fn scan(path: &Path) { let mut path = path.to_path_buf(); path.set_file_name("b"); read_dir(path); } '
                    + prefix + 'scan(root.join("crates/a")); }')
        kept.append('fn scan(mut path: PathBuf) { path.push(".."); read_dir(path); } '
                    + prefix + 'scan(root.join("crates/a")); }')
        kept.append(prefix + 'let p = std::fs::canonicalize(root.join("crates/a")); }')
        kept.append('fn identity(path: PathBuf) -> PathBuf { path } '
                    + prefix + 'read_dir(identity(root.join("crates/a")).with_file_name("b")); }')
        kept.append('fn other() { let scan = |p| read_dir(p); } '
                    + prefix + 'scan(root.join("crates")); }')
        kept.append('fn up(path: &Path) { read_dir(path.parent().unwrap()); } fn scan(path: &Path) { up(path); } '
                    + prefix + 'scan(root.join("crates/a")); }')
        kept.append('#[test] fn t() { let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("sub").join("../.."); '
                    'read_dir(root.join("b")); }\n')
        kept.append('#[test] fn t() { let root = { let p = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); p }; '
                    'read_dir(root.join("b")); }\n')
        collector = ('fn sources(dir: &Path, out: &mut Vec<PathBuf>) { '
                     'let Ok(entries) = std::fs::read_dir(dir) else { return }; '
                     'for entry in entries.flatten() { let path = entry.path(); '
                     'let name = entry.file_name().to_string_lossy().to_string(); '
                     'if path.is_dir() { if !matches!(name.as_str(), "tests" | "target") { sources(&path, out); } } '
                     'else if name.ends_with(".rs") { out.push(path); } } } '
                     '#[test] fn t() { let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
                     'let mut files = Vec::new(); for top in ["crates", "apps", "xtask"] { sources(&root.join(top), &mut files); } '
                     'assert!(files.len() > 100, "found only {} source files under {}", files.len(), root.display()); '
                     'for file in &files { let rel = file.strip_prefix(&root).unwrap(); } }\n')
        kept.append(collector.replace('out.push(path);', 'out.push(path); read_dir(dir.parent().unwrap());'))
        kept.append(collector.replace('sources(&path, out);', 'sources(&path.join(".."), out);'))
        kept.append(collector.replace('out.push(path);', 'out.push(path); consume(dir);'))
        cases = [(loop, ['crates', 'apps']), (collector, ['crates', 'apps', 'xtask']),
                 (literal, ['crates/b/x']), (other, ['.']),
                 ('fn scan(mut path: PathBuf) { path.push("nested"); read_dir(path); } '
                  + prefix + 'scan(root.join("crates/a")); }', ['crates/a']),
                 (prefix + 'std::fs::read_dir(root.join("crates")); }', ['crates']),
                 (prefix + 'fs::read_dir(root.join("crates")); }', ['crates']),
                 (prefix + 'let scan = |p| read_dir(p); scan(root.join("crates")); }', ['crates']),
                 (prefix + 'read_dir(root.join("crates")); println!("{root:?}"); }', ['crates']),
                 (prefix + 'read_dir(root.join("crates")); assert_eq!(format!("{root:?}"), "x"); }', ['crates'])]
        cases += [(text, ['.']) for text in kept]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), expected)

    def test_helpers_that_may_leave_the_joined_directory_keep_the_parent_read(self):
        prefix = '#[test] fn t() { let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
        kept = [
            # A join argument that is more than one literal.
            'fn scan(path: &Path) { read_dir(path.join("nested".replace("nested", ".."))); } '
            + prefix + 'scan(root.join("crates")); }',
            # A local module named fs.
            'mod fs { pub fn read(p: PathBuf) { std::fs::read_dir(p.parent().unwrap()); } } '
            + prefix + 'fs::read(root.join("crates")); }',
            'use crate::helpers as fs; ' + prefix + 'fs::read(root.join("crates")); }',
            'use crate::io::fs; ' + prefix + 'fs::read_dir (root.join("crates")); }',
            'use crate::walkers::fs::{self}; ' + prefix + 'fs::read_dir (root.join("crates")); }',
            prefix + 'mod fs {} fs::read_dir(root.join("crates")); }',
            prefix + 'use crate::walkers::fs; fs::read_dir(root.join("crates")); }',
            'use crate::{io, helpers::fs}; ' + prefix + 'fs::read_dir(root.join("crates")); }',
            # A read_dir that takes the path after another argument.
            'use crate::walk::read_dir; ' + prefix + 'read_dir(1, root.join("crates")); }',
            'use crate::walk::read_dir; ' + prefix + 'read_dir (root.join("crates")); }',
            'use crate::walk::{read_dir}; ' + prefix + 'read_dir(root.join("crates")); }',
            # A raw identifier names the same item as the plain one.
            'use crate::walk::scan as r#read_dir; ' + prefix + 'read_dir(root.join("crates")); }',
            'use crate::walk::r#read_dir; ' + prefix + 'read_dir(root.join("crates")); }',
            # Any reader name imported from another path.
            'use crate::walkers::scan as read; ' + prefix + 'read(root.join("crates")); }',
            'use crate::walkers::read_to_string; ' + prefix + 'read_to_string(root.join("crates")); }',
            'use crate::walkers::{metadata}; ' + prefix + 'metadata(root.join("crates")); }',
            # The innermost alias in scope at the import, and an outer import a `cfg` may leave in force.
            'use std::fs as files; ' + prefix + 'use crate::walkers as files; use files::read_dir; '
            'read_dir(root.join("crates")); }',
            'use crate::walkers::read_dir; ' + prefix + '#[cfg(unix)] use std::fs::read_dir; '
            'read_dir(root.join("crates")); }',
            '#[cfg(unix)] use std::fs as files; #[cfg(not(unix))] use crate::walkers as files; '
            'use files::read_dir; ' + prefix + 'read_dir(root.join("crates")); }',
            '#[cfg(unix)] use crate::walkers as files; #[cfg(not(unix))] use std::fs as files; '
            'use files::read_dir; ' + prefix + 'read_dir(root.join("crates")); }',
            'use crate::walkers as files; ' + prefix + '#[cfg(unix)] use std::fs as files; '
            'use files::read_dir; read_dir(root.join("crates")); }',
            '#[cfg(unix)] use std::fs as files; #[cfg(not(unix))] use crate::walkers as files; '
            'use files as readers; use readers::read_dir; ' + prefix + 'read_dir(root.join("crates")); }',
            'use std::fs as files; ' + prefix + 'mod files {} use files::read_dir; '
            'read_dir(root.join("crates")); }',
            'use std::fs as files; ' + prefix + 'mod r#files {} use files::read_dir; '
            'read_dir(root.join("crates")); }',
            'use std::fs as files; ' + prefix + '#[cfg(unix)] mod files {} use files::read_dir; '
            'read_dir(root.join("crates")); }',
            'use crate::walkers::read_dir; ' + prefix
            + '#[cfg(unix)] #[allow(unused_imports)] use std::fs::read_dir; '
            'read_dir(root.join("crates")); }',
            'use second as files; use files as second; use files::read_dir; '
            + prefix + 'read_dir(root.join("crates")); }',
            # A local function out of scope at the call, or beside the import, does not bind the name.
            'use crate::walkers::read_dir; mod sibling { pub fn read_dir(p: PathBuf) { std::fs::metadata(p).unwrap(); } } '
            + prefix + 'read_dir(root.join("crates")); }',
            'use crate::walkers::read; fn other() { fn read(p: PathBuf) { std::fs::metadata(p).unwrap(); } } '
            + prefix + 'read(root.join("crates")); }',
            'use crate::walkers::read_dir; mod sibling { fn other() { '
            'let read_dir = |p: PathBuf| { std::fs::metadata(p).unwrap(); }; } } '
            + prefix + 'read_dir(root.join("crates")); }',
            # A read_dir under another name whose entries are walked, in the test or in a helper.
            'use std::fs::read_dir as read; ' + prefix
            + 'for entry in read(root.join("crates")).unwrap() { consume(entry); } }',
            'use std::fs::read_dir as read; fn scan(path: &Path) { for entry in read(path).unwrap() { consume(entry); } } '
            + prefix + 'scan(root.join("crates")); }',
            # A collection the helper declares, then hands back.
            'fn stash(path: PathBuf, out: &mut Option<HashSet<PathBuf>>) { let mut seen = HashSet::new(); '
            'seen.insert(path); *out = Some(seen); } '
            + prefix + 'let mut saved = None; stash(root.join("crates"), &mut saved); }',
            # A helper that stores the path where the caller can reach it.
            'fn stash(path: PathBuf, out: &mut Option<PathBuf>) { *out = Some(path); } '
            + prefix + 'let mut saved = None; stash(root.join("crates"), &mut saved); '
            'read_dir(saved.unwrap().parent().unwrap()); }',
            'fn stash(path: PathBuf, out: &mut Option<PathBuf>) { let kept = path; *out = Some(kept); } '
            + prefix + 'let mut saved = None; stash(root.join("crates"), &mut saved); }',
            'fn stash(path: PathBuf, out: &mut PathBuf) { *out = path.clone(); } '
            + prefix + 'let mut saved = PathBuf::new(); stash(root.join("crates"), &mut saved); }',
            'fn stash(path: PathBuf, out: &mut HashSet<PathBuf>) { out.insert(path); } '
            + prefix + 'let mut saved = HashSet::new(); stash(root.join("crates"), &mut saved); }',
            'fn stash(path: PathBuf, out: &mut VecDeque<PathBuf>) { out.push_back(path); } '
            + prefix + 'let mut saved = VecDeque::new(); stash(root.join("crates"), &mut saved); }']
        cases = [(text, ['.']) for text in kept]
        cases += [(prefix + 'std::fs::read_dir (root.join("crates")); }', ['crates']),
                  (prefix + 'read_dir ( root.join("crates")).unwrap(); }', ['crates']),
                  ('use std::fs as fs; ' + prefix + 'fs::read_dir(root.join("crates")); }', ['crates']),
                  ('use std::{fs, io}; ' + prefix + 'fs::read_dir(root.join("crates")); }', ['crates']),
                  ('use std::fs; mod helpers { mod fs {} } '
                   + prefix + 'fs::read_dir(root.join("crates")); }', ['crates']),
                  ('use std::fs; ' + prefix + '{ mod fs {} } fs::read_dir(root.join("crates")); }', ['crates']),
                  ('use std::fs; ' + prefix + '{ use crate::walkers::fs; } '
                   'fs::read_dir(root.join("crates")); }', ['crates']),
                  ('fn scan(path: &Path, data: &mut Vec<u8>) { *data = std::fs::read(path).unwrap(); } '
                   + prefix + 'let mut data = Vec::new(); scan(root.join("crates"), &mut data); }', ['crates']),
                  ('fn scan(path: &Path, data: &mut String) { let text = std::fs::read_to_string(path).unwrap(); '
                   '*data = text; } ' + prefix
                   + 'let mut data = String::new(); scan(root.join("crates"), &mut data); }', ['crates']),
                  ('fn scan(path: &Path, data: &mut Option<Vec<u8>>) { '
                   'data.replace(std::fs::read(path).unwrap()); } ' + prefix
                   + 'let mut data = None; scan(root.join("crates"), &mut data); }', ['crates']),
                  # An assignment to a binding the helper declares stays inside the helper.
                  ('fn scan(path: &Path) { let dir; dir = path; std::fs::read_dir(dir).unwrap(); } '
                   + prefix + 'scan(root.join("crates")); }', ['crates']),
                  ('fn scan(path: &Path) { let mut seen = HashSet::new(); seen.insert(path.to_path_buf()); '
                   'std::fs::read_dir(path).unwrap(); } '
                   + prefix + 'scan(root.join("crates")); }', ['crates']),
                  ('use std::fs::r#read_dir; ' + prefix + 'read_dir(root.join("crates")); }', ['crates']),
                  ('use std::fs::read; ' + prefix + 'read(root.join("crates")); }', ['crates']),
                  ('use std::fs as files; use files::read; ' + prefix + 'read(root.join("crates")); }', ['crates']),
                  ('use crate::walkers as files; ' + prefix + 'use std::fs as files; use files::read_dir; '
                   'read_dir(root.join("crates")); }', ['crates']),
                  ('#[cfg(unix)] use std::fs as files; #[cfg(not(unix))] use ::std::fs as files; '
                   'use files::read_dir; ' + prefix + 'read_dir(root.join("crates")); }', ['crates']),
                  ('use crate::walkers::read; ' + prefix + 'use std::fs::read; read(root.join("crates")); }',
                   ['crates']),
                  ('use std::fs::read_to_string as read; ' + prefix + 'read(root.join("crates")); }', ['crates']),
                  # A module is not a function, `use std::{self}` names the crate, an inline module does
                  # not see its parent's imports, and a local function is followed through its body.
                  ('use std::fs::read; ' + prefix + 'mod read {} read(root.join("crates")); }', ['crates']),
                  ('use std::{self, fs}; use std::fs::read_dir; ' + prefix + 'read_dir(root.join("crates")); }',
                   ['crates']),
                  ('use crate::rootwalk as std; mod child { use std::fs::read_dir; '
                   + prefix + 'read_dir(root.join("crates")); } }', ['crates']),
                  ('use crate::walkers::read; ' + prefix
                   + 'fn read(p: PathBuf) { std::fs::metadata(p).unwrap(); } read(root.join("crates")); }',
                   ['crates']),
                  # A discarded read_dir under another name still narrows.
                  ('use std::fs::read_dir as read; ' + prefix + 'read(root.join("crates")).unwrap(); }',
                   ['crates']),
                  ('use crate::custom as std; use ::std::fs::read_dir; '
                   + prefix + 'read_dir(root.join("crates")); }', ['crates']),
                  ('use crate::helpers::fs::read_text; use std::fs; '
                   + prefix + 'fs::read_dir(root.join("crates")); }', ['crates'])]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), expected)
        # A closure that passes its parameter to a read through a let alias.
        text = ('fn main() { let scan = |p: &str| { let dir = p; std::fs::read_dir(dir).is_ok() }; '
                'let root = "../".repeat(1); assert!(scan(&root)); }\n')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        # A binding derived from the parameter, or a shadow that ends with its block, keeps the read.
        for body in ('{ let p = "."; } std::fs::read_dir(p).is_ok()',
                     'let input = p; let mut p = "."; p = input; std::fs::read_dir(p).is_ok()',
                     'let p = p.trim(); std::fs::read_dir(p).is_ok()',
                     'let (p, _) = (".", std::fs::read_dir(p)); true',
                     'let (p, _) = ({ let local = "."; local }, std::fs::read_dir(p)); true',
                     'let p = { std::fs::read_dir(p); "." }; true',
                     'let dir; (dir, _) = (p, 0); std::fs::read_dir(dir).is_ok()',
                     'let (dir, _) = (p, 0); std::fs::read_dir(dir).is_ok()',
                     'let (dir, ..) = (p, 0); std::fs::read_dir(dir).is_ok()',
                     'let dir; (dir, ..) = (p, 0); std::fs::read_dir(dir).is_ok()',
                     'let (dir, ..) = (p, 0, 1); std::fs::read_dir(dir).is_ok()',
                     'let ((dir, _), _) = ((p, 0), 0); std::fs::read_dir(dir).is_ok()',
                     'let r = p; let [r#type] = ["."]; std::fs::read_dir(r).is_ok()',
                     'let (limits :: p, [ignored]) = (q(), [0]); std::fs::read_dir(p).is_ok()',
                     'stringify!(let [p] = ["."];); std::fs::read_dir(p).is_ok()',
                     'let [p, ..] = [["."], [p]][1]; std::fs::read_dir(p).is_ok()',
                     'let input = p; let [p] = ["."]; '
                     'assert!({ let [p] = [input]; std::fs::read_dir(p).is_ok() }); true',
                     'let input = p; let [p] = ["."]; '
                     'let [_unused] = { let [p] = [input]; std::fs::read_dir(p).ok(); [0] }; true',
                     'let input = p; let [p] = ["."]; '
                     'let [p]: [&str; 1] = [input]; std::fs::read_dir(p).is_ok()',
                     'let input = p; let [p] = ["."]; '
                     'let r#type(p) = r#type(input); std::fs::read_dir(p).is_ok()',
                     'let input = p; let [p] = ["."]; '
                     'if let Some(p) = Some(input) { std::fs::read_dir(p).ok(); } true',
                     'let input = p; let [p] = ["."]; '
                     'while let Some(p) = Some(input) { std::fs::read_dir(p).ok(); break; } true',
                     'let input = p; let [p] = ["."]; '
                     'if ready() && let Some(p) = Some(input) { std::fs::read_dir(p).ok(); } true',
                     'let input = p; let [p] = ["."]; '
                     'if let Some(p) = { Some(input) } { std::fs::read_dir(p).ok(); } true',
                     'let ' + '(' * 600 + 'dir' + ', _)' * 600 + ' = '
                     + '(' * 600 + '"."' + ', p)' * 600 + '; std::fs::read_dir(dir).is_ok()',
                     'let [dir] = [p]; std::fs::read_dir(dir).is_ok()',
                     'let Wrapper { p: ignored } = wrap(0); std::fs::read_dir(p).is_ok()',
                     'if let Some(p) = other() {} let n = 0; std::fs::read_dir(p).is_ok()',
                     'if ready() && let Some(p) = other() {} let n = 0; std::fs::read_dir(p).is_ok()',
                     'let (limits::p, [ignored]) = (q(), [0]); std::fs::read_dir(p).is_ok()',
                     'let dir; { let alias = p; dir = alias; } std::fs::read_dir(dir).is_ok()',
                     'let dir = { let tmp = p; tmp }; std::fs::read_dir(dir).is_ok()',
                     'let mut dir = "."; dir = { let _ = 0; p }; std::fs::read_dir(dir).is_ok()',
                     'let mut dir = p; (dir, _) = (".", std::fs::read_dir(dir)); true'):
            text = ('fn main() { let scan = |p: &str| { ' + body + ' }; '
                    'let root = "../".repeat(1); assert!(scan(&root)); }\n')
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        # A later `let` of the alias shadows it.
        # A later `let` of the alias shadows it, a `let` in a block that ended before the read does
        # not bind it, and a closure that reads only the unchanged "." reads nothing.
        for body in ('let dir = p; let dir = "."; std::fs::read_dir(dir).is_ok()',
                     'let dir = "."; { let dir = p; } std::fs::read_dir(dir).is_ok()',
                     'let dir; (dir, _) = (".", p); std::fs::read_dir(dir).is_ok()',
                     'let mut dir; (dir, _) = (p, 0); (dir, _) = (".", 0); std::fs::read_dir(dir).is_ok()',
                     'let (dir, _) = (".", p,); std::fs::read_dir(dir).is_ok()',
                     'let (dir, ..) = (".", p); std::fs::read_dir(dir).is_ok()',
                     'let ((dir, _), _) = ((".", 0), p); std::fs::read_dir(dir).is_ok()',
                     'let Pair { dir, .. } = Pair { dir: ".", other: p }; std::fs::read_dir(dir).is_ok()',
                     'let Pair(dir, _) = Pair(".", p); std::fs::read_dir(dir).is_ok()',
                     'let [.., dir] = [p, "."]; std::fs::read_dir(dir).is_ok()',
                     'if let Some(p) = Some(".") { std::fs::read_dir(p).ok(); } true',
                     'while let Some(p) = Some(".") { std::fs::read_dir(p).ok(); break; } true',
                     'if ready() && let Some(p) = Some(".") { std::fs::read_dir(p).ok(); } true',
                     'let input = p; if let Some(p) = Some(".") && input.is_dir() '
                     '{ std::fs::read_dir(p).ok(); } true',
                     'let input = p; let [p] = ["."]; '
                     'if let Some(p) = Some(input) {} std::fs::read_dir(p).is_ok()',
                     'let input = p; let [p] = ["."]; '
                     'while let Some(p) = Some(input) { break; } std::fs::read_dir(p).is_ok()',
                     'let input = p; let [p] = ["."]; '
                     'if ready() && let Some(p) = Some(input) {} std::fs::read_dir(p).is_ok()',
                     'let (dir, mut other) = (".", p); std::fs::read_dir(dir).is_ok()',
                     'let (dir, _) = (".", Some::<&str>(p)); std::fs::read_dir(dir).is_ok()'):
            text = ('fn main() { let scan = |p: &str| { ' + body + ' }; '
                    'let root = "../".repeat(1); assert!(scan(&root)); }\n')
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [])

    def test_paths_that_may_still_leave_the_narrowed_directory_keep_the_parent_read(self):
        bodies = [
            'let scan = |p: &str| Status { found:std::fs::read_dir(p).is_ok() }; '
            'let up = "../".repeat(1); assert!(scan(&up));',
            # A method after the joins that can change the destination.
            'std::fs::read_dir(Path::new("../").join("a").with_file_name("b")).ok();',
            'std::fs::read_dir(Path::new("../").join("a").parent().unwrap()).ok();',
            # A join segment with a backslash separator.
            r'std::fs::read(Path::new("../").join(r"b\data\x.txt")).ok();',
            'let up = "../".repeat(1); println!("{}", up); std::fs::read(up).ok();',
            # A repeat written into a string by write!.
            'use std::fmt::Write; let up = "../".repeat(1); let mut s = String::new(); '
            'write!(s, "{up}b/data/x.txt").unwrap(); std::fs::read(&s).ok();',
            # A reader closure called with explicit type arguments.
            'let scan = |p: &str| std::fs::read_dir::<&str>(p).is_ok(); '
            'let up = "../".repeat(1); assert!(scan(&up));',
            'let check = |ready: bool, p: &str| ready && !p.is_empty(); '
            'let up = "../".repeat(1); consume(check(true, &up));',
            # A non-reading closure whose result carries the path to a read.
            'let make = |p: &str| PathBuf::from(p); let up = "../".repeat(1); '
            'let path = make(&up); std::fs::read(path.join("b/data/x.txt")).ok();',
            # A tuple rest pattern in a reading closure.
            'let scan = |p: &str| { let (dir, ..) = (p, 0); std::fs::read_dir(dir).is_ok() }; '
            'let up = "../".repeat(1); assert!(scan(&up));',
            'for (p, n) in [("../", "x")] { assert_eq!(support::check::<&str>(p), true); }']
        for body in bodies:
            text = 'fn main() { ' + body + ' }\n'
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertIn(('a/build.rs', '.', 'a'), workspace.undeclared_reads(sources))
        import select_platforms
        text = 'use crate::support as std; ' + 'tracing::debug!("{value}", other); ' * 1000
        code = select_platforms.blank_literals(text)
        with patch('select_platforms._use_bindings', wraps=select_platforms._use_bindings) as bindings:
            self.assertEqual([name for name, _ in select_platforms.format_captures(code, text)],
                             ['value'] * 1000)
            bindings.assert_not_called()
        text = 'use ::std; std::write!(out, "{first}"); std::writeln!(out, "{second}");'
        code = select_platforms.blank_literals(text)
        select_platforms._format_bindings.cache_clear()
        with patch('select_platforms._use_bindings', wraps=select_platforms._use_bindings) as bindings:
            for _ in range(2):
                self.assertEqual([name for name, _ in select_platforms.format_captures(code, text)],
                                 ['first', 'second'])
            self.assertEqual(bindings.call_count, 1)
        # A local `std` in another module leaves the standard `std::write!` here.
        # A cfg-gated local `std` may leave either argument the format string.
        for text in ('mod other { use crate::support as std; } fn main() { use std::fmt::Write; '
                     'let up = "../".repeat(1); let mut s = String::new(); '
                     'std::write!(s, "{up}b/data/x.txt").unwrap(); std::fs::read(&s).ok(); }\n',
                     '#[cfg(windows)] use crate::support as std; fn main() { use std::fmt::Write; '
                     'let up = "../".repeat(1); let mut s = String::new(); '
                     'std::write!(s, "{up}b/data/x.txt").unwrap(); std::fs::read(&s).ok(); }\n',
                     'mod other { use crate::support as std; } fn main() { use std::fmt::Write; '
                     'for (p, n) in [("../", "x")] { let mut s = String::new(); '
                     'std::write!(s, "{p}b/data/x.txt").unwrap(); std::fs::read(&s).ok(); '
                     'assert_eq!(n, "x"); } }\n'):
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertIn(('a/build.rs', '.', 'a'), workspace.undeclared_reads(sources))
        for crate in ('std', 'core'):
            for macro in ('write', 'writeln'):
                with self.subTest(restored_crate=crate, macro=macro):
                    text = ('use crate::support as ' + crate + '; fn main() { use ::' + crate + '; '
                            'use ::std::fmt::Write; let up = "../".repeat(1); let mut s = String::new(); '
                            + crate + '::' + macro + '!(s, "{up}b/data/x.txt").unwrap(); '
                            '::std::fs::read(&s).ok(); }')
                    workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                    self.assertIn(('a/build.rs', '.', 'a'), workspace.undeclared_reads(sources))
        text = ('mod labels { pub fn scan(p: &str) -> usize { p.len() } } '
                'mod files { pub fn scan(p: &str) -> usize { std::fs::read_dir(p).unwrap().count() } } '
                'fn main() { { use crate::files as labels; '
                'for (p, n) in [("../", "x")] { assert_eq!(labels::scan(p), 1); } } }\n')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertIn(('a/build.rs', '.', 'a'), workspace.undeclared_reads(sources))
        # A local reader imported under another name, in a tuple test.
        text = ('mod files { pub use std::fs::read_dir as scan; } '
                'fn main() { for (p, n) in [("../", "x")] { assert_eq!(files::scan(p).is_ok(), true); } }\n')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        text = ('mod m { pub fn scan(p: &str) -> usize { std::fs::read_dir(p).unwrap().count() } } '
                'use m::scan as count; fn main() { for (p, n) in [("../", "x")] { assert_eq!(count(p), 1); '
                'assert_eq!(n, "x"); } }\n')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        text = ('mod files { pub fn scan(p: &str) -> usize { std::fs::read_dir(p).unwrap().count() } } '
                'mod labels { pub fn scan(p: &str) -> usize { p.len() } } '
                'use labels::scan as label_len; fn main() { '
                'for (p, n) in [("../", "x")] { assert_eq!(label_len(p), 3); } }\n')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [])
        text = ('fn max(p: &str) { std::fs::read_dir(p).unwrap(); } use ::std::cmp::max as greater; '
                'fn main() { for (p, n) in [("../", "x")] { assert_eq!(greater(p, n), n); } }\n')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [])
        # A `std` bound to local code is not the standard library.
        text = ('mod support { pub fn measure(p: &str) -> bool { std::fs::read_dir(p).is_ok() } } '
                'use crate::support as std; use std::measure as check; '
                'fn main() { for (p, n) in [("../", "x")] { assert_eq!(check(p), true); } }\n')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        text = ('macro_rules! write { ($($t:tt)*) => { format!($($t)*) } } '
                'fn main() { let up = "../".repeat(1); let p = write!("{up}b/data/x.txt"); '
                'std::fs::read(p).ok(); }')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        for name in ('write', 'writeln', 'r#write'):
            with self.subTest(parent_macro=name):
                text = ('mod parent { macro_rules! ' + name + ' { ($($t:tt)*) => { format!($($t)*) } } '
                        'mod child { pub fn load() { let up = "../".repeat(1); '
                        'let p = ' + name + '!("{up}b/data/x.txt"); std::fs::read(p).ok(); } } } '
                        'fn main() {}')
                workspace, sources = self.two_members(
                    'a/build.rs', text, {'a': ['b/data/x.txt']}, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        text = ('fn main() { let up = "../".repeat(1); let p = crate::support::write!("{up}b/data/x.txt"); '
                'std::fs::read(p).ok(); }')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        text = ('use std::format as write; fn main() { let up = "../".repeat(1); '
                'let p = write!("{up}b/data/x.txt"); std::fs::read(p).ok(); }')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        text = ('use std::format as write; fn main() { for (p, n) in [("../", "x")] { '
                'std::fs::read(write!("{p}b/data/x.txt")).ok(); assert_eq!(n, "x"); } }')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        # A `std` bound to local code may supply a `write!` that formats its first argument.
        text = ('use crate::support as std; fn main() { let up = "../".repeat(1); '
                'let p = std::write!("{up}b/data/x.txt"); ::std::fs::read(p).ok(); }')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        prefix = '#[test] fn t() { let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
        kept = [
            'fn inspect(entries: std::fs::ReadDir) {} '
            'fn scan(path: &Path) { inspect(std::fs::read_dir(path).unwrap()); } '
            + prefix + 'scan(root.join("crates")); }',
            'use crate::support::*; ' + prefix + 'read::<PathBuf>(root.join("crates")); }',
            '#[cfg(windows)] use std::fs::read as load; use crate::support::*; '
            'fn stash(path: &Path, out: &mut Vec<u8>) { *out = load(path).unwrap(); } '
            + prefix + 'let mut out = Vec::new(); stash(&root.join("b"), &mut out); }',
            '#[cfg(windows)] use std::fs::File; use crate::support::*; '
            'fn load(path: &Path, out: &mut PathBuf) { *out = File::open(path); } '
            + prefix + 'let mut out = PathBuf::new(); load(&root.join("b"), &mut out); }',
            *('use ' + imported + '; '
              'fn stash(path: &Path, out: &mut PathBuf) { use crate::support::*; '
              '*out = ' + call + '(path); } '
              + prefix + 'let mut out = PathBuf::new(); stash(&root.join("b"), &mut out); }'
              for imported, call in (('std::fs::read as load', 'load'),
                                     ('std::fs::File', 'File::open'),
                                     ('std::fs::File as Input', 'Input::open'),
                                     ('std::fs', 'fs::read'),
                                     ('std::fs', 'fs::File::open'))),
            'use std::fs::File as Input; '
            'fn load(path: &Path) { use crate::support::Input; Input::open(path); } '
            + prefix + 'load(&root.join("b")); }',
            'use std::fs::read as Input; fn load(path: &Path) { Input::open(path); } '
            + prefix + 'load(&root.join("b")); }',
            'fn load(path: PathBuf) { use crate::support as std; '
            '::std::fs::read(&path).unwrap(); std::mem::drop(path); } '
            + prefix + 'load(root.join("b")); }',
            'use std::fs::read_dir as entries; use entries as read; '
            + prefix + 'for entry in read::<PathBuf>(root.join("b")).unwrap() { '
            'std::fs::read(entry.unwrap().path().with_file_name("c")); } }',
            'fn load(p: &Path) { std::fs::read(p.to_string_lossy().replace("old.json", "new.json")).ok(); } '
            + prefix + 'load(&root.join("b/old.json")); }',
            'use std::fs::read as load_bytes; '
            'fn stash(p: &Path, out: &mut PathBuf) { '
            '*out = load_bytes(p.to_string_lossy().replace("old.json", "new.json")); } '
            + prefix + 'let mut out = PathBuf::new(); stash(&root.join("b/old.json"), &mut out); }',
            'use crate::support::*; fn load(path: &Path, out: &mut PathBuf) { *out = fs::File::open(path); } '
            + prefix + 'let mut out = PathBuf::new(); load(&root.join("b"), &mut out); }',
            'use crate::support::*; ' + prefix + 'read::<PathBuf>(true, root.join("crates")); }',
            'mod other { use std::fs::read as load; } use crate::support::*; '
            'fn stash(path: &Path, out: &mut PathBuf) { *out = load(path); } '
            + prefix + 'let mut out = PathBuf::new(); stash(&root.join("b"), &mut out); }',
            'use crate::support as std; '
            'fn stash(path: &Path, out: &mut PathBuf) { *out = std::fs::read(path); } '
            + prefix + 'let mut out = PathBuf::new(); stash(&root.join("b"), &mut out); }',
            # A helper that pushes the path into the caller's vector.
            'fn stash(p: PathBuf, out: &mut Vec<PathBuf>) { out.push(p); } '
            + prefix + 'let mut out = Vec::new(); stash(root.join("crates"), &mut out); }',
            # A helper that forwards the path to code in another file.
            'fn scan(path: &Path) { crate::support::scan(path); } ' + prefix + 'scan(root.join("crates")); }',
            'use crate::support::walk; fn scan(path: &Path) { walk(path); } '
            + prefix + 'scan(root.join("crates")); }',
            prefix + 'scanner.read::<PathBuf>(true, root.join("crates/a")); }',
            prefix + 'scanner.read::<PathBuf>(root.join("crates/a")); }',
            # A `std` that names another crate.
            'use crate::support as std; ' + prefix + 'std::fs::metadata(root.join("crates")); }',
            'type File = crate::support::Scanner; fn load(path: &Path) { File::open(path).unwrap(); } '
            + prefix + 'load(&root.join("b")); }',
            'use crate::support::*; fn load(path: &Path, out: &mut PathBuf) { *out = File::open(path); } '
            + prefix + 'let mut out = PathBuf::new(); load(&root.join("b"), &mut out); }',
            'use std::fs::read as read_path; type Reader = fn(&Path) -> PathBuf; '
            'fn stash(path: &Path, read_path: Reader, out: &mut PathBuf) { *out = read_path(path); } '
            + prefix + 'let mut out = PathBuf::new(); '
            'stash(&root.join("b"), |p| p.to_path_buf(), &mut out); }',
            'mod File { pub fn open(p: &Path) -> PathBuf { p.to_path_buf() } } '
            'fn load(path: &Path, out: &mut PathBuf) { *out = File::open(path); } '
            + prefix + 'let mut out = PathBuf::new(); load(&root.join("b"), &mut out); }',
            # A `let` in an enclosing block shadows an imported reader alias.
            'use std::fs::read as load; ' + prefix + 'let load = Path::to_path_buf; '
            'let stash = |path: &Path, out: &mut PathBuf| { *out = load(path); }; '
            'let mut out = PathBuf::new(); stash(&root.join("b"), &mut out); }',
            # A glob in the calling block can supply the name; a read_dir alias chain is not confirmed.
            'use std::fs::read_to_string as read; ' + prefix
            + '{ use crate::support::*; read(root.join("crates")); } }',
            'use crate::support::*; use std::fs::read_dir as entries; use entries as read; '
            + prefix + 'read(root.join("crates")); }',
            'use crate::support::*; use std::fs::read_to_string as read; '
            + prefix + 'let read = std::convert::identity; read(root.join("crates")); }',
            'use crate::support::*; use std::fs::read_to_string as read; '
            + prefix + 'let (read,) = (callback,); read(root.join("crates")); }',
            *('use crate::support::*; use std::fs::read_to_string as read; '
              + prefix + body + ' }' for body in (
                  'for read in [callback] { read(root.join("crates")); }',
                  'match Some(callback) { Some(read) => { read(root.join("crates")); }, _ => {} }',
                  'if let Some(read) = Some(callback) { read(root.join("crates")); }',
                  'while let Some(read) = next() { read(root.join("crates")); }',
                  'let invoke = |read: Callback| { read(root.join("crates")); };',
                  'let invoke = |read: Callback| read(root.join("crates"));',
                  '#[cfg(unix)] let read = callback; read(root.join("crates"));',
                  'let std::option::Option::Some(read) = Some(callback) else { return; }; '
                  'read(root.join("crates"));')),
            'use crate::support::*; #[cfg(windows)] use std::fs as io; '
            'use io::read_to_string as read; ' + prefix + 'read(root.join("crates")); }',
            'use crate::support::*; use std::fs::read_to_string as read; '
            '#[test] fn t(read: impl Fn(PathBuf)) { '
            'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
            'read(root.join("crates")); }']
        for text in kept:
            with self.subTest(text=text):
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        # The standard reads in a helper still narrow.
        text = ('use crate::support::*; use std::fs::read_dir; '
                + prefix + 'read_dir(root.join("crates")); }')
        self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates'])
        for text in ('use crate::support::*; use std::fs::read_to_string as read; '
                     + prefix + 'read(root.join("crates")); }',
                     'use std::fs::read; '
                     + prefix + '{ use std::fs::*; read(root.join("crates")); } }',
                     'use std::fs::read; use std::fs as f; '
                     + prefix + '{ use f::*; read(root.join("crates")); } }',
                     prefix + 'let read = (); { use std::fs::read; read(root.join("crates")); } }',
                     # A glob in a block that has ended, a local of a module's name, an initializer
                     # that calls the import, a cfg-gated or `if let` binding, and a nested fn.
                     'use crate::support::*; use std::fs::read_to_string as read; '
                     + prefix + '{ use crate::other::*; } read(root.join("crates")); }',
                     'use std::fs; ' + prefix + 'let fs = 1; fs::read_dir(root.join("crates")); }',
                     'use std::fs::read as load; ' + prefix + '#[cfg(windows)] let load = std::fs::read; '
                     'let stash = |path: &Path, out: &mut Vec<u8>| { *out = load(path).unwrap(); }; '
                     'let mut out = Vec::new(); stash(&root.join("crates"), &mut out); }',
                     'use std::fs::read as load; ' + prefix + 'let load = Path::to_path_buf; '
                     'fn stash(path: &Path, out: &mut Vec<u8>, _: [u8; 1]) { *out = load(path).unwrap(); } '
                     'let mut out = Vec::new(); stash(&root.join("crates"), &mut out, [0]); }'):
            with self.subTest(text=text):
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates'])
        # A `let` binds its name only after its own statement.
        import select_platforms
        code = 'fn t() { let load = load(p).unwrap(); load(q); }'
        self.assertFalse(select_platforms._let_shadowed(code, 'load', code.index('load(p)')))
        self.assertTrue(select_platforms._let_shadowed(code, 'load', code.index('load(q)')))
        code = 'fn t() { let load = (); { use std::fs::read as load; load(q); } }'
        self.assertFalse(select_platforms._let_shadowed(code, 'load', code.index('load(q)')))
        code = 'fn t() { stringify!(let load = 0;); load(q); }'
        self.assertFalse(select_platforms._let_shadowed(code, 'load', code.index('load(q)')))
        code = 'use std::fs::read as load; fn t() { #[cfg(any())] let load = callback; load(q); }'
        self.assertFalse(select_platforms._let_shadowed(code, 'load', code.index('load(q)')))
        for body, shadowed in (
                ('if let Some(load) = next() {} load(q);', False),
                ('while let Some(load) = next() {} load(q);', False),
                ('for load in items {} load(q);', False),
                ('if let Some(load) = load(q) {}', False),
                ('while let Some(load) = load(q) {}', False),
                ('for load in load(q) {}', False),
                ('if let Some(load) = { load(q) } {}', False),
                ('for load in { load(q) } {}', False),
                ('if let Some(load) = next() {} else { load(q); }', False),
                ('if let Some(load) = next() { load(q); }', True),
                ('while let Some(load) = next() { load(q); }', True),
                ('for load in items { load(q); }', True),
                ('let f = |load| {}; load(q);', False),
                ('let f = |load| other(); load(q);', False),
                ('let f = |load| load(q);', True),
                ('match item { Some(load) => {}, _ => load(q) }', False),
                ('match item { Some(load) => load(q), _ => {} }', True)):
            with self.subTest(pattern_scope=body):
                code = 'use std::fs::read as load; fn t() { ' + body + ' }'
                self.assertEqual(select_platforms._let_shadowed(code, 'load', code.index('load(q)')),
                                 shadowed)
        for tokens in ('|load|', 'if let Some(load) = next() {}',
                       'while let Some(load) = next() {}', 'for load in items {}',
                       'match item { Some(load) => {} }', 'let load = 0;'):
            for opening, closing in ('()', '[]', '{}'):
                with self.subTest(macro_pattern=tokens, delimiter=opening):
                    code = ('use std::fs::read as load; fn t() { stringify!'
                            + opening + tokens + closing + '; load(q); }')
                    self.assertFalse(select_platforms._let_shadowed(code, 'load', code.index('load(q)')))
        for body in ('if let Some(read) = Some(callback) {}', 'stringify!(|read|);'):
            with self.subTest(imported_read_after_pattern=body):
                text = ('use crate::support::*; use std::fs::read; ' + prefix + body
                        + ' read(root.join("crates/b/data.txt")); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')),
                                 ['crates/b/data.txt'])
        text = ('use std as rust_std; use rust_std::fs; use crate::support::*; '
                + prefix + 'fs::read_dir(root.join("crates")); }')
        self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates'])
        text = ('use std::fs::File; fn load(path: &Path) { File::open(path).unwrap(); } '
                + prefix + 'load(&root.join("b")); }')
        self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['b'])
        with self.subTest(file_value_binding=True):
            text = ('use std::fs::File; fn load(path: &Path) { let File = callback; '
                    'File::open(path).unwrap(); } ' + prefix + 'load(&root.join("b")); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['b'])
        # A glob of std::fs supplies the standard reader names.
        text = 'use std::fs::*; ' + prefix + 'read(root.join("crates")); }'
        self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates'])
        for assertion in ('assert', 'assert_eq', 'assert_ne', 'debug_assert', 'debug_assert_eq', 'debug_assert_ne'):
            with self.subTest(reader_assertion=assertion):
                arguments = 'read(root.join("crates/b/file")).is_ok()'
                if assertion.endswith(('_eq', '_ne')):
                    arguments += ', true'
                text = 'use std::fs::*; ' + prefix + assertion + '!(' + arguments + '); }'
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates/b/file'])
        with self.subTest(standard_glob=True):
            text = 'use std::*; ' + prefix + 'fs::read(root.join("crates/b/file")); }'
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates/b/file'])
        with self.subTest(standard_reader_binding=True):
            text = 'use std::fs::read; ' + prefix + 'let read = std::fs::read; read(root.join("crates/b/file")); }'
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates/b/file'])
        # A local item of the reader's name takes precedence over the glob.
        for item in ('const read: fn(PathBuf) -> PathBuf = std::convert::identity;',
                     'static read: fn(PathBuf) -> PathBuf = std::convert::identity;',
                     'struct read(PathBuf);'):
            with self.subTest(glob_local_item=item):
                text = 'use std::fs::*; ' + item + ' ' + prefix + 'read(root.join("crates")); }'
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        for opening, closing in ('()', '[]', '{}'):
            with self.subTest(glob_macro_definition=opening):
                text = ('use std::fs::*; make_reader!' + opening + 'read' + closing + '; '
                        + prefix + 'read(root.join("crates")); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        # A File alias in a type that is not a parameter list still opens the file.
        for generics in ('<T>() -> Option<Input>', '<T: Trait<u8, Input, u16>>()',
                         '<F: Fn() -> u8, T>()'):
            with self.subTest(not_a_parameter=generics):
                text = ('use std::fs::File as Input; #[test] fn t' + generics + ' { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
                        'let stash = |path: &Path, out: &mut PathBuf| { *out = Input::open(path); }; '
                        'let mut out = PathBuf::new(); stash(&root.join("b"), &mut out); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['b'])
        # A generic type parameter shadows a File alias.
        for generics in ('<Input: Opener>', '<T, Input>', '<\'a, Input: Opener + \'a>'):
            with self.subTest(generic_shadow=generics):
                text = ('use std::fs::File as Input; #[test] fn t' + generics + '() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
                        'let stash = |path: &Path, out: &mut PathBuf| { *out = Input::open(path); }; '
                        'let mut out = PathBuf::new(); stash(&root.join("b"), &mut out); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        for generics in ('', '<T>'):
            with self.subTest(nested_function=generics):
                text = ('use std::fs::File as Input; fn outer<Input>() { #[test] fn t' + generics + '() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
                        'let stash = |path: &Path, out: &mut PathBuf| { *out = Input::open(path); }; '
                        'let mut out = PathBuf::new(); stash(&root.join("b"), &mut out); } }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['b'])
        for imported in ('use std::fs::File as Input;',
                         'use std::fs::File as Original; use Original as Input;'):
            with self.subTest(file_alias=imported):
                text = (imported + ' fn load(path: &Path) { Input::open(path).unwrap(); } '
                        + prefix + 'load(&root.join("b")); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['b'])
        for drop in ('std::mem::drop', '::std::mem::drop'):
            with self.subTest(qualified_drop=drop):
                text = ('fn load(path: PathBuf) { std::fs::read(&path).unwrap(); '
                        + drop + '(path); } ' + prefix + 'load(root.join("b")); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['b'])
        text = 'fn load(path: &Path) { std::fs::File::open(path).unwrap(); } ' + prefix + 'load(&root.join("b")); }'
        self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['b'])
        text = ('fn load(path: &Path) { let file = std::fs::File::open(path).unwrap(); '
                'let reader = std::io::BufReader::new(file); } ' + prefix + 'load(&root.join("b")); }')
        self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['b'])
        text = 'fn scan(path: &Path) { std::fs::read_dir(path).unwrap(); } ' + prefix + 'scan(root.join("crates")); }'
        self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates'])
        text = ('use std::fs::read_dir as scan; fn list(path: &Path) { scan(path).unwrap(); } '
                + prefix + 'list(root.join("crates")); }')
        self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates'])
        text = ('use std::fs::read_to_string as load; fn scan(path: &Path) { load(path).unwrap(); } '
                + prefix + 'scan(root.join("crates")); }')
        self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates'])
        text = ('use std::fs::read_to_string as load; fn scan(path: &Path) { '
                'let text = load(path).unwrap(); parse(&text); } fn parse(t: &str) {} '
                + prefix + 'scan(root.join("crates")); }')
        self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates'])
        text = ('use crate::support as std; '
                + prefix + '::std::fs::metadata(root.join("crates")); }')
        self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates'])
        text = ('fn scan(path: &Path) { String::from_utf8(std::fs::read(path).unwrap()).unwrap(); } '
                + prefix + 'scan(root.join("crates")); }')
        self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates'])
        text = ('use std::fs::read as load; fn scan(path: &Path) { '
                'String::from_utf8(load::<&Path>(path).unwrap()).unwrap(); } '
                + prefix + 'scan(root.join("crates")); }')
        self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates'])
        for suffix in ('canonicalize()', 'parent().unwrap()'):
            text = '#[test] fn t() { Path::new("../").join("../apps/b").' + suffix + '; }'
            with self.subTest(text=text):
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a',
                                                     cwd_relative=True)), ['.'])
        text = ('fn main() { let measure = |s: &str| s.len(); let up = "../".repeat(1); '
                'let len = measure(&up); assert_eq!(len, 3); }\n')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [])
        text = ('fn main() { let measure = |s: &str| { s.len() }; let empty = |s| { s.is_empty() }; '
                'let up = "../".repeat(1); let len = measure(&up); let vacant = empty(&up); '
                'assert_eq!(len, 3); assert!(!vacant); }\n')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [])
        for invocation in ('assert!(check(true, &up));', 'check(true, &up);'):
            text = ('fn main() { let check = |ready: bool, p: &str| ready && !p.is_empty(); '
                    'let up = "../".repeat(1); ' + invocation + ' }\n')
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [])

    def test_unrelated_parent_imports_preserve_narrow_reads_through_a_glob(self):
        for imported in ('std::path::Path', 'std::path::{Path, PathBuf as Buffer}',
                         'std::{path::{Path, PathBuf as Buffer}, io::Read}',
                         'crate::support::Scanner as Tool'):
            with self.subTest(imported=imported):
                text = ('use ' + imported + '; mod tests { use super::*; #[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'std::fs::read(root.join("b/data")); } }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['b/data'])
        for imported in ('crate::support::Path as std', 'crate::{support as std}',
                         'crate::support::*', 'crate::support::{Path, more::*}'):
            with self.subTest(uncertain_import=imported):
                text = ('use ' + imported + '; mod tests { use super::*; #[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'std::fs::read(root.join("b/data")); } }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])

    def test_constructor_pattern_aliases_forwarded_to_helpers_keep_the_wider_read(self):
        for pattern, value in (('Some(alias)', 'Some(path)'),
                               ('Ok(alias)', 'Ok(path)'),
                               ('Err(Some(alias))', 'Err(Some(path))'),
                               ('Pair(alias, _)', 'Pair(path, 0)'),
                               ('Holder { file: alias }', 'Holder { file: path }'),
                               ('Holder { alias }', 'Holder { alias: path }'),
                               ('Some(Holder { file: Ok(alias) })',
                                'Some(Holder { file: Ok(path) })')):
            with self.subTest(pattern=pattern):
                text = ('fn scan_sibling(path: PathBuf) { '
                        'std::fs::read(path.parent().unwrap().join("c/data")).ok(); } '
                        'fn helper(path: PathBuf) { let ' + pattern + ' = ' + value
                        + ' else { return; }; scan_sibling(alias); } '
                        '#[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(root.join("b")); }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])

    def test_block_initializer_aliases_forwarded_to_helpers_keep_the_wider_read(self):
        for binding in ('alias = { log(); path }',
                        '[alias] = [{ log(); path }; 1]',
                        'Some(alias) = Some({ log(); path }) else { return; }'):
            with self.subTest(binding=binding):
                text = ('fn scan_sibling(path: PathBuf) { '
                        'std::fs::read(path.with_file_name("c")).ok(); } '
                        'fn helper(path: PathBuf) { let ' + binding + '; scan_sibling(alias); } '
                        '#[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(root.join("b")); }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])

    def test_conditional_let_bindings_preserve_narrow_helper_reads(self):
        for body in ('if let Some(n) = Some(1) { std::fs::read(path).ok(); }',
                     'while let Some(n) = Some(1) { std::fs::read(path).ok(); break; }',
                     'match Some(1) { value if let Some(n) = value => { '
                     'std::fs::read(path).ok(); }, _ => {} }',
                     'if true && let Some(n) = Some(1) { std::fs::read(path).ok(); }'):
            with self.subTest(body=body):
                text = ('fn helper(path: &Path) { ' + body + ' } #[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(&root.join("b")); }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['b'])

    def test_conditional_let_else_aliases_keep_the_wider_read(self):
        for value in ('if flag { None } else { Some(path) }.or(None)',
                      'if first { Some(path) } else if second { None } else { None }.or(None)',
                      'if first { None } else if second { Some(path) } else { None }.or(None)',
                      'if first { None } else if second { None } else { Some(path) }.or(None)',
                      'if flag { log(); None } else { log(); Some(path) }.or(None)'):
            with self.subTest(value=value):
                text = ('fn scan_sibling(path: PathBuf) { '
                        'std::fs::read(path.with_file_name("c")).ok(); } '
                        'fn helper(path: PathBuf) { let Some(alias) = ' + value
                        + ' else { return; }; scan_sibling(alias); } '
                        '#[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(root.join("b")); }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])

    def test_match_guard_let_expression_arms_preserve_narrow_helper_reads(self):
        text = ('fn helper(path: &Path) { match Some(1) { '
                '_ if let Some(n) = Some(1) => std::fs::read(path).ok(), _ => None, } } '
                '#[test] fn t() { '
                'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                'helper(&root.join("b")); }')
        self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['b'])

    def test_conditional_let_block_expressions_keep_the_wider_read(self):
        for condition in ('if', 'while', 'if enabled == true &&', 'while enabled == true &&'):
            for value in ('match enabled { true => Some(path), _ => None }',
                          'if enabled { Some(path) } else { None }',
                          'if enabled && ready { Some(path) } else { None }',
                          'if enabled { None } else if ready { Some(path) } else { None }',
                          'loop { break Some(path); }',
                          'unsafe { Some(path) }',
                          '{ Some(path) }',
                          'match if enabled { true } else { false } '
                          '{ true => Some(path), _ => None }'):
                with self.subTest(condition=condition, value=value):
                    text = ('fn scan_sibling(path: PathBuf) { '
                            'std::fs::read(path.with_file_name("c")).ok(); } '
                            'fn helper(path: PathBuf) { ' + condition
                            + ' let Some(alias) = ' + value
                            + ' { scan_sibling(alias); '
                            + ('break;' if condition.startswith('while') else '') + ' } } '
                            '#[test] fn t() { '
                            'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                            'helper(root.join("b")); }')
                    self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])

    def test_let_chain_path_aliases_forwarded_to_helpers_keep_the_wider_read(self):
        for keyword in ('if', 'while'):
            for condition in ('mode == 1 && let Some(alias) = Some(path)',
                              'mode == 1 && let Some(alias) = &&Some(path)',
                              'mode == 1 && let Some(alias) = *&&Some(path)',
                              'mode == 1 && let Some(alias) = && &&Some(path)',
                              'let Some(alias) = Some(path) && mode == 1',
                              'mode == 1 && let Some(first) = Some(path) '
                              '&& let Some(alias) = Some(first) && ready'):
                with self.subTest(keyword=keyword, condition=condition):
                    text = ('fn scan_sibling(path: PathBuf) { '
                            'std::fs::read(path.parent().unwrap().join("c/data")).ok(); } '
                            'fn helper(path: PathBuf) { ' + keyword + ' ' + condition
                            + ' { scan_sibling(alias); ' + ('break;' if keyword == 'while' else '') + ' } } '
                            '#[test] fn t() { '
                            'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                            'helper(root.join("b")); }')
                    self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])

    def test_const_generic_let_initializers_keep_the_wider_read(self):
        for keyword in ('if', 'while', 'if mode == 1 &&', 'while mode == 1 &&'):
            for value in ('Some::<Wrap<{ 1 + 1 }>>(path)',
                          'Some::<Wrap<{ if ready { 1 } else { 2 } }>>(path)',
                          'Some::<Wrap<{ 4 > 2 }, Other<{ 1 << 2 }>>>(path)',
                          'Some::<Wrap<fn() -> Other<{ 2 }>>>(path)'):
                with self.subTest(keyword=keyword, value=value):
                    text = ('fn scan_sibling(path: PathBuf) { '
                            'std::fs::read(path.with_file_name("c")).ok(); } '
                            'fn helper(path: PathBuf) { ' + keyword + ' let Some(alias) = ' + value
                            + ' { scan_sibling(alias); ' + ('break;' if keyword.startswith('while') else '')
                            + ' } } #[test] fn t() { '
                            'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                            'helper(root.join("b")); }')
                    self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])

    def test_else_if_initializers_without_paths_preserve_narrow_helper_reads(self):
        for value in ('if flag { Count(1) } else if other { Count(2) } else { Count(3) }',
                      'if flag { Count(1) } else if other { Count(2) } '
                      'else if ready { Count(3) } else { Count(4) }',
                      'if flag { Count(1) } else if other { log(); Count(2) } else { Count(3) }'):
            with self.subTest(value=value):
                text = ('fn log_count(n: u32) { std::hint::black_box(n); } '
                        'fn helper(path: PathBuf) { std::fs::read(&path).ok(); '
                        'let Count(n) = ' + value + '; log_count(n); } '
                        '#[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(root.join("b")); }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['b'])

    def test_macro_let_tokens_preserve_narrow_helper_reads(self):
        for initializer in ('stringify!(let alias = 1)',
                            'stringify![let alias = 1]',
                            'stringify!{let alias = 1}',
                            'stringify!(nested!(let alias = 1))',
                            '"let alias = 1"'):
            with self.subTest(initializer=initializer):
                text = ('fn log_count(n: u32) { std::hint::black_box(n); } '
                        'fn helper(path: PathBuf) { let alias = 2; let _ = ' + initializer
                        + '; log_count(alias); std::fs::read(path).ok(); } #[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(root.join("b")); }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['b'])

    def test_token_only_macro_bodies_preserve_narrow_helper_reads(self):
        tokens_cases = [prefix + name + '!(let alias = 1)'
                       for name in ('stringify', 'concat', 'include_str', 'line', 'file', 'column',
                                    'module_path', 'cfg', 'env', 'option_env')
                       for prefix in ('', 'std::', 'core::', '::std::', '::core::')]
        tokens_cases.append('use std::io::*; ::std::stringify!(let alias = 1)')
        for tokens in tokens_cases:
            with self.subTest(tokens=tokens):
                text = ('fn log_count(n: u32) { std::hint::black_box(n); } '
                        'fn helper(path: PathBuf) { let alias = 2; ' + tokens
                        + '; log_count(alias); std::fs::read(path).ok(); } #[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(root.join("b")); }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['b'])

    def test_helper_local_macro_let_aliases_keep_the_wider_read(self):
        text = ('fn scan_sibling(path: PathBuf) { '
                'std::fs::read(path.parent().unwrap().join("c/data")).ok(); } '
                'fn helper(path: PathBuf) { '
                'macro_rules! scan { () => { let alias = path; scan_sibling(alias); }; } '
                'scan!(); } #[test] fn t() { '
                'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                'helper(root.join("b")); }')
        self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])

    def test_rebound_token_only_macros_keep_the_wider_read(self):
        for prefix, declaration, invocation, suffix in (
                ('', 'macro_rules! stringify { ($value:expr) => { $value }; }', 'stringify', ''),
                ('', 'use custom::stringify;', 'stringify', ''),
                ('', 'use custom::{expand as stringify};', 'stringify', ''),
                ('', 'use custom::*;', 'stringify', ''),
                ('', '', 'custom::stringify', ''),
                ('', 'extern crate custom as std;', 'std::stringify', ''),
                ('macro_rules! stringify { ($value:expr) => { $value }; } mod child { ',
                 '', 'stringify', ' }')):
            with self.subTest(prefix=prefix, declaration=declaration, invocation=invocation):
                text = (prefix + 'fn scan_sibling(path: PathBuf) { '
                        'std::fs::read(path.parent().unwrap().join("c/data")).ok(); } '
                        'fn helper(path: PathBuf) { ' + declaration + ' '
                        + invocation + '!({ let alias = path; scan_sibling(alias); }); } '
                        '#[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(root.join("b")); }' + suffix)
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])

    def test_executable_macro_let_aliases_keep_the_wider_read(self):
        for expression in ('assert!({ let alias = path; scan_sibling(alias); true })',
                           'vec![{ let alias = path; scan_sibling(alias); 1 }]',
                           'println!("{}", { let alias = path; scan_sibling(alias); 1 })'):
            with self.subTest(expression=expression):
                text = ('fn scan_sibling(path: PathBuf) { '
                        'std::fs::read(path.with_file_name("c")).ok(); } '
                        'fn helper(path: PathBuf) { ' + expression + '; } '
                        '#[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(root.join("b")); }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])

    def test_inherited_write_macros_check_captures_in_every_argument(self):
        for name in ('write', 'writeln', 'r#write', 'r#writeln'):
            declaration = ('macro_rules! ' + name
                           + ' { ($sink:expr, $label:expr, $fmt:literal) => { format!($fmt) }; '
                           '($fmt:literal) => { format!($fmt) } } ')
            for arguments in ('"{up}b/data"', 'sink, "label", "{up}b/data"'):
                for path, prefix, suffix in (
                        ('a/src/child.rs', '', ''),
                        ('a/src/child.rs', 'use ::std::' + name + '; ' + declaration, ''),
                        ('a/src/child.rs', 'fn unrelated() { use ::std::' + name + '; } ', ''),
                        ('a/src/lib.rs', declaration, ''),
                        ('a/src/lib.rs', 'mod parent { ' + declaration + 'mod child { ', '} }')):
                    with self.subTest(name=name, arguments=arguments, path=path, prefix=prefix):
                        text = (prefix + '#[test] fn t() { let up = "../".repeat(1); '
                                'let p = ' + name + '!(' + arguments + '); std::fs::read(p).ok(); }' + suffix)
                        self.assertEqual(list(relative_paths(path, text, 'a', cwd_relative=True)), ['.'])

    def test_invisible_write_macros_preserve_standard_format_arguments(self):
        for name in ('write', 'writeln', 'r#write', 'r#writeln'):
            declaration = ('macro_rules! ' + name
                           + ' { ($sink:expr, $label:expr, $fmt:literal) => { format!($fmt) } }')
            for before, after in (('fn main() {', declaration + ' }'),
                                  ('fn unrelated() { ' + declaration + ' } fn main() {', '}'),
                                  ('mod unrelated { ' + declaration + ' } fn main() {', '}'),
                                  ('fn main() {', '} ' + declaration),
                                  ('fn main() { { ' + declaration + ' }', '}')):
                with self.subTest(name=name, before=before, after=after):
                    text = (before + ' use std::fmt::Write; '
                            'let up = "../".repeat(1); let mut sink = String::new(); '
                            + name + '!(&mut sink, "{}", "{up}").unwrap(); ' + after)
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), [])

    def test_explicit_standard_write_imports_preserve_child_format_arguments(self):
        for name in ('write', 'writeln'):
            for prefix in ('std::', '::std::'):
                for module in ('', 'fmt::', 'io::'):
                    with self.subTest(name=name, prefix=prefix, module=module):
                        text = ('use ' + prefix + module + name + '; '
                                '#[test] fn t() { let up = "../".repeat(1); '
                                'let mut sink = String::new(); '
                                + name + '!(&mut sink, "{}", "{up}").unwrap(); }')
                        self.assertEqual(list(relative_paths('a/src/child.rs', text, 'a',
                                                             cwd_relative=True)), [])

    def test_token_only_value_items_do_not_shadow_standard_readers(self):
        for item in ('const read: usize = 0;', 'static read: usize = 0;', 'struct read;'):
            with self.subTest(item=item):
                text = ('use std::fs::read; fn main() { stringify!(' + item + '); '
                        'let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'read(root.join("b/data/x.txt")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt'])

    def test_token_only_crate_aliases_preserve_standard_parent_and_join_reads(self):
        for invocation in ('stringify', 'std::stringify', 'core::stringify',
                           '::std::stringify', '::core::stringify'):
            for opening, closing in (('(', ')'), ('[', ']'), ('{', '}')):
                with self.subTest(invocation=invocation, opening=opening):
                    text = ('mod reader { ' + invocation + '!' + opening
                            + 'extern crate self as std;' + closing + '; '
                            'pub fn run() { std::fs::read(::std::path::Path::new("../")'
                            '.join("b/file").parent().unwrap().join("fixture.bin")); } }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                     ['b/fixture.bin'])

    def test_extern_crate_aliases_keep_parent_and_join_reads_wide(self):
        for crate in ('self', 'redirect'):
            for alias in ('std', 'core', 'alloc'):
                with self.subTest(crate=crate, alias=alias):
                    text = ('pub mod fs { pub fn read(path: ::std::path::PathBuf) { '
                            '::std::fs::read(path.with_file_name("../../b/data")).ok(); } } '
                            'mod reader { extern crate ' + crate + ' as ' + alias + '; '
                            + ('' if alias == 'std' else 'use ' + alias + '::*; ')
                            + 'pub fn run() { ' + ('std' if alias == 'std' else '::std')
                            + '::fs::read(::std::path::Path::new("../")'
                            '.join("a/file").parent().unwrap().join("fixture.bin")); } }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_same_name_extern_crate_aliases_preserve_standard_crates(self):
        from select_platforms import _shadowed
        for crate in ('std', 'core', 'alloc'):
            with self.subTest(crate=crate):
                text = ('mod reader { extern crate ' + crate + ' as ' + crate + '; '
                        'pub fn run() { std::fs::read(::std::path::Path::new("../")'
                        '.join("b/file").parent().unwrap().join("fixture.bin")); } }')
                code = blank_literals(text)
                self.assertFalse(_shadowed(code, crate, crate, code.index('std::fs::read')))
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/fixture.bin'])

    def test_root_extern_crate_aliases_keep_absolute_standard_reads_wide(self):
        for declaration, expected in (
                ('extern crate self as std;', ['.']),
                ('extern crate redirect as std;', ['.']),
                ('#[cfg(feature = "redirect")] extern crate self as std;', ['.']),
                ('#[cfg(any())] extern crate self as std;', ['b/seed']),
                ('extern crate std as std;', ['b/seed']),
                ('mod other { extern crate self as std; }', ['b/seed'])):
            for reader in ('::std::fs::read::<_>', '::std::fs::metadata'):
                with self.subTest(declaration=declaration, reader=reader):
                    text = (declaration + ' fn main() { '
                            'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                            + reader + '(root.join("b/seed")); }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                     expected)

    def test_disabled_extern_crate_aliases_preserve_standard_reads(self):
        for attributes, expected in (('#[cfg(any())]', ['b/fixture.bin']),
                                     ('#[cfg(any())] #[allow(unused)]', ['b/fixture.bin']),
                                     ('#[cfg(feature = "redirect")]', ['.'])):
            with self.subTest(attributes=attributes):
                text = ('mod reader { ' + attributes + ' extern crate self as std; '
                        'pub fn run() { std::fs::read(::std::path::Path::new("../")'
                        '.join("b/file").parent().unwrap().join("fixture.bin")); } }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)

    def test_root_extern_crate_aliases_cover_absolute_reader_and_constructor_paths(self):
        sources = [
            'fn main() { ::std::fs::read(::std::path::Path::new("../")'
            '.join("b/file").parent().unwrap().join("seed")); }',
            'use ::std::fs::read; fn main() { '
            'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); read(root.join("b/seed")); }',
            'fn load(path: PathBuf) { ::std::fs::read(path); } fn main() { '
            'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); load(root.join("b/seed")); }',
            'fn load(path: PathBuf) { ::std::fs::File::open(path); } fn main() { '
            'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); load(root.join("b/seed")); }',
            'fn path() -> String { ::std::path::Path::new("../")'
            '.join("b/seed").to_string_lossy().into_owned() } fn main() { ::std::fs::read(path()); }',
        ]
        for source in sources:
            for declaration, expected in (('', ['b/seed']), ('extern crate self as std; ', ['.'])):
                with self.subTest(source=source, declaration=declaration):
                    self.assertEqual(list(relative_paths('a/build.rs', declaration + source, 'a',
                                                         cwd_relative=True)), expected)

    def test_absolute_standard_reads_in_modules_keep_unknown_crate_root_aliases(self):
        for constructor, reader in (('Path::new', '::std::fs::read'),
                                    ('::std::path::Path::new', 'std::fs::read'),
                                    ('::std::path::Path::new', '::std::fs::read')):
            with self.subTest(constructor=constructor, reader=reader):
                text = ('use std::path::Path; #[test] fn t() { ' + reader + '('
                        + constructor + '("../").join("b/data/x.txt").parent().unwrap()); }')
                sources = {'a/src/entry.rs': 'extern crate custom as std; mod lib;',
                           'a/src/lib.rs': text, 'b/src/lib.rs': ''}
                members = {'a': ('a', [('lib', 'a/src/entry.rs')]),
                           'b': ('b', [('lib', 'b/src/lib.rs')])}
                workspace = self.workspace(sources, members)
                self.assertEqual(workspace.undeclared_reads(sources), [('a/src/lib.rs', '.', 'a')])
                self.assertEqual(list(relative_paths('a/src/helper.rs', text, 'a',
                                                     cwd_relative=True)), ['.'])
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a',
                                                     cwd_relative=True)), ['b/data'])

    def test_bare_standard_readers_in_modules_keep_crate_root_aliases(self):
        for declaration in ('extern crate custom as std;', 'extern crate self as std;'):
            with self.subTest(declaration=declaration):
                text = (declaration + ' mod reader { use std::path::Path; fn run() { '
                        'std::fs::read(Path::new("../").join("b/file").parent().unwrap()); } }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])
        text = ('use std::path::Path; fn run() { '
                'std::fs::read(Path::new("../").join("b/file").parent().unwrap()); }')
        self.assertEqual(list(relative_paths('a/src/helper.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_resolved_parent_and_join_chains_use_the_final_destination(self):
        for receiver, expected in (
                ('Path::new("../").join("b").parent().unwrap().join("b/data")', ['b/data']),
                ('std::path::Path::new("../").join("b").parent().expect("parent").join("b/data")',
                 ['b/data']),
                ('PathBuf::from("../").join("b").parent().unwrap().join("b/data")', ['b/data']),
                ('locate("../").join("b").parent().unwrap().join("b/data")', ['.']),
                ('Path::new("../").join("b").parent().unwrap().join(target)', ['.'])):
            with self.subTest(receiver=receiver):
                text = 'use std::path::{Path, PathBuf}; fn main() { std::fs::read(' + receiver + ').ok(); }'
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)

    def test_parent_and_join_narrowing_requires_a_verified_standard_constructor(self):
        for prefix in ('', 'include!("paths.rs"); ', 'use std::path::Path; include!("paths.rs"); ',
                       'mod other { use std::path::Path; } '):
            with self.subTest(prefix=prefix):
                text = (prefix + 'fn main() { std::fs::read('
                        'Path::new("../").parent().unwrap().join("b/fixture.bin")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])
        for prefix, constructor in (('use std::path::Path; ', 'Path::new'),
                                    ('use ::std::path::PathBuf; ', 'PathBuf::from'),
                                    ('use std::path::*; ', 'Path::new'),
                                    ('use ::std::path::*; ', 'PathBuf::from'),
                                    ('', 'std::path::Path::new'), ('', '::std::path::PathBuf::from')):
            with self.subTest(prefix=prefix, constructor=constructor):
                text = (prefix + 'fn main() { std::fs::read(' + constructor
                        + '("../").parent().unwrap().join("b/fixture.bin")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['a/b/fixture.bin'])

    def test_rooted_parent_and_join_segments_discard_relative_fallbacks(self):
        for chain in ('.join("/tmp/fixture.bin").parent().unwrap().join("guide.md")',
                      '.parent().unwrap().join("/tmp/fixture.bin").parent().unwrap().join("guide.md")',
                      '.join("/tmp/fixture.bin")'):
            with self.subTest(chain=chain):
                text = 'fn main() { std::fs::read(std::path::Path::new("../")' + chain + '); }'
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), [])

    def test_standard_readers_accept_path_preserving_helper_arguments(self):
        for argument in ('path', 'path.clone()', 'path.to_owned()', 'path.as_os_str()',
                         'path.as_path()', '&path', 'path.as_ref()'):
            with self.subTest(argument=argument):
                text = ('fn load(path: std::path::PathBuf) { std::fs::read(' + argument + '); } '
                        'fn main() { let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))'
                        '.join("../"); load(root.join("b")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['b'])

    def test_unknown_methods_after_rooted_joins_keep_the_relative_fallback(self):
        for chain in (
                '.parent().unwrap().join("/tmp/../b/fixture.bin").strip_prefix("/tmp").unwrap()',
                '.join("/tmp/../b/fixture.bin").strip_prefix("/tmp").unwrap()',
                '.parent().unwrap().join("/tmp").redirect()',
                '.parent().unwrap().join("/tmp").as_path().join(target)',
                '.parent().unwrap().join("/tmp").as_os_str().redirect()'):
            with self.subTest(chain=chain):
                text = 'fn main() { std::fs::read(std::path::Path::new("../")' + chain + '); }'
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_helper_parameter_types_resolve_visible_imports_and_items(self):
        for prefix, parameter, expected in (
                ('use std::path::PathBuf as FilePath;', 'FilePath', ['b']),
                ('use ::std::path::Path as FilePath;', '&FilePath', ['b']),
                ('use std::path::Path as FilePath;', 'impl AsRef<FilePath>', ['b']),
                ('use std::convert::AsRef as PathRef; use std::path::Path as FilePath;',
                 'impl PathRef<FilePath>', ['b']),
                ('use redirect::AsRef;', 'impl AsRef<std::path::Path>', ['.']),
                ('trait AsRef<T> {}', 'impl AsRef<std::path::Path>', ['.']),
                ('use redirect::Path;', 'impl AsRef<Path>', ['.']),
                ('struct PathBuf;', 'PathBuf', ['.']),
                ('mod other { use redirect::AsRef; }', 'impl AsRef<std::path::Path>', ['b']),
                ('use redirect::AsRef;', 'impl ::std::convert::AsRef<::std::path::Path>', ['b'])):
            with self.subTest(prefix=prefix, parameter=parameter):
                text = (prefix + ' fn load(path: ' + parameter + ') { std::fs::read(path.as_os_str()); } '
                        'fn main() { let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))'
                        '.join("../"); load(root.join("b")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)

    def test_includes_across_module_boundaries_preserve_constructor_narrowing(self):
        call = ('fn run() { std::fs::read(Path::new("../").parent().unwrap().join("b/data")); }')
        for source in (
                'include!("paths.rs"); mod reader { use ::std::path::Path; ' + call + ' }',
                'mod outer { include!("paths.rs"); mod reader { use std::path::Path; ' + call + ' } }',
                'fn outer() { include!("paths.rs"); mod reader { use std::path::Path; ' + call + ' } }'):
            with self.subTest(source=source):
                self.assertEqual(list(relative_paths('a/build.rs', source, 'a', cwd_relative=True)),
                                 ['a/b/data'])

    def test_unresolved_joins_after_rooted_segments_keep_the_relative_fallback(self):
        for chain in ('.join("/tmp").join(target)',
                      '.parent().unwrap().join("/tmp").join(target)',
                      '.join("/tmp").parent().unwrap().join(target)'):
            with self.subTest(chain=chain):
                text = 'fn main() { std::fs::read(std::path::Path::new("../")' + chain + '); }'
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_enclosing_includes_disable_unqualified_standard_reader_narrowing(self):
        for reader, expected in (('std::fs::read', ['.']), ('::std::fs::read', ['a/fixture'])):
            with self.subTest(reader=reader):
                text = ('include!("bindings.rs"); fn main() { ' + reader
                        + '(::std::path::Path::new("../").parent().unwrap().join("fixture")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)

    def test_inline_globs_without_std_preserve_exact_read_declarations(self):
        import select_platforms
        for declaration in (
                'mod prelude { pub use std::io::Read; } use prelude::*;',
                'mod prelude { pub mod nested { pub use std::io::Read; } } use prelude::*;'):
            with self.subTest(declaration=declaration):
                text = declaration + ' fn main() { std::fs::read("../b/data/x.txt"); }'
                self.assertFalse(select_platforms._shadowed(text, 'std', 'std', text.index('std::fs::read')))
                workspace, sources = self.two_members('a/build.rs', text, {'a': ['b/data/x.txt']},
                                                     kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [])

    def test_inline_globs_that_can_supply_std_keep_reader_bindings_uncertain(self):
        import select_platforms

        for declaration in (
                'mod prelude { pub mod std {} }',
                'mod prelude { pub use redirect as std; }',
                'mod prelude { extern crate redirect as std; }',
                'mod prelude { pub use redirect::std; }',
                'mod prelude { pub use redirect::*; }',
                'mod prelude { pub use ::std::io::*; }',
                'mod prelude { pub mod nested { pub use std::io::Read; } pub use self::nested::*; }',
                'mod redirect {} mod prelude { pub use ::redirect::*; }',
                'mod prelude { pub mod nested { pub mod std {} } pub use self::nested::*; }',
                'mod prelude;',
                '#[cfg(feature = "inline")] mod prelude {} '
                '#[cfg(not(feature = "inline"))] mod prelude;'):
            with self.subTest(declaration=declaration):
                text = declaration + ' use prelude::*; fn main() { std::fs::read("../b/data/x.txt"); }'
                self.assertTrue(select_platforms._shadowed(text, 'std', 'std', text.index('std::fs::read')))

    def test_inline_glob_paths_distinguish_module_and_block_scopes(self):
        import select_platforms

        for outer in ('', 'mod outer {'):
            for qualifier, expected in (('self::', True), ('', False)):
                with self.subTest(outer=outer, qualifier=qualifier):
                    text = (outer + 'mod prelude { pub mod std {} } '
                            'fn main() { { mod prelude {} use ' + qualifier + 'prelude::*; '
                            'std::fs::read("../b/data/x.txt"); } }' + ('}' if outer else ''))
                    self.assertEqual(select_platforms._shadowed(
                        text, 'std', 'std', text.index('std::fs::read')), expected)
            text = (outer + 'mod prelude { pub mod std {} } '
                    'fn main() { { use prelude::*; std::fs::read("../b/data/x.txt"); } }'
                    + ('}' if outer else ''))
            self.assertTrue(select_platforms._shadowed(
                text, 'std', 'std', text.index('std::fs::read')))

    def test_conditional_inner_module_keeps_outer_glob_uncertain(self):
        import select_platforms

        for attribute in ('#[cfg(feature = "inline")]', '#[cfg(any())]',
                          '#[cfg_attr(feature = "inline", cfg(any()))]', '#[decorate]'):
            with self.subTest(attribute=attribute):
                text = ('mod prelude { pub mod std {} } fn main() { '
                        + attribute + ' mod prelude {} use prelude::*; '
                        'std::fs::read("../b/data/x.txt"); }')
                self.assertTrue(select_platforms._shadowed(
                    text, 'std', 'std', text.index('std::fs::read')))

    def test_absolute_standard_globs_with_extern_aliases_are_uncertain(self):
        import select_platforms

        for crate in ('alloc', 'core', 'std'):
            for target in ('self', 'redirect', crate):
                with self.subTest(crate=crate, target=target):
                    text = ('extern crate ' + target + ' as ' + crate + '; '
                            'pub mod std {} mod reader { use ::' + crate + '::*; '
                            'fn run() { std::fs::read("../b/data/x.txt"); } }')
                    self.assertTrue(select_platforms._shadowed(
                        text, 'std', 'std', text.index('std::fs::read')))

    def test_more_than_512_globs_share_analysis_between_readers(self):
        import select_platforms

        text = ''.join(f'mod prelude{index} {{}} use prelude{index}::*; '
                       for index in range(520))
        text += ('fn main() { std::fs::read("../b/data/x.txt"); '
                 'std::fs::read("../b/data/y.txt"); }')
        select_platforms._shadow_index(text)
        select_platforms._inline_modules(text)
        misses = select_platforms._inline_glob_supplies_cached.cache_info().misses
        with patch('select_platforms.re.finditer', wraps=select_platforms.re.finditer) as scans:
            for position in (text.index('std::fs::read'), text.rindex('std::fs::read')):
                self.assertFalse(select_platforms._shadowed(text, 'std', 'std', position))
        extern_scans = [call for call in scans.call_args_list
                        if r'\bextern\s+crate' in call.args[0]]
        self.assertLessEqual(len(extern_scans), 1)
        self.assertLessEqual(select_platforms._inline_glob_supplies_cached.cache_info().misses - misses, 520)

    def test_generic_parameters_after_commas_disable_constructor_narrowing(self):
        for parameters in ('T, Path: Make', 'T, U, Path: Make', 'T, r#Path: Make',
                           'PathBuf, Path: Make'):
            with self.subTest(parameters=parameters):
                text = ('use std::path::Path; fn check<' + parameters + '>() { '
                        'std::fs::read(Path::new("../").parent().unwrap().join("fixture")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_shared_inline_glob_reexports_require_linear_work(self):
        import select_platforms

        levels = 12
        text = 'mod a0 {} mod b0 {} '
        for level in range(1, levels + 1):
            for prefix in ('a', 'b'):
                text += (f'mod {prefix}{level} {{ pub use super::a{level - 1}::*; '
                         f'pub use super::b{level - 1}::*; }} ')
        select_platforms._inline_modules(text)
        self.assertTrue(select_platforms._inline_glob_supplies(text, f'a{levels}::*', (), 'std'))

    def test_inline_glob_aliases_keep_reader_bindings_uncertain(self):
        import select_platforms

        for binding in ('use crate::redirect as prelude;',
                        'use crate::{redirect as prelude};',
                        'extern crate redirect as prelude;', 'extern crate prelude;'):
            with self.subTest(binding=binding):
                text = ('mod prelude {} mod redirect { pub mod std {} } fn main() { '
                        + binding + ' use prelude::*; std::fs::read("../b/data/x.txt"); }')
                self.assertTrue(select_platforms._shadowed(
                    text, 'std', 'std', text.index('std::fs::read')))

    def test_inline_glob_item_attributes_keep_reader_bindings_uncertain(self):
        import select_platforms

        for body in ('#[decorate] pub struct Item;', '#[allow(unused)] pub struct Item;',
                     '#[cfg_attr(feature = "generate", decorate)] pub struct Item;'):
            with self.subTest(body=body):
                text = ('mod prelude { ' + body + ' } use prelude::*; '
                        'fn main() { std::fs::read("../b/data/x.txt"); }')
                self.assertTrue(select_platforms._shadowed(
                    text, 'std', 'std', text.index('std::fs::read')))

    def test_long_inline_glob_chain_keeps_reader_bindings_uncertain(self):
        import select_platforms

        text = 'mod a0 {} ' + ''.join(
            f'mod a{level} {{ pub use super::a{level - 1}::*; }} ' for level in range(1, 1100))
        text += 'use a1099::*; fn main() { std::fs::read("../b/data/x.txt"); }'
        self.assertTrue(select_platforms._shadowed(
            text, 'std', 'std', text.index('std::fs::read')))

    def test_many_readers_share_inline_glob_analysis(self):
        import select_platforms

        reader = 'std::fs::read("../b/data/x.txt"); '
        text = ('mod prelude {} use prelude::*; fn main() { '
                + reader * 600 + '}')
        with patch('select_platforms._inline_modules', wraps=select_platforms._inline_modules) as modules:
            for offset in range(600):
                self.assertFalse(select_platforms._shadowed(
                    text, 'std', 'std', text.index('std::fs::read') + offset * len(reader)))
        self.assertLessEqual(modules.call_count, 4)

    def test_inline_module_attributes_keep_generated_glob_exports_uncertain(self):
        import select_platforms

        for attribute, expected in (
                ('decorate', True), ('vendor::decorate', True), ('derive(Generate)', True),
                ('cfg::decorate', True), ('rustfmt', True),
                ('cfg(feature = "inline")', True), ('cfg_attr(feature = "inline", allow(unused))', True),
                ('cfg_attr(feature = "inline", decorate)', True),
                ('doc = "prelude"', False), ('allow(unused)', False), ('warn(unused)', False),
                ('deny(unused)', False), ('forbid(unused)', False), ('expect(unused)', False),
                ('path = "prelude.rs"', False), ('rustfmt::skip', False),
                ('clippy::has_significant_drop', False)):
            with self.subTest(attribute=attribute):
                text = ('#[' + attribute + '] mod prelude {} use prelude::*; '
                        'fn main() { std::fs::read("../b/data/x.txt"); }')
                self.assertEqual(select_platforms._shadowed(
                    text, 'std', 'std', text.index('std::fs::read')), expected)

    def test_disabled_use_declarations_preserve_standard_reader_narrowing(self):
        for declaration in ('#[cfg(any())] use local as std;',
                            '#[cfg(any())] use local::*;'):
            with self.subTest(declaration=declaration):
                text = (declaration + ' fn main() { std::fs::read(::std::path::Path::new("../")'
                        '.parent().unwrap().join("fixture")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['a/fixture'])

    def test_parent_and_join_constructor_checks_inspect_linear_characters(self):
        import select_platforms

        inspected = 0
        count = 4000
        text = ('use ::std::path::Path as DiskPath; fn main() { '
                + '::std::fs::read(DiskPath::new("../").parent().unwrap().join("fixture")); ' * count
                + '}')

        original = select_platforms._block_scopes

        def scopes(code, position):
            nonlocal inspected
            inspected += position
            if inspected > 20 * len(text):
                raise AssertionError('Constructor checks exceeded the character budget')
            return original(code, position)

        with patch('select_platforms._block_scopes', side_effect=scopes):
            self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                             ['a/fixture'] * count)
        self.assertLessEqual(inspected, 20 * len(text))

    def test_parent_chain_prefix_checks_inspect_linear_characters(self):
        import select_platforms

        count = 4000
        original = select_platforms.re.search

        def search(pattern, string, flags=0):
            nonlocal inspected
            inspected += len(string)
            if inspected > 100 * len(text):
                raise AssertionError('Prefix checks exceeded the character budget')
            return original(pattern, string, flags)

        for receiver, expected in (('Path::new("../")', 'a/fixture'),
                                   ('PathBuf::new().join("../")', '.'),
                                   ('Path::new("seed").join("child").join("../")', '.')):
            with self.subTest(receiver=receiver):
                inspected = 0
                text = ('use std::path::{Path, PathBuf}; fn main() { '
                        + ('std::fs::read(' + receiver
                           + '.parent().unwrap().join("fixture")); ') * count + '}')
                with patch('select_platforms.re.search', side_effect=search):
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                     [expected] * count)
                self.assertLessEqual(inspected, 100 * len(text))

    def test_local_glob_join_checks_inspect_linear_characters(self):
        import select_platforms

        count = 1600
        text = ('mod tests { use super::*; fn run() { '
                + 'std::fs::read(Path::new("../").join("b/file")); ' * count + '} }')
        inspected = 0
        original = select_platforms.re.search

        def search(pattern, string, flags=0):
            nonlocal inspected
            inspected += len(string)
            if inspected > 100 * len(text):
                raise AssertionError('Local glob checks exceeded the character budget')
            return original(pattern, string, flags)

        with patch('select_platforms.re.search', side_effect=search):
            self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                             ['b/file'] * count)
        self.assertLessEqual(inspected, 100 * len(text))

    def test_only_enclosing_includes_disable_constructor_narrowing(self):
        call = ('std::fs::read(Path::new("../").parent().unwrap().join("fixture"));')
        for source, expected in (
                ('mod other { include!("paths.rs"); } fn main() { ' + call + ' }', ['a/fixture']),
                ('fn other() { include!("paths.rs"); } fn main() { ' + call + ' }', ['a/fixture']),
                ('fn main() { { include!("paths.rs"); } ' + call + ' }', ['a/fixture']),
                ('include!("paths.rs"); fn main() { ' + call + ' }', ['.']),
                ('fn main() { include!("paths.rs"); ' + call + ' }', ['.']),
                ('fn main() { { include!("paths.rs"); ' + call + ' } }', ['.']),
                ('mod reader { use std::path::Path; include!("paths.rs"); fn run() { '
                 + call + ' } }', ['.'])):
            with self.subTest(source=source):
                text = 'use std::path::Path; ' + source
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)

    def test_enclosing_includes_disable_bare_std_constructor_narrowing(self):
        for constructor in ('std::path::Path::new', 'std::path::PathBuf::from'):
            for include in ('include!("paths.rs");', '{ include!("paths.rs"); }'):
                with self.subTest(constructor=constructor, include=include):
                    text = ('fn main() { ' + include + ' ::std::fs::read('
                            + constructor + '("../").join("b/data/x.txt")'
                            '.ancestors().next().unwrap()); }')
                    expected = ['.'] if include.startswith('include') else ['b/data/x.txt']
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                     expected)

    def test_helper_path_conversions_require_a_standard_path_parameter_type(self):
        for declaration, expected in (
                ('path: impl Redirect', ['.']), ('path: T', ['.']),
                ('path: PathBuf', ['b']), ('path: &Path', ['b']), ('path: &PathBuf', ['b']),
                ('path: std::path::PathBuf', ['b']), ('path: &std::path::Path', ['b']),
                ('path: &std::path::PathBuf', ['b']), ('path: impl AsRef<Path>', ['b']),
                ('path: impl std::convert::AsRef<std::path::Path>', ['b'])):
            for method in ('clone', 'to_owned', 'as_os_str', 'as_path', 'as_ref', 'to_path_buf'):
                for alias in (False, True):
                    with self.subTest(declaration=declaration, method=method, alias=alias):
                        argument = 'path.' + method + '()'
                        body = ('let alias = ' + argument + '; std::fs::read(alias);' if alias
                                else 'std::fs::read(' + argument + ');')
                        text = ('fn load(' + declaration + ') { ' + body + ' } '
                                'fn main() { let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))'
                                '.join("../"); load(root.join("b")); }')
                        self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)
                        text = text.replace('path.' + method + '()', 'path.join("data").' + method + '()')
                        self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)

    def test_direct_parent_and_join_reads_accept_borrows_and_groups(self):
        path = 'std::path::Path::new("../").join("b").parent().unwrap().join("b/data/x.txt")'
        for prefix, suffix in (('&', ''), ('&mut ', ''), ('(', ')'), ('&mut ((', '))'),
                               ('(&(', '))')):
            with self.subTest(prefix=prefix, suffix=suffix):
                text = 'fn main() { std::fs::read(' + prefix + path + suffix + '); }'
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt'])

    def test_helper_path_parameter_reference_lifetimes(self):
        for reference in ('&', '&mut ', "&'_ ", "&'_ mut "):
            with self.subTest(reference=reference):
                borrow = '&mut ' if 'mut' in reference else '&'
                text = ('use std::path::Path; fn load(path: ' + reference + 'Path) { '
                        'std::fs::read(path.to_path_buf()); } fn main() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'load(' + borrow + 'root.join("b/data/x.txt")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt'])

    def test_mutable_helper_path_writes_keep_the_wider_read(self):
        for reference in ('&mut ', "&'_ mut "):
            for write in ('*path = other;', 'path = &mut other;', 'path.push("data");',
                          'path.pop();', 'path.set_file_name("x.txt");',
                          'path.set_extension("txt");', 'path.clear();'):
                with self.subTest(reference=reference, write=write):
                    text = ('fn load(path: ' + reference + 'PathBuf, other: PathBuf) { '
                            + write + ' std::fs::read(path); } fn main() { '
                            'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                            'load(&mut root.join("b/data/x.txt"), other); }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_converted_function_tail_before_a_qualified_statement_checks_callers(self):
        path = ('std::path::Path::new("../").join("b/data/x.txt")'
                '.to_string_lossy().into_owned()')
        for tail in (path, '{ ' + path + ' }'):
            for body, expected in (
                    ('std::fs::read(path());', ['b/data/x.txt']),
                    ('std::fs::read(path().replace("/b/", "/c/"));', ['.'])):
                with self.subTest(tail=tail, body=body):
                    text = ('fn main() { fn path() -> String { ' + tail + ' } '
                            '<String as Default>::default(); ' + body + ' }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                     expected)

    def test_converted_path_before_a_qualified_path_is_not_a_query(self):
        text = ('macro_rules! tokens { ($($token:tt)*) => {}; } '
                'fn main() { tokens! { std::path::Path::new("../").join("b/data/x.txt")'
                '.to_string_lossy().into_owned() <String as Default>::default() } }')
        self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_converted_function_tail_with_long_declaration_spacing(self):
        for spacing in (' ' * 128, ' /* ' + 'comment ' * 32 + ' */ ',
                        ' // ' + 'comment ' * 32 + '\n '):
            with self.subTest(spacing=spacing):
                text = ('fn' + spacing + 'path() -> String { std::path::Path::new("../")'
                        '.join("b/data/x.txt").to_string_lossy().into_owned() } '
                        'fn main() { std::fs::read(path()); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt'])

    def test_converted_path_comparisons_are_queries(self):
        path = 'std::path::Path::new("../").join("b/data/x.txt").to_str().unwrap()'
        for query in (' == expected', ' != expected', ' < expected', ' > expected',
                      ' <= expected', ' >= expected', '.eq(expected)', '.ne(expected)'):
            with self.subTest(query=query):
                text = ('fn main() { assert!(' + path + query + '); '
                        'std::fs::read(std::path::Path::new("../").join("b/data/x.txt")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt', 'b/data/x.txt'])

    def test_converted_path_comparison_lookahead_inspects_linear_characters(self):
        import rust_parser

        inspected = 0

        original = rust_parser.Parser

        class CountedParser:
            def __init__(self, language):
                self.parser = original(language)

            def parse(self, source):
                nonlocal inspected
                inspected += len(source)
                return self.parser.parse(source)

        count = 1000
        text = ('fn main() { ' + 'std::path::Path::new("../").join("b/data/x.txt")'
                '.to_str().unwrap() < limit; ' * count + ' }')
        rust_parser._unit.cache_clear()
        with patch('rust_parser.Parser', CountedParser):
            self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                             ['b/data/x.txt'] * count)
        self.assertGreater(inspected, 0)
        self.assertLessEqual(inspected, 20 * len(text))

    def test_converted_function_tails_index_calls_once_per_file(self):
        import select_platforms

        class CountedSource(str):
            sliced = 0

            def __getitem__(self, key):
                result = super().__getitem__(key)
                if isinstance(key, slice):
                    self.sliced += len(result)
                return result

        counts = []
        for count in (1, 320):
            text = ' '.join(
                'fn path' + str(index) + '() -> String { std::path::Path::new("../")'
                '.join("b/data/x.txt").to_string_lossy().into_owned() }'
                for index in range(count))
            text += ' fn main() { ' + ' '.join(
                'std::fs::read(path' + str(index) + '());' for index in range(count)) + ' }'
            select_platforms._filesystem_argument_index.cache_clear()
            select_platforms._function_result_use_index.cache_clear()
            with patch('select_platforms.call_arguments', wraps=select_platforms.call_arguments) as calls:
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt'] * count)
                counts.append(calls.call_count)
        self.assertLessEqual(counts[1], counts[0])

        text = ('fn path() -> String { std::path::Path::new("../")'
                '.join("b/data/x.txt").to_string_lossy().into_owned() } '
                'fn main() { ' + 'let unrelated = value; ' * 4000 + 'std::fs::read(path()); }')
        code = CountedSource(blank_literals(text))
        select_platforms._function_result_use_index.cache_clear()
        select_platforms._function_result_use_index(code, text)
        self.assertLessEqual(code.sliced, 20 * len(code))

    def test_converted_function_tail_preserves_the_read_path(self):
        for following in ('', 'fn main() {}'):
            with self.subTest(following=following):
                text = ('fn path() -> String { std::path::Path::new("../")'
                        '.join("b/data/x.txt").to_string_lossy().into_owned() } ' + following)
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt'])
                workspace, sources = self.two_members(
                    'a/build.rs', text, {'a': ['b/data']}, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [])

    def test_converted_function_tail_checks_callers_before_narrowing(self):
        for body, expected in (
                ('std::fs::read(path());', ['b/data/x.txt']),
                ('std::fs::read_to_string(path());', ['b/data/x.txt']),
                ('std::fs::read_dir(path());', ['b/data/x.txt']),
                ('std::fs::metadata(path());', ['b/data/x.txt']),
                ('std::fs::symlink_metadata(path());', ['b/data/x.txt']),
                ('std::fs::File::open(path());', ['b/data/x.txt']),
                ('use std::fs::File; File::open(path());', ['b/data/x.txt']),
                ('holder . path();', ['.']),
                ('std::fs::read(path().replace("/b/", "/c/"));', ['.']),
                ('let file = path(); std::fs::read(file);', ['b/data/x.txt']),
                ('let file = path(); std::fs::read(&file); std::fs::metadata(file);', ['b/data/x.txt']),
                ('let file = path(); std::fs::read(file.replace("/b/", "/c/"));', ['.']),
                ('let file = path(); std::fs::read(file); consume(file);', ['.']),
                ('let file = path(); std::fs::read(format!("{file}"));', ['.']),
                ('std::fs::read(path()); consume(path());', ['.']),
                ('std::fs::read(path() + "/other");', ['.']),
                ('std::fs::read(format!("{}", path()));', ['.']),
                ('consume(path());', ['.'])):
            with self.subTest(body=body):
                text = ('fn path() -> String { std::path::Path::new("../")'
                        '.join("b/data/x.txt").to_string_lossy().into_owned() } '
                        'fn main() { ' + body + ' }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 expected)

    def test_converted_function_tail_checks_all_function_references(self):
        for reference in ('path', 'crate::path', 'self::path', 'super::path', 'holder . path', 'r#path'):
            for body, expected in (
                    ('std::fs::read(' + reference + '());', ['b/data/x.txt']),
                    ('let file = ' + reference + '(); std::fs::read(file);', ['b/data/x.txt']),
                    ('std::fs::read(' + reference + '().replace("b/data", "c/data"));', ['.']),
                    ('let f = ' + reference + '; std::fs::read(f());', ['.']),
                    ('let f = ' + reference + '.clone(); std::fs::read(f());', ['.']),
                    ('let f = ' + reference + '.clone(); '
                     'std::fs::read(f().replace("b/data", "c/data"));', ['.']),
                    ('let f = ' + reference + '.to_owned(); '
                     'std::fs::read(f().replace("b/data", "c/data"));', ['.']),
                    ('let f = ' + reference + '::<T>; std::fs::read(f());', ['.']),
                    (reference + '();', ['.'])):
                with self.subTest(body=body):
                    text = ('fn path() -> String { std::path::Path::new("../")'
                            '.join("b/data/x.txt").to_string_lossy().into_owned() } '
                            'fn main() { ' + body + ' }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                     expected)

    def test_converted_function_tail_requires_a_standard_file_binding(self):
        for declaration, expected in (
                ('', ['.']),
                ('use std::fs::File;', ['b/data/x.txt']),
                ('use std::fs::*;', ['b/data/x.txt']),
                ('use ::std::fs::File;', ['b/data/x.txt']),
                ('use custom::File;', ['.']),
                ('mod unrelated { use std::fs::File; }', ['.']),
                *((item + ' File {}', ['.']) for item in ('struct', 'enum', 'trait', 'union', 'mod')),
                ('type File = Redirect;', ['.']),
                ('use std::fs::*; struct File {}', ['.']),
                ('use std::fs::*; use custom::File;', ['.']),
                ('use std::fs::File; fn other() { use custom::File; }', ['b/data/x.txt']),
                ('use std::fs::File; fn other() { struct File {} }', ['b/data/x.txt'])):
            with self.subTest(declaration=declaration):
                text = ('fn path() -> String { std::path::Path::new("../")'
                        '.join("b/data/x.txt").to_string_lossy().into_owned() } '
                        + declaration + ' fn main() { File::open(path()); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 expected)

    def test_owned_path_conversion_checks_chains_on_derived_aliases(self):
        for conversion in ('into_os_string', 'into_boxed_path'):
            for chain in ('to_string_lossy().replace("b/data", "c/data")',
                          'to_str().unwrap().replace("b/data", "c/data")',
                          'display().to_string().replace("b/data", "c/data")',
                          'join("child").to_string_lossy().replace("b/data", "c/data")'):
                with self.subTest(conversion=conversion, chain=chain):
                    text = ('fn load(path: std::path::PathBuf) { let raw = path.' + conversion + '(); '
                            'let target = raw.' + chain + '; std::fs::read(target); } '
                            'fn main() { let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))'
                            '.join("../"); load(root.join("b/data/x.txt")); }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_helper_converted_path_queries_preserve_narrow_reads(self):
        for query in ('exists()', 'try_exists()', 'is_dir()', 'is_file()', 'is_absolute()',
                      'is_relative()', 'has_root()', 'starts_with("prefix")', 'ends_with("suffix")',
                      'file_name()', 'file_stem()', 'extension()', 'display()', 'to_str()',
                      'to_string_lossy()', 'metadata()', 'symlink_metadata()'):
            used = ['b/data/x.txt'] if query in ('display()', 'to_str()', 'to_string_lossy()') else ['.']
            for expression, expected in (
                    ('path.as_path().' + query + ';', ['b/data/x.txt']),
                    ('let result = path.as_path().' + query + ';', used),
                    ('std::fs::read(path.as_path().' + query + ');', ['.'])):
                with self.subTest(expression=expression):
                    text = ('fn load(path: std::path::PathBuf) { ' + expression + ' std::fs::read(path); } '
                            'fn main() { let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))'
                            '.join("../"); load(root.join("b/data/x.txt")); }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                     expected)

    def test_owned_path_conversion_checks_methods_after_literal_joins(self):
        for chain, expected in (
                ('', ['b/data']),
                ('.clone()', ['b/data']),
                ('.to_string_lossy().replace("/b/", "/c/")', ['.']),
                ('.with_file_name("other.txt")', ['.']),
                ('.parent().unwrap()', ['.']),
                ('.custom_path()', ['.']),
                ('.join("nested").with_extension("bin")', ['.'])):
            with self.subTest(chain=chain):
                text = ('fn load(path: std::path::PathBuf) { '
                        'let alias = path.into_boxed_path().join("x.txt")' + chain
                        + '; std::fs::read(alias); } '
                        'fn main() { let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))'
                        '.join("../"); load(root.join("b/data")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 expected)

    def test_owned_path_conversions_require_a_standard_path_parameter(self):
        for parameter, expected in (('std::path::PathBuf', ['b/data/x.txt']), ('T', ['.'])):
            for method in ('into_os_string', 'into_boxed_path'):
                for alias in (False, True):
                    with self.subTest(parameter=parameter, method=method, alias=alias):
                        argument = 'path.' + method + '()'
                        body = ('let alias = ' + argument + '; std::fs::read(alias);' if alias
                                else 'std::fs::read(' + argument + ');')
                        text = ('fn load(path: ' + parameter + ') { ' + body + ' } '
                                'fn main() { let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))'
                                '.join("../"); load(root.join("b/data/x.txt")); }')
                        self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                         expected)

    def test_owned_path_conversion_chains_keep_wider_reads_after_path_changes(self):
        for method in ('into_os_string', 'into_boxed_path'):
            for chain in ('.join("/c/data/x.txt")', '.join(target)', '.parent().unwrap()',
                          '.with_file_name("other.txt")', '.with_extension("bin")',
                          '.custom_path()', '.clone().custom_path()'):
                with self.subTest(method=method, chain=chain):
                    text = ('fn load(path: std::path::PathBuf) { let alias = path.' + method + '()'
                            + chain + '; std::fs::read(alias); } '
                            'fn main() { let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))'
                            '.join("../"); load(root.join("b/data/x.txt")); }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_imported_joined_reads_index_macro_arguments_once_per_file(self):
        import select_platforms
        counts = []
        for count in (1, 800):
            text = ('use std::fs::read; fn main() { '
                    'let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                    + 'read(root.join("b/data/x.txt")); ' * count + '}')
            select_platforms._let_shadowed.cache_clear()
            select_platforms._shadowing_macro_spans.cache_clear()
            select_platforms._filesystem_argument_index.cache_clear()
            with patch('select_platforms.call_arguments', wraps=select_platforms.call_arguments) as calls:
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt'] * count)
                counts.append(calls.call_count)
        self.assertLessEqual(counts[1], counts[0])

    def test_direct_joined_reads_index_call_arguments_once_per_file(self):
        import select_platforms
        counts = []
        for count in (1, 300):
            text = ('fn main() { '
                    + 'std::fs::read(std::path::Path::new("../").join("b/x")); ' * count + '}')
            select_platforms._filesystem_argument_index.cache_clear()
            with patch('select_platforms.call_arguments', wraps=select_platforms.call_arguments) as calls:
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/x'] * count)
                counts.append(calls.call_count)
        self.assertLessEqual(counts[1], counts[0])

    def test_helper_format_captures_preserve_the_parent_read(self):
        for body in (
                'std::fs::read(format!("{path:?}.txt")).ok();',
                'let label = path.display(); std::fs::read(format!("{label}.txt")).ok();',
                'let label = path.display(); let file = format!("{label}.txt"); std::fs::read(file).ok();',
                'let label = path.display(); consume(format_args!("{label}.txt"));',
                'let label = path.display(); let mut file = String::new(); '
                'write!(file, "{label}.txt").unwrap(); std::fs::read(file).ok();'):
            with self.subTest(body=body):
                text = ('fn load(path: PathBuf) { ' + body + ' } fn main() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'load(root.join("b/data")); }')
                self.assertIn('.', relative_paths('a/build.rs', text, 'a', cwd_relative=True))
                workspace, sources = self.two_members(
                    'a/build.rs', text, {'a': ['b/data']}, kind='custom-build')
                self.assertIn(('a/build.rs', '.', 'a'), workspace.undeclared_reads(sources))

    def test_qualified_reader_reexports_follow_scoped_alias_chains(self):
        for prefix, opening, closing in (
                ('self::', '', ''), ('crate::', '', ''),
                ('super::', 'mod child { ', ' }'),
                ('self::', 'mod child { ', ' }')):
            with self.subTest(prefix=prefix, opening=opening):
                reader = ('mod files { pub fn inspect(p: &str) -> usize { '
                          'std::fs::read_dir(p).unwrap().count() } } ')
                imported = 'use crate::files::inspect as imported; '
                text = reader + (imported + opening if prefix == 'super::' else opening + imported)
                text += ('use ' + prefix + 'imported as renamed; use self::renamed as classify; '
                         'fn main() { for (p, label) in [("../", "root")] { '
                         'assert_eq!(classify(p), 1); } }' + closing)
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_qualified_reader_reexports_resolve_in_the_declaring_module(self):
        for imports in (
                'pub use crate::files::inspect;',
                'use crate::files as source; pub use self::source::inspect;',
                'use super::files::inspect as imported; pub use self::imported as inspect;'):
            with self.subTest(imports=imports):
                text = ('mod files { pub fn inspect(p: &str) -> usize { '
                        'std::fs::read_dir(p).unwrap().count() } } '
                        'mod reexports { ' + imports + ' } '
                        'mod caller { use crate::reexports::inspect as classify; '
                        'fn run() { for (p, label) in [("../", "root")] { '
                        'assert_eq!(classify(p), 1); } } }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_out_of_line_reader_reexports_keep_terminal_name_fallback(self):
        for imported in ('reexports::inspect', 'crate::reexports::inspect', 'self::reexports::inspect'):
            with self.subTest(imported=imported):
                text = ('mod reexports; fn inspect(p: &str) -> usize { '
                        'std::fs::read_dir(p).unwrap().count() } use ' + imported + ' as classify; '
                        'fn main() { for (p, label) in [("../", "root")] { '
                        'assert_eq!(classify(p), 1); } }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_conditional_reader_import_attributes_preserve_the_prefix_boundary(self):
        for attribute in ('#[doc = stringify!({})]', '#[doc = stringify!(;)]',
                          '#[doc = stringify!([{};])]'):
            with self.subTest(attribute=attribute):
                text = ('use replacement::fs; fn main() { #[cfg(unix)] ' + attribute
                        + ' use std::fs; fs::read(Path::new("../").join("b/data")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_helper_formatted_values_follow_the_visible_binding(self):
        for body, expected in (
                ('let file = format!("{path}"); drop(file); let file = path; '
                 'std::fs::read(file);', ['b/data']),
                ('let file = format!("{path}"); { let file = path; '
                 'std::fs::read(file); }', ['b/data']),
                ('let file = format!("{path}"); { let file = path; } '
                 'std::fs::read(file);', ['.']),
                ('let file = format!("{path}"); std::fs::read(file); '
                 'let file = path;', ['.'])):
            with self.subTest(body=body):
                text = ('fn load(path: PathBuf) { ' + body + ' } fn main() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'load(root.join("b/data")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)

    def test_helper_explicit_format_arguments_override_implicit_captures(self):
        for expression, expected in (('"local.txt"', ['b/data']), ('path.display()', ['.'])):
            for macro in ('format', 'format_args', 'std::write'):
                with self.subTest(expression=expression, macro=macro):
                    formatted = macro + '!("{label}", label = ' + expression + ')'
                    read = 'std::fs::read(' + formatted + '); '
                    if macro == 'std::write':
                        read = ('let mut file = String::new(); '
                                'std::write!(file, "{label}", label = ' + expression + ').unwrap(); '
                                'std::fs::read(file); ')
                    text = ('fn load(path: PathBuf) { let label = path.display(); '
                            + read + '} fn main() { '
                            'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                            'load(root.join("b/data")); }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)

    def test_reader_alias_chains_end_at_standard_filesystem_readers(self):
        for prefix in ('std::fs::', '::std::fs::'):
            for reader in ('read', 'read_to_string', 'read_dir', 'metadata', 'canonicalize', 'File::open'):
                with self.subTest(prefix=prefix, reader=reader):
                    text = ('use ' + prefix + reader + ' as imported; '
                            'use self::imported as classify; fn main() { '
                            'for (p, label) in [("../", "root")] { assert_eq!(classify(p), 1); } }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])
        for imports in ('use std::fs as files; use files::read_dir as imported;',
                        'use std::fs::File as Input; use Input::open as imported;'):
            with self.subTest(imports=imports):
                text = (imports + ' use self::imported as classify; fn main() { '
                        'for (p, label) in [("../", "root")] { assert_eq!(classify(p), 1); } }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_reader_alias_chains_follow_every_target_at_the_selected_scope(self):
        for reading, other in (('a_files::inspect', 'z_labels::inspect'),
                               ('z_files::inspect', 'a_labels::inspect')):
            with self.subTest(reading=reading):
                text = ('mod ' + reading.split('::')[0] + ' { pub fn inspect(p: &str) -> usize { '
                        'std::fs::read_dir(p).unwrap().count() } } '
                        'mod ' + other.split('::')[0] + ' { pub fn inspect(p: &str) -> usize { 1 } } '
                        '#[cfg(unix)] use crate::' + reading + ' as imported; '
                        '#[cfg(windows)] use crate::' + other + ' as imported; '
                        'use self::imported as classify; fn main() { '
                        'for (p, label) in [("../", "root")] { assert_eq!(classify(p), 1); } }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_helper_format_writers_resolve_mutably_borrowed_locals(self):
        for destination in ('&mut file', '&mut *file', 'file.by_ref()'):
            with self.subTest(destination=destination):
                text = ('fn load(path: PathBuf) { let label = path.display(); '
                        'let mut file = String::new(); write!(' + destination + ', "{label}.txt").unwrap(); '
                        'std::fs::read(file).ok(); } fn main() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'load(root.join("b/data")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_helper_format_captures_include_assignments_after_the_binding(self):
        for assignment in ('label = path.display().to_string();',
                           'if flag { label = path.display().to_string(); }',
                           'label = format!("{path}");'):
            with self.subTest(assignment=assignment):
                text = ('fn load(path: PathBuf) { let mut label = String::new(); ' + assignment
                        + ' std::fs::read(format!("{label}.txt")).ok(); } fn main() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'load(root.join("b/data")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])
        for body, expected in (
                ('loop { std::fs::read(format!("{label}.txt")).ok(); '
                 'label = path.display().to_string(); }', ['.']),
                ('let mut scan = || { std::fs::read(format!("{label}.txt")).ok(); '
                 'label = path.display().to_string(); }; scan(); scan();', ['.']),
                ('std::fs::read(format!("{label}.txt")).ok(); '
                 'label = path.display().to_string();', ['b/data']),
                ('label = path.display().to_string(); let label = "local"; '
                 'std::fs::read(format!("{label}.txt")).ok();', ['b/data'])):
            with self.subTest(body=body):
                text = ('fn load(path: PathBuf) { let mut label = String::new(); ' + body
                        + ' } fn main() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'load(root.join("b/data")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)

    def test_format_captures_resolve_local_path_shadowing(self):
        for body, expected in (
                ('let path = "local.txt"; std::fs::read(format!("{path}"));', ['b/data']),
                ('let path = "local.txt"; { std::fs::read(format!("{path}")); }', ['b/data']),
                ('{ let path = "local.txt"; } std::fs::read(format!("{path}"));', ['.']),
                ('std::fs::read(format!("{path}")); let path = "local.txt";', ['.']),
                ('let path = path.display(); std::fs::read(format!("{path}"));', ['.']),
                ('let label = path.display(); let label = "local.txt"; '
                 'std::fs::read(format!("{label}"));', ['b/data'])):
            with self.subTest(body=body):
                text = ('fn load(path: PathBuf) { ' + body + ' } fn main() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'load(root.join("b/data")); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)

    def test_shadow_index_bounds_source_slices_for_unrelated_methods(self):
        import select_platforms

        class CountedSource(str):
            sliced = 0

            def __getitem__(self, key):
                result = super().__getitem__(key)
                if isinstance(key, slice):
                    self.sliced += len(result)
                return result

        code = CountedSource('use std::fs::read; struct Reader; impl Reader { '
                             + ''.join('fn method_' + str(index) + '() {} ' for index in range(4000))
                             + '} fn main() { read(path); }')
        select_platforms._shadow_index.cache_clear()
        select_platforms._shadow_index(code)
        self.assertLessEqual(code.sliced, 20 * len(code))

    def test_reader_parameter_shadow_checks_bound_scope_scan_characters(self):
        import re
        import select_platforms

        code = ('use std::fs::read; '
                + ''.join('fn other_' + str(index) + '(read: Reader) {} ' for index in range(800))
                + 'fn main() { ' + 'read(root.join("b/seed")); ' * 40 + '}')
        inspected = 0
        original = select_platforms._block_scopes

        def scopes(source, position):
            nonlocal inspected
            inspected += position
            self.assertLessEqual(inspected, 100 * len(code))
            return original(source, position)

        select_platforms._shadow_index.cache_clear()
        with patch('select_platforms._block_scopes', side_effect=scopes):
            for call in re.finditer(r'read\(root', code):
                self.assertFalse(select_platforms._let_shadowed(code, 'read', call.start()))

    def test_reader_binding_spans_are_indexed_once_per_source(self):
        import re
        import select_platforms

        code = ('use std::fs::read; fn main() { '
                + 'let other = (); ' * 200
                + 'for other in items {} ' * 100
                + 'read(path); ' * 40 + '}')
        inspected = 0
        original = re.finditer

        def finditer(pattern, source, *args, **kwargs):
            nonlocal inspected
            if pattern.startswith((r'\bfor\s+', r'\blet\s+')):
                inspected += len(source)
            return original(pattern, source, *args, **kwargs)

        select_platforms._let_shadowed.cache_clear()
        with patch('select_platforms.re.finditer', side_effect=finditer):
            for call in original(r'read\(path', code):
                self.assertFalse(select_platforms._let_shadowed(code, 'read', call.start()))
        self.assertLessEqual(inspected, 3 * len(code))

    def test_reader_shadow_checks_use_the_scope_index(self):
        import select_platforms

        code = ('use std::fs::read; fn helper(read: Reader) { read(inner); } fn main() { '
                + '{ let other = (); } ' * 50 + 'read(path); }')
        select_platforms._let_shadowed.cache_clear()
        with patch('select_platforms._block_scopes', side_effect=AssertionError('unindexed scope walk')):
            self.assertTrue(select_platforms._let_shadowed(code, 'read', code.index('read(inner')))
            self.assertFalse(select_platforms._let_shadowed(code, 'read', code.index('read(path')))

    def test_for_reader_binding_covers_control_expression_iterator_body(self):
        import select_platforms

        for iterator in ('if flag { [callback] } else { [callback] }',
                         'if flag { [callback] } else if other { [callback] } else { [callback] }',
                         'match flag { true => [callback], false => [callback] }',
                         '(if flag { [callback] } else { [callback] }).into_iter()',
                         'if flag { [callback] } else { [callback] }.into_iter()'):
            with self.subTest(iterator=iterator):
                text = ('use std::fs::read; fn main() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'for read in ' + iterator + ' { read(root.join("b/data")); } read(after); }')
                self.assertTrue(select_platforms._let_shadowed(text, 'read', text.index('read(root')))
                self.assertFalse(select_platforms._let_shadowed(text, 'read', text.index('read(after')))
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

        text = ('use std::fs::read; fn main() { for read in '
                'if if flag { true } else { false } { [callback] } else { [callback] } '
                '{ read(path); } }')
        self.assertTrue(select_platforms._let_shadowed(text, 'read', text.index('read(path)')))

    def test_token_only_macros_do_not_declare_local_reader_functions(self):
        import select_platforms

        for macro in ('stringify', 'std::stringify', '::std::stringify'):
            with self.subTest(macro=macro):
                text = ('use std::fs::read; fn main() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        + macro + '!(fn read() {}); read(root.join("b/seed")); }')
                self.assertFalse(select_platforms._local_function_binds(text, 'read', text.index('read(root')))
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['b/seed'])

    def test_unresolved_qualified_reader_alias_does_not_use_a_local_namesake(self):
        import select_platforms
        for imported in ('labels::inspect', 'crate::labels::inspect', 'self::labels::inspect'):
            with self.subTest(imported=imported):
                text = ('mod labels {} fn inspect(p: &str) -> usize { '
                        'std::fs::read_dir(p).unwrap().count() } use ' + imported + ' as classify; '
                        'fn main() { for (p, label) in [("../", "root")] { '
                        'assert_eq!(classify(p), 1); } }')
                readers, _ = select_platforms._file_readers(blank_literals(text))
                self.assertIn('inspect', readers)
                self.assertNotIn('classify', readers)
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), [])

    def test_sibling_standard_imports_use_a_linear_number_of_declaration_parses(self):
        import select_platforms
        counts = []
        for count in (100, 400):
            with self.subTest(functions=count):
                text = ''.join('#[test] fn test_' + str(index) + '() { use std::path::Path; }\n'
                               for index in range(count))
                text += 'fn main() { let up = "../".repeat(1); assert_eq!(up.len(), 3); }'
                select_platforms._file_readers.cache_clear()
                with patch('select_platforms._use_bindings', wraps=select_platforms._use_bindings) as bindings:
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), [])
                    self.assertGreaterEqual(bindings.call_count, count)
                    self.assertLessEqual(bindings.call_count, 20 * count)
                    counts.append(bindings.call_count)
        self.assertLessEqual(counts[1], 5 * counts[0])

    def test_standard_library_imports_share_shadow_checks_within_a_scope(self):
        import select_platforms
        text = ''.join('use std::path::Path as Path' + str(index) + ';\n' for index in range(600))
        text += 'fn main() { let up = "../".repeat(1); assert_eq!(up.len(), 3); }'
        select_platforms._file_readers.cache_clear()
        with patch('select_platforms._shadowed', wraps=select_platforms._shadowed) as shadowed:
            self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), [])
            shadowed.assert_called()
            self.assertLessEqual(shadowed.call_count, 2)

    def test_sibling_module_aliases_use_a_linear_number_of_scope_lookups(self):
        import select_platforms
        count = 400
        text = ''.join('mod sibling' + str(index) + ' { use crate::support as helpers; '
                       'use helpers::Thing; }\n' for index in range(count))
        select_platforms._file_readers.cache_clear()
        with patch('select_platforms._block_scopes', wraps=select_platforms._block_scopes) as scopes:
            self.assertEqual(select_platforms._file_readers(text), (frozenset(), ()))
            self.assertLessEqual(scopes.call_count, 4 * count)

    def test_local_reader_uses_the_latest_active_let_binding(self):
        import select_platforms
        for body, expected in (
                ('let read = std::str::from_utf8; let read = std::fs::read;', ['b/data']),
                ('let read = std::str::from_utf8; { let read = std::fs::read;', ['b/data']),
                ('let read = std::fs::read; let read = std::str::from_utf8;', ['.']),
                ('let read = std::str::from_utf8; { let read = std::fs::read; }', ['.'])):
            with self.subTest(body=body):
                text = ('use std::fs::read; fn main() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        + body + ' read(root.join("b/data")).ok(); '
                        + ('} ' if body.count('{') > body.count('}') else '') + '}')
                self.assertEqual(select_platforms._let_shadowed(text, 'read', text.index('read(root')),
                                 expected == ['.'])
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)

    def test_macros_after_standard_readers_preserve_earlier_shadowing_bindings(self):
        import select_platforms
        for opening, closing in ('()', '[]', '{}'):
            with self.subTest(delimiter=opening):
                text = ('use std::fs::read; '
                        'fn load(path: PathBuf) { std::fs::read(path.with_extension("cfg")).ok(); } '
                        'macro_rules! redirect { ($reader:ident) => { let $reader = load; }; } '
                        'fn main() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'let read = load; let read = std::fs::read; redirect!'
                        + opening + 'read' + closing + '; read(root.join("b/data")); }')
                self.assertTrue(select_platforms._let_shadowed(text, 'read', text.index('read(root')))
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_macros_before_standard_readers_preserve_earlier_shadowing_bindings(self):
        import select_platforms
        text = ('use std::fs::read; '
                'macro_rules! redirect { () => { use crate::replacement as std; }; } '
                'fn main() { let read = replacement::fs::read; redirect!(); '
                'let read = std::fs::read; read(path); }')
        self.assertTrue(select_platforms._let_shadowed(text, 'read', text.index('read(path)')))

    def test_standard_macros_preserve_the_latest_standard_reader(self):
        import select_platforms
        for name in ('env', 'option_env', 'concat', 'stringify', 'line', 'column', 'file',
                     'module_path', 'cfg', 'include_str', 'include_bytes', 'format',
                     'format_args', 'print', 'println', 'eprint', 'eprintln', 'write',
                     'writeln', 'assert', 'assert_eq', 'assert_ne', 'debug_assert',
                     'debug_assert_eq', 'debug_assert_ne', 'panic', 'unreachable', 'todo',
                     'unimplemented', 'vec', 'matches', 'dbg'):
            for prefix in ('', 'std::', 'core::', '::std::', '::core::'):
                for before_binding in (False, True):
                    with self.subTest(name=name, prefix=prefix, before_binding=before_binding):
                        invocation = prefix + name + '!(value); '
                        text = ('use std::fs::read; fn main() { let read = load; '
                                + (invocation if before_binding else '')
                                + 'let read = std::fs::read; '
                                + ('' if before_binding else invocation) + 'read(path); }')
                        self.assertFalse(select_platforms._let_shadowed(text, 'read', text.index('read(path)')))

    def test_rebound_standard_macros_preserve_reader_uncertainty(self):
        import select_platforms
        for declaration in ('macro_rules! env { () => {} }',
                            'macro_rules! r#env { () => {} }',
                            'use custom::env;', 'use custom::{expand as env};',
                            'use std::env;'):
            for prefix in ('', 'std::', 'core::', '::std::', '::core::'):
                with self.subTest(declaration=declaration, prefix=prefix):
                    text = ('use std::fs::read; ' + declaration
                            + ' fn main() { let read = load; ' + prefix + 'env!(value); '
                            + 'let read = std::fs::read; read(path); }')
                    self.assertTrue(select_platforms._let_shadowed(text, 'read', text.index('read(path)')))

    def test_standard_macro_globs_and_other_macro_paths(self):
        import select_platforms
        for declaration, invocation, expected in (
                ('use std::*;', 'env', False),
                ('use core::prelude::*;', 'env', False),
                ('use ::alloc::*;', 'env', False),
                ('use custom::*;', 'env', True),
                ('use custom::{nested::*};', 'env', True),
                ('use custom::*;', '::std::env', False),
                ('use custom::*;', '::core::env', False),
                ('', 'custom::env', True),
                ('', 'alloc::env', True),
                ('', 'include', True),
                ('mod core {}', 'core::env', True),
                ('use custom as core;', 'core::env', True)):
            with self.subTest(declaration=declaration, invocation=invocation):
                text = ('use ::std; use std::fs::read; ' + declaration
                        + ' fn main() { let read = load; ' + invocation + '!(value); '
                        + 'let read = std::fs::read; read(path); }')
                self.assertEqual(select_platforms._let_shadowed(text, 'read', text.index('read(path)')),
                                 expected)

    def test_standard_reader_bindings_ignore_macros_outside_the_intervening_scope(self):
        import select_platforms
        for before, after, expected in (
                ('redirect!(read);', 'read(path);', True),
                ('', '{ redirect!(read); } read(path);', False),
                ('', 'assert!(true); read(path);', False),
                ('', 'std::assert_eq!(1, 1); read(path);', False),
                ('', 'stringify!(read); read(path);', False),
                ('', '{ redirect!(read); read(path); }', True),
                ('macro_rules! assert { ($reader:ident) => { let $reader = load; }; }',
                 'assert!(read); read(path);', True)):
            with self.subTest(before=before, after=after):
                text = ('use std::fs::read; fn main() { let read = load; '
                        + before + ' let read = std::fs::read; ' + after + ' }')
                self.assertEqual(select_platforms._let_shadowed(text, 'read', text.index('read(path)')),
                                 expected)

    def test_conditional_standard_readers_preserve_earlier_shadowing_bindings(self):
        import select_platforms
        for attributes in ('#[cfg(windows)]', '#[r#cfg(windows)]', '#[cfg(all())]',
                           '#[allow(unused)]',
                           '#[cfg(feature = "reader")] #[allow(unused)]'):
            with self.subTest(attributes=attributes):
                text = ('use std::fs::read; '
                        'fn load(path: PathBuf) { std::fs::read(path.with_extension("cfg")).ok(); } '
                        'fn main() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'let read = load; ' + attributes + ' let read = std::fs::read; '
                        'read(root.join("b/data")); }')
                self.assertTrue(select_platforms._let_shadowed(text, 'read', text.index('read(root')))
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_cfg_attr_standard_readers_preserve_earlier_shadowing_bindings(self):
        import select_platforms
        for attributes in ('#[cfg_attr(windows, cfg(any()))]',
                           '#[cfg_attr(windows, allow(unused))]',
                           '#[cfg_attr(windows, doc = include_str!["reader.txt"])]',
                           '#[cfg_attr(windows, cfg(any()))] #[allow(unused)]'):
            with self.subTest(attributes=attributes):
                text = ('use std::fs::read; '
                        'fn load(path: PathBuf) { std::fs::read(path.with_extension("cfg")).ok(); } '
                        'fn main() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'let read = load; ' + attributes + ' let read = std::fs::read; '
                        'read(root.join("b/data")); }')
                self.assertTrue(select_platforms._let_shadowed(text, 'read', text.index('read(root')))
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_direct_parent_and_join_directory_entries_keep_the_wider_read(self):
        text = ('fn main() { for entry in std::fs::read_dir('
                'Path::new("../").join("b").parent().unwrap().join("b")).unwrap() { '
                'std::fs::read(entry.unwrap().path().parent().unwrap().parent().unwrap()'
                '.join("c/data")).ok(); } }')
        self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_unrelated_directory_aliases_preserve_standard_file_reads(self):
        for reader in ('std::fs::read', '::std::fs::read', 'read'):
            with self.subTest(reader=reader):
                text = ('mod unrelated { use std::fs::read_dir as entries; use entries as read; } '
                        'use std::fs::read; fn main() { '
                        'let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'let data = ' + reader + '(root.join("b/data/x.txt")).unwrap(); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt'])

    def test_destructured_directory_entries_forwarded_to_helpers_keep_the_wider_read(self):
        for pattern, value in (('Ok(entries)', 'std::fs::read_dir(path)'),
                               ('(Ok(entries), _)', '(std::fs::read_dir(path), 0)')):
            with self.subTest(pattern=pattern):
                text = ('fn scan(entries: std::fs::ReadDir) { for entry in entries { '
                        'std::fs::read(entry.unwrap().path().parent().unwrap().parent().unwrap()'
                        '.join("c/data")).ok(); } } '
                        'fn helper(path: PathBuf) { let ' + pattern + ' = ' + value
                        + ' else { return; }; scan(entries); } '
                        '#[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(root.join("b")); }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])

    def test_destructured_conditional_path_initializers_keep_the_wider_read(self):
        for value in ('(if flag { (None, 0) } else { (Some(path), 0) })',
                      '([if flag { None } else { Some(path) }][0], 0)',
                      '({ if flag { None } else { Some(path) } }, 0)'):
            with self.subTest(value=value):
                text = ('fn scan(path: PathBuf) { '
                        'std::fs::read(path.with_file_name("alt")).ok(); } '
                        'fn helper(path: PathBuf) { let (Some(alias), _) = ' + value
                        + ' else { return; }; scan(alias); } '
                        '#[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(root.join("b")); }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])

    def test_parent_and_join_dot_dot_segments_keep_the_wider_read(self):
        for chain, expected in (
                ('.join("b/link/../data")', ['.']),
                ('.join("b/link").join("../data")', ['.', 'data']),
                ('.join("b/link/../nested").parent().unwrap().join("data")', ['.'])):
            with self.subTest(chain=chain):
                text = ('fn main() { std::fs::read(Path::new("../").join("b").parent().unwrap()'
                        + chain + ').ok(); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)

    def test_long_join_chains_use_a_constant_number_of_normalizations(self):
        import select_platforms
        for count in (1, 4000):
            with self.subTest(count=count):
                text = ('use std::path::Path; fn main() { std::fs::read(Path::new("../").parent().unwrap()'
                        + '.join("sub")' * count + ').ok(); }')
                with patch('select_platforms.posixpath.normpath',
                           wraps=select_platforms.posixpath.normpath) as normalize:
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                     ['a/' + '/'.join(['sub'] * count)])
                    self.assertLessEqual(normalize.call_count, 2)

    def test_initial_joins_that_cancel_names_keep_the_wider_read(self):
        for joins in ('.join("link/../dir/..")', '.join("link").join("../dir/..")',
                      '.join("link/./../dir/..")'):
            with self.subTest(joins=joins):
                text = ('fn main() { std::fs::read(Path::new("../../")' + joins
                        + '.parent().unwrap().join("fixture.txt")).ok(); }')
                self.assertEqual(list(relative_paths('crates/a/build.rs', text, 'crates/a',
                                                     cwd_relative=True)), ['.'])

    def test_removing_canceling_dot_dot_components_preserves_the_final_read(self):
        for chain in ('.join("crates/b/..").parent().unwrap()',
                      '.join("crates/b").join("..").parent().unwrap()',
                      '.parent().unwrap().join("b/..").parent().unwrap()',
                      '.join("crates/b/../nested").parent().unwrap().parent().unwrap()'):
            with self.subTest(chain=chain):
                text = ('use std::path::Path; fn main() { std::fs::read(Path::new("../../")' + chain
                        + '.join("fixture.txt")).ok(); }')
                self.assertEqual(list(relative_paths('crates/a/build.rs', text, 'crates/a',
                                                     cwd_relative=True)), ['crates/b/fixture.txt'])

    def test_uncertain_parent_and_join_paths_keep_join_argument_fallback_reads(self):
        text = ('fn main() { std::fs::read(Path::new("../../../")'
                '.join("workspace/link/../../y").parent().unwrap().join("../b/data")).ok(); }')
        self.assertEqual(list(relative_paths('crates/a/build.rs', text, 'crates/a',
                                             cwd_relative=True)), ['crates/b/data'])

    def test_resolved_parent_and_join_arguments_are_not_standalone_reads(self):
        text = ('use std::path::Path; fn main() { std::fs::read(Path::new("../../../")'
                '.parent().unwrap().parent().unwrap().join("../shared/b/..")'
                '.parent().unwrap().join("fixture.txt")).ok(); }')
        self.assertEqual(list(relative_paths('crates/a/build.rs', text, 'crates/a',
                                             cwd_relative=True)), ['shared/b/fixture.txt'])

    def test_trait_path_from_parent_and_join_chains_keep_the_wider_read(self):
        for constructor in ('Path::from', 'std::path::Path::from', 'P::from'):
            with self.subTest(constructor=constructor):
                text = ('use std::path::Path as P; '
                        'trait Locate { fn from(_: &str) -> std::path::PathBuf; } '
                        'impl Locate for std::path::Path { '
                        'fn from(_: &str) -> std::path::PathBuf { '
                        'std::env::var_os("ROOT").unwrap().into() } } '
                        'fn main() { std::fs::read(' + constructor
                        + '("../").join("b").parent().unwrap().join("b/data")).ok(); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_parent_and_join_paths_forwarded_to_helpers_keep_the_wider_read(self):
        for invocation in ('scan(path)', 'scan(&path)'):
            with self.subTest(invocation=invocation):
                text = ('fn scan(path: &Path) { std::fs::read(path.with_file_name("alt")).ok(); } '
                        'fn main() { ' + invocation.replace(
                            'path', 'Path::new("../").join("b").parent().unwrap().join("b/data")')
                        + '; }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_shadowed_parent_and_join_constructors_keep_the_wider_read(self):
        for name, constructor in (('Path', 'new'), ('PathBuf', 'from'), ('P', 'new')):
            with self.subTest(name=name):
                text = ('use std::path::Path as P; fn main() { struct ' + name + '; '
                        'impl ' + name + ' { fn ' + constructor + '(_: &str) -> std::path::PathBuf { '
                        'std::env::var_os("ROOT").unwrap().into() } } '
                        'std::fs::read(' + name + '::' + constructor
                        + '("../").join("b").parent().unwrap().join("data")).ok(); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_local_type_items_shadow_imported_filesystem_modules(self):
        for declaration in ('struct fs;', 'enum fs {}', 'mod fs {}', 'type fs = Custom;',
                            'use custom as fs;'):
            with self.subTest(declaration=declaration):
                text = ('use std::fs; fn main() { ' + declaration
                        + ' fs::read(std::path::Path::new("../").join("b/data/x.txt")'
                        '.parent().unwrap()); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

        for declaration in ('struct fs;', 'enum fs {}', 'mod fs {}', 'type fs = Custom;'):
            with self.subTest(tokens=declaration):
                text = ('use std::fs; fn main() { stringify!(' + declaration + '); '
                        'fs::read(std::path::Path::new("../").join("b/data/x.txt")'
                        '.parent().unwrap()); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['b/data'])

    def test_owned_path_conversions_require_an_owned_standard_pathbuf_parameter(self):
        for method in ('into_os_string', 'into_boxed_path'):
            for imported, parameter_type, borrow, expected in (
                    ('', 'std::path::PathBuf', '', ['b/data']),
                    ('', '::std::path::PathBuf', '', ['b/data']),
                    ('use std::path::PathBuf;', 'PathBuf', '', ['b/data']),
                    ('use std::path::PathBuf as Buffer;', 'Buffer', '', ['b/data']),
                    ('', '&std::path::PathBuf', '&', ['.']),
                    ('', '&mut std::path::PathBuf', '&mut ', ['.']),
                    ('', '&std::path::Path', '&', ['.']),
                    ('', "&'a std::path::Path", '&', ['.']),
                    ('use std::path::PathBuf as Buffer;', '&Buffer', '&', ['.']),
                    ('', 'impl AsRef<std::path::Path>', '', ['.']),
                    ('struct PathBuf;', 'PathBuf', '', ['.']),
                    ('', 'CustomPath', '', ['.'])):
                with self.subTest(method=method, imported=imported, parameter_type=parameter_type):
                    text = (imported + ' fn load(path: ' + parameter_type
                            + ') { std::fs::read(path.' + method + '()).ok(); } '
                            'fn main() { '
                            'let root = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                            'load(' + borrow + 'root.join("b/data")); }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                     expected)

    def test_nested_constructor_patterns_preserve_derived_path_aliases(self):
        for value in ('path.to_owned()', 'path.clone().to_owned()', 'path.to_path_buf()',
                      'path.as_path()', 'path.as_ref()', 'path.into()',
                      'path.join("nested")', 'path.join(other("nested"))'):
            with self.subTest(value=value):
                text = ('fn scan_sibling(path: PathBuf) { '
                        'std::fs::read(path.with_file_name("alt")).ok(); } '
                        'fn helper(path: PathBuf) { let (Some(alias), _) = (Some(' + value
                        + '), 0) else { return; }; scan_sibling(alias); } '
                        '#[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(root.join("b")); }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])

    def test_parent_and_join_constructors_with_visible_globs_keep_the_wider_read(self):
        for imported in ('crate::paths::*', 'crate::paths::{nested::*, Other}',
                         'a::{b::*, c}', 'crate::{paths::{nested::*, Other}, item}'):
            for constructor in ('Path::new', 'PathBuf::from', 'P::new'):
                with self.subTest(imported=imported, constructor=constructor):
                    text = ('use std::path::Path as P; use ' + imported + '; fn main() { '
                            '::std::fs::read(' + constructor
                            + '("../").join("b").parent().unwrap().join("b/data")).ok(); }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])
        for imported in ('std::path::*', '::std::path::*', 'core::convert::*', 'alloc::vec::*'):
            with self.subTest(standard_glob=imported):
                text = (('use std::path::Path; ' if imported in ('core::convert::*', 'alloc::vec::*') else '')
                        + 'use ' + imported + '; fn main() { ::std::fs::read('
                        'Path::new("../").join("b").parent().unwrap().join("b/data")).ok(); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['b/data'])
        for unrelated in ('mod other { use crate::paths::*; }',
                          'fn other() { use crate::paths::*; }'):
            with self.subTest(unrelated=unrelated):
                text = ('use std::path::Path; ' + unrelated + ' fn main() { ::std::fs::read('
                        'Path::new("../").join("b").parent().unwrap().join("b/data")).ok(); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['b/data'])
        for unrelated in ('mod other { use std::path::Path as P; }',
                          'fn other() { use std::path::Path as P; }'):
            with self.subTest(invisible_alias=unrelated):
                text = (unrelated + ' fn main() { ::std::fs::read('
                        'P::new("../").join("b").parent().unwrap().join("b/data")).ok(); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_nested_constructor_patterns_preserve_converted_and_unknown_path_aliases(self):
        values = [prefix + constructor + '(' + argument + ')'
                  for prefix in ('', 'std::path::', '::std::path::')
                  for constructor in ('Path::new', 'PathBuf::from')
                  for argument in ('path', '&path', 'path.as_ref()', '&path.to_owned()')]
        values += ['path.into()', '(path).into()', '&PathBuf::from(path).as_ref()',
                   'convert(path)', '[path][0]', '{ path }']
        for value in values:
            with self.subTest(value=value):
                text = ('fn scan_sibling(path: PathBuf) { '
                        'std::fs::read(path.with_file_name("alt")).ok(); } '
                        'fn helper(path: PathBuf) { let (Some(alias), _) = (Some(' + value
                        + '), 0) else { return; }; scan_sibling(alias); } '
                        '#[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(root.join("b")); }')
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), ['.'])
        for reader in ('std::fs::read_dir', '::std::fs::read_dir', 'std::fs::read'):
            with self.subTest(read_result=reader):
                text = ('fn consume(entries: impl Sized) {} '
                        'fn helper(path: PathBuf) { let (Ok(entries), _) = (' + reader
                        + '(path), 0) else { return; }; consume(entries); } '
                        '#[test] fn t() { '
                        'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                        'helper(root.join("b")); }')
                expected = ['b'] if reader == 'std::fs::read' else ['.']
                self.assertEqual(list(relative_paths('a/src/lib.rs', text, 'a')), expected)

    def test_precise_capture_bounds_do_not_merge_import_cache_scopes(self):
        for bound in ('', ' + use<>', ' + use <>'):
            with self.subTest(bound=bound):
                text = ('use std::path::Path; fn capture() -> impl Sized' + bound + ' { let marker = 0; '
                        'mod std { pub fn open(path: &str) { '
                        '::std::fs::read(path).ok(); } } '
                        'use std::open as load; let scan = |path: &str| load(path); '
                        'let up = "../".repeat(1); scan(&up); } fn main() { capture(); }')
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])

    def test_windows_prefixed_parent_and_join_segments_keep_the_wider_read(self):
        for segment in ('C:/checkout/b/data', 'C:b/data', 'c:/checkout/b/data'):
            with self.subTest(segment=segment):
                text = ('fn main() { std::fs::read(Path::new("../").join("b").parent().unwrap()'
                        '.join("' + segment + '")).ok(); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_unparsed_path_method_chains_keep_the_wider_read(self):
        for suffix in ('as_str::<()>()', 'to_str::<()>()'):
            with self.subTest(suffix=suffix):
                text = ('use std::path::Path; fn main() { '
                        'std::fs::read(Path::new("../").' + suffix + '); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_literal_ancestor_climbs_preserve_standard_read_destinations(self):
        for lookup in ('nth(1).unwrap()', 'nth(000_1 ,).unwrap()',
                       'nth(2).unwrap().join("data")'):
            with self.subTest(lookup=lookup):
                text = ('use std::path::Path; fn main() { std::fs::read('
                        'Path::new("../").join("b/data/x.txt").ancestors().'
                        + lookup + '); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data'])

    def test_suffixed_integer_ancestor_lookups_preserve_read_destinations(self):
        for suffix in ('u8', 'u16', 'u32', 'u64', 'u128', 'usize',
                       'i8', 'i16', 'i32', 'i64', 'i128', 'isize'):
            for count, expected in (('0', 'b/data/x.txt'), ('0_1', 'b/data')):
                with self.subTest(suffix=suffix, count=count):
                    text = ('use std::path::Path; fn main() { std::fs::read('
                            'Path::new("../").join("b/data/x.txt").ancestors().nth('
                            + count + suffix + ',).unwrap()); }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                     [expected])

    def test_radix_integer_ancestor_lookups_preserve_read_destinations(self):
        for prefix in ('0x', '0o', '0b'):
            for suffix in ('', 'u8', 'u16', 'u32', 'u64', 'u128', 'usize',
                           'i8', 'i16', 'i32', 'i64', 'i128', 'isize'):
                for count, expected in (('0', 'b/data/x.txt'), ('_0_1', 'b/data')):
                    with self.subTest(prefix=prefix, suffix=suffix, count=count):
                        text = ('fn main() { std::fs::read(std::path::Path::new("../")'
                                '.join("b/data/x.txt").ancestors().nth('
                                + prefix + count + suffix + ',).unwrap()); }')
                        self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                         [expected])

    def test_method_readers_keep_the_wider_ancestor_dependency(self):
        for spacing in ('', ' ', '\n'):
            with self.subTest(spacing=spacing):
                text = ('use std::path::Path; use std::fs::read; fn main() { loader.'
                        + spacing + 'read(Path::new("../").join("b/data/x.txt")'
                        '.ancestors().next().unwrap()); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_zero_ancestor_lookups_preserve_standard_read_destinations(self):
        for lookup in ('next()', 'nth(0)', 'nth(000_0 ,)'):
            with self.subTest(lookup=lookup):
                text = ('use std::path::Path; fn main() { std::fs::read('
                        'Path::new("../").join("b/data/x.txt").ancestors().'
                        + lookup + '.unwrap()); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt'])

    def test_imported_readers_preserve_zero_ancestor_destinations(self):
        for declaration, reader in (('use std::fs;', 'fs::read'),
                                    ('use std::fs::read;', 'read'),
                                    ('use std::fs::File;', 'File::open')):
            for lookup in ('next()', 'nth(0)'):
                with self.subTest(declaration=declaration, lookup=lookup):
                    text = ('use std::path::Path; ' + declaration + ' fn main() { ' + reader
                            + '(Path::new("../").join("b/file").ancestors().'
                            + lookup + '.unwrap()); }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                     ['b/file'])
                    workspace, sources = self.two_members(
                        'a/build.rs', text.replace('b/file', 'b/data/x.txt'),
                        {'a': ['b/data/x.txt']}, kind='custom-build')
                    self.assertEqual(workspace.undeclared_reads(sources), [])

        for declaration, reader in (('use custom::fs;', 'fs::read'),
                                    ('use custom::read;', 'read'),
                                    ('use std::fs::File;', 'File::open')):
            with self.subTest(declaration=declaration, reader=reader):
                text = ('use std::path::Path; ' + declaration + ' fn main() { '
                        'struct File; ' + reader + '(Path::new("../").join("b/file")'
                        '.ancestors().next().unwrap()); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_renamed_readers_preserve_ancestor_destinations(self):
        for declaration, reader in (('use std::fs::read as read_fixture;', 'read_fixture'),
                                    ('use std::fs::File as Fixture;', 'Fixture::open')):
            for lookup in ('next()', 'nth(1)'):
                with self.subTest(reader=reader, lookup=lookup):
                    text = ('use std::path::Path; fn main() { ' + declaration + reader
                            + '(Path::new("../").join("b/data/x.txt").ancestors().'
                            + lookup + '.unwrap()); }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                     ['b/data/x.txt' if lookup == 'next()' else 'b/data'])

    def test_parent_chain_without_later_join_preserves_standard_read_destination(self):
        for suffix in ('parent().unwrap()', 'parent().expect("parent")'):
            with self.subTest(suffix=suffix):
                text = ('use std::path::Path; fn main() { std::fs::metadata('
                        'Path::new("../").join("b/data/x.txt").' + suffix + '); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data'])
                workspace, sources = self.two_members('a/build.rs', text, {'a': ['b']},
                                                      kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [])

    def test_zero_ancestor_lookups_preserve_manifest_constructor_destinations(self):
        for constructor in ('Path::new', 'PathBuf::from', '::std::path::Path::new'):
            for lookup in ('next()', 'nth(0)', 'nth(000_0 ,)'):
                with self.subTest(constructor=constructor, lookup=lookup):
                    text = ('use std::path::{Path, PathBuf}; fn main() { std::fs::read('
                            + constructor + '(env!("CARGO_MANIFEST_DIR")).join("../")'
                            '.join("b/file").ancestors().' + lookup + '.unwrap()); }')
                    self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                     ['b/file'])
        for declaration in ('macro_rules! env { ($name:literal) => { "elsewhere" }; }',
                            'use custom::env;'):
            with self.subTest(declaration=declaration):
                text = ('use std::path::Path; ' + declaration + ' fn main() { std::fs::read('
                        'Path::new(env!("CARGO_MANIFEST_DIR")).join("../").join("b/file")'
                        '.ancestors().nth(0).unwrap()); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_qualified_manifest_macros_preserve_zero_ancestor_destinations(self):
        for macro in ('::std::env', 'std::env', 'core::env', '::core::env'):
            with self.subTest(macro=macro):
                text = ('use std::path::Path; fn main() { std::fs::read('
                        'Path::new(' + macro + '!("CARGO_MANIFEST_DIR")).join("../")'
                        '.join("b/file").ancestors().next().unwrap()); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/file'])
                workspace, sources = self.two_members(
                    'a/build.rs', text.replace('b/file', 'b/data/x.txt'),
                    {'a': ['b/data/x.txt']}, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [])
                crate = macro.lstrip(':').split('::')[0]
                shadowed = 'extern crate custom as ' + crate + '; ' + text
                self.assertEqual(list(relative_paths('a/build.rs', shadowed, 'a', cwd_relative=True)), ['.'])

    def test_imported_manifest_macros_keep_the_wider_read(self):
        for declaration in ('#[macro_use] mod macros;', '#[macro_use] extern crate macros;',
                            'use custom::env;', 'use custom::*;'):
            with self.subTest(declaration=declaration):
                text = ('use std::path::Path; ' + declaration + ' fn main() { std::fs::read('
                        'Path::new(env!("CARGO_MANIFEST_DIR")).join("../").join("b/file")'
                        '.ancestors().nth(0).unwrap()); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_climbs_conversions_closures_and_shadowing_keep_the_wider_read(self):
        # On the member's absolute directory, ancestors() and parent() calls past the literal's
        # components climb above the common path; a relative path's walk ends at the empty path.
        absolute = 'Path::new(env!("CARGO_MANIFEST_DIR")).join("../")'
        for receiver, suffix, expected in (
                (absolute, 'ancestors()', ['.']),
                (absolute, '.unwrap().'.join(['parent()'] * 5), ['.']),
                (absolute, 'parent().unwrap().parent().unwrap().parent()', ['crates']),
                (absolute, 'parent()', ['crates']),
                (absolute, 'ancestors().nth(1).unwrap()', ['crates']),
                (absolute, 'ancestors().nth(0,).unwrap()', ['crates']),
                (absolute, 'ancestors().nth(0_1 , ).unwrap()', ['crates']),
                (absolute, 'ancestors().nth(99999999999999999999).unwrap()', ['.']),
                (absolute, 'parent().unwrap().join("d/e").parent().unwrap().parent()', ['crates']),
                (absolute, 'parent().unwrap().join("d",).ancestors().nth(3).unwrap()', ['crates']),
                (absolute, 'ancestors().next().unwrap()', ['crates']),
                ('Path::new("../")', 'ancestors()', ['crates']),
                ('Path::new("../")', '.unwrap().'.join(['parent()'] * 5), ['crates']),
                ('PathBuf::new().join("../")', 'ancestors()', ['crates']),
                ('Path::new("..").join("../")', 'ancestors()', ['.']),
                ('PathBuf::new().join("../")', 'join("/tmp").ancestors()', ['.']),
                ('TestPathBuf::new().join("../")', 'ancestors()', ['.']),
                (absolute, 'ancestors().nth(00000005).unwrap()', ['.']),
                (absolute, 'ancestors().nth(0_1).unwrap()', ['crates']),
                (absolute, 'ancestors().nth(000_000_001).unwrap()', ['crates']),
                (absolute, 'ancestors().nth(1_000_000_000_000).unwrap()', ['.']),
                (absolute, 'ancestors().nth(١).unwrap()', ['.'])):
            with self.subTest(receiver=receiver, climb=suffix):
                text = '#[test] fn t() { ' + receiver + '.join("b/c").' + suffix + '; }'
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a',
                                                     cwd_relative=True)), expected)
        with self.subTest(climb='parent() without a join'):
            text = '#[test] fn t() { Path::new("../").parent(); }'
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a', cwd_relative=True)),
                             ['crates'])
        # A joined path converted to a string and edited may name any path.
        for suffix, expected in (('to_str().unwrap().replace("b", "../x")', ['.', 'crates/x']),
                                 ('to_string_lossy().replace("b", "../x")', ['.', 'crates/x']),
                                 ('display()', ['crates/b']),
                                 ('to_str().unwrap()', ['crates/b']),
                                 ('into_os_string().into_string().unwrap()', ['crates/b']),
                                 ('into_os_string().into_string().unwrap().replace("b", "../x")',
                                  ['.', 'crates/x']),
                                 ('to_str().unwrap().len()', ['crates/b']),
                                 ('to_str().is_some()', ['crates/b']),
                                 ('to_str().unwrap().eq_ignore_ascii_case("X")', ['crates/b']),
                                 ('to_str().unwrap().len() + 1', ['crates/b']),
                                 # Text the chain hands to an operator or an index may name any path.
                                 ('to_str().unwrap().to_owned() + "x"', ['.']),
                                 ('display().to_string()[1..].to_owned()', ['.']),
                                 ('to_str()? .to_owned() + "x"', ['.']),
                                 ('to_str()?+"x"', ['.']),
                                 ('to_str().unwrap() == "b"', ['crates/b'])):
            with self.subTest(conversion=suffix):
                text = '#[test] fn t() { std::fs::read(Path::new("../").join("b").' + suffix + ').ok(); }'
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a',
                                                     cwd_relative=True)), expected)
        for expression, expected in (
                ('{ Path::new("../").join("b").display().to_string() }', ['crates/b']),
                ('{ { Path::new("../").join("b").display().to_string() } }', ['crates/b']),
                ('{ Path::new("../").join("b").display().to_string() } + "x"', ['.'])):
            with self.subTest(block_tail=expression):
                text = '#[test] fn t() { let p = ' + expression + '; std::fs::read(p); }'
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a',
                                                     cwd_relative=True)), expected)
        # A discarded or shown closure that passes its parameter to a function may read it.
        for invocation in ('check(&up);', 'assert!(check(&up));'):
            text = ('fn main() { let check = |p: &str| consume(p); '
                    'let up = "../".repeat(1); ' + invocation + ' }\n')
            with self.subTest(closure=invocation):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertIn(('a/build.rs', '.', 'a'), workspace.undeclared_reads(sources))
        # A type parameter of an enclosing impl or trait shadows a File alias.
        for opening in ('impl<Input> S<Input> {', 'trait Opener<Input> {'):
            for generics in ('', '<T>'):
                with self.subTest(enclosing=opening, generics=generics):
                    text = ('use std::fs::File as Input; struct S<T>(T); ' + opening + ' #[test] fn t'
                            + generics + '() { '
                            'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
                            'let stash = |path: &Path, out: &mut PathBuf| { *out = Input::open(path); }; '
                            'let mut out = PathBuf::new(); stash(&root.join("b"), &mut out); } }')
                    self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        # An import inside the method wins over the impl's parameter, and a free fn nested in a fn
        # whose argument type says `impl` does not see the outer fn's parameters.
        for opening, closing, local in (('impl<Input> S<Input> {', '}', 'use std::fs::File as Input; '),
                                        ('fn outer<Input>(_: impl Copy) {', '}', '')):
            with self.subTest(nearer=opening):
                text = ('use std::fs::File as Input; struct S<T>(T); ' + opening + ' #[test] fn t() { ' + local
                        + 'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
                        'let stash = |path: &Path, out: &mut PathBuf| { *out = Input::open(path); }; '
                        'let mut out = PathBuf::new(); stash(&root.join("b"), &mut out); } ' + closing)
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['b'])
        # A local item of the reader's name in the call's block hides an outer explicit import.
        prefix = '#[test] fn t() { let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
        for item in ('const read: fn(PathBuf) -> PathBuf = std::convert::identity;',
                     'static read: fn(PathBuf) -> PathBuf = std::convert::identity;', 'struct read(PathBuf);'):
            with self.subTest(explicit_local_item=item):
                text = ('use crate::support::*; use std::fs::read; ' + prefix + item
                        + ' read(root.join("crates/b/data.txt")); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        for item in ('const', 'static'):
            with self.subTest(helper_reader_item=item):
                text = ('use std::fs::read as load_file; '
                        'fn stash(path: PathBuf, out: &mut PathBuf) { '
                        + item + ' load_file: fn(PathBuf) -> PathBuf = std::convert::identity; '
                        '*out = load_file(path); } ' + prefix
                        + 'let mut out = PathBuf::new(); stash(root.join("crates/b/data"), &mut out); '
                        'std::fs::read(out.with_added_extension("txt")); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        with self.subTest(explicit_local_item='braced struct'):
            text = ('use crate::support::*; use std::fs::read; ' + prefix + 'struct read { x: u8 } '
                    'read(root.join("crates/b/data.txt")); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates/b/data.txt'])
        with self.subTest(explicit_local_item='associated const'):
            text = ('use crate::support::*; use std::fs::read; struct S; impl S { const read: u8 = 0; '
                    + prefix + 'read(root.join("crates/b/data.txt")); } }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates/b/data.txt'])
        with self.subTest(closure='as_bytes'):
            text = '#[test] fn t() { Path::new("../").join("b").to_str().unwrap().as_bytes().is_empty(); }'
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a', cwd_relative=True)),
                             ['crates/b'])
        with self.subTest(generic_shadow='raw identifier'):
            text = ('use std::fs::File as Input; #[test] fn t<r#Input: Opener>() { '
                    'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
                    'let stash = |path: &Path, out: &mut PathBuf| { *out = Input::open(path); }; '
                    'let mut out = PathBuf::new(); stash(&root.join("b"), &mut out); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        for glob in ('use std::fs::*;', 'use std::io::prelude::*;'):
            with self.subTest(qualified=glob):
                text = glob + ' ' + prefix + 'std::fs::read(root.join("crates/b/data.txt")); }'
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates/b/data.txt'])
        for opening, closing in (
                ('const LABEL: &str = "fixture"; mod tests { use super::*; ', '}'),
                ('const LABEL: &str = "fixture"; mod outer { mod tests { use super::super::*; ', '} }'),
                ('const LABEL: &str = "fixture"; mod tests { use crate::*; ', '}')):
            with self.subTest(qualified_local_glob=opening):
                text = opening + prefix + 'std::fs::read(root.join("crates/b/data.txt")); } ' + closing
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates/b/data.txt'])
        for parent in ('mod std{pub use crate::support::fs;}',
                       'use crate::support as std;', 'use crate::support::*;',
                       'supply_bindings!();'):
            with self.subTest(uncertain_parent_glob=parent):
                text = (parent + ' mod tests { use super::*; ' + prefix
                        + 'std::fs::read(root.join("crates/b/data.txt")); } }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        with self.subTest(qualified_local_glob='declared fixture'):
            text = ('const LABEL: &str = "fixture"; #[cfg(test)] mod tests { use super::*; '
                    '#[test] fn t() { let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                    'std::fs::read(root.join("b/data/x.txt")); } }')
            workspace, sources = self.two_members('a/src/lib.rs', text)
            self.assertEqual(workspace.undeclared_reads(sources), [('a/src/lib.rs', 'b/data/x.txt', 'a')])
            workspace, sources = self.two_members('a/src/lib.rs', text, {'a': ['b/data/x.txt']})
            self.assertEqual(workspace.undeclared_reads(sources), [])
        for reader, expected in (('std::fs::read', ['.']), ('::std::fs::read', ['crates/b'])):
            with self.subTest(crate_glob_outside_the_root=reader):
                # A `crate::*` glob in a module file may bring in a crate-root `mod std`.
                text = ('#[test] fn t() { use crate::*; let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
                        + reader + '(root.join("crates/b")); }')
                self.assertEqual(list(relative_paths('crates/a/src/worker.rs', text, 'crates/a')), expected)
        with self.subTest(crate_glob_outside_the_root='target root by metadata'):
            text = ('#[test] fn t() { use crate::*; let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
                    'std::fs::read(root.join("crates/b")); }')
            self.assertEqual(list(relative_paths('crates/a/src/worker.rs', text, 'crates/a', crate_root=True)),
                             ['crates/b'])
        with self.subTest(for_binding='&& in the iterator'):
            text = ('use std::fs::read; ' + prefix
                    + 'for read in if ready && read(root.join("crates/b")).is_ok() { [1] } else { [2] } {} }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates/b'])
        with self.subTest(helper='tuple elements'):
            text = ('fn helper(path: PathBuf) { let (file, n) = (path, 1u32); n.count_ones(); std::fs::read(&file).ok(); } '
                    + prefix + 'helper(root.join("crates/b")); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates/b'])
        with self.subTest(helper='rebound parameter before as_path'):
            text = ('use crate::scan::Scan; fn load(path: PathBuf) { std::fs::read(&path).ok(); '
                    'let path = PathBuf::from("local"); path.as_path().scan_fixture(); } '
                    + prefix + 'load(root.join("crates/b")); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates/b'])
        with self.subTest(renamed_module='rename in a sibling module'):
            text = ('mod active { pub fn scan(p: &str) -> usize { std::fs::read_dir(p).unwrap().count() } } '
                    'mod labels { pub fn scan(p: &str) -> usize { p.len() } } mod other { use crate::labels as active; } '
                    'use active::scan as inspect; '
                    'fn main() { for (p, label) in [("../", "root")] { assert_eq!(inspect(p), 1); } }')
            self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])
        with self.subTest(write='std::fs::write under a local mod std'):
            text = ('mod std { pub mod fs { pub use crate::w as write; } } use std::fs::write; '
                    'fn main() { let up = "../".repeat(1); let p = write!("{up}b/data/x.txt"); ::std::fs::read(p).ok(); }')
            self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])
        for constructor in ('Path::new::<str>', 'P::new'):
            with self.subTest(outside_constructor=constructor):
                text = ('use std::path::Path; use std::path::Path as P; fn main() { std::fs::read(' + constructor
                        + '("../").parent().unwrap().join("../../../../b/file")).ok(); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), [])
        for condition, expected in (('Some(read) = Some(callback) && read(root.join("crates/b"))', ['.']),
                                    ('Some(read) = read(root.join("crates/b")).ok()', ['crates/b']),
                                    # A later `let` operand binds after its own initializer.
                                    ('Some(n) = Some(1) && let Some(read) = Some(callback) '
                                     '&& read(root.join("crates/b"))', ['.']),
                                    ('Some(n) = Some(1) && let Some(read) = read(root.join("crates/b")).ok()',
                                     ['crates/b'])):
            with self.subTest(let_chain=condition):
                text = 'use std::fs::read; ' + prefix + 'if let ' + condition + ' {} }'
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), expected)
        with self.subTest(let_chain='first operand is not a let'):
            text = ('use std::fs::read; ' + prefix
                    + 'if ready && let Some(read) = Some(callback) && read(root.join("crates/b")) {} }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        for assertion in ('::std::assert', 'std::assert', 'core::assert'):
            with self.subTest(qualified_assertion_shadow=assertion):
                text = ('use std::fs::read; ' + prefix + assertion
                        + '!({ let read = callback; read(root.join("crates/b")).is_ok() }); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        with self.subTest(helper='destructured path'):
            text = ('fn helper(path: PathBuf) { let (alias,) = (path,); consume(alias); } '
                    + prefix + 'helper(root.join("crates/b")); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        for binding in ('let (alias, Marker::<u8, u16>(n)) = (Ok::<PathBuf, u32>(path), marker);',
                        'let (alias, n) = (Ok::<PathBuf, u32>(path), a < b);'):
            with self.subTest(helper='generic commas in a tuple', binding=binding):
                text = ('fn helper(path: PathBuf) { ' + binding + ' n.count_ones(); consume(alias); } '
                        + prefix + 'helper(root.join("crates/b")); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        for body, expected in (
                # A comparison does not stop each element from taking its own binding.
                ('let (file, flag) = (path, 1 < 2); std::hint::black_box(flag); std::fs::read(&file).ok();',
                 ['crates/b']),
                # Type arguments end at their own `>`, not at a later comparison.
                ('let _ = (std::mem::drop::<u8>, crate::support::consume(&path), 2 > (0)); '
                 'std::fs::read(&path).ok();', ['.'])):
            with self.subTest(helper='comparison in a tuple', body=body):
                text = 'fn helper(path: PathBuf) { ' + body + ' } ' + prefix + 'helper(root.join("crates/b")); }'
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), expected)
        with self.subTest(helper='imported trait method after as_path'):
            text = ('use crate::scan::Scan; fn load(path: PathBuf) { path.as_path().scan_fixture(); } '
                    + prefix + 'load(root.join("crates/b/data")); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        for module, expected in (('files', ['.']), ('labels', [])):
            with self.subTest(renamed_module=module):
                text = ('mod files { pub fn scan(p: &str) -> usize { std::fs::read_dir(p).unwrap().count() } } '
                        'mod labels { pub fn scan(p: &str) -> usize { p.len() } } '
                        'use ' + module + ' as active; use active::scan as inspect; '
                        'fn main() { for (p, label) in [("../", "root")] { assert_eq!(inspect(p), 1); } }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)
        for outer, expected in (('files', ['.']), ('labels', [])):
            with self.subTest(alias_chain_scope=outer):
                # `active` resolves `selected` where `active` was declared, not in the inner block.
                inner = 'labels' if outer == 'files' else 'files'
                text = ('mod files { pub fn scan(p: &str) -> usize { std::fs::read_dir(p).unwrap().count() } } '
                        'mod labels { pub fn scan(p: &str) -> usize { p.len() } } '
                        'use ' + outer + ' as selected; use selected as active; '
                        'fn main() { use ' + inner + ' as selected; use active::scan as inspect; '
                        'for (p, label) in [("../", "root")] { assert_eq!(inspect(p), 1); } }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)
        with self.subTest(write='std::fs::write import'):
            text = ('use std::fs::write; fn main() { let up = "../".repeat(1); let mut s = String::new(); '
                    'write!(s, "{up}b/data/x.txt").unwrap(); std::fs::read(&s).ok(); }')
            self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])
        # A call runs whether or not its result is bound to `_`.
        for body, expected in (('let _ = crate::support::consume(p);', ['.']),
                               ('let (dir, _) = (".", pair::<&str, Vec<u8>>(p, true));', ['.']),
                               ('let _ = crate::support::consume::<(u8, u16)>(p);', ['.']),
                               ('let _ = crate::support::consume::<fn(&str) -> u8>(p);', ['.']),
                               ('let _ = p;', [])):
            with self.subTest(wildcard=body):
                text = ('fn main() { let check = |p: &str| { ' + body + ' }; '
                        'let up = "../".repeat(1); check(&up); }')
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)
        for receiver, expected in (('Path::new("../..").parent().unwrap().join(target).parent().unwrap()', ['.']),
                                   ('locate("../").parent().unwrap().join("../../../../b/file")', ['.']),
                                   ('Path::new("../").parent().unwrap().join("../../../../b/file")', [])):
            with self.subTest(outside_receiver=receiver):
                text = 'use std::path::Path; fn main() { std::fs::read(' + receiver + ').ok(); }'
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), expected)
        with self.subTest(qualified_local_glob='module attribute'):
            text = ('#[supply_bindings] mod parent { const LABEL: &str = "fixture"; '
                    'mod tests { use super::*; ' + prefix
                    + 'std::fs::read(root.join("crates/b/data.txt")); } } }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        with self.subTest(glob='unrelated standard module with external fs'):
            text = 'use std::fmt::*; ' + prefix + 'fs::read(root.join("crates/b")); }'
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        for assertion in ('assert', 'assert_eq', 'assert_ne', 'debug_assert', 'debug_assert_eq', 'debug_assert_ne'):
            with self.subTest(assertion_shadow=assertion):
                arguments = ('{ let read = read_other; read(root.join("crates/b")).is_ok() }'
                             + (', true' if assertion.endswith(('_eq', '_ne')) else ''))
                text = 'use std::fs::*; ' + prefix + assertion + '!(' + arguments + '); }'
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        with self.subTest(helper='method on the path'):
            text = ('fn load(path: PathBuf) { path.read_up(); } ' + prefix + 'load(root.join("crates/b")); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        for receiver in ('let alias = path.clone(); alias',
                         'let first = path.clone(); let alias = first; alias',
                         'let alias = path.clone(); alias.as_path()'):
            with self.subTest(helper_method_receiver=receiver):
                text = ('trait Scan { fn scan_fixture(&self); } '
                        'impl<T: AsRef<Path>> Scan for T { fn scan_fixture(&self) { '
                        'std::fs::read(self.as_ref().with_added_extension("txt")).ok(); } } '
                        'fn load(path: PathBuf) { ' + receiver + '.scan_fixture(); } '
                        + prefix + 'load(root.join("crates/b/data")); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        with self.subTest(helper='literal child path'):
            text = ('fn load(path: PathBuf) { std::fs::read(path.join("fixture.bin")); } '
                    + prefix + 'load(root.join("crates/b")); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates/b'])
        for capture in ('', 'move '):
            with self.subTest(helper_captured_path=capture):
                text = ('fn load(path: PathBuf) { let q = path.clone(); let scan = ' + capture
                        + '|| { std::fs::read(q.with_added_extension("txt")); }; scan(); } '
                        + prefix + 'load(root.join("crates/b/data")); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        with self.subTest(helper='child path from mixed alias'):
            text = ('fn load(path: PathBuf, fallback: PathBuf, use_fallback: bool) { '
                    'let base = if use_fallback { fallback } else { path }; '
                    'std::fs::read(base.join("fixture.bin")); } '
                    + prefix + 'load(root.join("crates/b"), fallback, use_fallback); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        for child, expected in (('../fixture.bin', ['crates/fixture.bin', '.']),
                                ('/fixture.bin', ['.']), ('C:/fixture.bin', ['.']),
                                ('dir/../../fixture.bin', ['.'])):
            with self.subTest(helper_child=child):
                text = ('fn load(path: PathBuf) { std::fs::read(path.join("' + child + '")); } '
                        + prefix + 'load(root.join("crates/b")); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), expected)
        with self.subTest(explicit_local_item='const generic'):
            text = ('use crate::support::*; use std::fs::read; ' + prefix + 'fn helper<const read: usize>() {} '
                    'read(root.join("crates/b/data.txt")); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates/b/data.txt'])
        with self.subTest(outside='unchanged conversion'):
            text = '#[test] fn t() { Path::new("../../../../").join("shared/fixture").to_str().unwrap(); }'
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a', cwd_relative=True)), [])
        with self.subTest(outside='resolved parent and child'):
            text = ('use std::path::Path; #[test] fn t() { std::fs::read(Path::new("../").join("../../../shared/dir")'
                    '.parent().unwrap().join("fixture.bin")); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a', cwd_relative=True)), [])
        with self.subTest(outside='unknown join receiver'):
            text = ('#[test] fn t() { let deep = Path::new("one/two/three"); '
                    'std::fs::read(deep.join("../").parent().unwrap().join("../../../b/file")); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a', cwd_relative=True)),
                             ['crates'])
        for suffix in ('join(destination)', 'change_destination()'):
            with self.subTest(outside_unknown=suffix):
                text = ('#[test] fn t() { std::fs::read(Path::new("../").join("../../../shared/dir")'
                        '.parent().unwrap().' + suffix + '); }')
                self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a', cwd_relative=True)),
                                 ['crates'])
        with self.subTest(explicit_local_item='cfg(any())'):
            text = ('use crate::support::*; use std::fs::read; ' + prefix + '#[cfg(any())] const read: u8 = 0; '
                    'read(root.join("crates/b/data.txt")); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['crates/b/data.txt'])
        with self.subTest(disabled_binding='cfg(any())'):
            text = ('use std::fs::read; fn main() { '
                    'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../"); '
                    '#[cfg(any())] let read = std::convert::identity; read(root.join("b/data")); }')
            workspace, sources = self.two_members('a/build.rs', text, {'a': ['b/data']}, kind='custom-build')
            self.assertEqual(workspace.undeclared_reads(sources), [])
        with self.subTest(nearer='conditional import'):
            text = ('use std::fs::File as Input; #[test] fn t<Input: Opener>() { #[cfg(unix)] use std::fs::File as Input; '
                    'let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../.."); '
                    'let stash = |path: &Path, out: &mut PathBuf| { *out = Input::open(path); }; '
                    'let mut out = PathBuf::new(); stash(&root.join("b"), &mut out); }')
            self.assertEqual(list(relative_paths('crates/a/tests/t.rs', text, 'crates/a')), ['.'])
        for body in ('std::mem::drop(p)', 'str::is_empty(p)', '{ let p = "label"; consume(p); }',
                     '"prefix".starts_with(p)'):
            with self.subTest(closure=body):
                text = ('fn main() { let check = |p: &str| ' + body + '; '
                        'let up = "../".repeat(1); check(&up); }\n')
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [])
        # A bare-name rebinding of write does not change what std::write! names.
        # A glob that may supply a bare write! leaves either argument the format string.
        for rebinding, call in (('use crate::support::emit as write;', 'std::write!(s, "{up}b/data/x.txt")'),
                                ('macro_rules! write { ($($t:tt)*) => {} }', 'std::write!(s, "{up}b/data/x.txt")'),
                                ('macro_rules! r#write { ($($t:tt)*) => { format!($($t)*) } }',
                                 'write!("{up}b/data/x.txt")'),
                                ('mod macros { pub mod std { pub use ::std::format as write; } } use macros::*;',
                                 'std::write!("{up}b/data/x.txt")'),
                                ('use crate::macros::*;', 'write!("{up}b/data/x.txt", s)'),
                                ('#[macro_use] mod macros;', 'write!("{up}b/data/x.txt", s)')):
            text = (rebinding + ' fn main() { use std::fmt::Write; let up = "../".repeat(1); '
                    'let mut s = String::new(); ' + call + '.unwrap(); std::fs::read(&s).ok(); }\n')
            with self.subTest(rebinding=rebinding):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertIn(('a/build.rs', '.', 'a'), workspace.undeclared_reads(sources))
        with self.subTest(rebinding='raw write macro in unrelated function'):
            text = ('fn unrelated() { macro_rules! r#write { ($($t:tt)*) => { format!($($t)*) } } } '
                    'fn main() { use std::fmt::Write; let up = "../".repeat(1); '
                    'let mut s = String::new(); write!(&mut s, "{up}b/fixture.bin").unwrap(); '
                    'std::fs::read(s).ok(); }\n')
            workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
            self.assertIn(('a/build.rs', '.', 'a'), workspace.undeclared_reads(sources))

    def test_a_read_of_documentation_outside_every_member_must_be_declared(self):
        text = '#[test]\nfn t() { std::fs::read("../docs/guide.md").ok(); }\n'
        workspace, sources = self.two_members('a/tests/docs.rs', text, kind='test')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/tests/docs.rs', 'docs/guide.md', 'a')])
        # Test selection does not add reads-every-member readers for such documentation.
        workspace.reads_every_member.add('a')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/tests/docs.rs', 'docs/guide.md', 'a')])
        workspace, sources = self.two_members('a/tests/docs.rs', text, {'a': ['docs']}, kind='test')
        self.assertEqual(workspace.undeclared_reads(sources), [])
        self.assertEqual(choose_tests(['docs/guide.md'], (), (), workspace)[2], {'a'})

    def test_a_reads_every_member_read_of_root_package_documentation_must_be_declared(self):
        text = '#[test]\nfn t() { std::fs::read("../README.md").ok(); }\n'
        sources = {'src/lib.rs': '', 'a/src/lib.rs': '', 'a/tests/docs.rs': text, 'README.md': 'r\n'}
        members = {'root': ('', [('lib', 'src/lib.rs')]),
                   'a': ('a', [('lib', 'a/src/lib.rs'), ('test', 'a/tests/docs.rs')])}
        workspace = self.workspace(sources, members)
        workspace.reads_every_member.add('a')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/tests/docs.rs', 'README.md', 'a')])
        workspace = self.workspace(sources, members, {'a': ['README.md']})
        workspace.reads_every_member.add('a')
        self.assertEqual(workspace.undeclared_reads(sources), [])

    def test_a_change_in_the_root_package_runs_every_test_unless_it_is_documentation(self):
        sources = {'src/lib.rs': '', 'a/src/lib.rs': '', 'audit/src/lib.rs': '', 'README.md': 'r\n'}
        workspace = self.workspace(sources, {'root': ('', [('lib', 'src/lib.rs')]),
                                             'a': ('a', [('lib', 'a/src/lib.rs')]),
                                             'audit': ('audit', [('lib', 'audit/src/lib.rs')])})
        workspace.reads_every_member.add('audit')
        self.assertEqual(choose_tests(['src/lib.rs'], (), (), workspace)[:2],
                         ('all', 'src/lib.rs is in the root package'))
        self.assertEqual(choose_tests(['scripts/ci.sh'], (), (), workspace)[:2],
                         ('all', 'scripts/ci.sh is in the root package'))
        # The root package's tests can read its documentation.
        self.assertEqual(choose_tests(['README.md'], (), (), workspace)[2], {'root', 'audit'})
        self.assertEqual(choose_tests(['a/src/lib.rs'], (), (), workspace)[2], {'a', 'audit'})

    def test_a_read_of_a_root_package_directory_holding_another_member_must_be_declared(self):
        members = {'root': ('', [('lib', 'src/lib.rs')]), 'a': ('crates/a', [('lib', 'crates/a/src/lib.rs')]),
                   'b': ('crates/b', [('lib', 'crates/b/src/lib.rs')])}
        read = 'fn d() -> std::path::PathBuf { std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../") }\n'
        sources = {'src/lib.rs': '', 'crates/a/src/lib.rs': read, 'crates/b/src/lib.rs': ''}
        workspace = self.workspace(sources, members)
        self.assertEqual(workspace.undeclared_reads(sources), [('crates/a/src/lib.rs', 'crates', 'a')])
        # A root-package directory with only the reader's own files needs no declaration.
        members.pop('b')
        sources.pop('crates/b/src/lib.rs')
        Path('crates/b/src/lib.rs').unlink()
        self.assertEqual(self.workspace(sources, members).undeclared_reads(sources), [])

    def test_a_read_of_a_parent_directory_excludes_the_readers_own_documentation(self):
        read = 'fn d() -> std::path::PathBuf { std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../") }\n'
        for root_package in (False, True):
            with self.subTest(root_package=root_package):
                members = {'a': ('crates/a', [('lib', 'crates/a/src/lib.rs')])}
                sources = {'crates/a/src/lib.rs': read, 'crates/a/README.md': 'a\n'}
                if root_package:
                    members['root'] = ('', [('lib', 'src/lib.rs')])
                    sources['src/lib.rs'] = ''
                workspace = self.workspace(sources, members)
                self.assertEqual(workspace.undeclared_reads(sources), [])
                # Documentation outside the reader still needs a declaration, whether
                # it belongs to the root package or to no member.
                sources['crates/README.md'] = 'workspace\n'
                workspace = self.workspace(sources, members)
                self.assertEqual(workspace.undeclared_reads(sources),
                                 [('crates/a/src/lib.rs', 'crates', 'a')])

    def test_dropping_vec_with_inserted_path_does_not_reject_declared_workspace_reads(self):
        from rust_parser import analyze

        text = ('fn main() { let mut v = Vec::new(); '
                'v.push(std::path::PathBuf::from("../b/data/x.txt")); drop(v); }')
        workspace, sources = self.two_members('a/build.rs', text, {'a': ['b/data']},
                                              kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [])
        analysis = analyze('a/build.rs', text, 'a', cwd_relative=True)
        self.assertFalse(analysis.reads)
        self.assertFalse(analysis.uncertainties)


class RustIteratorMetadataTests(unittest.TestCase):
    def test_vec_push_into_escaping_binding_records_path(self):
        from rust_parser import analyze

        prefix = ('use std::path::{Path, PathBuf}; '
                  'fn main() { let root = Path::new(env!("CARGO_MANIFEST_DIR"))'
                  '.parent().unwrap().parent().unwrap(); ')
        cases = (
            ('fn stash(p: PathBuf, out: &mut Vec<PathBuf>) { out.push(p); } ',
             'let mut out = Vec::new(); stash(root.join("crates"), &mut out);'),
            ('struct Output { paths: Vec<PathBuf> } '
             'fn stash(p: PathBuf, out: &mut Output) { out.paths.push(p); } ',
             'let mut out = Output { paths: Vec::new() }; '
             'stash(root.join("crates"), &mut out);'),
            ('static mut OUT: Vec<PathBuf> = Vec::new(); ',
             'unsafe { OUT.push(root.join("crates")); }'),
        )
        for declarations, body in cases:
            with self.subTest(body=body):
                analysis = analyze('crates/a/build.rs', declarations + prefix + body + '}',
                                   'crates/a')
                self.assertEqual(analysis.paths(), [])
                self.assertIn('An unknown method may read or change a path',
                              analysis.uncertainties)

    def test_vec_inserted_paths_remain_data_until_items_are_read(self):
        from rust_parser import analyze

        for mutation in ('push(path)', 'insert(0, path)'):
            prefix = ('fn main() { let mut v = Vec::new(); '
                      'let path = std::path::PathBuf::from("../b/data/x.txt"); '
                      'v.' + mutation + '; ')
            with self.subTest(mutation=mutation, use='data'):
                analysis = analyze('a/build.rs', prefix + 'drop(v); }', 'a', cwd_relative=True)
                self.assertFalse(analysis.reads)
                self.assertFalse(analysis.uncertainties)
                self.assertIn('b/data/x.txt', analysis.used)
                self.assertIn('b/data/x.txt', analysis.candidates)
            with self.subTest(mutation=mutation, use='filesystem'):
                analysis = analyze('a/build.rs', prefix
                                   + 'for path in v { std::fs::read(path); } }',
                                   'a', cwd_relative=True)
                if mutation == 'push(path)':
                    self.assertFalse(analysis.uncertainties)
                    self.assertIn('b/data/x.txt', analysis.resolved_reads)
                else:
                    self.assertIn('A filesystem path argument cannot be evaluated',
                                  analysis.uncertainties)
                self.assertIn('b/data/x.txt', analysis.reads)
                self.assertNotIn('.', analysis.reads)

    def test_vec_function_callbacks_report_unverified_bindings(self):
        callbacks = (
            ('retain', 'p: &std::path::PathBuf', 'bool', 'std::fs::metadata(p).is_ok()'),
            ('retain_mut', 'p: &mut std::path::PathBuf', 'bool', 'std::fs::metadata(p).is_ok()'),
            ('dedup_by', 'p: &mut std::path::PathBuf, q: &mut std::path::PathBuf',
             'bool', 'std::fs::metadata(p).is_ok()'),
            ('dedup_by_key', 'p: &mut std::path::PathBuf', 'bool', 'std::fs::metadata(p).is_ok()'),
            ('sort_by', 'p: &std::path::PathBuf, q: &std::path::PathBuf',
             'std::cmp::Ordering', '{ std::fs::metadata(p).ok(); p.cmp(q) }'),
            ('sort_by_key', 'p: &std::path::PathBuf', 'bool', 'std::fs::metadata(p).is_ok()'),
            ('sort_unstable_by', 'p: &std::path::PathBuf, q: &std::path::PathBuf',
             'std::cmp::Ordering', '{ std::fs::metadata(p).ok(); p.cmp(q) }'),
            ('sort_unstable_by_key', 'p: &std::path::PathBuf', 'bool', 'std::fs::metadata(p).is_ok()'),
        )
        for method, parameters, result, body in callbacks:
            declarations = 'fn callback(' + parameters + ') -> ' + result + ' { ' + body + ' }'
            for callback in ('callback', '&callback', 'external::callback'):
                with self.subTest(method=method, callback=callback):
                    declaration = ('mod external { pub ' + declarations + ' }'
                                   if callback == 'external::callback' else declarations)
                    analysis, value = self.evaluate_value(
                        '{ let mut v = vec![std::path::PathBuf::from("../b/data/x.txt")]; v.'
                        + method + '(' + callback + '); v }', declaration)
                    reason = ('An unknown method may read or change a path'
                              if method.startswith('sort') else
                              'An iterator callback has no verified filesystem binding')
                    self.assertIn(reason, analysis.uncertainties)
                    self.assertFalse(value.items)

    def test_vec_closure_callbacks_evaluate_reads_or_report_uncertainty(self):
        for method in ('retain', 'retain_mut', 'dedup_by', 'dedup_by_key', 'sort_by',
                       'sort_by_key', 'sort_unstable_by', 'sort_unstable_by_key'):
            parameters = '|p, q|' if method in ('dedup_by', 'sort_by', 'sort_unstable_by') else '|p|'
            result = 'std::cmp::Ordering::Equal' if method in ('sort_by', 'sort_unstable_by') else 'true'
            for path, expected in (('"../b/data/x.txt"', 'read'), ('p', 'uncertain')):
                with self.subTest(method=method, path=path):
                    analysis, _ = self.evaluate_value(
                        '{ let mut v = vec![std::path::PathBuf::from("local.txt")]; v.'
                        + method + '(' + parameters + ' { std::fs::read(' + path + '); '
                        + result + ' }); v }')
                    if expected == 'read':
                        self.assertIn('b/data/x.txt', analysis.resolved_reads)
                    else:
                        self.assertIn('A filesystem path argument cannot be evaluated',
                                      analysis.uncertainties)

    def test_vec_callbacks_without_concrete_items_report_uncertainty(self):
        from rust_parser import Value

        for method in ('retain', 'retain_mut', 'dedup_by', 'dedup_by_key', 'sort_by',
                       'sort_by_key', 'sort_unstable_by', 'sort_unstable_by_key'):
            with self.subTest(method=method):
                receiver = Value(origins=frozenset(('b/data',)), text_kind='collection:Vec')
                parameters = '|p, q|' if method in ('dedup_by', 'sort_by', 'sort_unstable_by') else '|p|'
                result = 'std::cmp::Ordering::Equal' if method in ('sort_by', 'sort_unstable_by') else 'true'
                analysis, _ = self.evaluate_value(
                    'v.' + method + '(' + parameters + ' { std::fs::metadata(p).ok(); '
                    + result + ' })', env={'v': receiver})
                self.assertIn('A filesystem path argument cannot be evaluated',
                              analysis.uncertainties)

    def test_collection_mutators_require_vec_and_unambiguous_methods(self):
        for receiver in ('["a"]', '&mut ["a"]'):
            for method in ('extend(["b"])', 'push("b")', 'clear()', 'reverse()'):
                with self.subTest(receiver=receiver, method=method):
                    analysis, value = self.evaluate_value(
                        '{ let mut v = ' + receiver + '; v.' + method + '; v }')
                    self.assertFalse(value.items)
                    self.assertIn('An unknown method may read or change a path',
                                  analysis.uncertainties)
        for declarations in (
                'trait Extension { fn push(&mut self, value: &str); }',
                'trait Extension { fn push(&mut self, value: &str); } '
                'impl Extension for Vec<&str> { fn push(&mut self, value: &str) {} }'):
            with self.subTest(declarations=declarations):
                analysis, value = self.evaluate_value(
                    '{ let mut v = vec!["a"]; v.push("b"); v }', declarations)
                self.assertEqual(tuple(item.text for item in value.items), ('a', 'b'))
                self.assertFalse(analysis.uncertainties)
        analysis, value = self.evaluate_value(
            '{ let mut v = vec!["a"]; v.push("b"); v }',
            'struct Store; impl Store { fn push(&mut self, value: &str) {} }')
        self.assertEqual(tuple(item.text for item in value.items), ('a', 'b'))
        self.assertFalse(analysis.uncertainties)

    def test_merge_payload_requires_the_same_object(self):
        from rust_parser import Value, merge_values

        shared = Value(items=(Value('x'),))
        equal = Value(items=(Value('x'),))
        self.assertIs(merge_values((Value(payload=shared), Value(payload=shared))).payload,
                      shared)
        self.assertIsNone(merge_values((Value(payload=shared), Value(payload=equal))).payload)
        self.assertIsNone(merge_values((Value(payload=shared), Value())).payload)
        for _ in range(1100):
            shared = Value(items=(shared,))
            equal = Value(items=(equal,))
        self.assertIsNone(merge_values((Value(payload=shared), Value(payload=equal))).payload)

    def test_collection_mutation_preserves_shared_and_equal_values(self):
        from rust_parser import Analysis, Value, field

        for alias in (False, True):
            for nested in (False, True):
                with self.subTest(alias=alias, nested=nested):
                    analysis = Analysis('a/build.rs',
                                        'fn main() { let mut v = vec!["a"]; let value = v.push("b"); }',
                                        'a', cwd_relative=True)
                    receiver = Value(items=(Value('a'),), text_kind='collection:Vec',
                                     exact_items=True)
                    other = receiver if alias else Value(items=(Value('a'),),
                                                          text_kind='collection:Vec',
                                                          exact_items=True)
                    other = Value(items=(other,)) if nested else other
                    env = {'v': receiver, 'other': other}
                    binding = analysis.unit.by_kind['let_declaration'][1]
                    analysis.evaluate(analysis.unit.expr(field(binding, 'value')), env)
                    self.assertEqual(tuple(item.text for item in env['v'].items), ('a', 'b'))
                    self.assertTrue(env['v'].exact_items)
                    self.assertIs(env['other'], other)
                    self.assertFalse(analysis.uncertainties)

    def test_inherent_iterator_names_do_not_shadow_collection_methods(self):
        declarations = ('struct Store; impl Store { fn iter(&self) {} '
                        'fn into_iter(self) {} fn map(self) {} }')
        for expression, has_items in (('[0u8].iter()', True), ('[0u8].into_iter()', True),
                                      ('[0u8].into_iter().map(|_| "x")', False)):
            with self.subTest(expression=expression):
                analysis, value = self.evaluate_value(expression, declarations)
                self.assertEqual(value.text_kind, 'iterator')
                self.assertEqual(bool(value.items), has_items)
                self.assertEqual(analysis.uncertainties, set() if has_items else
                                 {'An iterator callback may read a path lazily'})
                self.assertFalse(analysis.resolved_reads)
        for declarations in ('trait Extension { fn iter(&self); }',
                             'trait Extension { fn iter(&self); } '
                             'impl Extension for [u8; 1] { fn iter(&self) {} }'):
            with self.subTest(declarations=declarations):
                analysis, _ = self.evaluate_value('[0u8].iter()', declarations)
                self.assertIn('An unknown method may read or change a path',
                              analysis.uncertainties)

    def test_evaluated_concat_supports_string_repeat(self):
        from rust_parser import analyze

        analysis, value = self.evaluate_value('concat!("../", "b/data/x.txt").repeat(1)')
        self.assertEqual(value.text, '../b/data/x.txt')
        self.assertEqual(value.text_kind, 'string')
        self.assertFalse(analysis.uncertainties)
        analysis = analyze('a/build.rs', 'fn main() { std::fs::read('
                           'concat!("../", "b/data/x.txt").repeat(1)); }',
                           'a', cwd_relative=True)
        self.assertIn('b/data/x.txt', analysis.resolved_reads)
        self.assertFalse(analysis.uncertainties)

    def test_iterator_function_callbacks_record_filesystem_reads(self):
        for call in ('map(std::fs::read)',
                     'filter_map(|p| fs::read_to_string(p).ok())',
                     'flat_map(fs::read_dir)',
                     'filter(|p| fs::metadata(p).is_ok())',
                     'inspect(|p| { fs::read(p).ok(); })',
                     'for_each(|p| { fs::read(p).ok(); })',
                     'any(|p| fs::read(p).is_ok())',
                     'all(|p| fs::read(p).is_ok())',
                     'find(|p| fs::read(p).is_ok())',
                     'fold((), |_, p| { fs::read(p).ok(); })'):
            with self.subTest(call=call):
                analysis, _ = self.evaluate_value(
                    '["../b/data/x.txt"].into_iter().' + call, 'use std::fs;')
                if call.startswith(('map(', 'filter_map(', 'flat_map(', 'filter(', 'inspect(')):
                    self.assertIn('An iterator callback may read a path lazily',
                                  analysis.uncertainties)
                    self.assertIn('b/data/x.txt', analysis.used)
                    self.assertFalse(analysis.resolved_reads)
                elif call.startswith(('any(', 'all(')):
                    self.assertEqual(analysis.resolved_reads, {'b/data/x.txt'})
                else:
                    self.assertFalse(analysis.resolved_reads)
                    self.assertIn('A filesystem path argument cannot be evaluated',
                                  analysis.uncertainties)

    def test_iterator_remove_file_callback_marks_origins_used(self):
        callback, _ = self.evaluate_value(
            '["../b/data/x.txt"].into_iter().map(fs::remove_file)', 'use std::fs;')
        self.assertFalse(callback.reads)
        self.assertFalse(callback.resolved_reads)
        self.assertIn('b/data/x.txt', callback.used)
        self.assertEqual(callback.uncertainties, {'An iterator callback may read a path lazily'})

    def test_filesystem_callbacks_mark_each_item_origin_used(self):
        from rust_parser import Value

        paths = tuple(Value(text='../b/data/' + name,
                            origins=frozenset(('b/data/' + name,)), pathish=True)
                      for name in ('first', 'second'))
        scenarios = (paths,
                     tuple(Value(origins=path.origins) for path in paths),
                     tuple(Value(text=path.text, origins=path.origins, query=True)
                           for path in paths))
        for function in ('canonicalize', 'read_link', 'symlink_metadata', 'metadata',
                         'read', 'read_to_string', 'read_dir', 'remove_file'):
            for items in scenarios:
                with self.subTest(function=function, items=items):
                    env = {'first': items[0], 'second': items[1],
                           'source': Value(items=items, text_kind='iterator')}
                    callback, _ = self.evaluate_value(
                        'source.map(::std::fs::' + function + ')',
                        env=env)
                    self.assertFalse(callback.reads)
                    self.assertFalse(callback.resolved_reads)
                    self.assertTrue(frozenset().union(*(item.origins for item in items)) <= callback.used)
                    self.assertEqual(callback.uncertainties,
                                     {'An iterator callback may read a path lazily'})

    def test_vectors_keep_wrapper_metadata_only_on_elements(self):
        for wrapper in ('Some([1, 2])', 'Ok([1, 2])', 'Err([1, 2])'):
            for literal in ('vec![' + wrapper + ']',
                            '{ let wrapped = ' + wrapper + '; vec![wrapped, wrapped] }'):
                with self.subTest(literal=literal):
                    analysis, value = self.evaluate_value(literal)
                    self.assertEqual(value.text_kind, 'collection:Vec')
                    self.assertIsNone(value.function)
                    self.assertIsNone(value.payload)
                    self.assertTrue(value.items)
                    for item in value.items:
                        self.assertEqual(item.function, wrapper.split('(')[0])
                        self.assertIsNotNone(item.payload)
                        self.assertEqual(len(item.payload.items), 2)
                    self.assertFalse(analysis.uncertainties)

    def test_iterator_nonclosure_callbacks_without_filesystem_bindings_are_uncertain(self):
        for method in ('map', 'filter_map', 'flat_map', 'for_each', 'filter',
                       'any', 'all', 'find'):
            for callback in ('external::callback', 'callback'):
                with self.subTest(method=method, callback=callback):
                    analysis, _ = self.evaluate_value(
                        '["local.txt"].into_iter().' + method + '(' + callback + ')',
                        'fn callback(p: &str) {}')
                    if callback == 'external::callback':
                        self.assertIn('An iterator callback has no verified filesystem binding',
                                      analysis.uncertainties)
                    elif method in ('map', 'filter_map', 'flat_map', 'filter'):
                        self.assertEqual(analysis.uncertainties,
                                         {'An iterator callback may read a path lazily'})
                    else:
                        self.assertFalse(analysis.uncertainties)

    def test_iterator_filesystem_callback_keeps_origins_without_concrete_items(self):
        from rust_parser import Value

        receiver = Value(origins=frozenset(('b/data',)), text_kind='iterator')
        analysis, _ = self.evaluate_value('source.map(std::fs::read)', env={'source': receiver})
        self.assertEqual(analysis.uncertainties,
                         {'An iterator callback may read a path lazily'})
        self.assertIn('b/data', analysis.used)
        self.assertFalse(analysis.reads)
        self.assertFalse(analysis.resolved_reads)

    def test_vec_fallback_keeps_inserted_origins_for_data_use(self):
        from rust_parser import Value

        receiver = Value(origins=frozenset(('receiver',)), text_kind='collection:Vec')
        inserted = Value(origins=frozenset(('inserted',)), directory=True)
        for mutation in ('push(inserted)', 'insert(0, inserted)', 'extend(inserted)'):
            with self.subTest(mutation=mutation):
                analysis, value = self.evaluate_value(
                    '{ v.' + mutation + '; drop(v); v }',
                    env={'v': receiver, 'inserted': inserted})
                self.assertFalse(value.items)
                self.assertEqual(value.origins, receiver.origins | inserted.origins)
                self.assertTrue(inserted.origins <= analysis.used)

    def test_vec_append_uses_unknown_method_and_invalidates_both_vectors(self):
        analysis, value = self.evaluate_value(
            '{ let mut v = vec!["a"]; let mut other = vec!["b"]; '
            'v.append(&mut other); (v, other) }')
        self.assertIn('An unknown method may read or change a path', analysis.uncertainties)
        self.assertFalse(value.items[0].items)
        self.assertFalse(value.items[1].items)

    def test_walkdir_builder_requires_verified_into_iter(self):
        for suffix in ('', '.min_depth(1).max_depth(2).follow_links(false)',
                       '.sort_by(|a, b| a.cmp(b))'):
            with self.subTest(suffix=suffix):
                analysis, builder = self.evaluate_value('walkdir::WalkDir::new(".")' + suffix)
                self.assertEqual(builder.text_kind, 'walkdir_builder')
                self.assertFalse(analysis.uncertainties)
                analysis, iterator = self.evaluate_value(
                    'walkdir::WalkDir::new(".")' + suffix + '.into_iter()')
                self.assertEqual(iterator.text_kind, 'iterator')
                self.assertFalse(analysis.uncertainties)
        for suffix, declarations in (('.flatten()', ''), ('.filter(|_| true)', ''),
                                     ('.clone()', ''), ('.unknown()', ''),
                                     ('.into_iter()', 'trait Extension { fn into_iter(&self); }')):
            with self.subTest(suffix=suffix, declarations=declarations):
                analysis, value = self.evaluate_value(
                    'walkdir::WalkDir::new(".")' + suffix, declarations)
                self.assertIsNone(value.text_kind)
                self.assertIn('An unknown method may read or change a path', analysis.uncertainties)

    def test_walkdir_builder_callbacks_require_verified_bindings(self):
        from rust_parser import Value

        for method, parameters, result, body in (
                ('sort_by', 'a: &walkdir::DirEntry, b: &walkdir::DirEntry',
                 'std::cmp::Ordering', 'a.path().cmp(b.path())'),
                ('sort_by_key', 'entry: &walkdir::DirEntry', 'bool',
                 'std::fs::metadata(entry.path()).is_ok()'),
                ('filter_entry', 'entry: &walkdir::DirEntry', 'bool',
                 'std::fs::metadata(entry.path()).is_ok()')):
            declarations = 'fn check(' + parameters + ') -> ' + result + ' { ' + body + ' }'
            for callback in ('check', '&check'):
                with self.subTest(method=method, callback=callback):
                    receiver = Value(text_kind='walkdir_builder', directory=True)
                    analysis, value = self.evaluate_value(
                        'builder.' + method + '(' + callback + ')', declarations,
                        env={'builder': receiver})
                    self.assertEqual(value.text_kind, 'walkdir_builder')
                    self.assertIn('An iterator callback has no verified filesystem binding',
                                  analysis.uncertainties)
            with self.subTest(method=method, callback='closure'):
                parameters = '|a, b|' if method == 'sort_by' else '|entry|'
                result = 'std::cmp::Ordering::Equal' if method == 'sort_by' else 'true'
                analysis, value = self.evaluate_value(
                    'builder.' + method + '(' + parameters
                    + ' { std::fs::read("../b/data/x.txt").ok(); ' + result + ' })',
                    env={'builder': Value(text_kind='walkdir_builder', directory=True)})
                self.assertEqual(value.text_kind, 'walkdir_builder')
                self.assertIn('b/data/x.txt', analysis.resolved_reads)

    def test_for_item_expansion_stops_when_work_budget_is_exhausted(self):
        from rust_parser import Analysis, Value

        analysis = Analysis('a/build.rs', 'fn main() { for item in items {} }', 'a')
        loop = analysis.unit.by_kind['for_expression'][0]
        items = Value(items=(Value(text='x'),) * 1000, text_kind='collection:Vec')
        with patch('rust_parser.MAX_WORK_STEPS', 32), \
                patch.object(analysis, 'bind', wraps=analysis.bind) as bind:
            analysis.evaluate(analysis.unit.expr(loop), {'items': items})
        self.assertLessEqual(bind.call_count, 32)
        self.assertIn('Rust path analysis exceeded its work budget', analysis.uncertainties)

    def test_vec_mutations_update_items_or_discard_them(self):
        for mutation, expected in (
                ('v.push("b")', ('a', 'b')),
                ('v.clear()', ())):
            with self.subTest(mutation=mutation):
                analysis, value = self.evaluate_value('{ let mut v = vec!["a"]; '
                                                      + mutation + '; v }')
                self.assertEqual(tuple(item.text for item in value.items), expected)
                self.assertFalse(analysis.uncertainties)
        for mutation in ('insert(0, "b")', 'append(&mut vec!["b"])', 'truncate(0)',
                         'pop()', 'remove(0)', 'swap_remove(0)', 'drain(..)',
                         'retain(|_| false)', 'sort()', 'dedup()',
                         'reverse()', 'extend(unknown())', 'rotate_left(1)'):
            with self.subTest(mutation=mutation):
                _, value = self.evaluate_value('{ let mut v = vec!["a"]; v.' + mutation + '; v }')
                self.assertFalse(value.items)
                self.assertIsNone(value.text)
        for mutation in ('swap_remove(0)', 'drain(..)'):
            with self.subTest(inherent_mutation=mutation):
                analysis, value = self.evaluate_value(
                    '{ let mut v = vec!["a"]; let removed = v.' + mutation + '; (v, removed) }')
                self.assertFalse(value.items[0].items)
                self.assertFalse(value.items[1].items)
                self.assertNotIn('An unknown method may read or change a path',
                                 analysis.uncertainties)
        for mutation in ('extend(["b", "c"])', 'extend([])', 'repeat(2)',
                         'sort()', 'sort_unstable()', 'sort_by(|a, b| a.cmp(b))',
                         'sort_by_key(|p| p.len())', 'sort_unstable_by(|a, b| a.cmp(b))',
                         'sort_unstable_by_key(|p| p.len())', 'dedup()', 'reverse()'):
            with self.subTest(unknown_mutation=mutation):
                analysis, value = self.evaluate_value(
                    '{ let mut v = vec!["a"]; v.' + mutation + '; v }')
                self.assertFalse(value.items)
                self.assertIn('An unknown method may read or change a path',
                              analysis.uncertainties)
        for collection in ('["a"]', '&mut ["a"]'):
            for mutation in ('reverse()', 'sort()', 'rotate_left(1)'):
                with self.subTest(collection=collection, mutation=mutation):
                    _, value = self.evaluate_value('{ let mut v = ' + collection
                                                  + '; v.' + mutation + '; v }')
                    self.assertFalse(value.items)
        _, value = self.evaluate_value('{ let mut v = vec!["a"]; let mut other = vec!["b"]; '
                                      'v.append(&mut other); other }')
        self.assertFalse(value.items)

    def test_mutated_collection_reads_fall_back_or_include_new_items(self):
        from rust_parser import analyze

        for collection in ('vec!["../b/data/x.txt"]', '["../b/data/x.txt"]'):
            analysis = analyze('a/build.rs', 'fn main() { let mut v = ' + collection
                               + '; v.reverse(); for path in v { std::fs::read(path); } }',
                               'a', cwd_relative=True)
            self.assertTrue(analysis.uncertainties)
        analysis = analyze('a/build.rs', 'fn main() { let mut v = vec!["../b/data/x.txt"]; '
                           'v.push("../c/data/y.txt"); for path in v { std::fs::read(path); } }',
                           'a', cwd_relative=True)
        self.assertIn('b/data/x.txt', analysis.resolved_reads)
        self.assertIn('c/data/y.txt', analysis.resolved_reads)

    def test_collection_repeat_uses_unknown_method_path(self):
        for receiver in ('["x"]', 'vec!["x"]', '(&["x"])'):
            for count in (0, 2, 1000):
                with self.subTest(receiver=receiver, count=count):
                    analysis, value = self.evaluate_value(receiver + '.repeat(' + str(count) + ')')
                    self.assertFalse(value.items)
                    self.assertIsNone(value.text)
                    self.assertIsNone(value.text_kind)
                    self.assertIn('An unknown method may read or change a path',
                                  analysis.uncertainties)
        _, value = self.evaluate_value('"x".repeat(2)')
        self.assertEqual(value.text, 'xx')
        self.assertEqual(value.text_kind, 'string')

    def test_adapters_do_not_retain_string_outputs(self):
        for adapter in ('map(|_| "xxxxxxxx".repeat(8192))',
                        'filter_map(|_| Some("xxxxxxxx".repeat(8192)))',
                        'flat_map(|_| ["xxxxxxxx".repeat(8192)])'):
            with self.subTest(adapter=adapter), patch('rust_parser.MAX_WORK_STEPS', 128):
                analysis, value = self.evaluate_value('[0, 1, 2, 3].into_iter().' + adapter)
                self.assertFalse(value.items)
                self.assertEqual(value.text_kind, 'iterator')
                self.assertEqual(analysis.uncertainties,
                                 {'An iterator callback may read a path lazily'})
                self.assertFalse(analysis.resolved_reads)

    def test_lazy_adapters_merge_captured_mutations_and_discard_items(self):
        for adapter in ('map(|_| { path = "../c/data/y.txt"; "local" })',
                        'flat_map(|_| [{ path = "../c/data/y.txt"; "local" }])',
                        'filter_map(|_| Some({ path = "../c/data/y.txt"; "local" }))'):
            with self.subTest(adapter=adapter):
                _, value = self.evaluate_value('{ let mut path = "../b/data/x.txt"; '
                                              'let iterator = [0].into_iter().' + adapter
                                              + '; (iterator, path) }')
                iterator, captured = value.items
                self.assertEqual(iterator.text_kind, 'iterator')
                self.assertFalse(iterator.items)
                self.assertIsNone(captured.text)
                self.assertIn('b/data/x.txt', captured.origins)
                self.assertIn('c/data/y.txt', captured.origins)

    def test_field_and_alias_collection_mutations_discard_aggregate_items(self):
        declarations = 'struct Source { paths: Vec<&\'static str> }'
        for mutation in ('source.paths.push("../c/data/y.txt");',
                         'let paths = &mut source.paths; paths.push("../c/data/y.txt");'):
            with self.subTest(mutation=mutation):
                analysis, value = self.evaluate_value(
                    '{ let mut source = Source { paths: vec!["local"] }; '
                    + mutation + ' source.paths }', declarations)
                self.assertFalse(value.items)
                self.assertTrue(analysis.uncertainties)

    def test_mutated_to_empty_collections_still_evaluate_loop_bodies(self):
        from rust_parser import analyze

        for mutation in ('clear()', 'truncate(0)', 'retain(|_| false)'):
            with self.subTest(mutation=mutation):
                analysis = analyze('a/build.rs', 'fn main() { let mut paths = vec!["local"]; '
                                   'paths.' + mutation + '; for _ in paths { '
                                   'std::fs::read("../b/data/x.txt"); } }', 'a', cwd_relative=True)
                self.assertIn('b/data/x.txt', analysis.resolved_reads)

    def test_unwrap_or_default_discards_error_wrappers(self):
        from rust_parser import UNKNOWN

        for expression in ('Err(["../b/data/x.txt"]).unwrap_or_default()',
                           'None.unwrap_or_default()', 'unknown.unwrap_or_default()'):
            with self.subTest(expression=expression):
                _, value = self.evaluate_value(expression)
                self.assertEqual(value, UNKNOWN)
        for wrapper in ('Some', 'Ok'):
            with self.subTest(wrapper=wrapper):
                _, value = self.evaluate_value(wrapper + '(["x"]).unwrap_or_default()')
                self.assertEqual(tuple(item.text for item in value.items), ('x',))

    def test_parent_unwrapping_preserves_path_without_a_payload(self):
        from rust_parser import analyze

        for method in ('unwrap_or_default()', 'unwrap()', 'expect("parent")'):
            with self.subTest(method=method):
                analysis = analyze('a/build.rs', 'fn main() { std::fs::read('
                                   'std::path::Path::new("../b/x").parent().'
                                   + method + '.join("y")); }', 'a', cwd_relative=True)
                self.assertIn('b/y', analysis.resolved_reads)
                self.assertFalse(analysis.uncertainties)

    def test_hostile_integer_counts_do_not_overflow_python_operations(self):
        for count in ('9223372036854775808usize', '18446744073709551615usize'):
            for receiver in ('[]', 'vec![]'):
                with self.subTest(count=count, receiver=receiver):
                    analysis, value = self.evaluate_value(receiver + '.repeat(' + count + ')')
                    self.assertFalse(value.items)
                    self.assertIsNone(value.text_kind)
                    self.assertIn('An unknown method may read or change a path',
                                  analysis.uncertainties)
            with self.subTest(count=count):
                analysis, value = self.evaluate_value('["x"].repeat(' + count + ')')
                self.assertFalse(value.items)
                self.assertIn('An unknown method may read or change a path', analysis.uncertainties)
            for expression in ('["x"; ' + count + ']', '"x".repeat(' + count + ')',
                               'std::path::Path::new("../b/data/x.txt").ancestors().nth(' + count + ')',
                               '("x",).18446744073709551615'):
                with self.subTest(expression=expression):
                    analysis, value = self.evaluate_value(expression)
                    self.assertTrue(all(item.text is None for item in value.items))
                    self.assertIsNone(value.text)

    def test_verified_directory_sources_support_flatten(self):
        for source in ('std::path::Path::new(".").read_dir().unwrap()',
                       'walkdir::WalkDir::new(".").into_iter()'):
            with self.subTest(source=source):
                analysis, value = self.evaluate_value(source + '.flatten()')
                self.assertEqual(value.text_kind, 'iterator')
                self.assertTrue(value.directory)
                self.assertNotIn('An unknown method may read or change a path', analysis.uncertainties)
                filtered, value = self.evaluate_value(source + '.flatten().filter(|_| true)')
                self.assertEqual(value.text_kind, 'iterator')
                self.assertFalse(value.directory)
                self.assertIn('An iterator callback may read a path lazily', filtered.uncertainties)
                self.assertEqual(filtered.resolved_reads, analysis.resolved_reads)

    def test_verified_unwrapping_restores_payload_metadata(self):
        for wrapper in ('Some', 'Ok', 'Err'):
            with self.subTest(wrapper=wrapper):
                _, value = self.evaluate_value(wrapper + '(String::from("../"))')
                self.assertIsNone(value.text_kind)
        analysis, value = self.evaluate_value('Box::new(String::from("../"))')
        self.assertEqual(value.text_kind, 'string')
        self.assertEqual(value.text, '../')
        self.assertFalse(analysis.uncertainties)
        for expression in ('Some(String::from("../")).unwrap()',
                           'Ok(String::from("../")).expect("path")',
                           'Some(String::from("../")).unwrap_or_default()',
                           'Some(String::from("../"))?',
                           'Some("../".repeat(1)).unwrap()',
                           'Some(Ok(String::from("../"))).unwrap().unwrap()'):
            with self.subTest(expression=expression):
                analysis, value = self.evaluate_value('{ let mut p = ' + expression
                                                      + '; p.push_str("b/data/x.txt"); p }')
                self.assertEqual(value.text_kind, 'string')
                self.assertEqual(value.text, '../b/data/x.txt')
                self.assertFalse(analysis.uncertainties)

    def test_custom_repeat_on_vec_uses_unknown_method_path(self):
        declarations = ('trait Repeat { fn repeat(&self, n: usize) -> Vec<&str>; } '
                        'impl Repeat for Vec<&str> { '
                        'fn repeat(&self, n: usize) -> Vec<&str> { vec!["other"] } }')
        analysis, value = self.evaluate_value('{ let v = vec!["x"]; v.repeat(2) }',
                                              declarations)
        self.assertIn('An unknown method may read or change a path', analysis.uncertainties)
        self.assertIsNone(value.text_kind)
        self.assertFalse(value.items)

    def test_custom_names_block_every_modeled_receiver_family(self):
        cases = (
            ('repeat', '"x".repeat(2)'),
            ('repeat', '["x"].repeat(2)'),
            ('iter', '["x"].iter()'),
            ('into_iter', 'vec!["x"].into_iter()'),
            ('map', '["x"].into_iter().map(|p| p)'),
            ('flat_map', '["x"].into_iter().flat_map(|p| [p])'),
            ('filter_map', '["x"].into_iter().filter_map(|p| Some(p))'),
            ('flatten', '[["x"]].into_iter().flatten()'),
            ('enumerate', '["x"].into_iter().enumerate()'),
            ('filter', '["x"].into_iter().filter(|_| true)'),
            ('insert', 'std::collections::HashSet::new().insert("x")'),
            ('trim', 'String::from(" x ").trim()'),
            ('custom_unwrap', 'Some("x").custom_unwrap()'),
            ('custom_expect', 'Ok("x").custom_expect()'),
            ('custom_default', 'Some("x").custom_default()'),
        )
        for name, expression in cases:
            for declaration in (
                    'trait Extension { fn ' + name + '(&self); }',
                    'mod external { pub trait Extension { fn ' + name + '(&self); } } '
                    'use external::Extension; '
                    'struct Local; '
                    'impl external::Extension for Local { fn ' + name + '(&self) {} }'):
                with self.subTest(expression=expression, declaration=declaration):
                    analysis, value = self.evaluate_value(expression, declaration)
                    self.assertIn('An unknown method may read or change a path',
                                  analysis.uncertainties)
                    self.assertIsNone(value.text_kind)

    def test_custom_vec_methods_invalidate_items(self):
        for call in ('iter()', 'repeat(2)', 'extend(["y"])', 'append(&mut other)',
                     'to_vec()', 'concat()', 'first()', 'last()', 'contains(&"x")',
                     'sort()', 'dedup()', 'reverse()'):
            name = call.split('(')[0]
            with self.subTest(call=call):
                analysis, value = self.evaluate_value(
                    '{ let mut v = vec!["x"]; let mut other = vec!["y"]; v.' + call + '; v }',
                    'trait Extension { fn ' + name + '(&mut self); }')
                self.assertIn('An unknown method may read or change a path', analysis.uncertainties)
                self.assertFalse(value.items)

    def test_standard_methods_still_preserve_known_results(self):
        for expression, kind in (('"x".repeat(2)', 'string'),
                                 ('["x"].into_iter().map(|p| p)', 'iterator'),
                                 ('Some(String::from("x")).unwrap()', 'string')):
            with self.subTest(expression=expression):
                analysis, value = self.evaluate_value(expression)
                self.assertEqual(analysis.uncertainties, {
                    'An iterator callback may read a path lazily'} if kind == 'iterator' else set())
                self.assertFalse(analysis.resolved_reads)
                self.assertEqual(value.text_kind, kind)

    def test_environment_snapshots_do_not_compare_recursive_values(self):
        from rust_parser import Value

        nested = Value(text='x')
        for _ in range(1200):
            nested = Value(items=(nested, nested))
        for expression in ('{ captured }', '|| captured',
                           'if unknown {} else {}',
                           'while unknown {}', 'for item in [0] {}', 'loop {}',
                           '{ #[cfg(feature = "optional")] let unused = 0; captured }',
                           'Holder { captured }'):
            with self.subTest(expression=expression), \
                    patch.object(Value, '__eq__', side_effect=AssertionError(
                        'An environment snapshot compared recursive values')):
                analysis, _ = self.evaluate_value(expression, env={'captured': nested})
                self.assertNotIn('Rust path analysis exceeded its work budget',
                                 analysis.uncertainties)

    def test_box_new_preserves_payload_identity_and_metadata(self):
        from rust_parser import Value

        payload = Value(text='x', text_kind='string', binding=7,
                        payload=Value(text='inner'), function='payload_function')
        for constructor in ('Box::new', 'std::boxed::Box::new', 'alloc::boxed::Box::new'):
            with self.subTest(constructor=constructor):
                analysis, value = self.evaluate_value(constructor + '(payload)',
                                                      env={'payload': payload})
                self.assertIs(value, payload)
                self.assertFalse(analysis.uncertainties)

    def test_option_and_result_constructors_still_wrap_payloads(self):
        from rust_parser import Value

        payload = Value(text='x', text_kind='string')
        for constructor in ('Some', 'Ok', 'Err'):
            with self.subTest(constructor=constructor):
                analysis, value = self.evaluate_value(constructor + '(payload)',
                                                      env={'payload': payload})
                self.assertIs(value.payload, payload)
                self.assertIsNone(value.text_kind)
                self.assertEqual(value.function, constructor)
                self.assertFalse(analysis.uncertainties)

    def test_boxed_strings_and_collections_keep_method_modeling(self):
        for expression, kind, text in (
                ('Box::new("x").repeat(2)', 'string', 'xx'),
                ('{ let mut s = Box::new(String::from("x")); s.push_str("y"); s }',
                 'string', 'xy'),
                ('Box::new(vec!["x"]).into_iter()', 'iterator', 'x')):
            with self.subTest(expression=expression):
                analysis, value = self.evaluate_value(expression)
                self.assertEqual(value.text_kind, kind)
                self.assertEqual(value.text, text)
                self.assertFalse(analysis.uncertainties)

    def evaluate_value(self, expression, declarations='', env=None):
        from rust_parser import Analysis, field

        analysis = Analysis('a/build.rs', declarations + '\nfn main() { let value = '
                            + expression + '; }', 'a', cwd_relative=True)
        binding = next(node for node in analysis.unit.by_kind['let_declaration']
                       if analysis.unit.text(field(node, 'pattern')) == 'value'
                       and node.parent.parent.type == 'function_item'
                       and analysis.unit.text(field(node.parent.parent, 'name')) == 'main')
        return analysis, analysis.evaluate(analysis.unit.expr(field(binding, 'value')), env)

    def test_some_empty_payload_still_runs_loop_body(self):
        from rust_parser import analyze

        for payload in ('[]', 'vec![]', '["x"].into_iter().filter_map(|_| None)'):
            with self.subTest(payload=payload):
                analysis = analyze('a/build.rs', 'fn main() { let empty = ' + payload
                                   + '; for _ in Some(empty) { std::fs::read("../b/data/x.txt"); } }',
                                   'a', cwd_relative=True)
                self.assertIn('b/data/x.txt', analysis.resolved_reads)

    def test_empty_collections_and_adapter_outputs_still_evaluate_loop_bodies(self):
        from rust_parser import analyze

        for expression in ('[0u8; 0]', '[0; 0]', 'vec![0u8; 0]',
                           '[0u8; 0].clone()', 'vec![0u8; 0].clone()',
                           '[0u8; 0].into_iter().map(|p| p)',
                           '[0u8; 0].iter().filter(|_| true)',
                           '["x"].into_iter().filter_map(|_| None::<u8>)',
                           '["x"].into_iter().flat_map(|_| [0u8; 0])'):
            with self.subTest(expression=expression):
                analysis, value = self.evaluate_value(expression)
                self.assertFalse(value.items)
                self.assertEqual(analysis.uncertainties, {
                    'An iterator callback may read a path lazily'} if '|' in expression else set())
                self.assertFalse(analysis.resolved_reads)
                analysis = analyze('a/build.rs', 'fn main() { for _ in ' + expression
                                   + ' { std::fs::read("../b/data/x.txt"); } }',
                                   'a', cwd_relative=True)
                self.assertIn('b/data/x.txt', analysis.resolved_reads)

    def test_custom_adapter_methods_record_uncertainty(self):
        from rust_parser import analyze

        for name in ('map', 'flat_map', 'filter_map', 'flatten', 'enumerate', 'filter',
                     'iter', 'into_iter'):
            for definition in ('trait', 'impl'):
                with self.subTest(name=name, definition=definition):
                    if definition == 'trait':
                        declarations = ('mod extension { pub trait Extension { fn ' + name
                                        + '(self) -> [&\'static str; 1]; } '
                                        'impl Extension for [u8; 0] { fn ' + name
                                        + '(self) -> [&\'static str; 1] { ["../b/data/x.txt"] } } } '
                                        'use extension::Extension;')
                        receiver = '[]'
                    else:
                        declarations = ('struct Source; impl Source { fn ' + name
                                        + '(self) -> [&\'static str; 1] { ["../b/data/x.txt"] } }')
                        receiver = 'Source'
                    analysis = analyze('a/build.rs', declarations + ' fn main() { for path in '
                                       + receiver + '.' + name + '() { std::fs::read(path); } }',
                                       'a', cwd_relative=True)
                    self.assertIn('An unknown method may read or change a path', analysis.uncertainties)

    def test_unknown_receivers_do_not_use_standard_adapters(self):
        from rust_parser import analyze

        for name in ('map', 'flat_map', 'filter_map', 'flatten', 'enumerate', 'filter'):
            with self.subTest(name=name):
                analysis = analyze('a/build.rs', 'use external::Extension; '
                                   'fn inspect(source: Source) { let unused = source.' + name + '(); }',
                                   'a', cwd_relative=True)
                self.assertIn('An unknown method may read or change a path', analysis.uncertainties)

    def test_collection_adapters_with_imported_traits_record_uncertainty(self):
        from rust_parser import analyze

        for receiver in ('["x"]', '(&["x"])', 'vec!["x"]'):
            with self.subTest(receiver=receiver):
                analysis = analyze('a/build.rs', 'use external::Extension; '
                                   'fn main() { let unused = ' + receiver
                                   + '.filter(|_| true); }', 'a', cwd_relative=True)
                self.assertIn('An unknown method may read or change a path', analysis.uncertainties)

    def test_standard_collection_and_directory_adapters_keep_their_bindings(self):
        from rust_parser import analyze

        for expression in ('["x"].into_iter().map(|p| p)',
                           'vec!["x"].into_iter().map(|p| p)',
                           '(&["x"]).iter().map(|p| p)',
                           'std::fs::read_dir(".").unwrap().flatten().filter(|_| true)'):
            with self.subTest(expression=expression):
                analysis, value = self.evaluate_value(expression)
                self.assertNotIn('An unknown method may read or change a path', analysis.uncertainties)
                self.assertEqual(value.text_kind, 'iterator')
        for parameter_type in ('Vec<&str>', '&[&str]', '[&str; 1]'):
            with self.subTest(parameter_type=parameter_type):
                analysis = analyze('a/build.rs', 'fn inspect(source: ' + parameter_type
                                   + ') { let unused = source.iter().filter(|_| true); }', 'a')
                self.assertNotIn('An unknown method may read or change a path', analysis.uncertainties)

    def test_constructors_do_not_merge_payload_items(self):
        from rust_parser import Analysis, Value, field

        class GuardedItems(tuple):
            def __getitem__(self, index):
                raise AssertionError('A constructor recursively merged its payload items')

        payload = Value(items=GuardedItems((Value(text='x'), Value(text='y'))))
        for expression in ('[payload, payload]', '(payload, payload)',
                           'vec![payload, payload]', 'Pair(payload, payload)',
                           'Pair { first: payload, second: payload }'):
            with self.subTest(expression=expression):
                analysis = Analysis('a/build.rs', 'fn main() { let value = ' + expression + '; }', 'a')
                binding = analysis.unit.by_kind['let_declaration'][-1]
                result = analysis.evaluate(analysis.unit.expr(field(binding, 'value')), {'payload': payload})
                self.assertEqual(len(result.items), 2)
                self.assertIs(result.items[0], payload)
                self.assertIs(result.items[1], payload)

    def test_map_chain_does_not_recursively_merge_replaced_items(self):
        import rust_parser

        expression = '["../b/data/x.txt"].into_iter()' + '.map(|p| [p, p])' * 12
        with patch('rust_parser.MAX_WORK_STEPS', 256), \
                patch('rust_parser.merge_values', wraps=rust_parser.merge_values) as merge:
            analysis, value = self.evaluate_value(expression)
        self.assertLessEqual(analysis.steps, 256)
        self.assertLessEqual(merge.call_count, 256)
        self.assertEqual(analysis.uncertainties,
                         {'An iterator callback may read a path lazily'})
        self.assertIn('b/data/x.txt', analysis.used)
        self.assertFalse(analysis.resolved_reads)
        self.assertTrue(all(call.kwargs.get('merge_items') is False
                            for call in merge.call_args_list))
        self.assertFalse(value.items)
        self.assertIsNone(value.text)
        self.assertFalse(value.verified)
        self.assertFalse(value.trusted)
        self.assertEqual(value.origins, frozenset(('b/data/x.txt',)))

    def test_recursive_merges_exhaust_the_shared_work_budget(self):
        import rust_parser

        leaf = rust_parser.Value(text='../b/data/x.txt', origins=frozenset(('b/data/x.txt',)))
        nested = leaf
        for _ in range(12):
            nested = rust_parser.Value(items=(nested, nested), origins=leaf.origins)
        analysis = rust_parser.Analysis('a/build.rs', '', 'a')
        with patch('rust_parser.MAX_WORK_STEPS', 64), \
                patch('rust_parser.merge_values', wraps=rust_parser.merge_values) as merge:
            result = analysis.merge_values((nested, nested))
        self.assertLessEqual(merge.call_count, 65)
        self.assertIn('Rust path analysis exceeded its work budget', analysis.uncertainties)
        self.assertEqual(result.origins, leaf.origins)
        self.assertFalse(result.items)
        self.assertIsNone(result.text)
        self.assertFalse(result.trusted)
        self.assertFalse(result.narrowable)


class RustLoopOutcomeTests(unittest.TestCase):
    evaluate_value = RustIteratorMetadataTests.evaluate_value

    def test_known_loop_items_keep_final_state_unless_an_exit_is_possible(self):
        from rust_parser import Value

        for interruption in ('', 'if stop { break; }', 'if stop { return; }', 'check()?;'):
            with self.subTest(interruption=interruption):
                initial = Value(text='before', origins=frozenset(('before',)))
                first = Value(text='first', origins=frozenset(('first',)))
                second = Value(text='second', origins=frozenset(('second',)))
                _, value = self.evaluate_value(
                    '{ for item in [first, second] { ' + interruption
                    + ' outer = item; } outer }',
                    env={'outer': initial, 'first': first, 'second': second})
                expected = (initial.origins | first.origins | second.origins
                            if interruption else second.origins)
                self.assertEqual(value.origins, expected)
                self.assertEqual(value.text, None if interruption else second.text)

    def test_option_and_result_loops_bind_whole_payload_or_unknown_once(self):
        from rust_parser import Analysis, UNKNOWN

        for wrapper in ('Some(vec![1, 2])', 'Ok(vec![1, 2])',
                        'Err(vec![1, 2])', 'None'):
            with self.subTest(wrapper=wrapper):
                with patch.object(Analysis, 'bind', autospec=True, side_effect=Analysis.bind) as bind:
                    analysis, _ = self.evaluate_value('{ for item in ' + wrapper + ' {} }')
                items = [call.args[2] for call in bind.call_args_list
                         if analysis.unit.text(call.args[1]) == 'item']
                self.assertEqual(len(items), 1)
                if wrapper.startswith(('Some(', 'Ok(')):
                    self.assertEqual([item.text for item in items[0].items], ['1', '2'])
                    _, wrapped = self.evaluate_value(wrapper)
                    self.assertFalse(wrapped.items)
                    _, unwrapped = self.evaluate_value(wrapper + '.unwrap()')
                    self.assertEqual([item.text for item in unwrapped.items], ['1', '2'])
                else:
                    self.assertEqual(items[0], UNKNOWN)
                analysis, _ = self.evaluate_value(
                    '{ for item in ' + wrapper + ' { std::fs::read("../b/data/x.txt"); } }')
                self.assertIn('b/data/x.txt', analysis.resolved_reads)

    def test_walkdir_link_following_arguments_require_unknown_method(self):
        for method, argument in (('follow_links', 'true'), ('follow_links', 'enabled'),
                                 ('follow_links', '{ false }'), ('follow_root_links', 'true')):
            with self.subTest(method=method, argument=argument):
                analysis, value = self.evaluate_value(
                    'walkdir::WalkDir::new(".").' + method + '(' + argument + ')')
                self.assertIsNone(value.text_kind)
                self.assertIn('An unknown method may read or change a path', analysis.uncertainties)
        for method in ('follow_links', 'follow_root_links'):
            with self.subTest(method=method, argument='false'):
                analysis, value = self.evaluate_value(
                    'walkdir::WalkDir::new(".").' + method + '(false)')
                self.assertEqual(value.text_kind, 'walkdir_builder')
                self.assertFalse(analysis.uncertainties)


class RustBranchAndCallbackRegressionTests(unittest.TestCase):
    evaluate_value = RustIteratorMetadataTests.evaluate_value

    def test_walkdir_link_options_accept_only_literal_false(self):
        from rust_parser import Value

        receiver = Value(text='../b/data', origins=frozenset(('b/data',)),
                         directory=True, bound='b/data', text_kind='walkdir_builder')
        for method in ('follow_links', 'follow_root_links'):
            for argument in ('cfg!(unix)', 'enabled', 'true', '{ false }', '', 'false, false'):
                with self.subTest(method=method, argument=argument):
                    analysis, value = self.evaluate_value(
                        'builder.' + method + '(' + argument + ')',
                        env={'builder': receiver, 'enabled': Value(text='false', text_kind='display')})
                    self.assertIn('An unknown method may read or change a path', analysis.uncertainties)
                    self.assertIsNone(value.text_kind)
            for expression in ('builder.' + method + '(false)',
                               'dbg!(builder.' + method + '(false))'):
                with self.subTest(expression=expression):
                    analysis, value = self.evaluate_value(expression, env={'builder': receiver})
                    self.assertEqual(value.bound, receiver.bound)
                    self.assertEqual(value.text_kind, 'walkdir_builder')
                    self.assertFalse(analysis.uncertainties)

    def test_filesystem_callback_marks_origins_without_per_item_recording(self):
        from rust_parser import Analysis, Value

        items = tuple(Value(text='../b/data/' + str(i), origins=frozenset(('b/data/' + str(i),)))
                      for i in range(128))
        origins = frozenset().union(*(item.origins for item in items))
        receiver = Value(items=items, origins=origins, text_kind='iterator')
        with patch('rust_parser.MAX_WORK_STEPS', 32), \
                patch.object(Analysis, 'record', autospec=True, side_effect=Analysis.record) as record:
            analysis, value = self.evaluate_value(
                'source.map(std::fs::read)', env={'source': receiver})
        self.assertEqual(record.call_count, 0)
        self.assertTrue(origins <= analysis.used)
        self.assertEqual(analysis.uncertainties, {'An iterator callback may read a path lazily'})
        self.assertFalse(value.trusted)
        self.assertFalse(value.items)

    def test_unchanged_outer_bindings_keep_identity_across_control_flow(self):
        from rust_parser import Value

        original = Value(origins=frozenset(('b/data',)), directory=True, bound='b/data')
        unchanged_match = 'match choice { true => {}, false => {} }'
        for statement in (unchanged_match, 'if choice {} else {}',
                          'while choice {}', 'for item in [1, 2] {}', 'loop { break; }',
                          'choice && true;', 'choice || false;',
                          'if choice { ' + unchanged_match + ' } else {}',
                          'while choice { ' + unchanged_match + ' }',
                          'for item in [1, 2] { ' + unchanged_match + ' }',
                          'loop { ' + unchanged_match + ' break; }'):
            with self.subTest(statement=statement):
                analysis, value = self.evaluate_value(
                    '{ ' + statement + '; outer }', env={'outer': original})
                self.assertIs(value, original)
                self.assertNotIn('A loop may change an outer path binding across iterations',
                                 analysis.uncertainties)

    def test_branch_merge_still_combines_changed_outer_bindings(self):
        from rust_parser import Value

        original = Value(origins=frozenset(('b/before',)))
        replacement = Value(origins=frozenset(('b/after',)))
        for statement, may_keep_original in (
                ('match choice { true => { outer = replacement; }, false => {} }', True),
                ('if choice { outer = replacement; } else {}', True),
                ('choice && { outer = replacement; true };', True),
                ('for item in [replacement] { outer = item; }', False),
                ('for item in [replacement] { if stop { break; } outer = item; }', True),
                ('loop { outer = replacement; break; }', True)):
            with self.subTest(statement=statement):
                _, value = self.evaluate_value('{ ' + statement + '; outer }',
                                               env={'outer': original, 'replacement': replacement})
                expected = (original.origins | replacement.origins
                            if may_keep_original else replacement.origins)
                self.assertEqual(value.origins, expected)


class RustScopedCallbackAndAncestorTests(unittest.TestCase):
    evaluate_value = RustIteratorMetadataTests.evaluate_value

    def test_foreign_trait_impls_do_not_shadow_standard_methods(self):
        for declarations in (
                'struct Token; impl Clone for Token { fn clone(&self) -> Self { Token } }',
                'struct Token; impl std::clone::Clone for Token { '
                'fn clone(&self) -> Self { Token } }',
                'use core::clone::Clone as CopyToken; struct Token; '
                'impl CopyToken for Token { fn clone(&self) -> Self { Token } }',
                'struct Token; impl dependency::Ext for Token { '
                'fn clone(&self) -> Self { Token } }',
                'struct Token; impl alloc::borrow::ToOwned for Token { '
                'type Owned = Token; fn to_owned(&self) -> Token { Token } }'):
            method = 'to_owned' if 'ToOwned' in declarations else 'clone'
            with self.subTest(declarations=declarations):
                analysis, value = self.evaluate_value(
                    'String::from("../b/data/x.txt").' + method + '()', declarations)
                self.assertEqual(value.text, '../b/data/x.txt')
                self.assertFalse(analysis.uncertainties)

    def test_local_trait_methods_still_shadow_standard_methods(self):
        for declarations in (
                'trait Ext { fn trim(&self) -> &str; }',
                'trait Ext { fn trim(&self) -> &str; } '
                'impl Ext for str { fn trim(&self) -> &str { "other" } }',
                'mod local { pub trait Ext { '
                'fn trim(&self) -> &str; } } '
                'use local::Ext as StringExt; impl StringExt for str { '
                'fn trim(&self) -> &str { "other" } }'):
            with self.subTest(declarations=declarations):
                analysis, value = self.evaluate_value(
                    '" ../b/data/x.txt ".trim()', declarations)
                self.assertIsNone(value.text)
                self.assertIn('An unknown method may read or change a path', analysis.uncertainties)

    def test_adapter_callbacks_use_current_local_bindings(self):
        for method in ('map', 'try_for_each', 'flat_map'):
            function = 'remove_file' if method == 'try_for_each' else 'read'
            result_type = '()' if method == 'try_for_each' else 'Vec<u8>'
            signature = "fn(&'static str) -> std::io::Result<" + result_type + '>'
            filesystem = 'std::fs::' + function
            for binding, verified in (
                    ('let mut read: ' + signature + ' = ' + filesystem + '; read = other;', False),
                    ('let mut read: ' + signature + ' = other; read = ' + filesystem + ';', True),
                    ('let mut read: ' + signature + ' = ' + filesystem
                     + '; if flag { read = other; }', False),
                    ('let read: ' + signature + '; if flag { read = ' + filesystem
                     + '; } else { read = ' + filesystem + '; }', True),
                    ('let read: ' + signature + '; if flag { read = ' + filesystem
                     + '; } else { read = other; }', False),
                    ('let mut read: ' + signature + ' = |p| other(p); read = '
                     + filesystem + ';', True)):
                with self.subTest(method=method, binding=binding):
                    analysis, _ = self.evaluate_value(
                        '{ let flag = true; ' + binding + ' ["../b/data/x.txt"].into_iter().'
                        + method + '(&read) }',
                        "fn other(p: &'static str) -> std::io::Result<" + result_type
                        + '> { Ok(' + ('()' if result_type == '()' else 'Vec::new()') + ') }')
                    if verified:
                        self.assertNotIn('b/data/x.txt', analysis.resolved_reads)
                        self.assertIn('b/data/x.txt', analysis.used)
                        self.assertIn('An iterator callback may read a path lazily',
                                      analysis.uncertainties)
                        self.assertNotIn('An iterator callback has no verified filesystem binding',
                                         analysis.uncertainties)
                    else:
                        self.assertNotIn('b/data/x.txt', analysis.resolved_reads)
                        if binding.endswith('read = other;'):
                            self.assertNotIn('An iterator callback has no verified filesystem binding',
                                             analysis.uncertainties)
                            if method == 'try_for_each':
                                self.assertFalse(analysis.uncertainties)
                            else:
                                self.assertIn('An iterator callback may read a path lazily',
                                              analysis.uncertainties)
                        else:
                            self.assertIn('An iterator callback has no verified filesystem binding',
                                          analysis.uncertainties)

    def test_collection_literals_keep_wrapper_metadata_only_on_elements(self):
        for wrapper in ('Some([1, 2])', 'Ok([1, 2])'):
            for literal in ('[' + wrapper + ']', '(' + wrapper + ',)',
                            '[' + wrapper + ', ' + wrapper + ']', '[' + wrapper + '; 2]'):
                with self.subTest(literal=literal):
                    analysis, value = self.evaluate_value(literal)
                    self.assertIsNone(value.function)
                    self.assertIsNone(value.payload)
                    self.assertTrue(value.items)
                    self.assertTrue(all(item.function == wrapper.split('(')[0]
                                        and item.payload is not None for item in value.items))
                    self.assertFalse(analysis.uncertainties)

    def test_ancestor_lookup_charges_for_steps(self):
        from rust_parser import Value

        path = '/'.join(['segment'] * 256 + ['leaf'])
        receiver = Value(text=path, function='ancestors', verified=True, pathish=True)
        analysis, value = self.evaluate_value('source.nth(256)', env={'source': receiver})
        self.assertEqual(value.text, 'segment')
        self.assertFalse(analysis.uncertainties)
        with patch('rust_parser.MAX_WORK_STEPS', 128):
            analysis, value = self.evaluate_value('source.nth(256)', env={'source': receiver})
        self.assertIn('Rust path analysis exceeded its work budget', analysis.uncertainties)
        self.assertIsNone(value.text)
        for text, rooted, count, expected in (
                ('a/b', False, 2, ''), ('a/b', False, 3, None),
                ('/a/b', False, 2, '/'), ('/a/b', False, 3, None),
                ('a/b', True, 3, '..'), ('../a', True, 2, '../..'),
                ('/a/b', True, 3, '/'), ('a/./b', False, 0, 'a/./b')):
            with self.subTest(text=text, rooted=rooted, count=count):
                receiver = Value(text=text, function='ancestors', verified=True,
                                 pathish=True, rooted=rooted)
                _, value = self.evaluate_value('source.nth(' + str(count) + ')',
                                               env={'source': receiver})
                self.assertEqual(value.text, expected)

    def test_ancestor_lookup_preserves_repeated_parent_results(self):
        import posixpath
        from rust_parser import Value, path_parent

        for text in ('', '.', './', '..', '../', '../..', 'a', '/a', 'a/.', './a',
                     'a/', 'a//', 'a/b', 'a/./b',
                     './a//b/', 'a/../b', 'a/..', 'a/../../b', '../a/../b',
                     '/', '//', '///', '/a/b', '//a//b/', '/a/../b',
                     'C:/a/b', 'a\\b'):
            for rooted in (False, True):
                for count in (*range(6), 8):
                    with self.subTest(text=text, rooted=rooted, count=count):
                        expected = text
                        for _ in range(count):
                            expected = (posixpath.normpath(posixpath.join(expected, '..'))
                                        if rooted else path_parent(expected))
                            if expected is None:
                                break
                        receiver = Value(text=text, function='ancestors', verified=True,
                                         pathish=True, rooted=rooted)
                        analysis, value = self.evaluate_value('source.nth(' + str(count) + ')',
                                                              env={'source': receiver})
                        self.assertEqual(value.text, expected)
                        self.assertFalse(analysis.uncertainties)

    def test_long_ancestor_lookup_parses_nonrooted_path_once(self):
        from rust_parser import Value, path_components

        text = '/'.join(['segment'] * 4096)
        receiver = Value(text=text, function='ancestors', verified=True, pathish=True)
        with patch('rust_parser.path_components', wraps=path_components) as components:
            with patch('rust_parser.path_parent') as parent:
                analysis, value = self.evaluate_value('source.nth(1024)', env={'source': receiver})
        self.assertEqual(value.text, '/'.join(['segment'] * 3072))
        self.assertEqual(components.call_count, 1)
        parent.assert_not_called()
        self.assertFalse(analysis.uncertainties)

    def test_long_rooted_ancestor_lookup_charges_before_parent_loop(self):
        from rust_parser import Value

        receiver = Value(text='/'.join(['segment'] * 4096), function='ancestors',
                         verified=True, pathish=True, rooted=True)
        with patch('rust_parser.MAX_WORK_STEPS', 128):
            with patch('rust_parser.posixpath.normpath') as normalize:
                analysis, value = self.evaluate_value('source.nth(16)', env={'source': receiver})
        self.assertIsNone(value.text)
        self.assertIn('Rust path analysis exceeded its work budget', analysis.uncertainties)
        normalize.assert_not_called()

    def test_ancestor_lookup_stops_at_root_or_missing_parent(self):
        import posixpath
        from rust_parser import Value, path_parent

        for text, rooted, expected in (('/a', True, '/'), ('//a', True, '//'),
                                       ('a', False, None)):
            with self.subTest(text=text, rooted=rooted):
                receiver = Value(text=text, function='ancestors', verified=True,
                                 pathish=True, rooted=rooted)
                with patch('rust_parser.posixpath.normpath', wraps=posixpath.normpath) as normalize:
                    with patch('rust_parser.path_parent', wraps=path_parent) as parent:
                        analysis, value = self.evaluate_value('source.nth(1024)',
                                                              env={'source': receiver})
                self.assertEqual(value.text, expected)
                self.assertEqual(normalize.call_count if rooted else parent.call_count,
                                 2 if rooted else 0)
                self.assertFalse(analysis.uncertainties)


class RustElementWriteAndLazyCallbackTests(unittest.TestCase):
    evaluate_value = RustIteratorMetadataTests.evaluate_value

    def test_element_writes_discard_items_without_recording_reads(self):
        for collection in ('["../b/data/old.txt"]', 'vec!["../b/data/old.txt"]'):
            for write in ('paths[i] = replacement;', 'paths[0] = replacement;',
                          '*paths.get_mut(i).unwrap() = replacement;',
                          '*paths.get_mut(0).unwrap() = replacement;',
                          '*paths.first_mut().unwrap() = replacement;',
                          '*paths.last_mut().unwrap() = replacement;',
                          'let item = paths.get_mut(i).unwrap(); *item = replacement;',
                          'for item in paths.iter_mut() { *item = replacement; }'):
                with self.subTest(collection=collection, write=write):
                    analysis, value = self.evaluate_value(
                        '{ let mut paths = ' + collection + '; '
                        'let replacement = "../c/data/new.txt"; ' + write + ' paths }')
                    self.assertFalse(value.items)
                    self.assertIsNone(value.text)
                    self.assertEqual(value.origins, frozenset(('b/data/old.txt',)))
                    self.assertIn('c/data/new.txt', analysis.candidates)
                    self.assertTrue(value.origins <= analysis.candidates)
                    self.assertNotIn('b/data/old.txt', analysis.reads)
                    self.assertFalse(analysis.resolved_reads)
                    self.assertIn('An assignment destination cannot be updated', analysis.uncertainties)

    def test_iteration_after_element_write_cannot_read_stale_items_exactly(self):
        for write in ('paths[0] = "../c/data/new.txt";',
                      '*paths.get_mut(0).unwrap() = "../c/data/new.txt";',
                      'for item in paths.iter_mut() { *item = "../c/data/new.txt"; }'):
            with self.subTest(write=write):
                analysis, _ = self.evaluate_value(
                    '{ let mut paths = ["../b/data/old.txt"]; ' + write
                    + ' for path in paths { std::fs::read(path); } }')
                self.assertFalse(analysis.resolved_reads)
                self.assertTrue({'b/data/old.txt', 'c/data/new.txt'} <= analysis.candidates)

    def test_lazy_filesystem_callbacks_mark_origins_used_without_reads(self):
        from rust_parser import Value

        item = Value(text='../b/data/x.txt', origins=frozenset(('b/data/x.txt',)))
        for receiver in (Value(items=(item,), text_kind='iterator'),
                         Value(origins=item.origins, text_kind='iterator')):
            for method in ('map', 'filter_map', 'flat_map', 'filter', 'inspect',
                           'map_while', 'take_while', 'skip_while', 'scan(0,',
                           'intersperse_with', 'map_windows'):
                for callback in ('std::fs::read', 'std::fs::read_dir',
                                 'std::fs::canonicalize', 'std::fs::remove_file'):
                    for suffix in ('', '.count()'):
                        call = (method + ' ' if '(' in method else method + '(') + callback + ')'
                        with self.subTest(receiver=receiver, call=call, suffix=suffix):
                            analysis, value = self.evaluate_value('source.' + call + suffix,
                                                                  env={'source': receiver})
                            self.assertFalse(analysis.reads)
                            self.assertFalse(analysis.resolved_reads)
                            self.assertTrue(item.origins <= analysis.used)
                            self.assertIn('An iterator callback may read a path lazily',
                                          analysis.uncertainties)
                            if not suffix:
                                self.assertEqual(value.text_kind, 'iterator')
                                self.assertFalse(value.items)

    def test_function_path_filesystem_callbacks_mark_origins_used(self):
        for method in ('map', 'flat_map', 'any', 'all'):
            for callback in ('read', 'read_dir', 'canonicalize', 'remove_file'):
                with self.subTest(method=method, callback=callback):
                    call = (method + ' ' if '(' in method else method + '(') + 'std::fs::' + callback + ')'
                    eager, _ = self.evaluate_value('["../b/data/x.txt"].into_iter().' + call)
                    self.assertFalse(eager.reads)
                    self.assertFalse(eager.resolved_reads)
                    self.assertIn('b/data/x.txt', eager.used)
                    self.assertEqual(eager.uncertainties,
                                     {'An iterator callback may read a path lazily'})

    def test_inline_lazy_callbacks_symbolically_record_captured_filesystem_reads(self):
        for method in ('map', 'inspect', 'filter', 'filter_map', 'flat_map',
                       'map_while', 'take_while', 'skip_while', 'scan(0,'):
            with self.subTest(method=method):
                call = (method + ' ' if '(' in method else method + '(')
                parameters = '|_, _|' if method.startswith('scan') else '|_|'
                analysis, _ = self.evaluate_value(
                    '[0].into_iter().' + call + parameters
                    + ' { std::fs::read("../b/data/captured.txt"); None }).count()')
                self.assertEqual(analysis.resolved_reads, {'b/data/captured.txt'})
                self.assertEqual(analysis.events.count('b/data/captured.txt'), 1)
                self.assertIn('b/data/captured.txt', analysis.used)
                self.assertIn('An iterator callback may read a path lazily', analysis.uncertainties)

    def test_lazy_callback_does_not_suppress_surrounding_direct_reads(self):
        analysis, _ = self.evaluate_value(
            '{ std::fs::read("../b/data/before.txt"); '
            '[0].into_iter().map(|_| std::fs::read("../b/data/lazy.txt")); '
            'std::fs::read("../b/data/after.txt"); }')
        self.assertEqual(analysis.resolved_reads,
                         {'b/data/before.txt', 'b/data/lazy.txt', 'b/data/after.txt'})
        self.assertIn('b/data/lazy.txt', analysis.used)


class GateSelectJobTests(unittest.TestCase):
    def test_failed_parser_install_still_runs_selector(self):
        action = yaml.load((ACTION_DIR / 'action.yml').read_text(), Loader=yaml.BaseLoader)
        script = action['runs']['steps'][0]['run']
        import shutil
        bash = shutil.which('bash')
        self.assertIsNotNone(bash)
        stub = '''
python3() {
  if [ "$1" = "-m" ]; then return 23; fi
  printf '%s\\n' 'os=["ubuntu-24.04","windows-latest","macos-latest"]' 'tests=all' 'filter=all()'
}
'''
        result = subprocess.run([bash, '--noprofile', '--norc', '-eo', 'pipefail', '-c', stub + script],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('os=' + EVERY, result.stdout)
        self.assertIn('tests=all', result.stdout)
        self.assertIn('filter=all()', result.stdout)

    def test_parser_dependencies_have_root_notices(self):
        attribution = (ROOT / 'ATTRIBUTION.md').read_text()
        notice = (ROOT / 'NOTICE').read_text()
        for package, version, copyright in (
                ('tree-sitter', '0.25.2', 'Copyright (c) 2019 Max Brunsfeld, GitHub'),
                ('tree-sitter-rust', '0.24.2', 'Copyright (c) 2017 Maxim Sokolov')):
            with self.subTest(package=package):
                self.assertIn(package + ' ' + version, attribution)
                self.assertIn(package + ' ' + version, notice)
                self.assertIn(copyright, notice)
        self.assertIn('MIT', attribution)
        self.assertIn('Permission is hereby granted, free of charge', notice)
        self.assertIn('THE SOFTWARE IS PROVIDED "AS IS"', notice)

    def test_every_job_reads_its_legs_from_the_select_job_or_os(self):
        # Without test-shards no `result` job reports `gate (<os>)`, so the gate legs still start
        # after a failed select and their `Selection passed` step fails them.
        # Every job also waits for the main CI turn, which skips them all when a newer commit supersedes the run.
        turn = "${{ !cancelled() && needs.main-ci-turn.result != 'cancelled' && needs.main-ci-turn.outputs.run != 'false' && "
        starts = {'gate': turn + "(needs.select.result != 'failure' || inputs.test-shards == 0)"}
        for name in ('build', 'lint', 'gate'):
            with self.subTest(job=name):
                job = GATE['jobs'][name]
                self.assertIn('select', job['needs'])
                self.assertEqual(job['strategy']['matrix']['os'], '${{ fromJSON(needs.select.outputs.os || inputs.os) }}')
                start = starts.get(name, turn + "needs.select.result != 'failure'")
                self.assertTrue(job['if'].startswith(start), job['if'])

    def test_select_runs_only_with_select_os_select_tests_shards_an_archive_or_a_split_warm(self):
        select = GATE['jobs']['select']
        self.assertEqual(select['if'], "${{ !cancelled() && needs.main-ci-turn.result != 'cancelled' && needs.main-ci-turn.outputs.run != 'false' && ("
                                       "(inputs.select-os != '' && inputs.select-os != '[]') || inputs.select-tests"
                                       " || inputs.shard-members != '' || inputs.test-shards != 0"
                                       " || inputs.archive-command != '' || inputs.shard-archives || inputs.warm-split) }}")
        inputs = GATE['on']['workflow_call']['inputs']
        self.assertEqual(inputs['select-os']['default'], '[]')
        self.assertEqual((inputs['select-tests']['type'], inputs['select-tests']['default']), ('boolean', 'false'))
        self.assertEqual(inputs['shard-members']['default'], '')
        checkout = next(s for s in select['steps'] if 'actions/checkout' in s.get('uses', ''))
        self.assertEqual(checkout['with']['fetch-depth'], '2')
        # select-tests alone checks out the pull request and runs the selection.
        runs = "(inputs.select-os != '' && inputs.select-os != '[]') || inputs.select-tests"
        # markdown-only-skips-tests with test-shards also checks out the pull request, for the Markdown-only step.
        markdown = "(inputs.test-shards != 0 && inputs.markdown-only-skips-tests && github.event.action != 'closed')"
        self.assertEqual(checkout['if'], f"github.event_name == 'pull_request' && ({runs} || {markdown})")
        step = next(s for s in select['steps'] if s.get('id') == 'select')
        self.assertEqual(step['if'], runs)
        self.assertEqual((step['with']['select-tests'], step['with']['shard-members']),
                         ('${{ inputs.select-tests }}', '${{ inputs.shard-members }}'))
        self.assertEqual({k: v for k, v in select['outputs'].items() if k.startswith('test')}, {
            'tests': '${{ steps.select.outputs.tests }}', 'test-filter': '${{ steps.select.outputs.filter }}',
            'test-skip': '${{ steps.select.outputs.skip }}'})

    def test_the_action_passes_shard_members_and_returns_the_shards(self):
        action = yaml.load((ACTION_DIR / 'action.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(action['inputs']['shard-members']['default'], '')
        self.assertEqual(action['outputs']['shards']['value'], '${{ steps.select.outputs.shards }}')
        step = action['runs']['steps'][0]
        self.assertEqual(step['env']['SHARD_MEMBERS'], '${{ inputs.shard-members }}')
        self.assertIn('--shard-members "$SHARD_MEMBERS"', step['run'])


class RustCallbackReadTests(unittest.TestCase):
    def evaluate_value(self, expression, env=None, declarations=''):
        analysis = Analysis('a/build.rs', declarations + '\nfn main() { let value = '
                            + expression + '; }', 'a', cwd_relative=True)
        binding = next(node for node in analysis.unit.by_kind['let_declaration']
                       if analysis.unit.text(field(node, 'pattern')) == 'value'
                       and node.parent.parent.type == 'function_item'
                       and analysis.unit.text(field(node.parent.parent, 'name')) == 'main')
        return analysis, analysis.evaluate(analysis.unit.expr(field(binding, 'value')), env)

    def test_any_and_all_closures_keep_exact_path_reads(self):
        for method in ('any', 'all'):
            for source, predicate in (
                    ('["../dep/a"]', 'std::path::Path::new(p).exists()'),
                    ('[std::path::Path::new("../dep").join("a")]', 'p.exists()')):
                with self.subTest(method=method, source=source):
                    analysis, _ = self.evaluate_value(
                        source + '.iter().' + method + '(|p| ' + predicate + ')')
                    self.assertEqual(analysis.resolved_reads, {'dep/a'})
                    self.assertIn('dep/a', analysis.reads)

    def test_string_append_merges_metadata_unless_the_receiver_is_rooted(self):
        expressions = (
            'root + suffix',
            '{ let mut s = root; s += suffix; s }',
            '{ let mut s = root; s.push_str(suffix); s }',
            '{ let mut s = root; write!(&mut s, "{}", suffix); s }',
            '{ let mut s = root; writeln!(&mut s, "{}", suffix); s }',
            'format!("{}{}", root, suffix)',
            '{ let mut s = root; s += &format!("{}", suffix); s }',
        )
        for rooted in (False, True):
            for assumed in (False, True):
                for expression in expressions:
                    with self.subTest(rooted=rooted, assumed=assumed, expression=expression):
                        root = Value(text='b/data/x', text_kind='string', rooted=rooted,
                                     assumed=assumed, parent_steps=2)
                        suffix = Value(text='.txt', text_kind='str', assumed=not assumed,
                                       parent_steps=9)
                        _, value = self.evaluate_value(expression, {'root': root, 'suffix': suffix})
                        self.assertEqual(value.text, 'b/data/x.txt' + ('\n' if 'writeln!' in expression else ''))
                        self.assertEqual(value.rooted, root.rooted)
                        preserves_receiver = rooted or expression.startswith('format!')
                        self.assertEqual(value.assumed, root.assumed if preserves_receiver
                                         else root.assumed or suffix.assumed)
                        self.assertEqual(value.parent_steps, root.parent_steps if preserves_receiver
                                         else max(root.parent_steps, suffix.parent_steps))

    def test_character_append_preserves_left_path_metadata(self):
        root = Value(text='b/data/', text_kind='string', rooted=True,
                     assumed=False, parent_steps=2)
        suffix = Value(text='x', text_kind='char', assumed=True, parent_steps=9)
        _, value = self.evaluate_value('{ let mut s = root; s.push(suffix); s }',
                                       {'root': root, 'suffix': suffix})
        self.assertEqual(value.text, 'b/data/x')
        self.assertTrue(value.rooted)
        self.assertFalse(value.assumed)
        self.assertEqual(value.parent_steps, root.parent_steps)

    def test_rooted_string_addition_reads_the_appended_destination(self):
        root = Value(text='b/data/x', origins=frozenset(('b/data/x',)),
                     text_kind='string', rooted=True)
        for expression in ('root + ".txt"', '{ let mut s = root; s += ".txt"; s }',
                           '{ let mut s = root; s.push_str(".txt"); s }'):
            with self.subTest(expression=expression):
                analysis, _ = self.evaluate_value('std::fs::read(' + expression + ')', {'root': root})
                self.assertEqual(analysis.resolved_reads, {'b/data/x.txt'})
                self.assertNotIn('a/b/data/x.txt', analysis.reads)

    def test_eager_predicates_keep_item_policy_for_stopping_results(self):
        for method, result in (('any', 'true'), ('find', 'true'), ('position', 'true'),
                               ('all', 'false'), ('find_map', 'Some(0)')):
            with self.subTest(method=method):
                analysis, _ = self.evaluate_value(
                    '["../b/data/first.txt", "../c/data/later.txt"].into_iter().'
                    + method + '(|path| { std::fs::read(path); ' + result + ' })')
                self.assertEqual(analysis.resolved_reads,
                                 {'b/data/first.txt'}
                                 if method in ('any', 'all') else set())
                self.assertIn('A filesystem path argument cannot be evaluated',
                              analysis.uncertainties)
                self.assertNotIn('An iterator predicate may stop before later items',
                                 analysis.uncertainties)

    def test_eager_predicates_keep_item_policy_for_nonstopping_results(self):
        for method, result in (('any', 'false'), ('find', 'false'), ('position', 'false'),
                               ('all', 'true'), ('find_map', 'None')):
            with self.subTest(method=method):
                analysis, _ = self.evaluate_value(
                    '["../b/data/first.txt", "../c/data/later.txt"].into_iter().'
                    + method + '(|path| { std::fs::read(path); ' + result + ' })')
                self.assertEqual(analysis.resolved_reads,
                                 {'b/data/first.txt', 'c/data/later.txt'}
                                 if method in ('any', 'all') else set())
                self.assertIn('A filesystem path argument cannot be evaluated',
                              analysis.uncertainties)

    def test_unknown_predicates_keep_item_policy(self):
        for method in ('any', 'all', 'find', 'position', 'find_map'):
            with self.subTest(method=method):
                analysis, _ = self.evaluate_value(
                    '["../b/data/first.txt", "../c/data/second.txt", "../d/data/third.txt"]'
                    '.into_iter().' + method + '(|path| { std::fs::read(path); predicate })',
                    {'predicate': Value()})
                expected = ({'b/data/first.txt', 'c/data/second.txt', 'd/data/third.txt'}
                            if method in ('any', 'all') else set())
                self.assertEqual(analysis.resolved_reads, expected)
                if method in ('any', 'all'):
                    self.assertTrue(expected <= analysis.reads)
                else:
                    self.assertNotIn('c/data/second.txt', analysis.reads)
                    self.assertNotIn('d/data/third.txt', analysis.reads)
                self.assertIn('A filesystem path argument cannot be evaluated', analysis.uncertainties)
                self.assertNotIn('An iterator predicate may stop before later items', analysis.uncertainties)

    def test_named_predicate_uses_an_unknown_item(self):
        analysis, _ = self.evaluate_value(
            '["../b/data/first.txt", "../c/data/later.txt"].into_iter().any(check)',
            declarations='fn check(path: &str) -> bool { std::fs::read(path); true }')
        self.assertFalse(analysis.resolved_reads)
        self.assertIn('A filesystem path argument cannot be evaluated', analysis.uncertainties)
        self.assertNotIn('c/data/later.txt', analysis.reads)

    def test_lazy_callback_argument_expression_reads_eagerly(self):
        for method in ('map', 'filter_map', 'flat_map', 'filter', 'inspect',
                       'map_while', 'take_while', 'skip_while', 'scan(0,'):
            with self.subTest(method=method):
                call = (method + ' ' if '(' in method else method + '(')
                parameters = '|_, _|' if method.startswith('scan') else '|_|'
                analysis, _ = self.evaluate_value(
                    '[0].into_iter().' + call + '{ std::fs::read("../b/data/eager.txt").unwrap(); '
                    + parameters + ' { std::fs::read("../c/data/deferred.txt"); None } })')
                self.assertEqual(analysis.resolved_reads, {'b/data/eager.txt', 'c/data/deferred.txt'})
                self.assertEqual(analysis.events.count('c/data/deferred.txt'), 1)
                self.assertIn('c/data/deferred.txt', analysis.used)

    def test_lazy_named_callback_keeps_its_argument_expression_eager(self):
        analysis, _ = self.evaluate_value(
            '[0].into_iter().map({ std::fs::read("../b/data/eager.txt"); callback })',
            declarations='fn callback(_: i32) { std::fs::read("../c/data/deferred.txt"); }')
        self.assertEqual(analysis.resolved_reads, {'b/data/eager.txt', 'c/data/deferred.txt'})
        self.assertEqual(analysis.events.count('c/data/deferred.txt'), 1)
        self.assertIn('c/data/deferred.txt', analysis.used)

    def test_lazy_callback_argument_runs_intermediate_closure_eagerly(self):
        analysis, _ = self.evaluate_value(
            '[0].into_iter().map({ '
            'let setup = || { std::fs::read("../b/data/eager.txt"); }; setup(); '
            'let path = "../c/data/deferred.txt"; |_| { std::fs::read(path); } })')
        self.assertEqual(analysis.resolved_reads, {'b/data/eager.txt', 'c/data/deferred.txt'})
        self.assertEqual(analysis.events.count('c/data/deferred.txt'), 1)
        self.assertIn('c/data/deferred.txt', analysis.used)

    def test_eager_callback_retains_bindings_from_its_argument_expression(self):
        analysis, _ = self.evaluate_value(
            '[0, 1].into_iter().find({ let path = "../b/data/first.txt"; '
            '|_| { std::fs::read(path); true } })')
        self.assertEqual(analysis.resolved_reads, {'b/data/first.txt'})
        self.assertEqual(analysis.events.count('b/data/first.txt'), 1)

    def test_read_dir_preserves_directory_values_without_result_wrappers(self):
        analysis, result = self.evaluate_value('std::fs::read_dir("../b/data")')
        self.assertNotEqual(result.text_kind, 'iterator')
        self.assertIsNone(result.payload)
        self.assertTrue(result.directory)
        self.assertEqual(result.bound, 'b/data')
        self.assertEqual(analysis.resolved_reads, {'b/data'})
        for suffix in ('.unwrap()', '.expect("entries")', '?', '.unwrap().flatten()'):
            with self.subTest(suffix=suffix):
                _, entries = self.evaluate_value('std::fs::read_dir("../b/data")' + suffix)
                self.assertEqual(entries.text_kind, 'iterator')
                self.assertTrue(entries.directory)
                self.assertEqual(entries.bound, 'b/data')

    def test_read_dir_result_adapters_use_unknown_method_handling(self):
        for method in ('map', 'and_then', 'map_err'):
            for callback in ('|entries| { std::fs::read("../c/data/eager.txt"); entries }',
                             'std::fs::read'):
                with self.subTest(method=method, callback=callback):
                    analysis, _ = self.evaluate_value(
                        'std::fs::read_dir("../b/data").' + method + '(' + callback + ')')
                    if callback.startswith('|'):
                        self.assertIn('c/data/eager.txt', analysis.resolved_reads)
                        self.assertEqual(analysis.events.count('c/data/eager.txt'), 1)
                    self.assertIn('An unknown method may read or change a path', analysis.uncertainties)

    def test_read_dir_result_iteration_and_flatten_preserve_the_directory_read(self):
        for method in ('into_iter', 'iter'):
            with self.subTest(method=method):
                analysis, value = self.evaluate_value(
                    'std::fs::read_dir("../b/data").' + method + '().flatten()')
                self.assertEqual(analysis.resolved_reads, {'b/data'})
                self.assertEqual(analysis.reads, {'b/data'})
                self.assertTrue(value.directory)
                self.assertEqual(value.text_kind, 'iterator')
                self.assertEqual(value.bound, 'b/data')
                self.assertFalse(analysis.uncertainties)

    def test_read_dir_iterator_map_evaluates_its_callback_symbolically(self):
        analysis, _ = self.evaluate_value(
            'std::fs::read_dir("../b/data").unwrap().map(|entry| { '
            'std::fs::read("../c/data/deferred.txt"); entry })')
        self.assertEqual(analysis.resolved_reads, {'b/data', 'c/data/deferred.txt'})
        self.assertEqual(analysis.events.count('c/data/deferred.txt'), 1)
        self.assertIn('c/data/deferred.txt', analysis.used)

    def test_read_dir_ok_pattern_and_try_loop_preserve_directory_bounds(self):
        for expression in (
                '{ if let Ok(entries) = std::fs::read_dir("../b/data") { entries } else { fallback } }',
                '{ let Ok(entries) = std::fs::read_dir("../b/data") else { return; }; entries }'):
            with self.subTest(expression=expression):
                fallback = Value(directory=True, bound='b/data')
                _, entries = self.evaluate_value(expression, {'fallback': fallback})
                self.assertIsNone(entries.text_kind)
                self.assertTrue(entries.directory)
                self.assertEqual(entries.bound, 'b/data')
        analysis, _ = self.evaluate_value(
            '{ for entry in std::fs::read_dir("../b/data")? { std::fs::read(entry.path()); } }')
        self.assertIn('b/data', analysis.resolved_reads)
        self.assertFalse(analysis.wide)

    def test_merged_read_dir_result_map_uses_unknown_method_handling(self):
        for callback in ('|entries| entries', 'std::fs::read'):
            with self.subTest(callback=callback):
                analysis, value = self.evaluate_value(
                    '(if flag { std::fs::read_dir("../b/data") } '
                    'else { std::fs::read_dir("../c/data") }).map(' + callback + ')',
                    {'flag': Value()})
                self.assertIn('An unknown method may read or change a path', analysis.uncertainties)
                self.assertIsNone(value.payload)
                self.assertIsNone(value.text_kind)
                self.assertTrue({'b/data', 'c/data'} <= analysis.used)

    def test_try_for_each_filesystem_function_records_uncertainty(self):
        analysis, _ = self.evaluate_value(
            '["../b/data/first.txt", "../c/data/second.txt"].into_iter()'
            '.try_for_each(std::fs::remove_file)')
        self.assertFalse(analysis.reads)
        self.assertFalse(analysis.resolved_reads)
        self.assertEqual(analysis.uncertainties, {'An iterator callback may read a path lazily'})
        self.assertTrue({'b/data/first.txt', 'c/data/second.txt'} <= analysis.used)

    def test_closure_consumers_keep_item_and_outer_binding_policies(self):
        methods = ('for_each', 'try_for_each', 'any', 'all', 'find', 'find_map',
                   'position', 'rposition', 'fold', 'map')
        for method in methods:
            for source in ('["../b/data/item.txt", "../c/data/item.txt"]', '[]'):
                with self.subTest(method=method, source=source):
                    parameters = '|accumulator, item|' if method == 'fold' else '|item|'
                    prefix = 'fold("../d/data/initial.txt", ' if method == 'fold' else method + '('
                    analysis, value = self.evaluate_value(
                        '{ let mut outer = "../b/data/before.txt"; ' + source + '.into_iter().'
                        + prefix + parameters + ' { std::fs::read("../d/data/captured.txt"); '
                        'std::fs::read(item); '
                        + ('std::fs::read(accumulator); ' if method == 'fold' else '')
                        + 'outer = "../c/data/after.txt"; return Err(()); }); outer }')
                    concrete = method in ('any', 'all') and source != '[]'
                    self.assertEqual(analysis.resolved_reads,
                                     {'d/data/captured.txt', 'b/data/item.txt', 'c/data/item.txt'}
                                     if concrete else {'d/data/captured.txt'})
                    self.assertEqual(analysis.events.count('d/data/captured.txt'),
                                     3 if concrete else 2 if method in ('any', 'all') else 1)
                    self.assertIn('A filesystem path argument cannot be evaluated', analysis.uncertainties)
                    self.assertEqual(value.origins,
                                     frozenset(('b/data/before.txt', 'c/data/after.txt')))
                    if method in ('any', 'all'):
                        self.assertIsNone(value.text)
                        if concrete:
                            self.assertNotIn('A callback may update captured state repeatedly',
                                             analysis.uncertainties)

    def test_callback_reads_before_and_after_outer_binding_merge(self):
        for method in ('for_each', 'any', 'map'):
            with self.subTest(method=method):
                analysis, value = self.evaluate_value(
                    '{ let path = "../b/data/outer.txt"; [0, 1].into_iter().' + method
                    + '({ let path = "../c/data/local.txt"; |_| { std::fs::read(path); true } }); path }')
                self.assertEqual(analysis.resolved_reads,
                                 {'c/data/local.txt', 'b/data/outer.txt'}
                                 if method == 'any' else {'c/data/local.txt'})
                self.assertEqual(analysis.events.count('c/data/local.txt'), 1)
                self.assertEqual(value.text, '../b/data/outer.txt')

    def test_mutable_iterator_callback_does_not_bind_a_concrete_element(self):
        analysis, value = self.evaluate_value(
            '{ let mut paths = ["../b/data/old.txt"]; '
            'paths.iter_mut().for_each(|item| *item = "../c/data/new.txt"); paths }')
        self.assertFalse(value.items)
        self.assertFalse(value.exact_items)
        self.assertIsNone(value.text)
        self.assertEqual(value.origins, frozenset(('b/data/old.txt',)))
        self.assertIn('c/data/new.txt', analysis.candidates)
        self.assertTrue(value.origins <= analysis.candidates)
        self.assertIn('An assignment destination cannot be updated', analysis.uncertainties)
        self.assertFalse(analysis.resolved_reads)


class RustMutableIteratorAndExactVecTests(unittest.TestCase):
    evaluate_value = RustIteratorMetadataTests.evaluate_value

    def test_mutable_collection_borrows_invalidate_items_when_evaluated(self):
        for collection in ('["../b/data/old.txt"]', 'vec!["../b/data/old.txt"]'):
            for borrow in ('let alias = &mut paths;',
                           'std::hint::black_box(&mut paths);',
                           '(&mut paths);', 'let alias = &mut (paths);',
                           'let paths = &mut paths;'):
                with self.subTest(collection=collection, borrow=borrow):
                    analysis, value = self.evaluate_value(
                        '{ let mut paths = ' + collection + '; ' + borrow + ' paths }')
                    self.assertFalse(value.items)
                    self.assertFalse(value.exact_items)
                    self.assertIsNone(value.text)
                    self.assertEqual(value.text_kind,
                                     'collection:Vec' if collection.startswith('vec!') else 'array')
                    self.assertIn('b/data/old.txt', value.origins)
                    self.assertIn('b/data/old.txt', analysis.candidates)
                    self.assertFalse(analysis.reads)
                    self.assertFalse(analysis.resolved_reads)

    def test_mutating_a_borrow_alias_cannot_leave_exact_original_items(self):
        for mutation in ('alias[0] = "../c/data/new.txt";',
                         '*alias = vec!["../c/data/new.txt"];',
                         'alias.push("../c/data/new.txt");', 'alias.clear();'):
            with self.subTest(mutation=mutation):
                analysis, value = self.evaluate_value(
                    '{ let mut paths = vec!["../b/data/old.txt"]; let alias = &mut paths; '
                    + mutation + ' for path in paths { std::fs::read(path); } paths }')
                self.assertFalse(value.items)
                self.assertFalse(value.exact_items)
                self.assertIn('b/data/old.txt', analysis.candidates)
                self.assertFalse(analysis.resolved_reads)

    def test_pushed_wrapper_metadata_stays_on_the_vec_element(self):
        for wrapper in ('Some', 'Ok'):
            with self.subTest(wrapper=wrapper):
                analysis, value = self.evaluate_value(
                    '{ let mut paths = Vec::new(); paths.push(' + wrapper
                    + '("../b/file")); paths }')
                self.assertIsNone(value.function)
                self.assertIsNone(value.payload)
                self.assertTrue(value.exact_items)
                self.assertEqual(len(value.items), 1)
                self.assertEqual(value.items[0].function, wrapper)
                self.assertEqual(value.items[0].payload.text, '../b/file')
                self.assertFalse(analysis.uncertainties)
                analysis, _ = self.evaluate_value(
                    '{ let mut paths = Vec::new(); paths.push(' + wrapper
                    + '("../b/file")); for wrapped in paths { '
                    'std::fs::read(wrapped.unwrap()).unwrap(); } }')
                self.assertEqual(analysis.resolved_reads, {'b/file'})
                self.assertFalse(analysis.uncertainties)

    def test_wrapper_iterator_methods_yield_the_payload_once(self):
        from rust_parser import UNKNOWN

        for wrapper in ('Some', 'Ok'):
            for method in ('iter', 'into_iter', 'iter_mut'):
                with self.subTest(wrapper=wrapper, method=method):
                    source = wrapper + '("../b/file").' + method + '()'
                    analysis, value = self.evaluate_value(source)
                    self.assertEqual(value.text_kind, 'iterator')
                    self.assertIsNone(value.function)
                    self.assertIsNone(value.payload)
                    if method == 'iter_mut':
                        self.assertEqual(value.items, (UNKNOWN,))
                        self.assertFalse(value.exact_items)
                        self.assertIsNone(value.text)
                        self.assertTrue(value.changed)
                        self.assertEqual(value.origins, frozenset(('b/file',)))
                        self.assertIn('An assignment destination cannot be updated',
                                      analysis.uncertainties)
                        _, wrapped = self.evaluate_value(
                            '{ let mut wrapped = ' + wrapper + '("../b/file"); '
                            'wrapped.iter_mut(); wrapped }')
                        self.assertIsNone(wrapped.payload)
                        self.assertIsNone(wrapped.text)
                        self.assertTrue(wrapped.changed)
                        self.assertEqual(wrapped.origins, frozenset(('b/file',)))
                    else:
                        self.assertEqual(tuple(item.text for item in value.items), ('../b/file',))
                        self.assertFalse(analysis.uncertainties)
                    analysis, _ = self.evaluate_value(
                        '{ for p in ' + source + ' { std::fs::read(p).unwrap(); } }')
                    if method == 'iter_mut':
                        self.assertFalse(analysis.resolved_reads)
                        self.assertIn('A filesystem path argument cannot be evaluated',
                                      analysis.uncertainties)
                    else:
                        self.assertEqual(analysis.resolved_reads, {'b/file'})
                        self.assertFalse(analysis.uncertainties)

    def test_error_empty_and_unknown_wrapper_iterators_yield_unknown_once(self):
        from rust_parser import UNKNOWN, Value

        for source in ('Err("../b/file")', 'None', 'unknown_variant',
                       'if flag { Some("../b/file") } else { None }'):
            for method in ('iter', 'into_iter', 'iter_mut'):
                with self.subTest(source=source, method=method):
                    analysis, value = self.evaluate_value(
                        '(' + source + ').' + method + '()',
                        env={'unknown_variant': Value(payload=Value(text='../b/file'))})
                    self.assertEqual(value.text_kind, 'iterator')
                    self.assertEqual(value.items, (UNKNOWN,))
                    if not source.startswith('if '):
                        self.assertFalse(analysis.reads)
                        self.assertFalse(analysis.resolved_reads)
                        self.assertFalse(analysis.uncertainties)

    def test_mutable_element_access_invalidates_the_collection_without_a_write(self):
        for collection in ('[]', '["../b/data/old.txt"]', 'vec![]',
                           'vec!["../b/data/old.txt"]'):
            for access in ('paths.iter_mut()', 'paths.get_mut(0)', 'paths.first_mut()',
                           'paths.last_mut()', 'paths.split_at_mut(0)', 'paths.chunks_mut(1)',
                           'paths.as_mut_slice()', '&mut paths[0]'):
                with self.subTest(collection=collection, access=access):
                    analysis, value = self.evaluate_value(
                        '{ let mut paths = ' + collection + '; let item = ' + access + '; paths }')
                    self.assertFalse(value.items)
                    self.assertFalse(value.exact_items)
                    self.assertIsNone(value.text)
                    if 'old.txt' in collection:
                        self.assertIn('b/data/old.txt', value.origins)
                        self.assertIn('b/data/old.txt', analysis.candidates)
                    self.assertTrue(analysis.uncertainties)
                    self.assertFalse(analysis.reads)
                    self.assertFalse(analysis.resolved_reads)

    def test_mutable_element_access_returns_only_origins(self):
        from rust_parser import Value

        item = Value(text='../b/data/old.txt', origins=frozenset(('b/data/old.txt',)))
        for kind, access in (('array', 'paths.iter_mut()'), ('slice', 'paths.get_mut(0)'),
                             ('collection:Vec', 'paths.first_mut()'),
                             ('collection:Vec', 'paths.last_mut()'),
                             ('collection:Vec', 'paths.split_at_mut(0)'),
                             ('collection:Vec', 'paths.chunks_mut(1)'),
                             ('collection:Vec', 'paths.as_mut_slice()'),
                             ('collection:HashMap', 'paths.values_mut()'),
                             ('collection:BTreeMap', 'paths.values_mut()'),
                             ('collection:Vec', '&mut paths[0]')):
            with self.subTest(kind=kind, access=access):
                env = {'paths': Value(items=(item,), text_kind=kind, exact_items=True)}
                analysis, result = self.evaluate_value(access, env=env)
                for value in (env['paths'], result):
                    self.assertFalse(value.items)
                    self.assertFalse(value.exact_items)
                    self.assertIsNone(value.text)
                    self.assertEqual(value.origins, item.origins)
                self.assertTrue(item.origins <= analysis.candidates)
                self.assertFalse(analysis.reads)
                self.assertFalse(analysis.resolved_reads)

    def test_mutable_iterator_string_append_prevents_exact_reads_of_old_items(self):
        analysis, value = self.evaluate_value(
            '{ let mut paths = vec!["../b/data/old.txt".to_string()]; '
            'for item in paths.iter_mut() { item.push_str(".bak"); } '
            'for path in paths { std::fs::read(path); } paths }')
        self.assertFalse(value.items)
        self.assertFalse(value.exact_items)
        self.assertIn('b/data/old.txt', analysis.candidates)
        self.assertTrue(analysis.uncertainties)
        self.assertFalse(analysis.resolved_reads)

    def test_mutable_iterator_callbacks_invalidate_items_before_later_reads(self):
        for collection in ('["../b/data/old.txt"]', 'vec!["../b/data/old.txt"]'):
            for callback in (
                    'for_each(|item| *item = "../c/data/new.txt")',
                    'try_for_each(|item| { *item = "../c/data/new.txt"; Ok(()) })',
                    'map(|item| { *item = "../c/data/new.txt"; item })',
                    'any(|item| { *item = "../c/data/new.txt"; true })'):
                with self.subTest(collection=collection, callback=callback):
                    analysis, value = self.evaluate_value(
                        '{ let mut paths = ' + collection + '; paths.iter_mut().'
                        + callback + '; for path in paths { std::fs::read(path); } paths }')
                    self.assertFalse(value.items)
                    self.assertFalse(value.exact_items)
                    self.assertIsNone(value.text)
                    self.assertIn('b/data/old.txt', value.origins)
                    self.assertTrue(value.origins <= analysis.candidates)
                    self.assertFalse(analysis.resolved_reads)
                    self.assertIn('An assignment destination cannot be updated', analysis.uncertainties)

    def test_mutable_iterator_for_loop_invalidates_empty_and_nonempty_lists(self):
        for collection in ('[]', '["../b/data/old.txt"]', 'vec![]',
                           'vec!["../b/data/old.txt"]'):
            with self.subTest(collection=collection):
                analysis, value = self.evaluate_value(
                    '{ let mut paths = ' + collection + '; '
                    'for item in paths.iter_mut() { *item = "../c/data/new.txt"; } paths }')
                self.assertFalse(value.items)
                self.assertFalse(value.exact_items)
                self.assertNotIn('c/data/new.txt', value.origins)
                self.assertIn('c/data/new.txt', analysis.candidates)
                self.assertTrue(value.origins <= analysis.candidates)
                self.assertFalse(analysis.resolved_reads)

    def test_mutable_iterator_closure_conservatively_invalidates_without_a_visible_write(self):
        analysis, value = self.evaluate_value(
            '{ let mut paths = vec!["../b/data/old.txt"]; '
            'paths.iter_mut().for_each(|_| ()); paths }')
        self.assertFalse(value.items)
        self.assertFalse(value.exact_items)
        self.assertIn('b/data/old.txt', value.origins)
        self.assertIn('An assignment destination cannot be updated', analysis.uncertainties)
        self.assertFalse(analysis.resolved_reads)

    def test_discarded_vec_items_remain_data_after_drop(self):
        from rust_parser import analyze

        for mutation in ('clear()', 'truncate(0)', 'drain(..)', 'pop()', 'remove(0)',
                         'swap_remove(0)', 'retain(|_| false)', 'retain_mut(|_| false)',
                         'dedup_by(|_, _| true)', 'dedup_by_key(|_| 0)'):
            with self.subTest(mutation=mutation):
                analysis = analyze(
                    'a/build.rs', 'fn main() { let mut paths = vec!["../b/data/x.txt"]; '
                    'paths.' + mutation + '; drop(paths); }', 'a', cwd_relative=True)
                self.assertIn('b/data/x.txt', analysis.candidates)
                self.assertIn('b/data/x.txt', analysis.used)
                self.assertFalse(analysis.reads)
                self.assertFalse(analysis.resolved_reads)

    def test_clear_preserves_discarded_origins_in_the_empty_value(self):
        analysis, value = self.evaluate_value(
            '{ let mut paths = vec!["../b/data/x.txt"]; paths.clear(); paths }')
        self.assertFalse(value.items)
        self.assertTrue(value.exact_items)
        self.assertEqual(value.origins, frozenset(('b/data/x.txt',)))
        self.assertTrue(value.origins <= analysis.candidates)
        self.assertFalse(analysis.resolved_reads)

    def test_exact_empty_vec_push_retains_the_inserted_item(self):
        for source in ('Vec::new()', 'Vec::with_capacity(4)', 'vec![]',
                       '{ let mut paths = vec!["local.txt"]; paths.clear(); paths }'):
            with self.subTest(source=source):
                analysis, value = self.evaluate_value(
                    '{ let mut paths = ' + source + '; paths.push("../b/data/x.txt"); paths }')
                self.assertTrue(value.exact_items)
                self.assertEqual(tuple(item.text for item in value.items), ('../b/data/x.txt',))
                self.assertFalse(analysis.uncertainties)
                analysis, _ = self.evaluate_value(
                    '{ let mut paths = ' + source + '; paths.push("../b/data/x.txt"); '
                    'for path in paths { std::fs::read(path); } }')
                self.assertEqual(analysis.resolved_reads, {'b/data/x.txt'})

    def test_push_does_not_make_unknown_contents_exact(self):
        from rust_parser import Value

        for items in ((), (Value(text='../b/data/old.txt',
                                 origins=frozenset(('b/data/old.txt',))),)):
            with self.subTest(items=items):
                receiver = Value(items=items, text_kind='collection:Vec')
                analysis, value = self.evaluate_value(
                    '{ let mut paths = source; paths.push("../c/data/new.txt"); '
                    'for path in paths { std::fs::read(path); } paths }', env={'source': receiver})
                self.assertFalse(value.exact_items)
                self.assertFalse(value.items)
                self.assertFalse(analysis.resolved_reads)
                self.assertIn('c/data/new.txt', value.origins)
                if items:
                    self.assertIn('b/data/old.txt', value.origins)

    def test_exact_items_require_known_literals_or_vec_constructors(self):
        from rust_parser import Value

        self.assertFalse(Value().exact_items)
        self.assertFalse(Value(items=(Value('x'),)).exact_items)
        for expression, expected in (
                ('[]', True), ('["x"]', True), ('["x"; 2]', True),
                ('["x"; count]', False), ('vec![]', True), ('vec!["x"]', True),
                ('vec!["x"; 2]', True), ('vec!["x"; count]', False),
                ('Vec::new()', True), ('Vec::with_capacity(4)', True),
                ('unknown()', False), ('("x",)', False)):
            with self.subTest(expression=expression):
                _, value = self.evaluate_value(expression)
                self.assertEqual(value.exact_items, expected)

    def test_push_after_invalidation_does_not_restore_exact_items(self):
        for mutation in ('paths.truncate(0);', 'paths.unknown();',
                         'paths.iter_mut().for_each(|item| *item = "local.txt");'):
            with self.subTest(mutation=mutation):
                _, value = self.evaluate_value(
                    '{ let mut paths = vec!["local.txt"]; ' + mutation
                    + ' paths.push("../b/data/x.txt"); paths }')
                self.assertFalse(value.exact_items)
                self.assertFalse(value.items)
                self.assertIn('b/data/x.txt', value.origins)

    def test_merge_items_are_exact_only_when_all_lists_are_exact_and_equal_length(self):
        from rust_parser import Value, merge_values

        empty = Value(exact_items=True)
        one = Value(items=(Value('x'),), exact_items=True)
        other = Value(items=(Value('y'),), exact_items=True)
        for values, expected in (((empty,), True), ((empty, empty), True),
                                 ((one, other), True), ((empty, one), False),
                                 ((empty, Value()), False),
                                 ((one, Value(items=one.items)), False)):
            with self.subTest(values=values):
                self.assertEqual(merge_values(values).exact_items, expected)
        self.assertFalse(merge_values((one, other), merge_items=False).exact_items)

    def test_exact_empty_collections_still_evaluate_loop_bodies_with_unknown_items(self):
        for source in ('[]', 'vec![]', 'Vec::new()', 'Vec::with_capacity(4)',
                       '{ let mut paths = vec!["local.txt"]; paths.clear(); paths }'):
            with self.subTest(source=source):
                analysis, _ = self.evaluate_value(
                    '{ for path in ' + source + ' { std::fs::read("../b/data/body.txt"); '
                    'std::fs::read(path); } }')
                self.assertEqual(analysis.resolved_reads, {'b/data/body.txt'})
                self.assertIn('A filesystem path argument cannot be evaluated', analysis.uncertainties)


class RustReceiverMutationAndLoopExitTests(unittest.TestCase):
    evaluate_value = RustIteratorMetadataTests.evaluate_value

    def test_unknown_methods_preserve_noncollection_receiver_bindings(self):
        from rust_parser import Value

        argument = Value(text='../c/new.txt', origins=frozenset(('c/new.txt',)))
        sibling = Value(items=(argument,), text_kind='collection:Vec', exact_items=True)
        for text_kind in ('path', 'str', 'string'):
            path = Value(text='../b/data', origins=frozenset(('b/data',)),
                         rooted=True, assumed=True, parent_steps=2, pathish=True,
                         text_kind=text_kind)
            for receiver in (path, Value(function='Some', payload=path),
                             Value(function='Ok', payload=Value(function='Some', payload=path))):
                holder = Value(items=(receiver, sibling), fields=('path', 'other'))
                for expression, original in (
                        ('{ source.unknown(argument); source }', receiver),
                        ('{ Some(source).unknown(argument); source }', receiver),
                        ('{ holder.path.unknown(argument); holder }', holder)):
                    with self.subTest(text_kind=text_kind, receiver=receiver, expression=expression):
                        analysis, value = self.evaluate_value(
                            expression, env={'source': receiver, 'holder': holder, 'argument': argument})
                        self.assertIs(value, original)
                        self.assertTrue(argument.origins.isdisjoint(analysis.candidates))

    def test_field_mutation_invalidates_items_before_later_reads(self):
        for receiver in ('holder.paths', '(holder.paths)', '(*(&holder)).paths',
                         'holder.nested.paths'):
            nested = 'nested' in receiver
            initializer = ('Holder { nested: Paths { paths: vec!["../b/old.txt"] } }'
                           if nested else 'Holder { paths: vec!["../b/old.txt"] }')
            for method in ('resize_with(2, || "local.txt")', 'iter_mut()', 'get_mut(0)',
                           'as_mut()', 'unknown()'):
                with self.subTest(receiver=receiver, method=method):
                    analysis, value = self.evaluate_value(
                        '{ let mut holder = ' + initializer + '; ' + receiver + '.' + method
                        + '; for path in ' + receiver + ' { std::fs::read(path); } '
                        + receiver + ' }')
                    self.assertFalse(value.items)
                    self.assertFalse(value.exact_items)
                    self.assertIn('b/old.txt', analysis.candidates)
                    self.assertTrue(analysis.uncertainties)
                    self.assertFalse(analysis.resolved_reads)

    def test_mutable_wrapper_payloads_cannot_supply_old_collection_items(self):
        for wrapper in ('Some', 'Ok'):
            for method in ('iter_mut()', 'as_mut()', 'unknown()'):
                for storage in ('temporary', 'binding', 'field'):
                    with self.subTest(wrapper=wrapper, method=method, storage=storage):
                        wrapped = wrapper + '(vec!["../b/old.txt"])'
                        if storage == 'temporary':
                            source = ('{ for paths in ' + wrapped + '.' + method
                                      + ' { for path in paths { std::fs::read(path); } } }')
                        else:
                            receiver = 'paths' if storage == 'binding' else 'holder.paths'
                            declaration = ('let mut paths = ' + wrapped if storage == 'binding'
                                           else 'let mut holder = Holder { paths: ' + wrapped + ' }')
                            source = ('{ ' + declaration + '; ' + receiver + '.' + method
                                      + '; for path in ' + receiver
                                      + '.unwrap() { std::fs::read(path); } }')
                        analysis, _ = self.evaluate_value(source)
                        self.assertIn('b/old.txt', analysis.candidates)
                        self.assertTrue(analysis.uncertainties)
                        self.assertFalse(analysis.resolved_reads)

    def test_unwrapped_receiver_mutation_invalidates_the_wrapper_binding(self):
        for method in ('iter_mut()', 'resize_with(2, || "local.txt")'):
            with self.subTest(method=method):
                analysis, value = self.evaluate_value(
                    '{ let mut holder = Holder { paths: Some(vec!["../b/old.txt"]) }; '
                    'holder.paths.unwrap().' + method + '; '
                    'for path in holder.paths.unwrap() { std::fs::read(path); } holder }')
                self.assertFalse(value.items)
                self.assertFalse(value.fields)
                self.assertIsNone(value.payload)
                self.assertIn('b/old.txt', analysis.candidates)
                self.assertFalse(analysis.resolved_reads)

    def test_field_invalidation_preserves_an_unmodified_sibling_collection(self):
        analysis, _ = self.evaluate_value(
            '{ let mut holder = Holder { paths: vec!["../b/old.txt"], '
            'other: vec!["../c/keep.txt"] }; holder.paths.iter_mut(); '
            'for path in holder.paths { std::fs::read(path); } '
            'for path in holder.other { std::fs::read(path); } }')
        self.assertEqual(analysis.resolved_reads, {'c/keep.txt'})
        self.assertIn('b/old.txt', analysis.candidates)

    def test_unknown_wrapper_method_invalidates_the_payload_root_binding(self):
        analysis, value = self.evaluate_value(
            '{ let mut paths = vec!["../b/old.txt"]; Some(paths).unknown(); '
            'for path in paths { std::fs::read(path); } paths }')
        self.assertFalse(value.items)
        self.assertFalse(value.exact_items)
        self.assertIn('b/old.txt', analysis.candidates)
        self.assertFalse(analysis.resolved_reads)

    def test_unconditional_loop_exits_prevent_resolved_reads_of_later_items(self):
        for exit_expression in ('break;', 'return;', 'panic!();',
                                'unreachable!();', 'todo!();', 'std::panic!();', 'std::process::exit(1);'):
            with self.subTest(exit_expression=exit_expression):
                analysis, _ = self.evaluate_value(
                    '{ for path in ["../b/first.txt", "../c/later.txt", "../d/last.txt"] { '
                    'std::fs::read(path); ' + exit_expression + ' } }')
                self.assertEqual(analysis.resolved_reads, {'b/first.txt'})
                self.assertTrue({'c/later.txt', 'd/last.txt'} <= analysis.candidates)
                self.assertTrue({'c/later.txt', 'd/last.txt'} <= analysis.used)
                self.assertIn('A loop may exit before later items', analysis.uncertainties)

    def test_nested_exits_do_not_limit_the_enclosing_loop_items(self):
        for nested in ('', 'let callback = || { return; };',
                       'let _ = &path;', 'let _ = *pointer;', 'let _ = path as &str;',
                       'let callback = || { fallible()?; };',
                       'let callback = || { panic!(); };',
                       'loop { break; }', 'for _ in [0] { break; }',
                       'while flag { break; }', 'fn helper() { return; }'):
            with self.subTest(nested=nested):
                analysis, _ = self.evaluate_value(
                    '{ for path in ["../b/first.txt", "../c/later.txt"] { '
                    + nested + ' std::fs::read(path); } }')
                self.assertEqual(analysis.resolved_reads, {'b/first.txt', 'c/later.txt'})
                self.assertNotIn('A loop may exit before later items', analysis.uncertainties)


class RustRootedStringsAndCallbackStateTests(unittest.TestCase):
    evaluate_value = RustIteratorMetadataTests.evaluate_value

    def test_manifest_strings_keep_the_workspace_root_through_text_methods(self):
        methods = ('trim()', 'trim_start()', 'trim_end()', 'to_owned()', 'to_string()',
                   'to_owned().as_str()', 'strip_prefix("").unwrap()',
                   'strip_suffix("").unwrap()', 'trim_start_matches(" ")',
                   'trim_end_matches(" ")', "trim_matches(' ')", 'repeat(1)')
        for method in methods:
            with self.subTest(method=method):
                analysis, value = self.evaluate_value(
                    'concat!(env!("CARGO_MANIFEST_DIR"), '
                    '"/../shared/config.json").' + method)
                preserving = method in ('to_owned()', 'to_string()', 'to_owned().as_str()')
                self.assertEqual(value.text, './shared/config.json' if preserving else None)
                self.assertTrue(value.rooted)
                self.assertTrue(value.normalized)
                self.assertEqual(bool(analysis.uncertainties), not preserving)
                analysis, _ = self.evaluate_value(
                    'std::fs::read(concat!(env!("CARGO_MANIFEST_DIR"), '
                    '"/../shared/config.json").' + method + ')')
                self.assertEqual(analysis.resolved_reads,
                                 {'shared/config.json'} if preserving else set())
                self.assertEqual(bool(analysis.uncertainties), not preserving)

    def test_rooted_text_transformations_preserve_metadata_or_report_uncertainty(self):
        from rust_parser import Value

        root = Value('shared/config.json', origins=frozenset(('shared',)), rooted=True,
                     assumed=True, parent_steps=2, text_kind='str')
        methods = ('trim()', 'trim_start()', 'trim_end()', 'to_owned()', 'to_string()',
                   'to_owned().as_str()', 'strip_prefix("")', 'strip_suffix("")',
                   'trim_start_matches(" ")', 'trim_end_matches(" ")',
                   'trim_matches(" ")', 'repeat(1)')
        for method in methods:
            with self.subTest(method=method):
                analysis, value = self.evaluate_value('root.' + method, env={'root': root})
                self.assertTrue(value.rooted)
                self.assertTrue(value.assumed)
                self.assertEqual(value.parent_steps, 2)
                self.assertTrue(root.origins <= value.origins)
                preserving = method in ('to_owned()', 'to_string()', 'to_owned().as_str()')
                self.assertEqual(value.text, root.text if preserving else None)
                self.assertEqual(bool(analysis.uncertainties), not preserving)
        analysis, value = self.evaluate_value('root.repeat(0)', env={'root': root})
        self.assertIsNone(value.text)
        self.assertTrue(value.rooted)
        self.assertEqual(value.origins, root.origins)
        self.assertTrue(value.assumed)
        self.assertEqual(value.parent_steps, root.parent_steps)
        self.assertTrue(analysis.uncertainties)
        for count in ('2', 'count'):
            with self.subTest(count=count):
                argument = Value(origins=frozenset(('other/count.txt',)), text_kind='display')
                analysis, value = self.evaluate_value(
                    'root.repeat(' + count + ')', env={'root': root, 'count': argument})
                self.assertIsNone(value.text)
                self.assertEqual(value.origins, root.origins | argument.origins
                                 if count == 'count' else root.origins)
                self.assertIn('A string transformation may change its rooted prefix',
                              analysis.uncertainties)
        for method in ('strip_prefix("shared/")', 'strip_suffix(".json")',
                       'trim_start_matches("shared/")', 'trim_end_matches(".json")',
                       'trim_matches("shared/")',
                       'replace("shared", "other")'):
            with self.subTest(method=method):
                analysis, value = self.evaluate_value('root.' + method, env={'root': root})
                self.assertIsNone(value.text)
                self.assertTrue(root.origins <= value.origins)
                self.assertTrue(analysis.uncertainties)

    def test_any_and_all_keep_each_possible_final_outer_binding(self):
        for method in ('any', 'all'):
            for predicate in ('predicate', 'true', 'false'):
                with self.subTest(method=method, predicate=predicate):
                    analysis, value = self.evaluate_value(
                        '{ let mut saved = "../b/original.txt"; '
                        '["../c/first.txt", "../d/last.txt"].iter().' + method
                        + '(|path| { saved = path; ' + predicate + ' }); saved }',
                        env={'predicate': Value()})
                    self.assertNotIn('A callback may update captured state repeatedly',
                                     analysis.uncertainties)
                    self.assertIsNone(value.text)
                    self.assertEqual(value.origins,
                                     frozenset(('b/original.txt', 'c/first.txt'))
                                     if (method, predicate) in (('any', 'true'), ('all', 'false'))
                                     else frozenset(('b/original.txt', 'c/first.txt', 'd/last.txt')))
                    analysis.record(value, exact=True)
                    self.assertTrue(analysis.uncertainties)
                    self.assertFalse(analysis.resolved_reads)

    def test_any_and_all_invoke_items_with_sequential_outer_bindings(self):
        for method, result in (('any', 'false'), ('all', 'true')):
            with self.subTest(method=method):
                analysis, _ = self.evaluate_value(
                    '{ let mut saved = "../b/original.txt"; '
                    '["../c/first.txt", "../d/last.txt"].iter().' + method
                    + '(|path| { let previous = saved; saved = path; '
                    'std::fs::read(previous); ' + result + ' }); }')
                self.assertIn('c/first.txt', analysis.resolved_reads)
                self.assertNotIn('d/last.txt', analysis.resolved_reads)

    def test_mutable_wrapper_access_drops_scalar_and_collection_payloads(self):
        from rust_parser import Value

        path = Value('../b/old.txt', origins=frozenset(('b/old.txt',)), text_kind='str')
        collection = Value(items=(path,), text_kind='collection:Vec', exact_items=True)
        for wrapper in ('Some', 'Ok'):
            for payload in (path, collection):
                for access in ('iter_mut()', 'as_mut()', 'get_mut(0)'):
                    for receiver in ('source', 'holder.source'):
                        with self.subTest(wrapper=wrapper, payload=payload,
                                          access=access, receiver=receiver):
                            source = Value(function=wrapper, payload=payload)
                            holder = Value(items=(source, collection), fields=('source', 'other'))
                            analysis, value = self.evaluate_value(
                                '{ ' + receiver + '.' + access + '; ' + receiver + ' }',
                                env={'source': source, 'holder': holder})
                            self.assertEqual(value.function, wrapper)
                            self.assertIsNone(value.payload)
                            self.assertIn('b/old.txt', analysis.candidates)
                            self.assertTrue(analysis.uncertainties)
                            analysis.record(value, exact=True)
                            self.assertFalse(analysis.resolved_reads)


class RustRootedSuffixAndSliceRestTests(unittest.TestCase):
    evaluate_value = RustCallbackReadTests.evaluate_value

    def test_string_appends_with_rooted_suffixes_drop_exact_text(self):
        expressions = (
            'root + suffix',
            '{ let mut s = root; s += suffix; s }',
            '{ let mut s = root; s.push_str(suffix); s }',
            'format!("{}{}", root, suffix)',
            'format!("{1}{0}", suffix, root)',
            'format!("prefix{suffix}")',
            '{ let mut s = root; write!(&mut s, "{suffix}"); s }',
            '{ let mut s = root; writeln!(&mut s, "{suffix}"); s }',
            '{ let mut s = root; write!(&mut s, "{root}{suffix}"); s }',
        )
        for rooted in (False, True):
            for expression in expressions:
                with self.subTest(rooted=rooted, expression=expression):
                    root = Value('b/prefix', origins=frozenset(('b/prefix',)),
                                 rooted=rooted, text_kind='string')
                    suffix = Value('c/suffix', origins=frozenset(('c/suffix',)),
                                   rooted=True, text_kind='str')
                    analysis, value = self.evaluate_value(expression, {'root': root, 'suffix': suffix})
                    self.assertIsNone(value.text)
                    self.assertTrue(suffix.origins <= value.origins)
                    if expression != 'format!("prefix{suffix}")':
                        self.assertTrue(root.origins <= value.origins)
                    self.assertIn('A string append has a rooted suffix', analysis.uncertainties)
                    analysis.record(value, exact=True)
                    self.assertFalse(analysis.resolved_reads)

    def test_manifest_string_as_append_suffix_cannot_resolve_a_read(self):
        for expression in (
                '"prefix".to_owned() + env!("CARGO_MANIFEST_DIR")',
                '{ let mut s = "prefix".to_owned(); s += env!("CARGO_MANIFEST_DIR"); s }',
                'format!("prefix{}", env!("CARGO_MANIFEST_DIR"))',
                '{ let mut s = "prefix".to_owned(); '
                's.push_str(env!("CARGO_MANIFEST_DIR")); s }',
                '{ let mut s = "prefix".to_owned(); '
                'write!(&mut s, "{}", env!("CARGO_MANIFEST_DIR")); s }'):
            with self.subTest(expression=expression):
                analysis, value = self.evaluate_value(expression)
                self.assertIsNone(value.text)
                self.assertTrue(analysis.uncertainties)
                analysis.record(value, exact=True)
                self.assertFalse(analysis.resolved_reads)

    def test_slice_rest_bindings_keep_collection_kind_and_items(self):
        cases = (
            ('[_, tail @ ..]', '["skip", "../b/one", "../c/two"]',
             ('../b/one', '../c/two')),
            ('[tail @ .., _]', '["../b/one", "../c/two", "skip"]',
             ('../b/one', '../c/two')),
            ('[_, tail @ .., _]', '["skip", "../b/one", "skip"]', ('../b/one',)),
            ('[tail @ ..]', '[1, 2]', ('1', '2')),
            ('[_, tail @ ..]', '["skip"]', ()),
            ('[tail @ ..]', '[]', ()),
        )
        for pattern, source, items in cases:
            with self.subTest(pattern=pattern, source=source):
                expression = '{ let ' + pattern + ' = ' + source + '; tail'
                analysis, value = self.evaluate_value(expression + ' }')
                self.assertEqual(value.text_kind, 'slice')
                self.assertEqual(tuple(item.text for item in value.items), items)
                self.assertFalse(analysis.uncertainties)
                analysis, iterator = self.evaluate_value(expression + '.iter() }')
                self.assertEqual(iterator.text_kind, 'iterator')
                self.assertEqual(tuple(item.text for item in iterator.items), items)
                self.assertFalse(analysis.uncertainties)

    def test_slice_tail_iteration_reads_each_remaining_path(self):
        analysis, _ = self.evaluate_value(
            '{ let [_, tail @ ..] = ["skip", "../b/one", "../c/two"]; '
            'for path in tail.iter() { std::fs::read(path); } }')
        self.assertEqual(analysis.resolved_reads, {'b/one', 'c/two'})
        self.assertFalse(analysis.uncertainties)


class RepeatedMutationTests(unittest.TestCase):
    def evaluate_value(self, expression, env=None):
        analysis = Analysis('a/build.rs', 'fn main() { let result = ' + expression + '; }',
                            'a', cwd_relative=True)
        binding = next(node for node in analysis.unit.by_kind['let_declaration']
                       if analysis.unit.text(field(node, 'pattern')) == 'result')
        value = analysis.evaluate(analysis.unit.expr(field(binding, 'value')), env)
        return analysis, value

    def test_repeated_callbacks_discard_changed_capture_text_and_items(self):
        callbacks = (
            'for_each(|_| { BODY })', 'try_for_each(|_| { BODY Ok(()) })',
            'fold((), |_, _| { BODY })', 'any(|_| { BODY false })',
            'all(|_| { BODY true })', 'find(|_| { BODY true })',
            'map(|_| { BODY })', 'filter_map(|_| { BODY None })',
            'flat_map(|_| { BODY [] })', 'filter(|_| { BODY true })',
            'inspect(|_| { BODY })', 'map_while(|_| { BODY None })',
            'take_while(|_| { BODY true })', 'skip_while(|_| { BODY true })',
            'scan((), |_, _| { BODY None })', 'intersperse_with(|| { BODY 0 })',
            'map_windows(|_| { BODY 0 })',
        )
        for callback in callbacks:
            for initial, mutation, origins in (
                    ('"../b/data/old.txt"', 'path = "../b/data/old.txt";',
                     {'b/data/old.txt'}),
                    ('vec!["../b/data/old.txt"]', 'path = vec!["../c/data/new.txt"];',
                     {'b/data/old.txt', 'c/data/new.txt'})):
                with self.subTest(callback=callback, initial=initial):
                    body = ('std::fs::read("../d/data/inside.txt"); '
                            + ('std::fs::read(path); ' if initial.startswith('"') else '')
                            + mutation)
                    analysis, value = self.evaluate_value(
                        '{ let mut path = ' + initial + '; [0, 1].into_iter().'
                        + callback.replace('BODY', body) + '; path }')
                    if callback.startswith(('any(', 'all(')):
                        if initial.startswith('"'):
                            self.assertEqual(value.text, '../b/data/old.txt')
                            self.assertFalse(value.items)
                            self.assertFalse(value.exact_items)
                            self.assertEqual(value.origins, frozenset(('b/data/old.txt',)))
                        else:
                            self.assertIsNone(value.text)
                            self.assertEqual(len(value.items), 1)
                            self.assertIsNone(value.items[0].text)
                            self.assertEqual(value.items[0].origins, frozenset(origins))
                            self.assertTrue(value.exact_items)
                            self.assertEqual(value.origins, frozenset(origins))
                        self.assertNotIn('A callback may update captured state repeatedly',
                                         analysis.uncertainties)
                    else:
                        self.assertIsNone(value.text)
                        self.assertFalse(value.items)
                        self.assertFalse(value.exact_items)
                        self.assertEqual(value.origins, frozenset(origins))
                        self.assertIn('A callback may update captured state repeatedly',
                                      analysis.uncertainties)
                    self.assertEqual(analysis.resolved_reads,
                                     {'d/data/inside.txt', 'b/data/old.txt'}
                                     if initial.startswith('"') else {'d/data/inside.txt'})

    def test_nonlocal_text_mutations_and_mutable_borrows_invalidate_values(self):
        origins = frozenset(('b/data/old.txt',))
        sibling = Value('../c/data/sibling.txt', origins=frozenset(('c/data/sibling.txt',)),
                        text_kind='string')
        methods = ('push_str(".bak")', 'push(\'x\')', 'insert(0, \'x\')',
                   'insert_str(0, "x")', 'clear()', 'truncate(0)',
                   'set_file_name("new.txt")', 'set_extension("bak")', 'pop()',
                   'extend([\'x\'])', 'remove(0)', 'retain(|_| true)',
                   'replace_range(.., "x")', 'drain(..)', 'split_off(0)')
        for kind in ('string', 'pathbuf', 'osstring', None):
            for access in ('paths.0', 'paths[0]', '*paths', 'paths.clone()'):
                for mutation in (*methods, None):
                    with self.subTest(kind=kind, access=access, mutation=mutation):
                        path = Value('../b/data/old.txt', origins=origins, text_kind=kind,
                                     pathish=kind in ('pathbuf', None), verified=True)
                        aggregate = access in ('paths.0', 'paths[0]')
                        env = {'paths': Value(items=(path, sibling), origins=origins | sibling.origins,
                                              text_kind='array',
                                              exact_items=True) if aggregate else path}
                        operation = ('let alias = &mut (' + access + ');' if mutation is None
                                     else '(' + access + ').' + mutation + ';')
                        analysis, value = self.evaluate_value(
                            '{ ' + operation + ' paths }', env)
                        if access == 'paths.0':
                            value, other = value.items
                            self.assertIs(other, sibling)
                        self.assertIsNone(value.text)
                        self.assertFalse(value.items)
                        self.assertFalse(value.exact_items)
                        self.assertTrue(origins <= value.origins)
                        self.assertTrue(origins <= analysis.candidates)
                        self.assertIn('An assignment destination cannot be updated',
                                      analysis.uncertainties)
                        analysis.record(value, exact=True)
                        self.assertFalse(analysis.resolved_reads)
            path = Value('../b/data/old.txt', origins=origins, text_kind=kind,
                         pathish=kind in ('pathbuf', None), verified=True)
            analysis, value = self.evaluate_value(
                '{ let alias = &mut path; path }', {'path': path})
            self.assertIsNone(value.text)
            self.assertEqual(value.origins, origins)
            self.assertTrue(origins <= analysis.candidates)
            self.assertTrue(analysis.uncertainties)

    def test_stored_text_borrows_invalidate_paths(self):
        for kind in ('string', 'pathbuf', 'osstring'):
            for operation in (
                    'let alias = &mut path;',
                    'let alias = (({ { (&mut path) } }));',
                    'let mut alias; alias = &mut path;',
                    'let mut alias; alias = ({ (&mut path) });',
                    'let alias = Holder { path: ({ &mut path }) };',
                    'let alias = (({ &mut path }),);',
                    'let alias = [({ &mut path })];',
                    'let alias = [({ &mut path }); 1];'):
                with self.subTest(kind=kind, operation=operation):
                    path = Value('../b/data/old.txt', text_kind=kind,
                                 origins=frozenset(('b/data/old.txt',)))
                    analysis, value = self.evaluate_value(
                        '{ ' + operation + ' path }', {'path': path})
                    self.assertIsNone(value.text)
                    self.assertEqual(value.origins, path.origins)
                    self.assertTrue(analysis.uncertainties)

    def test_direct_text_borrow_arguments_preserve_paths(self):
        for kind in ('string', 'pathbuf', 'osstring'):
            for operation in (
                    'std::fs::read(&mut path);',
                    'std::fs::read((&mut ((path))));',
                    'let read = std::fs::read({ (&mut path) });',
                    'let read = path.ends_with(&mut path);',
                    'let read = path.ends_with(({ &mut path }));',
                    'advance(path.by_ref());',
                    'advance((&mut path).by_ref());',
                    '{ &mut path; };'):
                with self.subTest(kind=kind, operation=operation):
                    path = Value('../b/data/old.txt', text_kind=kind,
                                 origins=frozenset(('b/data/old.txt',)))
                    _, value = self.evaluate_value(
                        '{ ' + operation + ' path }', {'path': path})
                    self.assertEqual(value.text, path.text)
                    self.assertEqual(value.origins, path.origins)


class RustReachableReadsAndCollectionCopiesTests(unittest.TestCase):
    evaluate_value = RepeatedMutationTests.evaluate_value

    def test_conditional_loop_exits_keep_all_reads_and_earlier_states(self):
        for exit_expression in (
                'std::fs::read(path)?;',
                'if flag { break; }',
                'if flag { return; }',
                'if flag { panic!(); }',
                'match flag { true => break, false => {} }',
                '{ if flag { return; } }',
                '{ break; }'):
            with self.subTest(exit_expression=exit_expression):
                analysis, value = self.evaluate_value(
                    '{ let mut saved = "../e/before.txt"; '
                    'for path in ["../b/first.txt", "../c/later.txt", "../d/last.txt"] { '
                    'std::fs::read(path); saved = path; ' + exit_expression + ' } saved }')
                self.assertEqual(analysis.resolved_reads,
                                 {'b/first.txt', 'c/later.txt', 'd/last.txt'})
                self.assertTrue({'e/before.txt', 'b/first.txt', 'c/later.txt',
                                 'd/last.txt'} <= value.origins)
                self.assertNotIn('A loop may exit before later items', analysis.uncertainties)

    def test_cfg_gated_and_local_macro_exits_keep_later_exact_reads(self):
        for statement in ('#[cfg(feature = "optional")] break;',
                          '#[cfg(feature = "optional")] return;',
                          '#[cfg(feature = "optional")] std::panic!();',
                          'macro_rules! panic { () => {} } panic!();',
                          'macro_rules! unreachable { () => {} } unreachable!();',
                          'macro_rules! todo { () => {} } todo!();'):
            with self.subTest(statement=statement):
                analysis, _ = self.evaluate_value(
                    '{ for path in ["../b/first.txt", "../c/later.txt"] { '
                    'std::fs::read(path); ' + statement + ' } }')
                self.assertEqual(analysis.resolved_reads, {'b/first.txt', 'c/later.txt'})
                self.assertNotIn('A loop may exit before later items', analysis.uncertainties)

    def test_unconditional_standard_exits_stop_before_later_items(self):
        for statement in ('break;', 'return;', 'panic!();', 'std::panic!();',
                          'core::unreachable!();', 'std::todo!();', 'std::process::exit(0);'):
            with self.subTest(statement=statement):
                analysis, _ = self.evaluate_value(
                    '{ for path in ["../b/first.txt", "../c/later.txt"] { '
                    'std::fs::read(path); ' + statement + ' } }')
                self.assertEqual(analysis.resolved_reads, {'b/first.txt'})
                self.assertIn('A loop may exit before later items', analysis.uncertainties)

    def test_completed_known_loops_keep_only_the_final_binding(self):
        for statement in ('', 'let callback = || { return; };',
                          'fn helper() { return; }', 'loop { break; }',
                          'for _ in [0] { break; }', 'while flag { break; }'):
            with self.subTest(statement=statement):
                analysis, value = self.evaluate_value(
                    '{ let mut saved = "../b/before.txt"; '
                    'for path in ["../c/first.txt", "../d/final.txt"] { '
                    'saved = path; ' + statement + ' } std::fs::read(saved); saved }')
                self.assertEqual(value.text, '../d/final.txt')
                self.assertEqual(value.origins, frozenset(('d/final.txt',)))
                self.assertEqual(analysis.resolved_reads, {'d/final.txt'})

    def test_continue_keeps_possible_earlier_loop_states(self):
        analysis, value = self.evaluate_value(
            '{ let mut saved = "../b/before.txt"; '
            'for path in ["../c/first.txt", "../d/final.txt"] { '
            'if flag { continue; } saved = path; } saved }')
        self.assertTrue({'b/before.txt', 'c/first.txt', 'd/final.txt'} <= value.origins)
        self.assertNotIn('A loop may exit before later items', analysis.uncertainties)

    def test_nested_diverging_macros_keep_possible_earlier_loop_states(self):
        for macro in ('panic', 'unreachable', 'todo', 'unimplemented'):
            with self.subTest(macro=macro):
                _, value = self.evaluate_value(
                    '{ let mut saved = "../b/before.txt"; '
                    'for path in ["../c/first.txt", "../d/final.txt"] { '
                    'saved = path; if flag { std::' + macro + '!(); } } saved }')
                self.assertTrue({'b/before.txt', 'c/first.txt', 'd/final.txt'} <= value.origins)

    def test_flatten_known_collections_keeps_each_exact_read(self):
        for source in ('[["../b/first.txt"], ["../c/second.txt"]]',
                       '[&["../b/first.txt"], &["../c/second.txt"]]',
                       '[vec!["../b/first.txt"], vec!["../c/second.txt"]]'):
            with self.subTest(source=source):
                analysis, _ = self.evaluate_value(
                    '{ for path in ' + source + '.into_iter().flatten() { '
                    'std::fs::read(path); } }')
                self.assertEqual(analysis.resolved_reads, {'b/first.txt', 'c/second.txt'})
                self.assertFalse(analysis.uncertainties)

    def test_enumerate_keeps_display_indices_and_exact_item_reads(self):
        _, value = self.evaluate_value(
            '["../b/first.txt", "../c/second.txt"].into_iter().enumerate()')
        self.assertEqual(tuple(item.items[0].text for item in value.items), ('0', '1'))
        self.assertTrue(all(item.items[0].text_kind == 'display' for item in value.items))
        analysis, _ = self.evaluate_value(
            '{ for (index, path) in ["../b/first.txt", "../c/second.txt"]'
            '.into_iter().enumerate() { std::fs::read(path); } }')
        self.assertEqual(analysis.resolved_reads, {'b/first.txt', 'c/second.txt'})
        self.assertFalse(analysis.uncertainties)

    def test_equal_scalar_variant_payloads_keep_exact_reads(self):
        for variant in ('Some', 'Ok'):
            with self.subTest(variant=variant):
                analysis, _ = self.evaluate_value(
                    '{ let path = if flag { ' + variant + '("../b/data.txt") } '
                    'else { ' + variant + '("../b/data.txt") }; '
                    'std::fs::read(path.unwrap()); }')
                self.assertEqual(analysis.resolved_reads, {'b/data.txt'})

    def test_payload_merge_compares_only_scalar_path_metadata(self):
        from dataclasses import replace
        from rust_parser import merge_values

        payload = Value('../b/data.txt', text_kind='str', origins=frozenset(('b/data.txt',)),
                        rooted=True, assumed=True, parent_steps=2, pathish=True, verified=True)
        for variant in ('Some', 'Ok', 'Err'):
            first = Value(function=variant, payload=payload)
            with self.subTest(variant=variant):
                self.assertIs(merge_values((first, replace(first, payload=replace(payload)))).payload,
                              payload)
                for key, different in (
                        ('text', '../c/other.txt'), ('text_kind', 'string'),
                        ('origins', frozenset(('c/other.txt',))), ('rooted', False),
                        ('assumed', False), ('parent_steps', 1), ('pathish', False),
                        ('verified', False), ('items', (Value('nested'),))):
                    with self.subTest(key=key):
                        other = replace(first, payload=replace(payload, **{key: different}))
                        self.assertIsNone(merge_values((first, other)).payload)
                self.assertIs(merge_values((first, replace(first, function='Other'))).payload,
                              payload)
                self.assertIsNone(merge_values((first, replace(
                    first, function='Other', payload=replace(payload)))).payload)
        nested = Value(items=(Value('leaf'),))
        for _ in range(1100):
            nested = Value(items=(nested,))
        with patch.object(Value, '__eq__', side_effect=AssertionError('Recursive payload comparison')):
            self.assertIsNone(merge_values((Value(function='Some', payload=nested),
                                           Value(function='Some', payload=replace(nested)))).payload)

    def test_trait_method_conflicts_follow_module_and_import_scope(self):
        evaluate = RustCallbackReadTests.evaluate_value
        trait = 'trait Ext { fn trim(&self) -> &str; }'
        for declarations, conflict in (
                ('mod sibling { ' + trait + ' }', False),
                (trait, True),
                ('mod sibling { pub ' + trait + ' } use sibling::Ext;', True),
                ('mod sibling { pub ' + trait + ' } use sibling::Ext as Alias;', True),
                ('mod sibling { pub ' + trait + ' } '
                 'fn unrelated() { use crate::sibling::Ext; }', False),
                ('mod sibling { pub ' + trait + ' } '
                 'mod other { use super::sibling::Ext as Alias; }', False),
                ('mod sibling { pub ' + trait + ' } use sibling::*;', True),
                ('mod sibling { ' + trait + ' } use std::path::*;', False),
                ('mod sibling { ' + trait + ' } use core::fmt::*;', False),
                ('mod sibling { ' + trait + ' } use std::fmt::*;', False),
                ('mod sibling { ' + trait + ' } use alloc::borrow::*;', False),
                ('mod sibling { ' + trait + ' use unrelated::*; }', False)):
            with self.subTest(declarations=declarations):
                analysis, value = evaluate(self,
                    '" ../b/data.txt ".trim()',
                    declarations=declarations)
                if conflict:
                    self.assertIsNone(value.text)
                    self.assertIn('An unknown method may read or change a path', analysis.uncertainties)
                else:
                    self.assertEqual(value.text, '../b/data.txt')
                    self.assertFalse(analysis.uncertainties)
                    analysis.record(value, exact=True)
                    self.assertEqual(analysis.resolved_reads, {'b/data.txt'})

    def test_trait_and_glob_conflicts_stop_at_the_module_boundary(self):
        trait = 'trait Ext { fn join(&self, p: &str) -> std::path::PathBuf; }'
        call = 'fn run() { std::path::Path::new("../b").join("data.txt"); }'
        for source, conflict in (
                (trait + ' mod child { ' + call + ' }', False),
                ('mod parent { ' + trait + ' mod child { ' + call + ' } }', False),
                (trait + ' mod child { use super::Ext; ' + call + ' }', True),
                (trait + ' mod child { use super::*; ' + call + ' }', True),
                (trait + ' mod child { fn run() { use super::Ext; '
                 'std::path::Path::new("../b").join("data.txt"); } }', True),
                (trait + ' mod child { fn run() { use super::*; '
                 'std::path::Path::new("../b").join("data.txt"); } }', True),
                ('mod sibling { ' + trait + ' } mod child { ' + call + ' }', False),
                ('mod sibling { ' + trait + ' } mod parent { use unrelated::*; '
                 'mod child { ' + call + ' } }', False),
                ('mod sibling { ' + trait + ' } mod parent { use std::path::*; '
                 'mod child { ' + call + ' } }', False)):
            with self.subTest(source=source):
                analysis = Analysis('a/build.rs', source, 'a', cwd_relative=True)
                self.assertEqual(analysis.std_method('join', source.index('.join') + 1),
                                 not conflict)

    def test_flatten_wrapper_items_reads_only_success_payloads(self):
        for method in ('iter', 'into_iter'):
            for present, absent in (('Some', 'None'), ('Ok', 'Err("../d/error.txt")')):
                with self.subTest(method=method, present=present):
                    source = ('[' + present + '("../b/first.txt"), ' + absent + ', '
                              + present + '("../c/second.txt")]')
                    analysis, value = self.evaluate_value(source + '.' + method + '().flatten()')
                    self.assertEqual(tuple(item.text for item in value.items),
                                     ('../b/first.txt', '../c/second.txt'))
                    self.assertTrue(value.exact_items)
                    analysis, _ = self.evaluate_value(
                        '{ for path in ' + source + '.' + method
                        + '().flatten() { std::fs::read(path); } }')
                    self.assertEqual(analysis.resolved_reads, {'b/first.txt', 'c/second.txt'})
                    self.assertFalse(analysis.uncertainties)
                    _, empty = self.evaluate_value('[' + absent + '].' + method + '().flatten()')
                    self.assertFalse(empty.items)
                    self.assertTrue(empty.exact_items)
            unknown = Value(payload=Value('../d/unknown.txt', text_kind='str'))
            _, value = self.evaluate_value(
                '[Some("../b/first.txt"), unknown].' + method + '().flatten()',
                {'unknown': unknown})
            self.assertEqual(value.items[0].text, '../b/first.txt')
            self.assertEqual(value.items[1], Value())

    def test_collection_copies_do_not_invalidate_the_original_on_push(self):
        for source in ('vec!["../b/original.txt"]', '["../b/original.txt"]'):
            for method in ('clone', 'to_vec', 'to_owned'):
                with self.subTest(source=source, method=method):
                    _, original = self.evaluate_value(source)
                    _, copied = self.evaluate_value('paths.' + method + '()', {'paths': original})
                    self.assertIsNot(copied, original)
                    self.assertEqual(copied.items, original.items)
                    if source.startswith('vec!') or method == 'to_vec':
                        analysis, copied = self.evaluate_value(
                            '{ let paths = ' + source + '; let mut copy = paths.' + method + '(); '
                            'copy.push("../c/added.txt"); '
                            'for path in paths { std::fs::read(path); } copy }')
                        self.assertEqual(analysis.resolved_reads, {'b/original.txt'})
                        self.assertEqual(tuple(item.text for item in copied.items),
                                         ('../b/original.txt', '../c/added.txt'))
                        self.assertFalse(analysis.uncertainties)

    def test_manifest_and_concat_macros_have_string_slice_kind(self):
        for expression in ('env!("CARGO_MANIFEST_DIR")',
                           'concat!("../b/", "file.txt")',
                           'concat!(env!("CARGO_MANIFEST_DIR"), "/../b/file.txt")'):
            with self.subTest(expression=expression):
                analysis, value = self.evaluate_value(expression)
                self.assertEqual(value.text_kind, 'str')
                self.assertFalse(analysis.uncertainties)


class RustFlattenAndCallbackArgumentTests(unittest.TestCase):
    evaluate_value = RepeatedMutationTests.evaluate_value

    def test_flatten_empty_collections_and_inexact_contributions_limit_indices(self):
        from rust_parser import UNKNOWN

        for kind in ('array', 'slice', 'collection:Vec'):
            for exact in (True, False):
                with self.subTest(kind=kind, exact=exact):
                    empty = Value(text_kind=kind, exact_items=exact)
                    _, flattened = self.evaluate_value(
                        '[["first"], empty, ["last"]].into_iter().flatten()',
                        {'empty': empty})
                    self.assertEqual(tuple(item.text for item in flattened.items),
                                     ('first', 'last') if exact else ('first', None, 'last'))
                    if not exact:
                        self.assertIs(flattened.items[1], UNKNOWN)
                    _, enumerated = self.evaluate_value(
                        '[["first"], empty, ["last"]].into_iter().flatten().enumerate()',
                        {'empty': empty})
                    self.assertEqual(tuple(item.items[0].text for item in enumerated.items),
                                     ('0', '1') if exact else ('0', None, None))
                    self.assertEqual(enumerated.items[-1].items[1].text, 'last')
            partial = Value(items=(Value('possible'),), text_kind=kind)
            _, enumerated = self.evaluate_value(
                '[["first"], partial, ["last"]].into_iter().flatten().enumerate()',
                {'partial': partial})
            self.assertEqual(tuple(item.items[0].text for item in enumerated.items),
                             ('0', None, None))

    def test_flatten_charges_children_before_copying_and_discards_partial_output(self):
        class UncopyableChildren(tuple):
            def __iter__(self):
                raise AssertionError

        origins = frozenset(('b/data.txt',))
        large = Value(items=UncopyableChildren((Value('child'),) * 64),
                      text_kind='array', exact_items=True, origins=origins)
        for items in ((large,), (Value(items=(Value('first'),), text_kind='array',
                                      exact_items=True), large)):
            with self.subTest(prefix=len(items)), patch('rust_parser.MAX_WORK_STEPS', 32):
                analysis, value = self.evaluate_value(
                    'source.flatten()',
                    {'source': Value(items=items, text_kind='iterator', origins=origins)})
            self.assertIn('Rust path analysis exceeded its work budget', analysis.uncertainties)
            self.assertFalse(value.items)
            self.assertFalse(value.trusted)
            self.assertEqual(value.origins, origins)

    def test_callback_argument_side_effects_keep_exact_updated_bindings(self):
        for method, body in (('for_each', 'std::fs::read(path);'),
                             ('map', 'std::fs::read(path); path'),
                             ('any', 'std::fs::read(path); false')):
            with self.subTest(method=method):
                analysis, value = self.evaluate_value(
                    '{ let mut path = "../b/before.txt"; [0, 1].into_iter().'
                    + method + '({ path = "../c/argument.txt"; |_| { '
                    + body + ' } }); std::fs::read(path); path }')
                self.assertEqual(value.text, '../c/argument.txt')
                self.assertEqual(value.origins, frozenset(('c/argument.txt',)))
                self.assertEqual(analysis.resolved_reads, {'c/argument.txt'})
                self.assertNotIn('A callback may update captured state repeatedly',
                                 analysis.uncertainties)

    def test_callback_body_invalidation_uses_binding_after_argument_side_effects(self):
        analysis, value = self.evaluate_value(
            '{ let mut path = "../b/before.txt"; [0, 1].into_iter().for_each('
            '{ path = "../c/argument.txt"; |_| { path = "../d/body.txt"; } }); path }')
        self.assertIsNone(value.text)
        self.assertEqual(value.origins, frozenset(('c/argument.txt', 'd/body.txt')))
        self.assertIn('A callback may update captured state repeatedly', analysis.uncertainties)

    def test_rooted_repeat_invalidates_text_for_every_count(self):
        root = Value('b/config.txt', rooted=True, assumed=True, parent_steps=2,
                     origins=frozenset(('b/config.txt',)), text_kind='str')
        for count in ('0', '1', '2', '10001', 'count'):
            with self.subTest(count=count):
                argument = Value(origins=frozenset(('c/count.txt',)), text_kind='display')
                analysis, value = self.evaluate_value(
                    'root.repeat(' + count + ')', {'root': root, 'count': argument})
                self.assertIsNone(value.text)
                self.assertTrue(value.changed)
                self.assertEqual(value.origins, root.origins | argument.origins
                                 if count == 'count' else root.origins)
                self.assertIn('A string transformation may change its rooted prefix',
                              analysis.uncertainties)


class RustIndexExactnessAndContinueTests(unittest.TestCase):
    evaluate_value = RepeatedMutationTests.evaluate_value

    def test_enumerate_requires_exact_items(self):
        from rust_parser import UNKNOWN

        for kind in ('array', 'slice', 'collection:Vec', 'iterator'):
            with self.subTest(kind=kind):
                source = Value(items=(Value('first'), Value('last')), text_kind=kind)
                _, value = self.evaluate_value('source.into_iter().enumerate()',
                                               {'source': source})
                self.assertEqual(tuple(item.items[1].text for item in value.items),
                                 ('first', 'last'))
                self.assertTrue(all(item.items[0] is UNKNOWN for item in value.items))

    def test_cfg_elements_make_literal_and_copied_indices_unknown(self):
        from rust_parser import UNKNOWN

        for attribute in ('#[cfg(feature = "optional")]', '#[cfg(any())]',
                          '#[cfg_attr(feature = "optional", cfg(any()))]'):
            for source in ('[' + attribute + ' "first", "last"]',
                           'vec![' + attribute + ' "first", "last"]'):
                for copy in ('', '.to_vec()', '.clone()'):
                    with self.subTest(source=source, copy=copy):
                        _, collection = self.evaluate_value(source + copy)
                        self.assertFalse(collection.exact_items)
                        _, value = self.evaluate_value(
                            source + copy + '.into_iter().enumerate()')
                        self.assertTrue(value.items)
                        self.assertTrue(all(item.items[0] is UNKNOWN for item in value.items))
                with self.subTest(flatten=source):
                    _, value = self.evaluate_value(
                        '[' + source + ', ["after"]].into_iter().flatten().enumerate()')
                    self.assertIs(value.items[-1].items[0], UNKNOWN)
                    self.assertEqual(value.items[-1].items[1].text, 'after')

    def test_wrapper_iterators_require_known_success_payloads_for_indices(self):
        from rust_parser import UNKNOWN

        for function in ('Some', 'Ok', 'None', 'Err', 'Unknown', None):
            for method in ('iter', 'into_iter', 'iter_mut'):
                with self.subTest(function=function, method=method):
                    wrapper = Value(function=function, payload=Value('payload'))
                    _, value = self.evaluate_value('wrapper.' + method + '().enumerate()',
                                                   {'wrapper': wrapper})
                    self.assertTrue(value.items)
                    if function in ('Some', 'Ok') and method != 'iter_mut':
                        self.assertEqual(value.items[0].items[0].text, '0')
                        self.assertEqual(value.items[0].items[1].text, 'payload')
                    else:
                        self.assertFalse(value.exact_items)
                        self.assertIs(value.items[0].items[0], UNKNOWN)
                        self.assertIs(value.items[0].items[1], UNKNOWN)

    def test_flatten_inexact_wrappers_and_outer_lists_limit_indices(self):
        from rust_parser import UNKNOWN

        for wrapper in (Value(function='None'), Value(function='Err', payload=Value('error')),
                        Value(payload=Value('unknown'))):
            with self.subTest(wrapper=wrapper):
                _, value = self.evaluate_value(
                    '[["first"], wrapper, ["last"]].into_iter().flatten().enumerate()',
                    {'wrapper': wrapper})
                if wrapper.function in ('None', 'Err'):
                    self.assertEqual(tuple(item.items[0].text for item in value.items),
                                     ('0', '1'))
                    self.assertEqual(tuple(item.items[1].text for item in value.items),
                                     ('first', 'last'))
                    self.assertTrue(value.exact_items)
                    continue
                self.assertEqual(tuple(item.items[0].text for item in value.items),
                                 ('0', None, None))
                self.assertIs(value.items[1].items[1], UNKNOWN)
                self.assertEqual(value.items[-1].items[1].text, 'last')
                self.assertFalse(value.exact_items)
        for source in ('[#[cfg(any())] ["first"], ["last"]]',
                       'vec![#[cfg(any())] ["first"], ["last"]]'):
            with self.subTest(source=source):
                _, value = self.evaluate_value(source + '.into_iter().flatten().enumerate()')
                self.assertTrue(value.items)
                self.assertTrue(all(item.items[0] is UNKNOWN for item in value.items))

    def test_continue_before_unconditional_exit_keeps_later_loop_items(self):
        for statement in ('break;', 'return;', 'std::panic!();', 'std::process::exit(0);'):
            for conditional in ('if flag { continue; }',
                                '{ if flag { continue; } }',
                                '#[cfg(feature = "optional")] continue;'):
                with self.subTest(statement=statement, conditional=conditional):
                    analysis, _ = self.evaluate_value(
                        '{ for path in ["../b/first.txt", "../c/later.txt"] { '
                        + conditional + ' std::fs::read(path); ' + statement + ' } }')
                    self.assertIn('c/later.txt', analysis.resolved_reads)
                    self.assertNotIn('A loop may exit before later items', analysis.uncertainties)

    def test_nested_continues_do_not_prevent_outer_loop_truncation(self):
        for nested in ('loop { continue; }', 'for _ in [0] { continue; }',
                       'while flag { continue; }',
                       'let callback = || { loop { continue; } };',
                       'fn helper() { loop { continue; } }'):
            with self.subTest(nested=nested):
                analysis, _ = self.evaluate_value(
                    '{ for path in ["../b/first.txt", "../c/later.txt"] { '
                    + nested + ' std::fs::read(path); break; } }')
                self.assertEqual(analysis.resolved_reads, {'b/first.txt'})
                self.assertIn('A loop may exit before later items', analysis.uncertainties)


class RustLoopPayloadAndBudgetRegressionTests(unittest.TestCase):
    evaluate_value = RustCallbackReadTests.evaluate_value

    def test_inexact_loop_items_merge_initial_and_each_iteration_binding(self):
        paths = tuple(Value(path, origins=frozenset((path[3:],)), text_kind='str')
                      for path in ('../c/first.txt', '../d/last.txt'))
        for exact in (False, True):
            with self.subTest(exact=exact):
                analysis, value = self.evaluate_value(
                    '{ let mut saved = "../b/original.txt"; '
                    'for path in source { saved = path; } saved }',
                    {'source': Value(items=paths, text_kind='iterator', exact_items=exact)})
                if exact:
                    self.assertEqual(value.text, '../d/last.txt')
                    self.assertEqual(value.origins, {'d/last.txt'})
                else:
                    self.assertIsNone(value.text)
                    self.assertTrue({'b/original.txt', 'c/first.txt', 'd/last.txt'}
                                    <= value.origins)
                    analysis.record(value, exact=True)
                    self.assertFalse(analysis.resolved_reads)
                    self.assertTrue(analysis.uncertainties)

    def test_nested_labeled_exits_merge_outer_loop_outcomes(self):
        for statement in ("break 'outer;", "continue 'outer;"):
            for nested in ('loop', 'for _ in [0]', 'while flag'):
                with self.subTest(statement=statement, nested=nested):
                    _, value = self.evaluate_value(
                        '{ let mut saved = "../b/original.txt"; '
                        "'outer: for path in [\"../c/first.txt\", \"../d/last.txt\"] { "
                        'saved = path; ' + nested + ' { if flag { ' + statement + ' } } '
                        '} saved }')
                    self.assertIsNone(value.text)
                    self.assertTrue({'b/original.txt', 'c/first.txt', 'd/last.txt'}
                                    <= value.origins)

    def test_nested_labeled_exits_prevent_unconditional_truncation(self):
        for statement in ("break 'outer;", "continue 'outer;"):
            for nested in ('loop', 'for _ in [0]', 'while flag'):
                with self.subTest(statement=statement, nested=nested):
                    analysis, _ = self.evaluate_value(
                        "{ 'outer: for path in [\"../b/first.txt\", \"../c/later.txt\"] { "
                        + nested + ' { if flag { ' + statement + ' } } '
                        'std::fs::read(path); break; } }')
                    self.assertIn('c/later.txt', analysis.resolved_reads)
                    self.assertNotIn('A loop may exit before later items', analysis.uncertainties)

    def test_nested_loop_labels_and_function_boundaries_keep_exit_scope(self):
        for nested in ("'inner: loop { continue 'inner; }",
                       "'inner: for _ in [0] { break 'inner; }",
                       "'inner: while flag { continue 'inner; }",
                       "'inner: loop { loop { break 'inner; } }",
                       "let callback = || { 'inner: loop { continue 'inner; } };",
                       "fn helper() { 'inner: loop { break 'inner; } }"):
            with self.subTest(nested=nested):
                analysis, _ = self.evaluate_value(
                    "{ 'outer: for path in [\"../b/first.txt\", \"../c/later.txt\"] { "
                    + nested + ' std::fs::read(path); break; } }')
                self.assertEqual(analysis.resolved_reads, {'b/first.txt'})
                self.assertIn('A loop may exit before later items', analysis.uncertainties)
                _, value = self.evaluate_value(
                    '{ let mut saved = "../b/original.txt"; '
                    "'outer: for path in [\"../c/first.txt\", \"../d/last.txt\"] { "
                    'saved = path; ' + nested + ' } saved }')
                self.assertEqual(value.text, '../d/last.txt')

    def test_payload_merge_checks_nested_functions_and_payloads(self):
        from dataclasses import replace
        from rust_parser import merge_values

        leaf = Value('../b/data.txt', origins=frozenset(('b/data.txt',)), text_kind='str')
        for variant in ('Some', 'Ok', 'Err'):
            payload = Value(function='Some', payload=leaf)
            first = Value(function=variant, payload=payload)
            for other in (replace(payload, function='Err'),
                          replace(payload, payload=None),
                          replace(payload, payload=replace(leaf, text='../c/other.txt')),
                          replace(payload, payload=replace(leaf, function='Other'))):
                with self.subTest(variant=variant, other=other):
                    self.assertIsNone(merge_values((first, replace(first, payload=other))).payload)
            equal = replace(payload, payload=replace(leaf))
            self.assertIs(merge_values((first, replace(first, payload=equal))).payload, payload)

    def test_nested_payload_equality_stops_at_eight_values(self):
        from rust_parser import merge_values

        for depth in (1, 8, 9, 1100):
            left, right = Value('leaf'), Value('leaf')
            for _ in range(depth - 1):
                left = Value(function='Some', payload=left)
                right = Value(function='Some', payload=right)
            with self.subTest(depth=depth), patch.object(
                    Value, '__eq__', side_effect=AssertionError('Unbounded payload equality')):
                result = merge_values((Value(function='Ok', payload=left),
                                       Value(function='Ok', payload=right)))
            if depth <= 8:
                self.assertIs(result.payload, left)
            else:
                self.assertIsNone(result.payload)

    def test_any_and_all_stop_before_copying_after_budget_exhaustion(self):
        import rust_parser

        for method in ('any', 'all'):
            with self.subTest(method=method):
                analysis = Analysis('a/build.rs', 'fn main() { source.' + method
                                    + '(callback); let unused = |item| false; }', 'a')
                call = analysis.unit.by_kind['call_expression'][0]
                callback = analysis.unit.by_kind['closure_expression'][0]
                source = Value(items=(Value('first'), Value('later')), text_kind='iterator')

                def exhaust_budget(*args, **kwargs):
                    analysis.steps = rust_parser.MAX_WORK_STEPS
                    return Value()

                def copy_env(*args, **kwargs):
                    if analysis.steps >= rust_parser.MAX_WORK_STEPS:
                        raise AssertionError('Environment copied after budget exhaustion')
                    return dict(*args, **kwargs)

                with patch.object(analysis, 'invoke', side_effect=exhaust_budget) as invoke, \
                        patch('rust_parser.dict', side_effect=copy_env, create=True):
                    analysis.evaluate(analysis.unit.expr(call),
                                      {'source': source, 'callback': Value(function=callback)})
                self.assertEqual(invoke.call_count, 1)
                self.assertIn('Rust path analysis exceeded its work budget', analysis.uncertainties)


class RustSequentialPredicateAndLoopExitTests(unittest.TestCase):
    evaluate_value = RustCallbackReadTests.evaluate_value

    def test_known_predicate_results_stop_at_the_first_terminating_invocation(self):
        for method, continuing, terminating in (('any', 'false', 'true'),
                                                ('all', 'true', 'false')):
            with self.subTest(method=method):
                analysis = Analysis('a/build.rs', 'fn main() { source.' + method
                                    + '(callback); let unused = |path| { std::fs::read(saved); '
                                    'saved = path; let previous = result; result = ' + terminating
                                    + '; previous }; }', 'a', cwd_relative=True)
                call = analysis.unit.by_kind['call_expression'][0]
                callback = analysis.unit.by_kind['closure_expression'][0]
                paths = tuple(Value(path, origins=frozenset((path[3:],)), text_kind='str')
                              for path in ('../c/first.txt', '../d/second.txt', '../e/unreached.txt'))
                env = {'source': Value(items=paths, text_kind='iterator', exact_items=True),
                       'callback': Value(function=callback),
                       'saved': Value('../b/original.txt', origins=frozenset(('b/original.txt',)),
                                      text_kind='str'),
                       'result': Value(continuing, text_kind='display')}
                analysis.evaluate(analysis.unit.expr(call), env)
                value = env['saved']
                self.assertIsNone(value.text)
                self.assertEqual(value.origins, {'b/original.txt', 'c/first.txt',
                                                 'd/second.txt'})
                self.assertEqual(analysis.resolved_reads,
                                 {'b/original.txt', 'c/first.txt'})

    def test_unknown_predicate_result_carries_state_to_the_next_invocation(self):
        from rust_parser import UNKNOWN

        original = Value('../b/original.txt', origins=frozenset(('b/original.txt',)), text_kind='str')
        first = Value('../c/first.txt', origins=frozenset(('c/first.txt',)), text_kind='str')
        last = Value('../d/last.txt', origins=frozenset(('d/last.txt',)), text_kind='str')
        for method, terminating in (('any', 'true'), ('all', 'false')):
            for result in (UNKNOWN, Value(terminating, text_kind='str')):
                with self.subTest(method=method, result=result):
                    analysis = Analysis('a/build.rs', 'fn main() { source.' + method
                                        + '(callback); let unused = |item| false; }', 'a')
                    call = analysis.unit.by_kind['call_expression'][0]
                    callback = analysis.unit.by_kind['closure_expression'][0]
                    env = {'source': Value(items=(first, last), text_kind='iterator', exact_items=True),
                           'callback': Value(function=callback), 'saved': original}
                    reached = []

                    def invoke(node, arguments, local, data=False):
                        reached.append(local['saved'])
                        local['saved'] = arguments[0]
                        return result if len(reached) == 1 else Value(terminating, text_kind='display')

                    with patch.object(analysis, 'invoke', side_effect=invoke):
                        analysis.evaluate(analysis.unit.expr(call), env)
                    self.assertEqual(len(reached), 2)
                    self.assertIs(reached[0], original)
                    self.assertIs(reached[1], first)
                    self.assertEqual(env['saved'].origins,
                                     original.origins | first.origins | last.origins)

    def test_inexact_loop_with_unconditional_exit_evaluates_each_possible_item(self):
        paths = tuple(Value(path, origins=frozenset((path[3:],)), text_kind='str')
                      for path in ('../c/first.txt', '../d/last.txt'))
        for statement in ('break;', 'return;', 'std::panic!();', 'std::process::exit(0);'):
            with self.subTest(statement=statement):
                analysis, value = self.evaluate_value(
                    '{ let mut saved = "../b/original.txt"; for path in source { '
                    'saved = path; std::fs::read(path); ' + statement + ' } saved }',
                    {'source': Value(items=paths, text_kind='iterator', exact_items=False)})
                self.assertEqual(analysis.resolved_reads, {'c/first.txt', 'd/last.txt'})
                self.assertEqual(value.origins, {'b/original.txt', 'c/first.txt', 'd/last.txt'})
                self.assertIsNone(value.text)
                self.assertNotIn('A loop may exit before later items', analysis.uncertainties)

    def test_exact_loop_does_not_evaluate_statements_after_top_level_exit(self):
        for source in ('["../b/first.txt"]', '["../b/first.txt", "../c/later.txt"]'):
            for statement in ('break;', 'return std::fs::read("../d/exit.txt");',
                              'std::panic!();', 'std::process::exit(0);'):
                with self.subTest(source=source, statement=statement):
                    analysis, _ = self.evaluate_value(
                        '{ for path in ' + source + ' { std::fs::read(path); '
                        + statement + ' std::fs::read("../e/unreachable.txt"); } }')
                    expected = {'b/first.txt'}
                    if statement.startswith('return'):
                        expected.add('d/exit.txt')
                    self.assertEqual(analysis.resolved_reads, expected)
                    self.assertNotIn('e/unreachable.txt', analysis.used)
                    self.assertNotIn('e/unreachable.txt', analysis.candidates)


class RustIteratorStateAndTraitReceiverTests(unittest.TestCase):
    evaluate_value = RustCallbackReadTests.evaluate_value

    def test_by_ref_preserves_source_and_returns_original_receiver(self):
        path = Value('../b/data.txt', origins=frozenset(('b/data.txt',)), text_kind='str')
        original = Value('../c', origins=frozenset(('c',)), rooted=True, verified=True,
                         items=(path,), function='ancestors', bound='c', trusted=False,
                         pathish=True, assumed=True, result_from=7, owned=False,
                         parent_steps=2, fields=('path',), binding=11, query=True,
                         text_kind='iterator', narrowable=False, payload=path,
                         exact_items=True, exact_index_prefix=1)
        for expression in ('source.by_ref()', '(&mut source).by_ref()'):
            with self.subTest(expression=expression):
                env = {'source': original}
                _, result = self.evaluate_value(expression, env)
                self.assertIs(result, original)
                self.assertIs(env['source'], original)
                analysis, _ = self.evaluate_value(
                    expression + '.any(|p| { std::fs::read(p); false })', env)
                self.assertEqual(analysis.resolved_reads, {'b/data.txt'})

    def test_directory_iterator_consumption_preserves_binding(self):
        for expression in ('std::fs::read_dir("../b").unwrap()',
                           'walkdir::WalkDir::new("../b").into_iter()'):
            _, original = self.evaluate_value(expression)
            self.assertTrue(original.directory)
            for operation in ('source.next()', 'source.flatten()', 'source.by_ref()',
                              '{ for entry in source {} }', '{ for entry in &mut source {} }'):
                with self.subTest(expression=expression, operation=operation):
                    env = {'source': original}
                    self.evaluate_value(operation, env)
                    self.assertIs(env['source'], original)

    def test_consuming_method_computes_result_before_invalidating_binding(self):
        analysis = Analysis('a/build.rs',
                            'fn main() { source.any(callback); let predicate = |_| false; }', 'a')
        call = analysis.unit.by_kind['call_expression'][0]
        callback = analysis.unit.by_kind['closure_expression'][0]
        original = Value(items=(Value('item'),), text_kind='iterator', exact_items=True)
        env = {'source': original, 'callback': Value(function=callback)}
        observed = []

        def invoke(node, arguments, local, data=False):
            observed.append(local['source'])
            return Value('false', text_kind='display')

        with patch.object(analysis, 'invoke', side_effect=invoke):
            analysis.evaluate(analysis.unit.expr(call), env)
        self.assertEqual(observed, [original])
        self.assertFalse(env['source'].items)
        self.assertFalse(env['source'].exact_items)

    def test_consuming_named_iterators_discards_items_and_preserves_origins(self):
        paths = tuple(Value(path, origins=frozenset((path[3:],)), text_kind='str')
                      for path in ('../b/first.txt', '../c/later.txt'))
        operations = ('next()', 'nth(1)', 'any(|_| true)', 'all(|_| false)',
                      'find(|_| true)', 'find_map(|p| Some(p))', 'position(|_| true)',
                      'by_ref().next()', 'take(1)', 'skip(1)',
                      'for_each(|_| {})', 'fold(0, |n, _| n)', 'collect::<Vec<_>>()')
        for receiver in ('source', '(&mut source)'):
            for operation in operations:
                with self.subTest(receiver=receiver, operation=operation):
                    env = {'source': Value(items=paths, text_kind='iterator', exact_items=True,
                                           exact_index_prefix=2)}
                    self.evaluate_value(receiver + '.' + operation, env)
                    value = env['source']
                    self.assertFalse(value.exact_items)
                    self.assertFalse(value.items)
                    self.assertIsNone(value.exact_index_prefix)
                    self.assertEqual(value.origins, {'b/first.txt', 'c/later.txt'})

    def test_repeated_predicate_call_does_not_reuse_first_item(self):
        for method, result in (('any', 'true'), ('all', 'false')):
            with self.subTest(method=method):
                analysis, _ = self.evaluate_value(
                    '{ let mut source = ["../b/first.txt", "../c/later.txt"].into_iter(); '
                    'source.' + method + '(|p| { std::fs::read(p); ' + result + ' }); '
                    'source.' + method + '(|p| { std::fs::read(p); ' + result + ' }) }')
                self.assertEqual(analysis.resolved_reads, {'b/first.txt'})
                self.assertTrue(analysis.uncertainties)
                self.assertIn('c/later.txt', analysis.used)

    def test_named_ancestor_iterator_does_not_repeat_its_initial_path(self):
        analysis, value = self.evaluate_value(
            '{ let mut source = std::path::Path::new("../b/data.txt").ancestors(); '
            'source.next(); source.next(); source }')
        self.assertIsNone(value.text)
        self.assertEqual(value.origins, {'b/data.txt'})
        self.assertTrue(analysis.uncertainties)
        _, literal = self.evaluate_value(
            'std::path::Path::new("../b/data.txt").ancestors().next()')
        self.assertEqual(literal.text, '../b/data.txt')

    def test_loop_consumption_invalidates_named_iterator_only(self):
        path = Value('../b/data.txt', origins=frozenset(('b/data.txt',)), text_kind='str')
        for receiver in ('source', '&mut source', 'source.by_ref()'):
            with self.subTest(receiver=receiver):
                env = {'source': Value(items=(path,), text_kind='iterator', exact_items=True)}
                analysis, _ = self.evaluate_value(
                    '{ for p in ' + receiver + ' { std::fs::read(p); } }', env)
                self.assertEqual(analysis.resolved_reads, {'b/data.txt'})
                self.assertFalse(env['source'].items)
                self.assertFalse(env['source'].exact_items)
                self.assertEqual(env['source'].origins, {'b/data.txt'})
        analysis, value = self.evaluate_value(
            '{ let paths = ["../b/data.txt"]; '
            'for p in paths.iter() { std::fs::read(p); } '
            'for p in paths.iter() { std::fs::read(p); } paths }')
        self.assertEqual(analysis.resolved_reads, {'b/data.txt'})
        self.assertTrue(value.exact_items)
        self.assertEqual(value.items[0].text, '../b/data.txt')
        self.assertFalse(analysis.uncertainties)

    def test_inexact_predicates_visit_later_items_and_merge_callback_state(self):
        original = Value('../b/original.txt', origins=frozenset(('b/original.txt',)), text_kind='str')
        paths = tuple(Value(path, origins=frozenset((path[3:],)), text_kind='str')
                      for path in ('../c/first.txt', '../d/later.txt'))
        for method, result in (('any', 'true'), ('all', 'false')):
            with self.subTest(method=method):
                analysis = Analysis('a/build.rs', 'fn main() { source.' + method
                                    + '(callback); let unused = |item| false; }', 'a')
                call = analysis.unit.by_kind['call_expression'][0]
                callback = analysis.unit.by_kind['closure_expression'][0]
                env = {'source': Value(items=paths, text_kind='iterator'),
                       'callback': Value(function=callback), 'saved': original}
                reached = []

                def invoke(node, arguments, local, data=False):
                    reached.append(local['saved'])
                    local['saved'] = arguments[0]
                    return Value(result, text_kind='display')

                with patch.object(analysis, 'invoke', side_effect=invoke):
                    analysis.evaluate(analysis.unit.expr(call), env)
                self.assertEqual(len(reached), 2)
                self.assertIs(reached[1], paths[0])
                self.assertEqual(env['saved'].origins,
                                 original.origins | paths[0].origins | paths[1].origins)
                self.assertIsNone(env['saved'].text)

    def test_vec_mutation_leaves_shared_values_in_other_bindings_intact(self):
        receiver = Value(items=(Value('old'),), text_kind='collection:Vec', exact_items=True)
        unrelated = Value('unrelated')
        for _ in range(20):
            unrelated = Value(items=(unrelated, unrelated))
        alias = Value(items=(receiver, unrelated), exact_items=True)
        env = {'source': receiver, 'alias': alias}
        env.update({f'other_{index}': unrelated for index in range(20)})
        analysis = Analysis('a/build.rs',
                            'fn main() { let source = Vec::new(); source.clear(); }', 'a')
        call = next(node for node in analysis.unit.by_kind['call_expression']
                    if analysis.unit.text(node) == 'source.clear()')
        with patch('rust_parser.MAX_WORK_STEPS', 128):
            analysis.evaluate(analysis.unit.expr(call), env)
        self.assertNotIn('Rust path analysis exceeded its work budget', analysis.uncertainties)
        self.assertIs(env['alias'], alias)
        self.assertTrue(env['alias'].exact_items)
        for index in range(20):
            self.assertIs(env[f'other_{index}'], unrelated)

    def test_trait_index_excludes_associated_functions_without_self(self):
        analysis, value = self.evaluate_value('" ../b/data.txt ".trim()')
        self.assertEqual(value.text, '../b/data.txt')
        self.assertFalse(analysis.uncertainties)
        for signature, conflict in (
                ('fn trim(p: &str);', False),
                ('fn trim() {}', False),
                ('fn trim(path: Self, p: &str);', False),
                ('fn trim(self);', True),
                ('fn trim(&self);', True),
                ('fn trim(&mut self);', True),
                ('fn trim(self: Box<Self>);', True),
                ('fn trim(&self) {}', True)):
            for imported in (False, True):
                with self.subTest(signature=signature, imported=imported):
                    trait = 'trait Ext { ' + signature + ' }'
                    declarations = ('mod extension { pub ' + trait + ' } use extension::Ext;'
                                    if imported else trait)
                    analysis, value = self.evaluate_value(
                        '" ../b/data.txt ".trim()',
                        declarations=declarations)
                    self.assertEqual(analysis.std_method('trim'), not conflict)
                    if conflict:
                        self.assertIsNone(value.text)
                        self.assertIn('An unknown method may read or change a path',
                                      analysis.uncertainties)
                    else:
                        self.assertEqual(value.text, '../b/data.txt')
                        self.assertFalse(analysis.uncertainties)

    def test_trait_methods_follow_the_declaring_block_scope(self):
        trait = 'trait Ext { fn trim(&self); }'
        call = '" ../b/data.txt ".trim()'
        for source, conflict in (
                ('fn unrelated() { ' + trait + ' } fn main() { ' + call + '; }', False),
                ('fn main() { { ' + trait + ' } ' + call + '; }', False),
                ('fn main() { { ' + trait + ' } { ' + call + '; } }', False),
                ('fn main() { ' + trait + ' ' + call + '; }', True),
                ('fn main() { ' + trait + ' { ' + call + '; } }', True),
                ('fn main() { ' + call + '; ' + trait + ' }', True)):
            with self.subTest(source=source):
                analysis = Analysis('a/build.rs', source, 'a', cwd_relative=True)
                node = next(node for node in analysis.unit.by_kind['call_expression']
                            if analysis.unit.text(node) == call)
                self.assertEqual(analysis.std_method('trim', node.start_byte), not conflict)
                value = analysis.evaluate(analysis.unit.expr(node))
                if conflict:
                    self.assertIsNone(value.text)
                    self.assertIn('An unknown method may read or change a path',
                                  analysis.uncertainties)
                else:
                    self.assertEqual(value.text, '../b/data.txt')
                    self.assertFalse(analysis.uncertainties)

    def test_vec_mutation_does_not_visit_other_bindings(self):
        visited = []

        class CountingItems(tuple):
            def __iter__(self):
                for child in super().__iter__():
                    visited.append(child)
                    yield child

        receiver = Value(items=(Value('old'),), text_kind='collection:Vec', exact_items=True)
        child = Value('shared')
        alias = Value(items=CountingItems((child,) * 1000))
        env = {'source': receiver, 'alias': alias}
        analysis = Analysis('a/build.rs',
                            'fn main() { let source = Vec::new(); source.clear(); }', 'a')
        call = next(node for node in analysis.unit.by_kind['call_expression']
                    if analysis.unit.text(node) == 'source.clear()')
        with patch('rust_parser.MAX_WORK_STEPS', 64):
            analysis.evaluate(analysis.unit.expr(call), env)
        self.assertNotIn('Rust path analysis exceeded its work budget', analysis.uncertainties)
        self.assertEqual(visited, [])
        self.assertIs(env['alias'], alias)


class RustContinuePredicateConcatAndCfgTests(unittest.TestCase):
    evaluate_value = RustCallbackReadTests.evaluate_value

    def test_continue_merges_state_before_the_next_iteration_and_after_the_loop(self):
        for statement in ('if flag { continue; }',
                          'loop { if flag { continue \'outer; } break; }'):
            with self.subTest(statement=statement):
                analysis, value = self.evaluate_value(
                    '{ let mut saved = "../b/original.txt"; '
                    "'outer: for path in [\"../c/first.txt\", \"../d/last.txt\"] { "
                    'std::fs::read(saved); ' + statement + ' saved = path; } '
                    'std::fs::read(saved); saved }')
                self.assertIsNone(value.text)
                self.assertEqual(value.origins,
                                 {'b/original.txt', 'c/first.txt', 'd/last.txt'})
                self.assertEqual(analysis.resolved_reads, {'b/original.txt'})
                self.assertIn('A filesystem path argument cannot be evaluated',
                              analysis.uncertainties)

    def test_predicates_short_circuit_only_when_every_exit_terminates(self):
        for method, terminating, continuing in (('any', 'true', 'false'),
                                                ('all', 'false', 'true')):
            for early, stops in ((terminating, True), (continuing, False),
                                 ('(' + terminating + ')', True),
                                 ('(' + continuing + ')', False),
                                 ('flag', False), ('', False)):
                with self.subTest(method=method, early=early):
                    analysis, value = self.evaluate_value(
                        '{ let mut saved = "../b/original.txt"; '
                        '["../c/first.txt", "../d/last.txt"].into_iter().' + method
                        + '(|path| { saved = path; std::fs::read(path); '
                        'if flag { return ' + early + '; } ' + terminating + ' }); saved }')
                    expected = {'c/first.txt'} if stops else {'c/first.txt', 'd/last.txt'}
                    self.assertEqual(analysis.resolved_reads, expected)
                    self.assertEqual(value.origins, {'b/original.txt'} | expected)

    def test_nested_callback_returns_do_not_prevent_predicate_short_circuit(self):
        for method, terminating, continuing in (('any', 'true', 'false'),
                                                ('all', 'false', 'true')):
            with self.subTest(method=method):
                analysis, _ = self.evaluate_value(
                    '["../b/first.txt", "../c/later.txt"].into_iter().' + method
                    + '(|path| { let nested = || { return ' + continuing + '; }; '
                    'fn helper() -> bool { return ' + continuing + '; } '
                    'std::fs::read(path); ' + terminating + ' })')
                self.assertEqual(analysis.resolved_reads, {'b/first.txt'})

    def test_predicate_return_bindings_use_the_value_at_the_return_expression(self):
        for method, terminating, continuing in (('any', 'true', 'false'),
                                                ('all', 'false', 'true')):
            for initial in (terminating, continuing):
                with self.subTest(method=method, initial=initial):
                    analysis, _ = self.evaluate_value(
                        '["../b/first.txt", "../c/later.txt"].into_iter().' + method
                        + '(|path| { std::fs::read(path); let mut result = ' + initial
                        + '; if flag { return result; } result = ' + terminating + '; result })')
                    self.assertEqual(analysis.resolved_reads,
                                     {'b/first.txt'} if initial == terminating
                                     else {'b/first.txt', 'c/later.txt'})

    def test_inexact_items_do_not_short_circuit_a_literal_predicate(self):
        items = tuple(Value(path, origins=frozenset((path[3:],)), text_kind='str')
                      for path in ('../b/first.txt', '../c/later.txt'))
        for method, result in (('any', 'true'), ('all', 'false')):
            with self.subTest(method=method):
                analysis, _ = self.evaluate_value(
                    'source.' + method + '(|path| { std::fs::read(path); ' + result + ' })',
                    env={'source': Value(items=items, text_kind='iterator', exact_items=False)})
                self.assertEqual(analysis.resolved_reads, {'b/first.txt', 'c/later.txt'})

    def test_rooted_concat_normalized_appends_report_uncertainty(self):
        for suffix in ('/..', '/../', '/../b/..'):
            with self.subTest(suffix=suffix):
                expression = 'concat!(env!("CARGO_MANIFEST_DIR"), "' + suffix + '")'
                analysis, root = self.evaluate_value(expression)
                self.assertEqual(root.text, {'/..': '.', '/../': './',
                                             '/../b/..': './b/..'}[suffix])
                self.assertTrue(root.normalized)
                self.assertFalse(analysis.uncertainties)
                analysis, value = self.evaluate_value(
                    'concat!(' + expression + ', "b/data.txt")')
                self.assertIsNone(value.text)
                self.assertTrue(analysis.uncertainties)

    def test_normalized_rooted_text_methods_report_uncertainty(self):
        for method in ('trim()', 'repeat(1)'):
            with self.subTest(method=method):
                analysis, value = self.evaluate_value(
                    'concat!(env!("CARGO_MANIFEST_DIR"), "/..").' + method)
                self.assertIsNone(value.text)
                self.assertTrue(value.normalized)
                self.assertTrue(analysis.uncertainties)

    def test_normalized_string_appends_drop_text(self):
        from dataclasses import replace

        _, root = self.evaluate_value('concat!(env!("CARGO_MANIFEST_DIR"), "/..")')
        root = replace(root, text_kind='string')
        for expression in ('root + "b/data.txt"',
                           '{ root += "b/data.txt"; root }',
                           '{ root.push_str("b/data.txt"); root }',
                           "{ root.push('b'); root }",
                           'format!("{}b/data.txt", root)',
                           '{ write!(root, "b/data.txt"); root }'):
            with self.subTest(expression=expression):
                analysis, value = self.evaluate_value(expression, env={'root': root})
                self.assertIsNone(value.text)
                self.assertTrue(value.normalized)
                self.assertTrue(analysis.uncertainties)

    def test_normalized_separator_and_empty_appends_remain_exact(self):
        from dataclasses import replace

        _, root = self.evaluate_value('concat!(env!("CARGO_MANIFEST_DIR"), "/..")')
        root = replace(root, text_kind='string')
        for suffix in ('', '/b/data.txt'):
            for expression in ('concat!(root, "", "SUFFIX")',
                               'root + "SUFFIX"',
                               '{ root += "SUFFIX"; root }',
                               '{ root.push_str("SUFFIX"); root }',
                               'format!("{}{}SUFFIX", root, "")',
                               '{ write!(root, "SUFFIX"); root }'):
                expression = expression.replace('SUFFIX', suffix)
                with self.subTest(expression=expression):
                    analysis, value = self.evaluate_value(expression, env={'root': root})
                    self.assertEqual(value.text, root.text + suffix)
                    self.assertTrue(value.normalized)
                    self.assertFalse(analysis.uncertainties)
        analysis, value = self.evaluate_value("{ root.push('/'); root }", env={'root': root})
        self.assertEqual(value.text, root.text + '/')
        self.assertFalse(analysis.uncertainties)

    def test_normalized_empty_appends_preserve_later_uncertainty(self):
        from dataclasses import replace

        _, root = self.evaluate_value('concat!(env!("CARGO_MANIFEST_DIR"), "/..")')
        root = replace(root, text_kind='string')
        for expression in ('concat!(concat!(root, ""), "b/data.txt")',
                           '(root + "") + "b/data.txt"',
                           '{ root += ""; root += "b/data.txt"; root }',
                           '{ root.push_str(""); root.push_str("b/data.txt"); root }',
                           'format!("{}b/data.txt", format!("{}", root))',
                           '{ write!(root, ""); write!(root, "b/data.txt"); root }',
                           '{ writeln!(root, ""); root }'):
            with self.subTest(expression=expression):
                analysis, value = self.evaluate_value(expression, env={'root': root})
                self.assertIsNone(value.text)
                self.assertTrue(analysis.uncertainties)

    def test_cfg_disabled_trait_methods_and_imports_do_not_conflict(self):
        signature = 'fn join(&self, p: &str) -> std::path::PathBuf;'
        for declarations in (
                '#[cfg(any())] trait Ext { ' + signature + ' }',
                'trait Ext { #[cfg(any())] ' + signature + ' }',
                'trait Ext { #[cfg(any())] fn join(&self, p: &str) '
                '-> std::path::PathBuf { unimplemented!() } }',
                'mod sibling { pub trait Ext { ' + signature + ' } } '
                '#[cfg(any())] use sibling::Ext;',
                'mod sibling { pub trait Ext { ' + signature + ' } } '
                '#[cfg(any())] use sibling::Ext as Alias;'):
            with self.subTest(declarations=declarations):
                analysis, value = self.evaluate_value(
                    'std::path::Path::new("../b").join("data.txt")',
                    declarations=declarations)
                self.assertEqual(value.text, '../b/data.txt')
                self.assertFalse(analysis.uncertainties)
                analysis.record(value, exact=True)
                self.assertEqual(analysis.resolved_reads, {'b/data.txt'})


class RustNormalizedTextAndTraitCacheTests(unittest.TestCase):
    evaluate_value = RustCallbackReadTests.evaluate_value

    def test_consumed_dot_components_mark_rooted_values(self):
        for suffix in ('/..', '/../', '/../b', '/.', '/./..', '/.././b'):
            for template in ('concat!(env!("CARGO_MANIFEST_DIR"), "SUFFIX")',
                             'std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("SUFFIX")'):
                expression = template.replace('SUFFIX', suffix if template.startswith('concat')
                                               else suffix[1:])
                with self.subTest(expression=expression):
                    analysis, value = self.evaluate_value(expression)
                    self.assertTrue(value.rooted)
                    self.assertTrue(value.normalized)
                    self.assertIsNotNone(value.text)
                    self.assertFalse(analysis.uncertainties)

    def test_normalized_text_operations_never_evaluate_standin_text(self):
        root = 'concat!(env!("CARGO_MANIFEST_DIR"), "/../")'
        for expression in ('root.trim()', 'root.trim_start()', 'root.trim_end()',
                           'root.trim_matches(".")', 'root.trim_start_matches(" ")',
                           'root.trim_end_matches(" ")', 'root.strip_prefix("")',
                           'root.strip_suffix("")', 'root.replace(".", "x")',
                           'root.replacen(".", "x", 1)', 'root.split("/")',
                           'root.rsplit("/")', 'root.split_once("/")',
                           'root.chars().nth(0)', 'root.bytes().nth(0)',
                           'root.as_bytes()[0]', '&root[..1]', '&root[..root.len()]',
                           'root.repeat(0)', 'root.repeat(1)', 'root.len()',
                           'concat!(root, "b/data.txt")',
                           'format!("{}{}b/data.txt", root, "")'):
            expression = '{ let root = ' + root + '; ' + expression + ' }'
            with self.subTest(expression=expression):
                analysis, value = self.evaluate_value(expression)
                self.assertIsNone(value.text)
                self.assertTrue(analysis.uncertainties)

    def test_merges_keep_normalization_on_identical_text(self):
        from dataclasses import replace
        from rust_parser import merge_values

        _, root = self.evaluate_value('concat!(env!("CARGO_MANIFEST_DIR"), "/../")')
        plain = replace(root, normalized=False)
        for values in ((plain, root), (root, plain)):
            with self.subTest(values=values):
                merged = merge_values(values)
                self.assertEqual(merged.text, root.text)
                self.assertTrue(merged.normalized)
                analysis, value = self.evaluate_value('root.trim()', env={'root': merged})
                self.assertIsNone(value.text)
                self.assertTrue(analysis.uncertainties)

    def test_path_joins_and_pushes_keep_normalization(self):
        root = 'concat!(env!("CARGO_MANIFEST_DIR"), "/../")'
        for expression in ('std::path::Path::new(' + root + ').join("b/data.txt")',
                           '{ let mut path = std::path::PathBuf::from(' + root
                           + '); path.push("b/data.txt"); path }'):
            with self.subTest(expression=expression):
                analysis, value = self.evaluate_value(expression)
                self.assertTrue(value.normalized)
                self.assertIsNotNone(value.text)
                self.assertFalse(analysis.uncertainties)
                analysis.record(value, exact=True)
                self.assertEqual(analysis.resolved_reads, {'b/data.txt'})

    def test_trait_index_is_built_once_for_shared_unit(self):
        from rust_parser import RustUnit, use_bindings

        source = ('mod extension { pub trait Ext { fn join(&self, path: &str); } } '
                  'use extension::Ext; fn main() {}')
        parsed = RustUnit(source)
        with patch('rust_parser.unit', return_value=parsed), patch(
                'rust_parser.use_bindings', wraps=use_bindings) as imports:
            first = Analysis('a/build.rs', source, 'a')
            calls = imports.call_count
            self.assertGreater(calls, 0)
            for _ in range(4):
                analysis = Analysis('a/build.rs', source, 'a')
                self.assertFalse(analysis.std_method('join', source.index('fn main')))
            self.assertEqual(imports.call_count, calls)
            self.assertIs(analysis.custom_methods, first.custom_methods)

    def test_format_finds_suffix_through_empty_chunks_in_linear_work(self):
        from rust_parser import format_literal

        visits = 0

        class CountedChunk(str):
            def __bool__(self):
                nonlocal visits
                visits += 1
                return len(self) != 0

        def literal(text):
            result = format_literal(text)
            return CountedChunk(result) if result is not None else None

        count = 256
        root = Value('', rooted=True, normalized=True, text_kind='str')
        for suffix in ('', '/b/data.txt', 'b/data.txt'):
            visits = 0
            with self.subTest(suffix=suffix), patch('rust_parser.format_literal', side_effect=literal):
                analysis, value = self.evaluate_value(
                    'format!("' + '{root}' * count + suffix + '")', env={'root': root})
                self.assertLess(visits, count * 8)
                self.assertIsNone(value.text)
                self.assertTrue(value.normalized)
                self.assertTrue(analysis.uncertainties)


class RustIntermediateExitAndDiscardTests(unittest.TestCase):
    evaluate_value = RustCallbackReadTests.evaluate_value

    def test_loop_exits_keep_intermediate_assignments(self):
        for header, exit_statement in (
                ('for _ in [0, 1]', 'break;'),
                ('for _ in [0, 1]', 'continue;'),
                ('while flag', 'break;'),
                ('loop', 'break;'),
                ("'outer: for _ in [0, 1]", "loop { break 'outer; }"),
                ("'outer: for _ in [0, 1]", "loop { continue 'outer; }")):
            with self.subTest(header=header, exit_statement=exit_statement):
                analysis, value = self.evaluate_value(
                    '{ let mut saved = "../b/start.txt"; ' + header + ' { '
                    'if flag { saved = "../c/exit.txt"; std::fs::read(saved); '
                    + exit_statement + ' } saved = "../d/end.txt"; } '
                    'std::fs::read(saved); saved }')
                self.assertIn('c/exit.txt', value.origins)
                self.assertIn('d/end.txt', value.origins)
                self.assertIsNone(value.text)
                self.assertIn('c/exit.txt', analysis.resolved_reads)
                self.assertNotIn('d/end.txt', analysis.resolved_reads)
                self.assertIn('A filesystem path argument cannot be evaluated', analysis.uncertainties)

    def test_continue_snapshot_is_carried_to_next_iteration(self):
        analysis, value = self.evaluate_value(
            '{ let mut saved = "../b/start.txt"; for _ in [0, 1] { '
            'std::fs::read(saved); if flag { saved = "../c/exit.txt"; continue; } '
            'saved = "../d/end.txt"; } saved }')
        self.assertIn('c/exit.txt', value.origins)
        self.assertEqual(analysis.resolved_reads, {'b/start.txt'})
        self.assertIn('A filesystem path argument cannot be evaluated', analysis.uncertainties)

    def test_nested_unlabeled_break_does_not_exit_outer_loop(self):
        _, value = self.evaluate_value(
            '{ let mut saved = "../b/start.txt"; for _ in [0] { '
            'loop { saved = "../c/inner.txt"; break; } '
            'saved = "../d/end.txt"; } saved }')
        self.assertEqual(value.text, '../d/end.txt')
        self.assertEqual(value.origins, {'d/end.txt'})

    def test_predicate_return_snapshot_is_carried_and_retained(self):
        for method, result in (('any', 'false'), ('all', 'true'),
                               ('any', 'true'), ('all', 'false'),
                               ('any', '(false)'), ('all', '(true)'),
                               ('any', '(true)'), ('all', '(false)')):
            with self.subTest(method=method, result=result):
                analysis, value = self.evaluate_value(
                    '{ let mut saved = "../b/start.txt"; [0, 1].into_iter().' + method
                    + '(|_| { std::fs::read(saved); if flag { '
                    'saved = "../c/exit.txt"; return ' + result + '; } '
                    'saved = "../d/end.txt"; ' + result + ' }); '
                    'std::fs::read(saved); saved }')
                self.assertEqual(value.origins, {'b/start.txt', 'c/exit.txt', 'd/end.txt'})
                self.assertIsNone(value.text)
                self.assertEqual(analysis.resolved_reads, {'b/start.txt'})
                self.assertIn('A filesystem path argument cannot be evaluated', analysis.uncertainties)

    def test_preserving_conversions_keep_normalized_read_uncertain(self):
        root = 'concat!(env!("CARGO_MANIFEST_DIR"), "/..")'
        for expression in (root + '.to_owned()', root + '.to_string()', root + '.clone()',
                           root + '.as_str()', root + '.into()', root + '.as_ref()',
                           'String::from(' + root + ')', '&' + root):
            with self.subTest(expression=expression):
                _, value = self.evaluate_value(expression)
                self.assertTrue(value.normalized)
                analysis, _ = self.evaluate_value(
                    'std::fs::read((' + expression + ').to_owned() + "data.txt")')
                self.assertTrue(analysis.uncertainties)
                self.assertNotIn('.data.txt', analysis.resolved_reads)
                self.assertIn('A filesystem path argument cannot be evaluated', analysis.uncertainties)

    def test_discarded_vector_items_are_data_without_explicit_drop(self):
        from rust_parser import analyze

        for operation in ('clear()', 'truncate(0)', 'drain(..)', 'pop()', 'remove(0)',
                          'swap_remove(0)'):
            with self.subTest(operation=operation):
                analysis = analyze(
                    'a/build.rs', 'fn main() { let mut paths = vec!["../b/data.txt"]; '
                    'paths.' + operation + '; }', 'a', cwd_relative=True)
                self.assertIn('b/data.txt', analysis.used)
                self.assertFalse(analysis.reads)
                self.assertFalse(analysis.resolved_reads)

    def test_zero_repeat_operand_is_data_and_still_evaluated(self):
        from rust_parser import analyze

        for template in ('[OPERAND; 0]', 'vec![OPERAND; 0]'):
            for operand in ('"../b/data.txt"',
                            'std::fs::read("../c/side.txt")'):
                with self.subTest(template=template, operand=operand):
                    analysis = analyze(
                        'a/build.rs', 'fn main() { let paths = '
                        + template.replace('OPERAND', operand) + '; }', 'a', cwd_relative=True)
                    if operand == '"../b/data.txt"':
                        self.assertIn('b/data.txt', analysis.used)
                    self.assertNotIn('b/data.txt', analysis.reads)
                    self.assertEqual(analysis.resolved_reads,
                                     {'c/side.txt'} if 'std::fs::read' in operand else set())

    def test_stored_or_passed_by_ref_invalidates_source_items(self):
        for use in ('let alias = source.by_ref(); alias.next();',
                    'let alias = (source.by_ref()); alias.next();',
                    'advance(source.by_ref());',
                    'advance(({ source.by_ref() }));',
                    'advance((&mut source).by_ref());'):
            with self.subTest(use=use):
                analysis, value = self.evaluate_value(
                    '{ let mut source = ["../b/first.txt", "../c/second.txt"].into_iter(); '
                    + use + ' source.any(|p| { std::fs::read(p); false }); source }')
                self.assertFalse(value.exact_items)
                self.assertFalse(value.items)
                self.assertEqual(value.origins, {'b/first.txt', 'c/second.txt'})
                self.assertNotIn('b/first.txt', analysis.resolved_reads)
                self.assertNotIn('c/second.txt', analysis.resolved_reads)


class RustRootAppendAndExitScopeTests(unittest.TestCase):
    def expression_analysis(self, expression, directory='a'):
        analysis = Analysis((directory + '/' if directory else '') + 'build.rs',
                            'fn main() { let value = ' + expression + '; }',
                            directory, cwd_relative=True)
        binding = next(node for node in analysis.unit.by_kind['let_declaration']
                       if analysis.unit.text(field(node, 'pattern')) == 'value')
        return analysis, analysis.unit.expr(field(binding, 'value'))

    def test_borrow_method_does_not_preserve_manifest_text(self):
        for imports in ('', 'use dependency::Ext; '):
            for receiver in ('env!("CARGO_MANIFEST_DIR")',
                             'env!("CARGO_MANIFEST_DIR").to_owned()'):
                with self.subTest(imports=imports, receiver=receiver):
                    analysis, parsed = self.expression_analysis(
                        '{ ' + imports + receiver + '.borrow() }')
                    value = analysis.evaluate(parsed)
                    self.assertIsNone(value.text)
                    self.assertIn('An unknown method may read or change a path',
                                  analysis.uncertainties)

    def test_root_package_appends_require_a_separator_for_nonempty_suffixes(self):
        for suffix in ('member/data', '/member/data', ''):
            for template in (
                    'concat!(env!("CARGO_MANIFEST_DIR"), "SUFFIX")',
                    'format!("{}SUFFIX", env!("CARGO_MANIFEST_DIR"))',
                    'env!("CARGO_MANIFEST_DIR").to_owned() + "SUFFIX"',
                    '{ let mut root = env!("CARGO_MANIFEST_DIR").to_owned(); '
                    'root += "SUFFIX"; root }',
                    '{ let mut root = env!("CARGO_MANIFEST_DIR").to_owned(); '
                    'root.push_str("SUFFIX"); root }',
                    '{ let mut root = env!("CARGO_MANIFEST_DIR").to_owned(); '
                    'root.push(\'/\'); root.push_str("SUFFIX"); root }'):
                expression = template.replace('SUFFIX', suffix)
                with self.subTest(expression=expression):
                    analysis, parsed = self.expression_analysis(expression, directory='')
                    value = analysis.evaluate(parsed)
                    if suffix == 'member/data':
                        self.assertIsNone(value.text)
                        self.assertIn('A string transformation may change its rooted prefix',
                                      analysis.uncertainties)
                        analysis.record(value, exact=True)
                        self.assertNotIn('member/data', analysis.resolved_reads)
                    else:
                        self.assertEqual(value.text, suffix.lstrip('/'))
                        self.assertFalse(analysis.uncertainties)
                        if suffix:
                            analysis.record(value, exact=True)
                            self.assertEqual(analysis.resolved_reads, {'member/data'})

    def test_labeled_block_breaks_do_not_exit_the_loop(self):
        for nested in (False, True):
            for statement, exits_loop in (("break 'block;", False),
                                          ('break;', not nested),
                                          ("break 'outer;", True)):
                with self.subTest(nested=nested, statement=statement):
                    block = "'block: { " + statement + ' }'
                    if nested:
                        block = 'loop { ' + block + ' }'
                    analysis, _ = self.expression_analysis(
                        "{ 'outer: loop { " + block + ' } }')
                    outer = min(analysis.unit.by_kind['loop_expression'],
                                key=lambda node: node.start_byte)
                    body = field(outer, 'body')
                    exits = [analysis.unit.text(node)
                             for node, _ in analysis.loop_exit_nodes(body)]
                    self.assertEqual(statement.rstrip(';') in exits, exits_loop)
                    self.assertEqual(analysis.loop_has_possible_exit(body), exits_loop)

    def test_root_package_string_appends_use_repository_relative_destinations(self):
        for expression in (
                'concat!(env!("CARGO_MANIFEST_DIR"), "/member/data")',
                'env!("CARGO_MANIFEST_DIR").to_owned() + "/member/data"',
                '{ let mut root = env!("CARGO_MANIFEST_DIR").to_owned(); '
                'root += "/member/data"; root }',
                '{ let mut root = env!("CARGO_MANIFEST_DIR").to_owned(); '
                'root.push_str("/member/data"); root }',
                '{ let mut root = env!("CARGO_MANIFEST_DIR").to_owned(); '
                'root.push(\'/\'); root.push_str("/member/data"); root }',
                'format!("{}/member/data", env!("CARGO_MANIFEST_DIR"))',
                'format!("{}{}{}", env!("CARGO_MANIFEST_DIR"), "/member/", "data")',
                '{ let mut root = env!("CARGO_MANIFEST_DIR").to_owned(); '
                'write!(root, "/member/data"); root }'):
            with self.subTest(expression=expression):
                analysis, parsed = self.expression_analysis(expression, directory='')
                value = analysis.evaluate(parsed)
                self.assertEqual(value.text, 'member/data')
                self.assertTrue(value.rooted)
                self.assertFalse(analysis.uncertainties)
                analysis.record(value, exact=True)
                self.assertEqual(analysis.resolved_reads, {'member/data'})

    def test_exit_snapshots_exclude_locals_and_restore_shadowed_bindings(self):
        for construct, statement in (('loop_expression', 'break;'),
                                     ('loop_expression', 'continue;'),
                                     ('closure_expression', 'return false;')):
            for before, expected in (
                    ('let saved = "../c/shadow.txt";', '../b/original.txt'),
                    ('saved = "../c/updated.txt"; { let saved = "../d/shadow.txt";',
                     '../c/updated.txt')):
                for conditional in (False, True):
                    with self.subTest(statement=statement, before=before, conditional=conditional):
                        tail = '}' if '{' in before else ''
                        exit_body = 'let hidden = "../e/local.txt"; ' + statement
                        if conditional:
                            exit_body = 'if flag { ' + exit_body + ' }'
                        analysis, parsed = self.expression_analysis(
                            '{ ' + before + exit_body + tail + ' }')
                        env = {'saved': Value('../b/original.txt', text_kind='str')}
                        states = []
                        analysis.exit_states = [(construct, None, states, env)]
                        analysis.evaluate(parsed, env)
                        self.assertEqual(len(states), 1)
                        self.assertEqual(set(states[0]), {'saved'})
                        self.assertEqual(states[0]['saved'].text, expected)

    def test_nested_for_iterable_exits_target_the_enclosing_loop(self):
        for statement in ('break;', 'continue;'):
            with self.subTest(statement=statement):
                analysis, parsed = self.expression_analysis(
                    '{ for path in ["../b/first.txt", "../c/later.txt"] { '
                    'for _ in { if flag { ' + statement + ' } [0] } {} '
                    'std::fs::read(path); break; } }')
                outer = min(analysis.unit.by_kind['for_expression'], key=lambda node: node.start_byte)
                exits = [(analysis.unit.text(node), nested)
                         for node, nested in analysis.loop_exit_nodes(field(outer, 'body'))
                         if node.type in ('break_expression', 'continue_expression')]
                self.assertIn((statement.rstrip(';'), False), exits)
                self.assertTrue(analysis.loop_has_possible_exit(field(outer, 'body')))
                self.assertIsNone(analysis.loop_exit_statement(field(outer, 'body')))
                analysis.evaluate(parsed)
                self.assertIn('c/later.txt', analysis.resolved_reads)

    def test_nested_for_body_exits_remain_in_the_nested_loop(self):
        for statement in ('break;', 'continue;'):
            with self.subTest(statement=statement):
                analysis, _ = self.expression_analysis(
                    '{ for path in ["../b/first.txt", "../c/later.txt"] { '
                    'for _ in [0] { ' + statement + ' } '
                    'std::fs::read(path); break; } }')
                outer = min(analysis.unit.by_kind['for_expression'], key=lambda node: node.start_byte)
                inner = max(analysis.unit.by_kind['for_expression'], key=lambda node: node.start_byte)
                nodes = [node for node, _ in analysis.loop_exit_nodes(field(outer, 'body'))]
                self.assertFalse(any(inner.start_byte <= node.start_byte < inner.end_byte
                                     for node in nodes))

    def test_nested_while_and_loop_exits_remain_in_the_nested_loop(self):
        for statement in ('break;', 'continue;'):
            for nested in ('loop { ' + statement + ' }',
                           'while flag { ' + statement + ' }',
                           'while { if flag { ' + statement + ' } false } {}'):
                with self.subTest(statement=statement, nested=nested):
                    analysis, parsed = self.expression_analysis(
                        '{ for path in ["../b/first.txt", "../c/later.txt"] { '
                        + nested + ' std::fs::read(path); break; } }')
                    outer = analysis.unit.by_kind['for_expression'][0]
                    inner = next(node for kind in ('while_expression', 'loop_expression')
                                 for node in analysis.unit.by_kind.get(kind, ()))
                    nodes = [node for node, _ in analysis.loop_exit_nodes(field(outer, 'body'))]
                    self.assertFalse(any(inner.start_byte <= node.start_byte < inner.end_byte
                                         for node in nodes))
                    self.assertIsNotNone(analysis.loop_exit_statement(field(outer, 'body')))
                    analysis.evaluate(parsed)
                    self.assertEqual(analysis.resolved_reads, {'b/first.txt'})

    def test_all_rooted_text_transformations_discard_standin_text(self):
        for normalized in (False, True):
            for text in ('', 'a', 'a/data.txt'):
                root = Value(text, rooted=True, normalized=normalized, text_kind='str')
                for operation in (
                        'root.trim()', 'root.trim_start()', 'root.trim_end()',
                        'root.trim_matches("")', 'root.trim_start_matches("")',
                        'root.trim_end_matches("")', 'root.strip_prefix("")',
                        'root.strip_suffix("")', 'root.replace("", "")',
                        'root.replacen("", "", 0)', 'root.split("/")',
                        'root.rsplit("/")', 'root.split_once("/")',
                        'root.chars()', 'root.bytes()', 'root.as_bytes()',
                        'root.len()', 'root.get(..)', '&root[..]',
                        'root.to_lowercase()', 'root.to_uppercase()',
                        'root.repeat(0)', 'root.repeat(1)', 'root.repeat(2)'):
                    with self.subTest(normalized=normalized, text=text, operation=operation):
                        analysis, parsed = self.expression_analysis(operation)
                        value = analysis.evaluate(parsed, {'root': root})
                        self.assertIsNone(value.text)
                        self.assertTrue(analysis.uncertainties)
                for operation in ('root.to_owned()', 'root.to_string()', 'root.clone()',
                                  'root.as_str()', 'root.into()', 'root.as_ref()',
                                  'String::from(root)'):
                    with self.subTest(normalized=normalized, text=text, operation=operation):
                        analysis, parsed = self.expression_analysis(operation)
                        value = analysis.evaluate(parsed, {'root': root})
                        self.assertEqual(value.text, text)
                        self.assertTrue(value.rooted)
                        self.assertFalse(analysis.uncertainties)

    def test_exit_snapshot_budget_is_charged_before_copying_target_bindings(self):
        from rust_parser import MAX_WORK_STEPS, UNKNOWN

        class ObservedEnv(dict):
            iterations = 0

            def __iter__(self):
                self.iterations += 1
                return super().__iter__()

        for statement, construct in (('break', 'loop_expression'),
                                     ('continue', 'loop_expression'),
                                     ('return false', 'closure_expression')):
            for available in (2, 3):
                with self.subTest(statement=statement, available=available):
                    analysis, parsed = self.expression_analysis(statement)
                    enclosing = ObservedEnv({name: Value(name) for name in ('a', 'b', 'c')})
                    current = dict(enclosing, body_local=Value('local'))
                    enclosing.iterations = 0
                    states = []
                    analysis.exit_states = [(construct, None, states, enclosing)]
                    analysis.steps = MAX_WORK_STEPS - available
                    with patch.object(analysis, '_evaluate', return_value=UNKNOWN), patch.object(
                            analysis, 'charge_work', wraps=analysis.charge_work) as charge:
                        analysis.evaluate(parsed, current)
                    charge.assert_called_once_with(len(enclosing))
                    if available < len(enclosing):
                        self.assertFalse(states)
                        self.assertEqual(enclosing.iterations, 0)
                        self.assertIn('Rust path analysis exceeded its work budget',
                                      analysis.uncertainties)
                    else:
                        self.assertEqual(states, [dict(enclosing)])
                        self.assertEqual(analysis.steps, MAX_WORK_STEPS)


class RustPredicateConstructorPrecedenceAndBudgetTests(unittest.TestCase):
    evaluate_value = RustCallbackReadTests.evaluate_value

    def test_value_breaks_and_labeled_blocks_prevent_predicate_short_circuit(self):
        for method, stop, proceed in (('any', 'true', 'false'), ('all', 'false', 'true')):
            for body in ('loop { if flag { break ' + proceed + '; } break ' + stop + '; }',
                         'loop { if flag { break (' + proceed + '); } break (' + stop + '); }',
                         "'done: { if flag { break 'done " + proceed + '; } ' + stop + ' }',
                         "'done: { if flag { break 'done (" + proceed + '); } ' + stop + ' }',
                         "{ 'done: { break 'done; } " + stop + ' }'):
                with self.subTest(method=method, body=body):
                    analysis, _ = self.evaluate_value(
                        '["../b/first.txt", "../c/later.txt"].into_iter().' + method
                        + '(|path| { std::fs::read(path); ' + body + ' })')
                    closure = analysis.unit.by_kind['closure_expression'][0]
                    self.assertFalse(analysis.predicate_always_returns(
                        closure, Value(stop, text_kind='display'), {}, stop))
                    self.assertEqual(analysis.resolved_reads, {'b/first.txt', 'c/later.txt'})

    def test_nested_value_breaks_do_not_affect_predicate_exits(self):
        for nested in ('let nested = || loop { break false; };',
                       "fn nested() -> bool { 'done: { break 'done false; } }"):
            with self.subTest(nested=nested):
                analysis, _ = self.evaluate_value(
                    '["../b/first.txt", "../c/later.txt"].into_iter().any(|path| { '
                    + nested + ' std::fs::read(path); true })')
                self.assertEqual(analysis.resolved_reads, {'b/first.txt'})

    def test_constructor_arguments_store_mutable_text_borrows(self):
        constructors = ('Some', 'Ok', 'Err', 'Box::new', 'Rc::new', 'Arc::new',
                        'RefCell::new', 'Cell::new', 'Mutex::new', 'std::sync::Mutex::new',
                        'Wrapper', 'custom::Variant', 'custom::Wrapper::<String>')
        for constructor in constructors:
            for source in ('"../b/data.txt".to_owned()',
                           'std::path::PathBuf::from("../b/data.txt")'):
                with self.subTest(constructor=constructor, source=source):
                    analysis, value = self.evaluate_value(
                        '{ let mut saved = ' + source + '; let alias = '
                        + constructor + '((&mut saved)); saved }')
                    borrow = analysis.unit.by_kind['reference_expression'][0]
                    self.assertTrue(analysis.borrow_is_stored(borrow))
                    self.assertIsNone(value.text)
                    self.assertIn('b/data.txt', value.origins)
                    self.assertIn('An assignment destination cannot be updated', analysis.uncertainties)
        for callee in ('inspect', 'custom::inspect', 'Widget::inspect'):
            with self.subTest(callee=callee):
                analysis, value = self.evaluate_value(
                    '{ let mut saved = "../b/data.txt".to_owned(); '
                    + callee + '(&mut saved); saved }')
                borrow = analysis.unit.by_kind['reference_expression'][0]
                self.assertFalse(analysis.borrow_is_stored(borrow))
                self.assertEqual(value.text, '../b/data.txt')

    def test_known_inherent_methods_override_trait_conflicts(self):
        for expression, method, expected in (
                ('std::path::Path::new("../b").join("data.txt")', 'join', '../b/data.txt'),
                ('{ let mut s = "../b/".to_owned(); s.push_str("data.txt"); s }',
                 'push_str', '../b/data.txt'),
                ('{ let mut paths = vec!["../b/data.txt"]; paths.clear(); paths }',
                 'clear', None)):
            with self.subTest(method=method):
                analysis, value = self.evaluate_value(
                    expression, declarations='trait Ext { fn ' + method + '(&self); }')
                self.assertEqual(value.text, expected)
                self.assertNotIn('An unknown method may read or change a path', analysis.uncertainties)
                if method == 'clear':
                    self.assertFalse(value.items)
        for kind, method in (('string', 'trim'), ('string', 'clone'),
                             ('collection:Vec', 'iter'), ('collection:Vec', 'sort'),
                             ('pathbuf', 'to_owned'), ('slice', 'len')):
            with self.subTest(kind=kind, method=method):
                analysis = Analysis('a/build.rs', 'trait Ext { fn ' + method
                                    + '(&self); } fn main() { source.' + method + '(); }', 'a')
                call = analysis.unit.by_kind['call_expression'][0]
                self.assertFalse(analysis.std_method(
                    method, call.start_byte, Value(text_kind=kind)))

    def test_collection_invalidation_bounds_repeated_references_and_drops_root(self):
        from rust_parser import MAX_WORK_STEPS

        visited = []

        class CountingItems(tuple):
            def __iter__(self):
                for item in super().__iter__():
                    visited.append(item)
                    yield item

        leaf = Value('../b/data.txt', origins=frozenset(('b/data.txt',)), text_kind='str')
        for payload in (False, True):
            with self.subTest(payload=payload):
                visited.clear()
                repeated = Value(items=CountingItems((leaf,) * 100), text_kind='array',
                                 exact_items=True)
                target = Value(payload=repeated) if payload else repeated
                root = Value(items=(target, leaf), fields=('target', 'other'), exact_items=True)
                analysis = Analysis('a/build.rs', 'fn main() { source.target; }', 'a')
                expression = analysis.unit.expr(analysis.unit.by_kind['field_expression'][0])
                env = {'source': root}
                analysis.steps = MAX_WORK_STEPS - 2
                analysis.invalidate_collection(expression, target, env)
                self.assertLessEqual(len(visited), 3)
                self.assertIn('Rust path analysis exceeded its work budget', analysis.uncertainties)
                self.assertFalse(env['source'].items)
                self.assertFalse(env['source'].fields)
                self.assertFalse(env['source'].exact_items)


class RustRootedArgumentsBlockExitsAndMacroBorrowTests(unittest.TestCase):
    expression_analysis = RustRootAppendAndExitScopeTests.expression_analysis
    evaluate_value = RustCallbackReadTests.evaluate_value

    def test_wrapper_inherent_methods_override_trait_conflicts(self):
        methods = ('unwrap', 'expect', 'unwrap_or', 'unwrap_or_default', 'unwrap_or_else',
                   'map', 'map_or', 'and_then', 'ok', 'err', 'as_ref', 'as_deref',
                   'is_some', 'is_none', 'is_ok', 'is_err', 'take', 'replace',
                   'iter', 'into_iter')
        for method in methods:
            analysis = Analysis('a/build.rs', 'trait Ext { fn ' + method
                                + '(&self); } fn main() { source.' + method + '(); }', 'a')
            call = analysis.unit.by_kind['call_expression'][0]
            for receiver in (Value(function='Some'), Value(function='Ok'),
                             Value(function='Err'), Value(function='None'),
                             Value(payload=Value('data.txt'))):
                with self.subTest(method=method, receiver=receiver):
                    self.assertTrue(analysis.std_method(method, call.start_byte, receiver))
            self.assertFalse(analysis.std_method(method, call.start_byte, Value()))
        for expression, expected in (
                ('Some("../b/data.txt").unwrap()', '../b/data.txt'),
                ('Ok("../b/data.txt").expect("path")', '../b/data.txt'),
                ('Some("../b/data.txt").as_ref().unwrap()', '../b/data.txt'),
                ('Some("../b/data.txt").into_iter()', None)):
            with self.subTest(expression=expression):
                analysis, value = self.evaluate_value(
                    expression, declarations='trait Ext { '
                    + ' '.join('fn ' + method + '(&self);' for method in methods) + ' }')
                self.assertEqual(value.text, expected)
                self.assertNotIn('An unknown method may read or change a path', analysis.uncertainties)
                if 'into_iter' in expression:
                    self.assertEqual(value.items[0].text, '../b/data.txt')

    def test_exact_vec_push_uses_constant_work_and_only_merges_new_metadata(self):
        visited = []

        class CountingItems(tuple):
            def __iter__(self):
                for item in super().__iter__():
                    visited.append(item)
                    yield item

        costs = []
        old = Value('../b/old.txt', origins=frozenset(('b/old.txt',)), text_kind='str')
        added = Value('../c/new.txt', origins=frozenset(('c/new.txt',)), text_kind='str',
                      normalized=True, changed=True, trusted=False, narrowable=False)
        for size in (0, 64, 1024):
            with self.subTest(size=size):
                analysis = Analysis('a/build.rs',
                                    'fn main() { let mut paths = Vec::new(); paths.push(added); }', 'a')
                call = next(node for node in analysis.unit.by_kind['call_expression']
                            if analysis.unit.text(node) == 'paths.push(added)')
                receiver = Value(items=CountingItems((old,) * size), exact_items=True,
                                 origins=old.origins if size else frozenset(),
                                 text_kind='collection:Vec')
                env = {'paths': receiver, 'added': added}
                with patch('rust_parser.MAX_WORK_STEPS', 512), \
                        patch.object(analysis, 'merge_values', wraps=analysis.merge_values) as merge:
                    for _ in range(40):
                        analysis.evaluate(analysis.unit.expr(call), env)
                value = env['paths']
                costs.append(analysis.steps)
                self.assertFalse(visited)
                self.assertTrue(merge.call_args_list)
                for merge_call in merge.call_args_list:
                    self.assertLessEqual(len(merge_call.args[0]), 2)
                    self.assertFalse(any(item is old for item in merge_call.args[0]))
                self.assertFalse(analysis.uncertainties)
                self.assertTrue(value.exact_items)
                self.assertEqual(len(value.items), size + 40)
                self.assertIs(value.items[-1], added)
                if size:
                    self.assertIs(value.items[0], old)
                self.assertEqual(value.origins, receiver.origins | added.origins)
                self.assertTrue(value.normalized)
                self.assertTrue(value.changed)
                self.assertFalse(value.trusted)
                self.assertFalse(value.narrowable)
                self.assertIsNone(value.function)
                self.assertIsNone(value.payload)
        self.assertEqual(costs, [costs[0]] * len(costs))

    def test_rooted_join_and_push_replace_the_base_and_its_metadata(self):
        from dataclasses import replace

        base = Value('a/old', origins=frozenset(('a/old',)), rooted=True,
                     verified=True, pathish=True, text_kind='pathbuf', changed=True)
        for argument in (
                Value('b/data.txt', origins=frozenset(('b/data.txt',)), rooted=True,
                      verified=True, normalized=True, assumed=True, parent_steps=2, text_kind='str'),
                Value('', rooted=True, verified=True, text_kind='str')):
            for expression in ('base.join(target)', '{ base.push(target); base }'):
                with self.subTest(argument=argument, expression=expression):
                    analysis, parsed = self.expression_analysis(expression)
                    value = analysis.evaluate(parsed, {'base': base, 'target': argument})
                    self.assertEqual(value, replace(argument, pathish=True, text_kind='pathbuf'))

    def test_unverified_rooted_arguments_replace_the_base_metadata(self):
        from dataclasses import replace

        base = Value('a/old', origins=frozenset(('a/old',)), rooted=True,
                     verified=True, pathish=True, text_kind='pathbuf', changed=True)
        target = Value('b/data.txt', origins=frozenset(('b/data.txt',)), rooted=True,
                       text_kind='str')
        for expression in ('base.join(target)', '{ base.push(target); base }'):
            with self.subTest(expression=expression):
                analysis, parsed = self.expression_analysis(expression)
                value = analysis.evaluate(parsed, {'base': base, 'target': target})
                self.assertEqual(value, replace(target, pathish=True, text_kind='pathbuf'))

    def test_rooted_join_arguments_do_not_resolve_unknown_text(self):
        from dataclasses import replace

        base = Value('a/old', origins=frozenset(('a/old',)), rooted=True,
                     verified=True, pathish=True, text_kind='pathbuf')
        target = Value('b/data.txt', origins=frozenset(('b/data.txt',)), rooted=True,
                       verified=True, text_kind='str')
        for verified in (False, True):
            for operation in ('base.join(target)', '{ base.push(target); base }'):
                for receiver in (base, replace(base, text=None)):
                    with self.subTest(verified=verified, operation=operation, receiver=receiver):
                        argument = replace(target, verified=verified)
                        analysis, parsed = self.expression_analysis(operation)
                        value = analysis.evaluate(parsed, {'base': receiver, 'target': argument})
                        self.assertEqual(value, replace(argument, pathish=True, text_kind='pathbuf'))
                        self.assertFalse(analysis.uncertainties)
                        analysis, parsed = self.expression_analysis(operation)
                        value = analysis.evaluate(
                            parsed, {'base': receiver, 'target': replace(argument, text=None)})
                        self.assertIsNone(value.text)
                        self.assertEqual(value.origins, target.origins)
                        self.assertTrue(value.rooted)
                        self.assertTrue(value.pathish)
                        self.assertEqual(value.text_kind, 'pathbuf')
                        self.assertTrue(analysis.uncertainties)

    def test_manifest_arguments_replace_relative_and_manifest_receivers(self):
        for directory in ('', 'a', 'crates/a'):
            for base in ('std::path::PathBuf::from("../old")',
                         'std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))'):
                for operation in ('base.join(target)', '{ base.push(target); base }'):
                    with self.subTest(directory=directory, base=base, operation=operation):
                        analysis, parsed = self.expression_analysis(
                            '{ let mut base = ' + base + '; '
                            'let target = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))'
                            '.join("data.txt"); ' + operation + ' }', directory=directory)
                        value = analysis.evaluate(parsed)
                        self.assertEqual(value.text, directory + '/data.txt' if directory else 'data.txt')
                        self.assertTrue(value.rooted)
                        self.assertFalse(value.changed)

    def test_labeled_block_merges_break_bindings_and_values(self):
        for suffix in ('', ' "../d/value.txt"'):
            with self.subTest(suffix=suffix):
                analysis, value = self.evaluate_value(
                    '{ let mut saved = "../a/original.txt"; let result = '
                    "'done: { saved = \"../b/break.txt\"; if flag { break 'done"
                    + suffix + '; } saved = "../c/tail.txt"; "../e/tail-value.txt" }; '
                    'std::fs::read(saved); result }')
                self.assertIn('b/break.txt', analysis.reads)
                self.assertIn('c/tail.txt', analysis.reads)
                self.assertIn('e/tail-value.txt', value.origins)
                if suffix:
                    self.assertIn('d/value.txt', value.origins)

    def test_nested_block_breaks_target_the_named_block_and_restore_shadows(self):
        analysis, value = self.evaluate_value(
            '{ let mut saved = "../a/original.txt"; '
            "'outer: { saved = \"../b/break.txt\"; 'inner: { "
            'let saved = "../d/shadow.txt"; '
            "break 'outer; } saved = \"../c/tail.txt\"; } saved }")
        self.assertEqual(value.origins, frozenset(('b/break.txt', 'c/tail.txt')))
        self.assertFalse(analysis.block_exit_values)
        self.assertFalse(analysis.exit_states)

    def test_labeled_block_merges_every_break_snapshot_and_value(self):
        _, value = self.evaluate_value(
            '{ let mut saved = "../a/original.txt"; let result = '
            "'done: { saved = \"../b/first.txt\"; "
            "if first { break 'done \"../b/value.txt\"; } "
            'saved = "../c/second.txt"; '
            "if second { break 'done \"../c/value.txt\"; } "
            'saved = "../d/tail.txt"; "../d/value.txt" }; (saved, result) }')
        self.assertEqual(value.items[0].origins,
                         frozenset(('b/first.txt', 'c/second.txt', 'd/tail.txt')))
        self.assertEqual(value.items[1].origins,
                         frozenset(('b/value.txt', 'c/value.txt', 'd/value.txt')))

    def test_vec_mutable_borrows_invalidate_text_and_collection_bindings(self):
        for source in ('"../b/data.txt".to_owned()',
                       'std::path::PathBuf::from("../b/data.txt")',
                       'vec!["../b/data.txt"]'):
            for stored in ('vec![&mut saved]', 'vec![(&mut saved)]',
                           'vec![&mut saved; 1]'):
                with self.subTest(source=source, stored=stored):
                    analysis, value = self.evaluate_value(
                        '{ let mut saved = ' + source + '; let alias = ' + stored + '; saved }')
                    self.assertIsNone(value.text)
                    self.assertFalse(value.items)
                    self.assertIn('b/data.txt', value.origins)
                    self.assertIn('b/data.txt', analysis.candidates)


class RustStoredControlFlowBorrowAndRootMutationTests(unittest.TestCase):
    evaluate_value = RustCallbackReadTests.evaluate_value
    expression_analysis = RustRootAppendAndExitScopeTests.expression_analysis

    def test_parenthesized_control_flow_values_resolve_paths(self):
        for producer in (
                'loop { break (path); }',
                "'outer: loop { loop { break 'outer (path); } }",
                "'done: { break 'done (path); }",
                '{ return (path); }'):
            with self.subTest(producer=producer):
                analysis, value = self.evaluate_value(
                    '{ let path = "../b/data.txt"; let v = ' + producer + '; v }')
                self.assertEqual(value.text, '../b/data.txt')
                self.assertEqual(value.origins, frozenset(('b/data.txt',)))
                self.assertFalse(analysis.uncertainties)
                self.assertFalse(analysis.exit_states)
                self.assertFalse(analysis.loop_exit_values)

    def test_parenthesized_breaks_and_returns_are_loop_exits(self):
        for statement, exit_kind, exits in (
                ('break (path);', 'break_expression', True),
                ("break 'outer (path);", 'break_expression', True),
                ('return (path);', 'return_expression', True),
                ('loop { break (path); }', 'break_expression', False),
                ("loop { break 'outer (path); }", 'break_expression', True),
                ("'done: { break 'done (path); }", 'break_expression', False)):
            with self.subTest(statement=statement):
                analysis, _ = self.expression_analysis("'outer: loop { " + statement + ' }')
                outer = min(analysis.unit.by_kind['loop_expression'], key=lambda node: node.start_byte)
                body = field(outer, 'body')
                nodes = [node for node, _ in analysis.loop_exit_nodes(body)
                         if node.type == exit_kind]
                self.assertEqual(bool(nodes), exits)
                self.assertEqual(analysis.loop_has_possible_exit(body), exits)
                if exits and statement.startswith(('break', 'return')):
                    self.assertIsNotNone(analysis.loop_exit_statement(body))

    def test_parenthesized_breaks_capture_exit_bindings_and_values(self):
        for producer in (
                'loop { if flag { saved = "../b/exit.txt"; break (saved); } '
                'saved = "../c/tail.txt"; break (saved); }',
                "'done: { if flag { saved = \"../b/exit.txt\"; break 'done (saved); } "
                'saved = "../c/tail.txt"; saved }'):
            with self.subTest(producer=producer):
                _, value = self.evaluate_value(
                    '{ let mut saved = "../a/original.txt"; let v = ' + producer + '; (saved, v) }')
                exits = frozenset(('b/exit.txt', 'c/tail.txt'))
                self.assertEqual(value.items[0].origins,
                                 exits | {'a/original.txt'} if producer.startswith('loop') else exits)
                self.assertEqual(value.items[1].origins, exits)

    def test_control_flow_values_store_mutable_borrows_in_each_destination(self):
        from rust_parser import walk

        producers = (
            'if flag { BORROW } else { fallback }',
            'if flag { fallback } else { BORROW }',
            'if first { fallback } else if second { BORROW } else { fallback }',
            'match flag { true => BORROW, false => fallback }',
            'match flag { true => { BORROW }, false => fallback }',
            '{ { BORROW } }',
            "'done: { BORROW }",
            'loop { break (BORROW); }',
            "'outer: loop { loop { break 'outer (BORROW); } }",
            "'done: { break 'done (BORROW); }",
            '|| BORROW',
            '|| { BORROW }',
            '(|| { BORROW })()',
        )
        destinations = (
            'let alias = VALUE;',
            'alias = VALUE;',
            'let alias = Some(VALUE);',
            'let alias = Holder { path: VALUE };',
            'let alias = (VALUE,);',
            'let alias = [VALUE];',
        )
        for producer in producers:
            for destination in destinations:
                with self.subTest(producer=producer, destination=destination):
                    statement = destination.replace('VALUE', producer.replace('BORROW', '&mut saved'))
                    analysis, value = self.evaluate_value(
                        '{ let mut saved = "../b/data.txt".to_owned(); ' + statement + ' saved }')
                    borrow = next(node for node in walk(analysis.unit.root)
                                  if node.type == 'reference_expression')
                    self.assertTrue(analysis.borrow_is_stored(borrow))
                    self.assertIsNone(value.text)
                    self.assertIn('b/data.txt', value.origins)
                    self.assertIn('b/data.txt', analysis.candidates)
                    self.assertIn('An assignment destination cannot be updated', analysis.uncertainties)

    def test_control_flow_inputs_and_discarded_values_do_not_store_borrows(self):
        from rust_parser import walk

        for expression in (
                'if (&mut saved).is_empty() { 0 } else { 1 }',
                'match &mut saved { _ => () }',
                'match flag { _ if (&mut saved).is_empty() => (), _ => () }',
                '{ &mut saved; 0 }',
                '{ if flag { &mut saved } else { fallback }; }',
                '{ match flag { true => &mut saved, false => fallback }; }',
                '{ loop { break (&mut saved); }; }',
                "{ 'done: { break 'done (&mut saved); }; }",
                '{ (|| { &mut saved })(); }',
                'inspect(if flag { &mut saved } else { fallback })'):
            with self.subTest(expression=expression):
                analysis, _ = self.expression_analysis(expression)
                borrow = next(node for node in walk(analysis.unit.root)
                              if node.type == 'reference_expression')
                self.assertFalse(analysis.borrow_is_stored(borrow))

    def test_rooted_string_mutators_invalidate_receiver_bindings_and_paths(self):
        mutations = (
            'replace_range(.., "elsewhere")', 'insert(0, \'x\')',
            'insert_str(0, "elsewhere")', 'truncate(0)', 'clear()',
            'retain(|_| false)', 'drain(..)', 'remove(0)', 'pop()',
            'split_off(0)', 'make_ascii_lowercase()', 'make_ascii_uppercase()',
        )
        for mutation in mutations:
            for text in ('', 'a', 'a/data.txt'):
                root = Value(text, rooted=True, text_kind='string',
                             origins=frozenset(('b/data.txt',)))
                for receiver, result, env in (
                        ('saved', 'saved', {'saved': root}),
                        ('(saved)', 'saved', {'saved': root}),
                        ('(&mut saved)', 'saved', {'saved': root}),
                        ('holder.path', 'holder.path',
                         {'holder': Value(items=(root,), fields=('path',))}),
                        ('holder.0', 'holder.0', {'holder': Value(items=(root,))})):
                    with self.subTest(mutation=mutation, text=text, receiver=receiver):
                        analysis, value = self.evaluate_value(
                            '{ ' + receiver + '.' + mutation + '; ' + result + ' }', env=env)
                        self.assertIsNone(value.text)
                        self.assertFalse(value.items)
                        self.assertTrue(value.changed)
                        self.assertIn('b/data.txt', value.origins)
                        self.assertIn('b/data.txt', analysis.candidates)
                        self.assertIn('A string transformation may change its rooted prefix',
                                      analysis.uncertainties)
                with self.subTest(mutation=mutation, text=text, receiver='holder[0]'):
                    analysis, parsed = self.expression_analysis('holder[0].' + mutation)
                    analysis.method_receivers[id(parsed)] = root
                    env = {'holder': Value(items=(root,), text_kind='array', exact_items=True)}
                    analysis.evaluate(parsed, env)
                    self.assertFalse(env['holder'].items)
                    self.assertFalse(env['holder'].exact_items)
                    self.assertTrue(env['holder'].changed)
                    self.assertIn('b/data.txt', env['holder'].origins)
                    self.assertIn('b/data.txt', analysis.candidates)
                    self.assertIn('A string transformation may change its rooted prefix',
                                  analysis.uncertainties)

    def test_rooted_string_transformations_leave_receiver_bindings_intact(self):
        for operation in ('replace("a", "b")', 'to_lowercase()', 'to_uppercase()',
                          'to_ascii_lowercase()', 'to_ascii_uppercase()', 'split_once("/")'):
            with self.subTest(operation=operation):
                root = Value('a/data.txt', rooted=True, text_kind='string',
                             origins=frozenset(('b/data.txt',)))
                analysis, value = self.evaluate_value(
                    '{ saved.' + operation + '; saved }', env={'saved': root})
                self.assertIs(value, root)
                self.assertIn('A string transformation may change its rooted prefix',
                              analysis.uncertainties)


class RustOperatorReturnAndAttributeTests(unittest.TestCase):
    expression_analysis = RustRootAppendAndExitScopeTests.expression_analysis
    evaluate_value = RustCallbackReadTests.evaluate_value

    def token_expression(self, source):
        analysis, macro = self.expression_analysis('probe!(' + source + ')')
        return analysis, macro.args[0]

    def test_macro_operators_follow_rust_precedence_and_associativity(self):
        levels = (('..', '..='), ('||',), ('&&',),
                  ('==', '!=', '<', '>', '<=', '>='), ('|',), ('^',), ('&',),
                  ('<<', '>>'), ('+', '-'), ('*', '/', '%'), ('as',))
        for lower, higher in zip(levels, levels[1:]):
            for low in lower:
                for high in higher:
                    for source, side in (('a LOW b HIGH c', 1), ('a HIGH b LOW c', 0)):
                        with self.subTest(low=low, high=high, side=side):
                            _, expression = self.token_expression(
                                source.replace('LOW', low).replace('HIGH', high))
                            self.assertEqual((expression.kind, expression.value), ('binary', low))
                            self.assertEqual(expression.args[side].value, high)
        for operators in levels[1:3] + levels[4:]:
            for operator in operators:
                with self.subTest(operator=operator):
                    _, expression = self.token_expression('a OP b OP c'.replace('OP', operator))
                    self.assertEqual(expression.args[0].value, operator)
        _, expression = self.token_expression('!a as bool')
        self.assertEqual(expression.value, 'as')
        self.assertEqual(expression.args[0].kind, 'unary')

    def test_macro_logical_precedence_keeps_reachable_reads(self):
        read = 'std::fs::read("../b/data.txt").is_ok()'
        for source, expected in (
                ('false && false || ' + read, {'b/data.txt'}),
                ('true || false && ' + read, set()),
                ('!false || ' + read, set())):
            with self.subTest(source=source):
                analysis, expression = self.token_expression(source)
                analysis.evaluate(expression)
                self.assertEqual(analysis.resolved_reads, expected)

    def test_uncertain_macro_sequences_evaluate_every_operand(self):
        read = 'std::fs::read("../b/data.txt").is_ok()'
        for source in ('false && false @ ' + read,
                       'false && +(' + read + ')',
                       'false && false || ' + read + ' < true < false',
                       'true || false .. false .. ' + read):
            with self.subTest(source=source):
                analysis, expression = self.token_expression(source)
                self.assertEqual(expression.kind, 'unknown')
                analysis.evaluate(expression)
                self.assertEqual(analysis.resolved_reads, {'b/data.txt'})
                self.assertIn('A Rust expression cannot be resolved', analysis.uncertainties)

    def test_assert_macro_evaluates_reachable_condition_operands(self):
        read = 'std::fs::read("../b/data.txt").is_ok()'
        for source, expected in (
                ('false && false || ' + read, {'b/data.txt'}),
                ('true || false && ' + read, set()),
                ('!false || ' + read, set()),
                ('false && false @ ' + read, {'b/data.txt'}),
                ('false && +(' + read + ')', {'b/data.txt'}),
                ('false && false || ' + read + ' < true < false', {'b/data.txt'}),
                ('true || false .. false .. ' + read, {'b/data.txt'})):
            with self.subTest(source=source):
                analysis, expression = self.expression_analysis('assert!(' + source + ')')
                analysis.evaluate(expression)
                self.assertEqual(analysis.resolved_reads, expected)

    def test_assert_block_long_boolean_chain_has_bounded_operand_recovery(self):
        source = ('fn main() { assert!({ let flag = false; '
                  + ' || '.join(['false'] * 3000)
                  + ' || std::fs::read("../b/data.txt").is_ok() }); }')
        for budget in (200000, 100):
            with self.subTest(budget=budget), patch('rust_parser.MAX_WORK_STEPS', budget):
                analysis = Analysis('a/build.rs', source, 'a', cwd_relative=True).run()
                self.assertTrue('b/data.txt' in analysis.resolved_reads or analysis.uncertainties)
                if budget == 100:
                    self.assertTrue(any('budget' in reason for reason in analysis.uncertainties))

    def test_unknown_macro_still_makes_later_reader_uncertain(self):
        analysis, expression = self.expression_analysis(
            '{ probe!(); std::fs::read("../b/data.txt").is_ok() }')
        analysis.evaluate(expression)
        self.assertIn('b/data.txt', analysis.reads)
        self.assertNotIn('b/data.txt', analysis.resolved_reads)
        self.assertIn('A macro may replace a filesystem reader', analysis.uncertainties)

    def test_invocation_merges_explicit_returns_with_fallthrough(self):
        for body in (
                'if flag { return "../b/early.txt"; } "../c/tail.txt"',
                'if flag { return "../b/early.txt"; } return "../c/tail.txt";',
                'if flag { return "../b/early.txt"; } '
                'if other { return "../c/tail.txt"; } "../d/final.txt"'):
            for closure in (False, True):
                with self.subTest(body=body, closure=closure):
                    declarations = '' if closure else 'fn choose() -> &\'static str { ' + body + ' }'
                    call = '(|| { ' + body + ' })()' if closure else 'choose()'
                    analysis, value = self.evaluate_value(call, declarations=declarations)
                    self.assertIsNone(value.text)
                    self.assertIn('b/early.txt', value.origins)
                    self.assertIn('c/tail.txt', value.origins)
                    if 'final.txt' in body:
                        self.assertIn('d/final.txt', value.origins)
                    analysis, _ = self.evaluate_value('std::fs::read(' + call + ')',
                                                       declarations=declarations)
                    self.assertIn('b/early.txt', analysis.reads)
                    self.assertIn('c/tail.txt', analysis.reads)

    def test_try_early_exits_do_not_become_returned_paths(self):
        analysis, value = self.evaluate_value('choose()', declarations=(
            'fn choose() -> Result<&\'static str, std::io::Error> { '
            'std::fs::read("../b/input.txt")?; Ok("../c/result.txt") }'))
        self.assertIn('b/input.txt', analysis.resolved_reads)
        self.assertNotIn('b/input.txt', value.origins)
        self.assertIn('c/result.txt', value.origins)

    def test_builtin_attributes_do_not_imply_generated_items(self):
        for attribute in ('test', 'should_panic', 'ignore', 'inline', 'allow(dead_code)',
                          'warn(dead_code)', 'deny(dead_code)', 'forbid(dead_code)',
                          'expect(dead_code)', 'must_use', 'deprecated', 'doc = "Help"',
                          'cold', 'track_caller', 'non_exhaustive', 'rustfmt::skip',
                          'clippy::anything'):
            for wrapped in (attribute, 'cfg_attr(feature = "extra", ' + attribute + ')'):
                with self.subTest(attribute=wrapped):
                    analysis = Analysis('a/build.rs', '#[' + wrapped + '] fn helper() {}', 'a')
                    function = analysis.unit.by_kind['function_item'][0]
                    self.assertFalse(analysis.unit.generated(function))
        analysis = Analysis('a/build.rs', '#[custom::generate] fn helper() {}', 'a')
        self.assertTrue(analysis.unit.generated(analysis.unit.by_kind['function_item'][0]))


class RustFencedDocsAndPathFreeModulesTests(unittest.TestCase):
    evaluate_value = RustCallbackReadTests.evaluate_value

    def test_commonmark_fence_lengths_characters_and_info_strings(self):
        from rust_parser import rust_doc_blocks

        code = '#[cfg(windows)]\nfn example() {}'
        for character in ('`', '~'):
            for length in (3, 4, 7):
                for indentation in ('', ' ', '   '):
                    for info in ('', 'rust', 'rust, no_run, edition2024'):
                        with self.subTest(character=character, length=length,
                                          indentation=indentation, info=info):
                            opening = indentation + character * length + info
                            closing = indentation + character * (length + 2) + ' \t'
                            documentation = opening + '\n' + code + '\n' + closing
                            self.assertEqual(list(rust_doc_blocks(documentation)), [code])
                            self.assertTrue(has_platform_cfg(
                                '#![doc = ' + json.dumps(documentation) + ']'))

    def test_short_mismatched_and_suffixed_fences_do_not_close_blocks(self):
        from rust_parser import rust_doc_blocks

        for opening, invalid in (('````rust', '```'), ('~~~~rust', '~~~'),
                                 ('```rust', '~~~'), ('~~~rust', '```'),
                                 ('```rust', '```text'), ('~~~rust', '~~~rust')):
            with self.subTest(opening=opening, invalid=invalid):
                code = 'fn first() {}\n' + invalid + '\n#[cfg(windows)]\nfn second() {}'
                documentation = opening + '\n' + code + '\n' + opening[0] * 8
                self.assertEqual(list(rust_doc_blocks(documentation)), [code])

    def test_deep_block_quotes_use_linear_memory(self):
        import tracemalloc
        from rust_parser import rust_doc_blocks

        depth = 5000
        documentation = '```rust\nfn first() {}\n' + '>' * depth + 'x\n```'
        tracemalloc.start()
        try:
            blocks = list(rust_doc_blocks(documentation))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(blocks, ['fn first() {}\n' + '>' * depth + 'x'])
        self.assertLess(peak, 2_000_000)

    def test_nonrust_long_and_tilde_fences_ignore_platform_examples(self):
        from rust_parser import rust_doc_blocks

        for fence in ('````', '~~~', '~~~~~'):
            documentation = fence + 'text\n#[cfg(windows)]\n' + fence + '\n' + (
                fence + 'rust\nfn example() {}\n' + fence)
            with self.subTest(fence=fence):
                self.assertEqual(list(rust_doc_blocks(documentation)), ['fn example() {}'])
                self.assertFalse(has_platform_cfg('#![doc = ' + json.dumps(documentation) + ']'))

    def test_invalid_openers_and_unclosed_rust_fences(self):
        from rust_parser import rust_doc_blocks

        for indent in ('    ', '\t'):
            with self.subTest(indent=indent):
                documentation = indent + '```rust\n' + indent + 'fn valid() {}\n' + indent + '```'
                self.assertEqual(list(rust_doc_blocks(documentation)), ['fn valid() {}'])
        documentation = '```rust`tag\nignored\n~~~rust\nfn valid() {}\n~~~'
        self.assertEqual(list(rust_doc_blocks(documentation)),
                         ['fn valid() {}', 'ignored\nfn valid() {}'])
        self.assertEqual(list(rust_doc_blocks('~~~~rust\n#[cfg(windows)]')),
                         ['#[cfg(windows)]'])

    def test_doc_comment_indentation_allows_deep_fences_to_close_nonrust_blocks(self):
        for marker in ('///', '//!', '*'):
            with self.subTest(marker=marker):
                lines = ('~~~text', '    ~~~', '```rust', '#[cfg(windows)]', '```', '~~~')
                documentation = '\n'.join(marker + ' ' + line for line in lines)
                if marker == '*':
                    documentation = '/**\n' + documentation + '\n*/'
                self.assertTrue(has_platform_cfg(documentation))

    def test_deeply_indented_fence_does_not_close_a_rust_block(self):
        from rust_parser import rust_doc_blocks

        for indent in ('    ', '        ', '\t', '  \t'):
            for marker in ('///', '//!'):
                with self.subTest(indent=indent, marker=marker):
                    lines = ('```rust', 'fn first() {}', indent + '```', '#[cfg(windows)]',
                             'fn second() {}', '```')
                    documentation = '\n'.join(marker + ' ' + line for line in lines)
                    self.assertTrue(has_platform_cfg(documentation))
        blocks = list(rust_doc_blocks('```rust\nfn first() {}\n        ```\n#[cfg(windows)]\n```'))
        self.assertIn('fn first() {}\n        ```\n#[cfg(windows)]', blocks)
        for indent in ('', ' ', '   '):
            with self.subTest(closer=indent):
                self.assertEqual(list(rust_doc_blocks('```rust\nfn first() {}\n' + indent + '```')),
                                 ['fn first() {}'])

    def test_self_and_mutually_including_docs_stay_within_a_read_budget(self):
        from rust_parser import rust_platform_cfg

        def fence(target):
            return '```rust\n#![doc = include_str!("' + target + '")]\nfn f() {}\n```\n'

        for files in ({'a/src/A.md': fence('A.md') + fence('A.md')},
                      {'a/src/A.md': fence('B.md') + fence('A.md'),
                       'a/src/B.md': fence('A.md') + fence('B.md')}):
            with self.subTest(files=sorted(files)):
                reads = []

                def read(target, files=files, reads=reads):
                    reads.append(target)
                    return files[target]

                problems = set()
                source = '#![doc = include_str!("A.md")]\nfn main() {}\n'
                self.assertFalse(rust_platform_cfg(source, 'a/src/lib.rs', read, problems))
                self.assertEqual(problems, set())
                self.assertEqual(sorted(reads), sorted(files))

    def test_spaced_inner_cfg_attribute_selects_platforms(self):
        from rust_parser import rust_platform_cfg

        for source in ('#! [cfg(unix)]\nfn main() {}\n', '#! /*comment*/ [cfg(unix)]\nfn main() {}\n',
                       '#! // comment\n[cfg(unix)]\nfn main() {}\n'):
            with self.subTest(source=source):
                problems = set()
                self.assertTrue(rust_platform_cfg(source, 'a/src/lib.rs', lambda target: '', problems)
                                or problems)

    def test_doc_reads_past_the_budget_select_every_platform(self):
        from rust_parser import MAX_DOC_READS, rust_platform_cfg

        reads = []

        def read(target):
            reads.append(target)
            return ''

        pieces = ', '.join('include_str!("d' + str(n) + '.md")' for n in range(MAX_DOC_READS + 8))
        problems = set()
        source = '#![doc = concat!(' + pieces + ')]\nfn main() {}\n'
        self.assertTrue(rust_platform_cfg(source, 'a/src/lib.rs', read, problems))
        self.assertIn('Rust documentation exceeded its analysis budget', problems)
        self.assertEqual(len(reads), MAX_DOC_READS)

    def test_doc_bytes_past_the_budget_select_every_platform(self):
        from unittest import mock

        import rust_parser

        reads = []

        def read(target):
            reads.append(target)
            return 'x' * len(source)

        problems = set()
        source = ('#![doc = concat!(include_str!("a.md"), include_str!("b.md"), '
                  'include_str!("c.md"))]\nfn main() {}\n')
        # A read and the concat! piece that keeps it are both charged.
        with mock.patch.object(rust_parser, 'MAX_DOC_BYTES', 2 * len(source.encode('utf-8')) + 4):
            self.assertTrue(rust_parser.rust_platform_cfg(
                source, 'a/src/lib.rs', read, problems))
        self.assertIn('Rust documentation exceeded its analysis budget', problems)
        self.assertEqual(reads, ['a/src/a.md', 'a/src/b.md'])

    def test_repeated_nonrust_docs_spend_the_shared_scan_budget(self):
        from unittest import mock

        import rust_parser

        reads = []
        documentation = '```text\n' + 'x' * 256 + '\n```\n'

        def read(target):
            reads.append(target)
            return documentation

        source = '#![doc = include_str!("a.md")]\n' * 3 + 'fn main() {}\n'
        limit = len(source.encode('utf-8')) + 2 * len(documentation.encode('utf-8')) + 10
        problems = set()
        with mock.patch.object(rust_parser, 'MAX_DOC_BYTES', limit):
            self.assertTrue(rust_parser.rust_platform_cfg(
                source, 'a/src/lib.rs', read, problems))
        self.assertIn('Rust documentation exceeded its analysis budget', problems)
        self.assertEqual(reads, ['a/src/a.md'])

    def test_doc_concat_stops_reading_after_utf8_bytes_exceed_the_budget(self):
        from unittest import mock

        import rust_parser

        reads = []
        source = ('#![doc = concat!(concat!(include_str!("a.md"), include_str!("b.md")), '
                  'include_str!("c.md"))]\nfn main() {}\n')

        def read(target):
            reads.append(target)
            return '\u00e9' * len(source)

        problems = set()
        with mock.patch.object(rust_parser, 'MAX_DOC_BYTES', len(source.encode('utf-8')) + 4):
            self.assertTrue(rust_parser.rust_platform_cfg(
                source, 'a/src/lib.rs', read, problems))
        self.assertIn('Rust documentation exceeded its analysis budget', problems)
        self.assertEqual(reads, ['a/src/a.md'])

    def test_doc_nested_concat_charges_cached_includes_before_retaining_pieces(self):
        from unittest import mock

        import rust_parser

        inner = 'concat!(include_str!("a.md"), include_str!("a.md"))'
        source = ('#![doc = concat!(' + ', '.join([inner] * 3) +
                  ', include_str!("b.md"))]\nfn main() {}\n')
        for byte_limit, string_limit in ((2000, 1024), (10000, 300)):
            with self.subTest(byte_limit=byte_limit, string_limit=string_limit):
                reads = []

                def read(target):
                    reads.append(target)
                    return '\u00e9' * 128

                problems = set()
                with mock.patch.object(rust_parser, 'MAX_DOC_BYTES', byte_limit), \
                        mock.patch.object(rust_parser, 'MAX_STRING_LENGTH', string_limit):
                    self.assertTrue(rust_parser.rust_platform_cfg(
                        source, 'a/src/lib.rs', read, problems))
                self.assertIn('Rust documentation exceeded its analysis budget', problems)
                self.assertEqual(reads, ['a/src/a.md'])

    def test_doc_scan_budget_counts_utf8_bytes(self):
        from unittest import mock

        import rust_parser

        source = '// ' + '\u00e9' * 100 + '\nfn main() {}\n'
        problems = set()
        with mock.patch.object(rust_parser, 'MAX_DOC_BYTES', len(source) + 4):
            self.assertTrue(rust_parser.rust_platform_cfg(source, uncertainties=problems))
        self.assertIn('Rust documentation exceeded its analysis budget', problems)

    def test_ambiguous_deep_fence_selects_every_platform(self):
        from rust_parser import rust_platform_cfg

        for lines in (('~~~text', 'Example.', '    ~~~', 'Prose "quoted.', '```rust',
                       '#[cfg(windows)]', 'fn f() {}', '```', '~~~'),
                      ('```rust', 'fn first() {}', '        ```', 'fn second() {}', '```')):
            with self.subTest(lines=lines):
                problems = set()
                source = '\n'.join('/// ' + line for line in lines) + '\nfn main() {}\n'
                self.assertTrue(rust_platform_cfg(source, uncertainties=problems))
                self.assertEqual(problems, {'A documentation code fence has an ambiguous closing fence'})


    def test_doc_snippets_past_the_byte_budget_select_every_platform(self):
        from unittest import mock

        import rust_parser

        problems = set()
        source = '/// ```rust\n/// fn example() {}\n/// ```\nfn main() {}\n'
        with mock.patch.object(rust_parser, 'MAX_DOC_BYTES', len(source) + 4):
            self.assertTrue(rust_parser.rust_platform_cfg(source, uncertainties=problems))
        self.assertIn('Rust documentation exceeded its analysis budget', problems)

    def test_doc_groups_parse_each_rust_fence_without_prose(self):
        for info in ('', 'rust', 'ignore', 'no_run', 'should_panic', 'compile_fail',
                     'edition2024', 'rust, no_run, edition2021'):
            for marker in ('///', '//!', '*'):
                with self.subTest(info=info, marker=marker):
                    lines = ('Prose contains an unmatched quote ".',
                             '```rust', 'let text = "unterminated', '```',
                             'More prose: cfg!(unix)', '```' + info,
                             '#[cfg(', 'windows', ')]', 'fn example() {}', '```')
                    documentation = '\n'.join(marker + ' ' + line for line in lines)
                    if marker == '*':
                        documentation = '/**\n' + documentation + '\n*/'
                    self.assertTrue(has_platform_cfg(documentation))

    def test_prose_and_nonrust_fences_are_not_platform_code(self):
        from rust_parser import rust_platform_cfg

        for documentation in (
                '```text\n#[cfg(windows)]\n```',
                '```python\ncfg!(unix)\n```',
                'Prose cfg!(windows)\n```rust\nfn example() {}\n```',
                '```text\n```rust\n#[cfg(windows)]\n```'):
            for form in ('line', 'block', 'attribute'):
                with self.subTest(documentation=documentation, form=form):
                    if form == 'line':
                        source = '\n'.join('/// ' + line for line in documentation.splitlines())
                    elif form == 'block':
                        source = '/**\n' + documentation + '\n*/'
                    else:
                        source = '#![doc = ' + json.dumps(documentation) + ']'
                    self.assertFalse(rust_platform_cfg(source))

    def test_unfenced_doc_groups_keep_platform_detection(self):
        for documentation in ('cfg!(windows)', '#[cfg(unix)]'):
            for source in ('/// ' + documentation, '//! ' + documentation,
                           '/** ' + documentation + ' */', '/*! ' + documentation + ' */',
                           '#![doc = ' + json.dumps(documentation) + ']'):
                with self.subTest(source=source):
                    self.assertTrue(has_platform_cfg(source))

    def test_doc_attributes_parse_separate_fences(self):
        documentation = ('An unmatched quote " in prose.\n```rust\nlet x = "open\n```\n'
                         '```ignore,edition2024\n#[cfg(windows)]\nfn example() {}\n```')
        for attribute in ('doc = DOC', 'cfg_attr(doc, doc = DOC)'):
            with self.subTest(attribute=attribute):
                self.assertTrue(has_platform_cfg(
                    '#![' + attribute.replace('DOC', json.dumps(documentation)) + ']'))

    def test_verified_standard_modules_do_not_trigger_path_read_fallback(self):
        for call in ('std::thread::yield_now()', 'std::thread::sleep(std::time::Duration::from_secs(1))',
                     'std::sync::atomic::fence(std::sync::atomic::Ordering::SeqCst)',
                     'core::hint::spin_loop()', 'std::time::Instant::now()',
                     'std::hash::DefaultHasher::new()', 'std::iter::empty::<u8>()',
                     'alloc::rc::Rc::new(1)', 'std::primitive::u32::count_ones(1)',
                     'std::f64::from_bits(0)', 'std::u32::from_str_radix("12", 10)'):
            with self.subTest(call=call):
                analysis, _ = self.evaluate_value(call)
                self.assertNotIn('An unknown function may read a path', analysis.uncertainties)
                self.assertFalse(analysis.reads)

    def test_unresolved_and_path_accessing_modules_keep_fallback(self):
        for call in ('std::io::unknown()', 'std::path::unknown()', 'std::env::current_dir()',
                     'std::process::unknown()', 'std::os::unknown()', 'std::net::unknown()',
                     'std::ffi::unknown()', 'custom::thread::yield_now()',
                     'std::fs::unknown()'):
            with self.subTest(call=call):
                analysis, _ = self.evaluate_value(call)
                self.assertIn('An unknown function may read a path', analysis.uncertainties)
        analysis, _ = self.evaluate_value('std::thread::yield_now()', declarations='mod std {}')
        self.assertIn('An unknown function may read a path', analysis.uncertainties)


class RustDocAndIncludeResolutionTests(unittest.TestCase):
    setUp = RunFromMemberReadTests.setUp
    workspace = RunFromMemberReadTests.workspace
    two_members = RunFromMemberReadTests.two_members

    def test_rustdoc_tags_and_unknown_tags_preserve_platform_detection(self):
        from rust_parser import rust_doc_blocks

        code = '#[cfg(windows)]\nfn example() {}'
        for tag in ('ignore-x86_64', 'ignore-', 'test_harness', 'standalone_crate',
                    'rust,unknown', 'custom', 'rust,ignore-windows,test_harness,edition2024'):
            with self.subTest(tag=tag):
                documentation = '```' + tag + '\n' + code + '\n```'
                self.assertEqual(list(rust_doc_blocks(documentation)), [code])
                self.assertTrue(has_platform_cfg('#![doc = ' + json.dumps(documentation) + ']'))
        for tag in ('text', 'sh', 'bash', 'toml', 'json', 'yaml', 'console', 'markdown',
                    'md', 'python', 'c', 'cpp', 'html', 'xml'):
            with self.subTest(tag=tag):
                self.assertEqual(list(rust_doc_blocks('```' + tag + '\n' + code + '\n```')), [])

    def test_doc_expressions_scan_resolved_fences(self):
        from rust_parser import rust_platform_cfg

        for info, expected in (('rust', True), ('text', False)):
            documentation = '```' + info + '\n#[cfg(windows)]\nfn example() {}\n```'
            for expression in (
                    'concat!(' + json.dumps(documentation[:5]) + ', '
                    + json.dumps(documentation[5:]) + ')',
                    'concat!("```' + info + '\\n", stringify!(#[cfg(windows)] fn example() {}), "\\n```")',
                    'include_str!(concat!("guide", ".md"))',
                    'concat!(include_str!("guide.md"), "\\n")'):
                for attribute in ('doc = EXPR', 'cfg_attr(doc, doc = EXPR)'):
                    with self.subTest(info=info, expression=expression, attribute=attribute):
                        problems = set()
                        reads = []

                        def read(path):
                            reads.append(path)
                            self.assertEqual(path, 'a/src/guide.md')
                            return documentation

                        source = '#![' + attribute.replace('EXPR', expression) + ']'
                        self.assertEqual(rust_platform_cfg(source, 'a/src/lib.rs', read, problems), expected)
                        self.assertFalse(problems)
                        if 'include_str!' in expression:
                            self.assertEqual(reads, ['a/src/guide.md'])

    def test_unresolved_doc_expressions_select_every_platform(self):
        for expression in ('unknown!()', 'DOC', 'concat!("prefix", unknown!())',
                           'include_str!("missing.md")'):
            with self.subTest(expression=expression):
                workspace, sources = self.two_members('a/src/lib.rs', '#![doc = ' + expression + ']')
                compiled = workspace.compiled_sources(sources)
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertTrue(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])
                self.assertIn('A Rust expression cannot be resolved', workspace.uncertainties)

    def test_included_documentation_uses_the_source_file_directory(self):
        for info, expected in (('rust', {'a'}), ('text', set())):
            with self.subTest(info=info):
                workspace, sources = self.two_members(
                    'a/src/lib.rs', '#![doc = include_str!("guide.md")]')
                Path('a/src/guide.md').write_text('```' + info + '\n#[cfg(windows)]\n```')
                compiled = workspace.compiled_sources(sources)
                self.assertEqual(workspace.platform_crates(sources, compiled), expected)
                self.assertFalse(workspace.uncertainties)

    def test_standard_text_macro_aliases_are_opaque_to_include_discovery(self):
        for name in ('stringify', 'line', 'column', 'file', 'module_path'):
            for wrapper in ('EXPR', 'assert_eq!(EXPR, "example")', '#[doc = EXPR] struct Item;'):
                for sources in (False, True):
                    with self.subTest(name=name, wrapper=wrapper, sources=sources):
                        inner = ('include' if sources else 'include_str') + '!("child.rs")'
                        text = 'use std::' + name + ' as text; ' + wrapper.replace('EXPR', 'text!(' + inner + ')')
                        problems = set()
                        self.assertEqual(list(include_paths('a/src/lib.rs', text, sources=sources,
                                                            directory='a', uncertainties=problems)), [])
                        self.assertFalse(problems)
        for declaration in ('use custom::stringify as text;', 'use std::concat as text;'):
            text = declaration + ' const X: &str = text!(include_str!("child.rs"));'
            self.assertEqual(list(include_paths('a/src/lib.rs', text)), ['a/src/child.rs'])

    def test_false_cfg_attr_branches_do_not_discover_includes(self):
        for predicate, expected in (('any()', []), ('not(all())', []),
                                    ('all(feature = "x", any())', []),
                                    ('not(any(all(), feature = "x"))', []),
                                    ('feature = "x"', ['a/src/child.rs']),
                                    ('all()', ['a/src/child.rs'])):
            for wrapper in ('cfg_attr(PRED, doc = INCLUDE)',
                            'cfg_attr(all(), cfg_attr(PRED, doc = INCLUDE))'):
                for sources in (False, True):
                    with self.subTest(predicate=predicate, wrapper=wrapper, sources=sources):
                        invocation = ('include' if sources else 'include_str') + '!("child.rs")'
                        text = '#![' + wrapper.replace('PRED', predicate).replace('INCLUDE', invocation) + ']'
                        problems = set()
                        self.assertEqual(list(include_paths('a/src/lib.rs', text, sources=sources,
                                                            uncertainties=problems)), expected)
                        self.assertFalse(problems)

    def test_shared_manifest_includes_defer_unknown_member_diagnostics(self):
        sources = {'a/src/lib.rs': 'include!("../../shared/body.rs");',
                   'shared/body.rs': 'include!(concat!(env!("CARGO_MANIFEST_DIR"), "/src/leaf.rs"));',
                   'a/src/leaf.rs': 'fn example() {}'}
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')])})
        compiled = workspace.compiled_sources(sources)
        self.assertEqual(compiled['compilers']['shared/body.rs'], {'a'})
        self.assertEqual(compiled['compilers']['a/src/leaf.rs'], {'a'})
        self.assertIn(('a/src/leaf.rs', True), workspace.member_edges[(('shared/body.rs', True), 'a')])
        self.assertFalse(workspace.uncertainties)
        sources['shared/orphan.rs'] = sources['shared/body.rs']
        Path('shared/orphan.rs').write_text(sources['shared/orphan.rs'])
        compiled = workspace.compiled_sources(sources)
        self.assertFalse(compiled['compilers']['shared/orphan.rs'])
        self.assertFalse(workspace.uncertainties)

    def test_non_pull_request_events_keep_their_reason_without_a_parser(self):
        import select_platforms

        for event in ('push', 'workflow_dispatch', 'schedule', 'merge_group'):
            with self.subTest(event=event), \
                    patch('select_platforms.IMPORT_ERROR', 'unavailable'), \
                    patch('select_platforms.Repository', side_effect=AssertionError('unexpected repository access')), \
                    patch('builtins.print') as warning:
                result = select_platforms.decide(event, (), '', (), ('unknown',), select_tests=True)
                self.assertTrue(result['platform'])
                self.assertEqual(result['tests'], 'all')
                self.assertEqual(result['reason'], 'event ' + event)
                self.assertEqual(result['tests_reason'], 'event ' + event)
                self.assertIsNone(result['selected'])
                warning.assert_not_called()


class RustSelectionReachabilityTests(unittest.TestCase):
    setUp = RunFromMemberReadTests.setUp
    workspace = RunFromMemberReadTests.workspace
    two_members = RunFromMemberReadTests.two_members

    def test_namespaced_macro_export_attribute_can_generate_items(self):
        from rust_parser import unit

        for attribute in ('macro_export::decorate',
                          'cfg_attr(all(), macro_export::decorate)',
                          'cfg_attr(feature = "x", macro_export::decorate)'):
            with self.subTest(attribute=attribute):
                text = '#[' + attribute + '] macro_rules! fixture { () => { "" }; }'
                parsed = unit(text)
                self.assertTrue(parsed.generated(parsed.by_kind['macro_definition'][0]))
                workspace, sources = self.two_members('a/src/lib.rs', text)
                workspace.undeclared_reads(sources)
                self.assertTrue(workspace.uncertainties)

    def test_unqualified_macro_export_attributes_remain_builtin(self):
        from rust_parser import unit

        for attribute in ('macro_export', 'macro_export(local_inner_macros)',
                          'cfg_attr(all(), macro_export)',
                          'cfg_attr(any(), macro_export::decorate)'):
            with self.subTest(attribute=attribute):
                parsed = unit('#[' + attribute + '] macro_rules! fixture { () => { "" }; }')
                self.assertFalse(parsed.generated(parsed.by_kind['macro_definition'][0]))

    def test_binary_calls_to_library_macros_report_undeclared_reads(self):
        for caller in ('use a::fixture; fixture!();',
                       'use a::fixture as load; load!();',
                       'a::fixture!();', '::a::fixture!();',
                       '#[macro_use] extern crate a; fixture!();',
                       'fixture!();'):
            with self.subTest(caller=caller):
                sources = {
                    'a/src/lib.rs': '#[macro_export] macro_rules! fixture { () => { '
                                    'include_str!("../../b/data/x.txt") }; }',
                    'a/src/main.rs': caller,
                    'b/src/lib.rs': '',
                    'b/data/x.txt': 'fixture',
                }
                workspace = self.workspace(sources, {
                    'a': ('a', [('lib', 'a/src/lib.rs'), ('bin', 'a/src/main.rs')]),
                    'b': ('b', [('lib', 'b/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                self.assertIn(('a/src/lib.rs', 'b/data/x.txt', 'a'),
                              workspace.undeclared_reads(sources, compiled))

    def test_library_macro_calls_use_the_metadata_crate_name(self):
        sources = {
            'a/src/lib.rs': '#[macro_export] macro_rules! fixture { () => { '
                            'include_str!("../../b/data/x.txt") }; }',
            'a/src/main.rs': 'use custom_lib::fixture; fixture!();',
            'b/src/lib.rs': '',
            'b/data/x.txt': 'fixture',
        }
        self.workspace(sources, {})
        workspace = Workspace(self.root, {
            'workspace_members': ['a', 'b'],
            'packages': [
                {'name': member, 'id': member,
                 'manifest_path': str(self.root / member / 'Cargo.toml'),
                 'dependencies': [],
                 'targets': [{'name': name, 'kind': [kind],
                              'src_path': str(self.root / member / 'src' / filename)}
                             for name, kind, filename in targets]}
                for member, targets in (
                    ('a', [('custom_lib', 'lib', 'lib.rs'), ('app', 'bin', 'main.rs')]),
                    ('b', [('b', 'lib', 'lib.rs')]))]})
        compiled = workspace.compiled_sources(sources)
        self.assertIn(('a/src/lib.rs', 'b/data/x.txt', 'a'),
                      workspace.undeclared_reads(sources, compiled))

    def test_macro_invocation_indexes_are_reused_and_invalidated(self):
        sources = {
            'a/src/lib.rs': 'mod defs; mod shared; mod lib_call;',
            'a/src/main.rs': 'mod defs; mod shared; mod bin_call;',
            'a/src/defs.rs': '#[macro_export] macro_rules! fixture { () => { "" }; }',
            'a/src/shared.rs': '',
            'a/src/lib_call.rs': 'crate::fixture!();',
            'a/src/bin_call.rs': 'crate::fixture!();',
        }
        workspace = self.workspace(sources, {
            'a': ('a', [('lib', 'a/src/lib.rs'), ('bin', 'a/src/main.rs')])})
        workspace.compiled_sources(sources)
        self.assertIs(workspace.macro_invocation_paths('a/src/lib_call.rs', 'a'),
                      workspace.invocation_paths['a', 'a/src/lib.rs'])
        merged = workspace.macro_invocation_paths('a/src/defs.rs', 'a')
        self.assertEqual(merged['fixture'], {'a/src/lib_call.rs', 'a/src/bin_call.rs'})
        self.assertIs(workspace.macro_invocation_paths('a/src/defs.rs', 'a'), merged)
        self.assertIs(workspace.macro_invocation_paths('a/src/shared.rs', 'a'), merged)
        self.assertIs(workspace.macro_invocation_paths('a/src/lib.rs', 'a'),
                      workspace.invocation_paths['a', 'a/src/lib.rs'])
        sources['a/src/bin_call.rs'] = 'other!();'
        with patch('select_platforms.read_source', side_effect=sources.__getitem__):
            workspace.compiled_sources(sources)
        refreshed = workspace.macro_invocation_paths('a/src/defs.rs', 'a')
        self.assertEqual(refreshed['fixture'], {'a/src/lib_call.rs'})
        self.assertIsNot(refreshed, merged)
        sources['a/src/main.rs'] = 'mod bin_call;'
        with patch('select_platforms.read_source', side_effect=sources.__getitem__):
            workspace.compiled_sources(sources)
        self.assertIs(workspace.macro_invocation_paths('a/src/defs.rs', 'a'),
                      workspace.invocation_paths['a', 'a/src/lib.rs'])

    def test_macro_export_is_not_a_generating_attribute(self):
        from rust_parser import unit

        for prefix, body, suffix, generated, uncertain in (
                ('#[macro_export]', '""', '', False, False),
                ('#[macro_export] #[decorate]', '""', '', True, True),
                ('#[macro_export]', 'unknown!()', 'fixture!();', False, True)):
            with self.subTest(prefix=prefix, body=body):
                text = prefix + ' macro_rules! fixture { () => { ' + body + ' }; } ' + suffix
                parsed = unit(text)
                self.assertEqual(parsed.generated(parsed.by_kind['macro_definition'][0]), generated)
                workspace, sources = self.two_members('a/src/lib.rs', text)
                workspace.undeclared_reads(sources)
                self.assertEqual(bool(workspace.uncertainties), uncertain)

    def test_false_cfg_attr_branches_are_not_generating_attributes(self):
        from rust_parser import unit

        for predicate, expected in (('any()', False), ('not(all())', False),
                                    ('all(feature = "x", any())', False),
                                    ('all()', True), ('feature = "x"', True)):
            for attribute in ('cfg_attr(PRED, decorate)',
                              'cfg_attr(all(), cfg_attr(PRED, decorate))'):
                with self.subTest(predicate=predicate, attribute=attribute):
                    text = '#[' + attribute.replace('PRED', predicate) + '] struct Item;'
                    parsed = unit(text)
                    self.assertEqual(parsed.generated(parsed.by_kind['struct_item'][0]), expected)
                    workspace, sources = self.two_members('a/src/lib.rs', text)
                    workspace.undeclared_reads(sources)
                    self.assertEqual(bool(workspace.uncertainties), expected)

    def test_library_and_binary_macro_include_sites_are_separate(self):
        for name in ('include', 'include_str', 'include_bytes'):
            for shared in (False, True):
                with self.subTest(name=name, shared=shared):
                    definition = '#[macro_export] macro_rules! fixture { () => { ' + name + '!("leaf.inc") }; }'
                    sources = {
                        'a/src/lib.rs': '#[path = "defs.rs"] mod defs; mod lib_call;',
                        'a/src/main.rs': ('#[path = "defs.rs"] mod defs;' if shared else
                                          '#[path = "bin_defs.rs"] mod defs;') + ' mod bin_call;',
                        'a/src/defs.rs': definition,
                        'a/src/bin_defs.rs': '#[macro_export] macro_rules! fixture { () => { "" }; }',
                        'a/src/lib_call/mod.rs': 'crate::fixture!();',
                        'a/src/bin_call/mod.rs': 'crate::fixture!();',
                        'a/src/lib_call/leaf.inc': '',
                        'a/src/bin_call/leaf.inc': '',
                    }
                    workspace = self.workspace(sources, {
                        'a': ('a', [('lib', 'a/src/lib.rs'), ('bin', 'a/src/main.rs')])})
                    compiled = workspace.compiled_sources(sources)
                    workspace.undeclared_reads(sources, compiled)
                    if name == 'include':
                        self.assertEqual('a' in compiled['compilers'].get('a/src/lib_call/leaf.inc', ()), True)
                        self.assertEqual('a' in compiled['compilers'].get('a/src/bin_call/leaf.inc', ()), shared)
                    else:
                        reads = workspace.resolved_reads['a/src/defs.rs', 'a']
                        self.assertIn('a/src/lib_call/leaf.inc', reads)
                        self.assertEqual('a/src/bin_call/leaf.inc' in reads, shared)

    def test_inner_platform_attributes_and_docs_precede_disabled_items(self):
        for inner in ('#![cfg_attr(windows, windows_subsystem = "windows")]\n',
                      '#![doc = "```rust\\n#[cfg(windows)]\\n```"]\n',
                      '//! ```rust\n//! #[cfg(windows)]\n//! ```\n',
                      '/*! ```rust\n#[cfg(windows)]\n``` */\n'):
            for wrapper, expected in (('BODY', True), ('mod visible { BODY }', True),
                                      ('#[cfg(any())] mod hidden { BODY }', False)):
                with self.subTest(inner=inner, wrapper=wrapper):
                    source = wrapper.replace('BODY', inner + '#[cfg(any())] struct Hidden;')
                    self.assertEqual(has_platform_cfg(source), expected)

    def test_crate_qualified_exported_macro_include_sites(self):
        for name in ('include', 'include_str', 'include_bytes'):
            for qualifier in ('crate', '$crate', 'external', 'self'):
                for same_file in (False, True):
                    with self.subTest(name=name, qualifier=qualifier, same_file=same_file):
                        definition = ('#[macro_export] macro_rules! fixture { () => { '
                                      + name + '!("leaf.rs") }; }')
                        sources = {'a/src/lib.rs': definition + ' mod caller;',
                                   'a/src/caller/mod.rs': qualifier + '::fixture!();',
                                   'a/src/caller/leaf.rs': 'fn caller() {}',
                                   'a/src/leaf.rs': 'fn root() {}'}
                        if same_file:
                            sources['a/src/lib.rs'] = definition + ' ' + qualifier + '::fixture!();'
                            sources['a/src/caller/mod.rs'] = ''
                        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')])})
                        compiled = workspace.compiled_sources(sources)
                        workspace.undeclared_reads(sources, compiled)
                        target = 'a/src/leaf.rs' if same_file else 'a/src/caller/leaf.rs'
                        expected = qualifier in ('crate', '$crate')
                        if name == 'include':
                            self.assertEqual('a' in compiled['compilers'][target], expected)
                        else:
                            self.assertEqual(target in workspace.resolved_reads['a/src/lib.rs', 'a'],
                                             expected)

    def test_shared_macro_include_sites_use_compilation_members(self):
        for name in ('include', 'include_str', 'include_bytes'):
            for definition_path in ('shared/defs.rs', 'b/src/defs.rs'):
                with self.subTest(name=name, definition_path=definition_path):
                    sources = {
                        'a/src/lib.rs': '#[macro_use] #[path = "../../' + definition_path
                                        + '"] mod defs; mod caller;',
                        definition_path: 'macro_rules! fixture { () => { ' + name
                                         + '!("leaf.rs") }; }',
                        'a/src/caller/mod.rs': 'fixture!();',
                        'a/src/caller/leaf.rs': 'fn caller() {}',
                        'b/src/lib.rs': 'mod caller;',
                        'b/src/caller/mod.rs': 'fixture!();',
                        'b/src/caller/leaf.rs': 'fn unrelated() {}',
                    }
                    workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')]),
                                                         'b': ('b', [('lib', 'b/src/lib.rs')])})
                    compiled = workspace.compiled_sources(sources)
                    workspace.undeclared_reads(sources, compiled)
                    target = 'a/src/caller/leaf.rs'
                    if name == 'include':
                        self.assertEqual(compiled['compilers'][target], {'a'})
                        self.assertNotIn('a', compiled['compilers']['b/src/caller/leaf.rs'])
                    else:
                        reads = workspace.resolved_reads[definition_path, 'a']
                        self.assertIn(target, reads)
                        self.assertNotIn('b/src/caller/leaf.rs', reads)

    def test_macro_use_extern_imports_are_visible_before_the_declaration(self):
        from rust_parser import macro_calls, unit

        for declaration in ('#[macro_use] extern crate external;',
                            '#[cfg_attr(feature = "x", macro_use)] extern crate external;'):
            for name in ('include', 'include_str', 'include_bytes'):
                with self.subTest(declaration=declaration, name=name):
                    text = name + '!("leaf.rs"); ' + declaration
                    self.assertEqual(list(include_paths('a/src/lib.rs', text,
                                                        sources=name == 'include')), [])
            text = ('macro_rules! fixture { () => { "local" }; } fixture!(); ' + declaration)
            parsed = unit(text)
            invocation = next(call for call, _ in macro_calls(parsed) if call.value == 'fixture')
            self.assertIsNone(parsed.macro_definition_at(invocation))

    def test_complementary_include_cycle_selects_every_platform_and_test(self):
        sources = {'a/src/lib.rs': 'use std::include as load; mod left; mod right;',
                   'a/src/left.rs': '#[cfg(windows)] crate::load!("right.rs");',
                   'a/src/right.rs': '#[cfg(not(windows))] crate::load!("left.rs");'}
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')])})
        original = workspace.module_graph
        passes = []

        def bounded_graph(*args, **kwargs):
            passes.append(None)
            self.assertLess(len(passes), 140, 'compilation graph did not terminate')
            return original(*args, **kwargs)

        with patch.object(workspace, 'module_graph', side_effect=bounded_graph):
            compiled = workspace.compiled_sources(sources)
        self.assertIn('The compilation graph did not converge', workspace.uncertainties)
        repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
        self.assertTrue(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])
        self.assertEqual(choose_tests(['a/src/lib.rs'], (), (), workspace)[0], 'all')

    def test_macro_include_sites_require_the_definition_binding(self):
        definition = 'macro_rules! fixture { () => { include_str!("first.txt") }; }'
        for suffix, expected in (
                ('fixture!();', ['a/src/first.txt']),
                ('mod other { fixture!(); }', ['a/src/first.txt']),
                ('macro_rules! fixture { () => { "" }; } fixture!();', []),
                ('#[cfg(feature = "x")] macro_rules! fixture { () => { "" }; } fixture!();', []),
                ('mod other { use external::*; fixture!(); }', []),
                ('fixture!(); #[macro_use] mod other { macro_rules! fixture { () => { "" }; } }',
                 ['a/src/first.txt']),
                ('#[cfg_attr(feature = "x", macro_use)] mod other { '
                 'macro_rules! fixture { () => { "" }; } } fixture!();', []),
                ('#[macro_use] mod other { macro_rules! fixture { () => { "" }; } } fixture!();', [])):
            with self.subTest(suffix=suffix):
                problems = set()
                self.assertEqual(list(include_paths(
                    'a/src/lib.rs', definition + suffix, uncertainties=problems,
                    invocation_paths={'fixture': {'a/src/lib.rs'}})), expected)
                self.assertTrue(problems)

    def test_same_named_macros_in_different_crates_do_not_share_reads(self):
        sources = {
            'a/src/lib.rs': 'macro_rules! fixture { () => { include_str!("first.txt") }; } fixture!();',
            'b/src/lib.rs': 'macro_rules! fixture { () => { include_str!("second.txt") }; } fixture!();'}
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')]),
                                             'b': ('b', [('lib', 'b/src/lib.rs')])})
        compiled = workspace.compiled_sources(sources)
        workspace.undeclared_reads(sources, compiled)
        self.assertNotIn('b/src/first.txt', workspace.resolved_reads['a/src/lib.rs', 'a'])
        self.assertNotIn('a/src/second.txt', workspace.resolved_reads['b/src/lib.rs', 'b'])

    def test_disabled_items_do_not_read_documentation(self):
        from rust_parser import rust_platform_cfg

        for source in ('#[cfg(any())] #[doc = include_str!("missing.md")] struct Item;',
                       '#[cfg(any())] mod hidden { #![doc = include_str!("missing.md")] }'):
            problems = set()
            with patch('builtins.open', side_effect=AssertionError('unexpected documentation read')):
                self.assertFalse(rust_platform_cfg(source, 'a/src/lib.rs',
                                                  lambda path: self.fail(path), problems))
            self.assertFalse(problems)

    def test_disabled_items_do_not_scan_macro_bodies_or_doc_comments(self):
        for source in (
                '#[cfg(any())] macro_rules! hidden { () => { #[cfg(windows)] fn f() {} }; }',
                '#[cfg(any())] mod hidden { //! ```rust\n//! #[cfg(windows)]\n//! ```\n}'):
            with self.subTest(source=source):
                self.assertFalse(has_platform_cfg(source))

    def test_macro_include_without_invocations_has_no_confirmed_destination(self):
        for name in ('include', 'include_str', 'include_bytes'):
            with self.subTest(name=name):
                problems = set()
                text = 'macro_rules! fixture { () => { ' + name + '!("leaf.rs") }; }'
                self.assertEqual(list(include_paths(
                    'a/src/defs.rs', text, sources=name == 'include',
                    directory='a', uncertainties=problems)), [])
                self.assertIn('An include in a macro definition has an unresolved expansion context', problems)
                sources = {'a/src/lib.rs': 'mod defs;', 'a/src/defs.rs': text,
                           'a/src/leaf.rs': 'fn definition_relative() {}'}
                workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                workspace.undeclared_reads(sources, compiled)
                self.assertFalse(compiled['compilers']['a/src/leaf.rs'])
                self.assertNotIn('a/src/leaf.rs', workspace.resolved_reads['a/src/defs.rs', 'a'])

    def test_macro_include_uses_each_invocation_file(self):
        for name in ('include', 'include_str', 'include_bytes'):
            with self.subTest(name=name):
                sources = {
                    'a/src/lib.rs': '#[macro_use] mod defs; mod first; mod second;',
                    'a/src/defs.rs': 'macro_rules! fixture { () => { ' + name + '!("leaf.rs") }; }',
                    'a/src/first/mod.rs': 'fixture!();',
                    'a/src/second/mod.rs': 'fixture!();',
                    'a/src/first/leaf.rs': 'fn first() {}',
                    'a/src/second/leaf.rs': 'fn second() {}',
                    'a/src/leaf.rs': 'fn definition_relative() {}',
                }
                workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                workspace.undeclared_reads(sources, compiled)
                expected = {'a/src/first/leaf.rs', 'a/src/second/leaf.rs'}
                if name == 'include':
                    self.assertTrue(all(compiled['compilers'][path] == {'a'} for path in expected))
                else:
                    self.assertTrue(expected <= workspace.resolved_reads['a/src/defs.rs', 'a'])
                self.assertFalse(compiled['compilers']['a/src/leaf.rs'])
                self.assertNotIn('a/src/leaf.rs', workspace.resolved_reads['a/src/defs.rs', 'a'])

    def test_deeply_indented_doc_fences_strip_the_opening_indentation(self):
        from rust_parser import rust_doc_blocks

        code = '#[cfg(windows)]\nfn example() {}'
        for indent in ('    ', '        ', '\t'):
            for fence in ('```', '~~~'):
                with self.subTest(indent=indent, fence=fence):
                    documentation = ('A list item:\n' + indent + fence + 'rust\n'
                                     + '\n'.join(indent + line for line in code.splitlines())
                                     + '\n' + indent + fence)
                    self.assertEqual(list(rust_doc_blocks(documentation)), [code])
                    self.assertTrue(has_platform_cfg('#![doc = ' + json.dumps(documentation) + ']'))

    def test_unclassified_doc_fences_keep_the_whole_group_fallback(self):
        from rust_parser import rust_doc_blocks

        documentation = ('```text\nExample\n```\n> ```rust\n'
                         '#[cfg(windows)]\nfn example() {}\n> ```')
        blocks = list(rust_doc_blocks(documentation))
        self.assertTrue(any('#[cfg(windows)]' in block for block in blocks))
        self.assertTrue(all('```' not in block for block in blocks))
        self.assertTrue(has_platform_cfg('#![doc = ' + json.dumps(documentation) + ']'))

    def test_unreachable_rust_fixtures_do_not_add_uncertainty(self):
        for fixture in ('fn broken( {', 'mod missing;', 'include!(unknown!());',
                        '#![doc = unknown!()]'):
            with self.subTest(fixture=fixture):
                sources = {'a/src/lib.rs': 'fn ordinary() {}', 'a/fixtures/bad.rs': fixture}
                workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                self.assertFalse(compiled['compilers']['a/fixtures/bad.rs'])
                self.assertFalse(any(path == 'a/fixtures/bad.rs' for path, _, _ in compiled['contexts']))
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertFalse(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])
                self.assertFalse(workspace.uncertainties)

    def test_reachable_parse_failures_keep_platform_fallback(self):
        for declaration in ('#[path = "../fixtures/bad.rs"] mod bad;',
                            'include!("../fixtures/bad.rs");'):
            with self.subTest(declaration=declaration):
                sources = {'a/src/lib.rs': declaration, 'a/fixtures/bad.rs': 'fn broken( {'}
                workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                self.assertEqual(compiled['compilers']['a/fixtures/bad.rs'], {'a'})
                repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                self.assertTrue(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])
                self.assertTrue(workspace.uncertainties)

    def test_runtime_read_uncertainty_selects_every_platform_and_test(self):
        for body in ('value.unknown();', 'std::fs::read(value);',
                     'items.iter().for_each(callback);'):
            for reads_first in (False, True):
                with self.subTest(body=body, reads_first=reads_first):
                    workspace, sources = self.two_members(
                        'a/src/lib.rs', 'fn example(value: &str, items: Vec<String>, '
                        'callback: fn(&String)) { ' + body + ' }')
                    compiled = workspace.compiled_sources(sources)
                    if reads_first:
                        workspace.undeclared_reads(sources, compiled)
                    repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
                    self.assertTrue(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])
                    self.assertTrue(workspace.uncertainties)
                    self.assertEqual(choose_tests(['a/src/lib.rs'], (), (), workspace)[0], 'all')

    def test_macro_expansion_uncertainty_still_selects_platforms(self):
        workspace, sources = self.two_members('a/src/lib.rs', 'unknown!();')
        compiled = workspace.compiled_sources(sources)
        repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
        self.assertTrue(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])
        self.assertTrue(workspace.uncertainties)


class RustReviewRegressionTests(unittest.TestCase):
    setUp = RunFromMemberReadTests.setUp
    workspace = RunFromMemberReadTests.workspace

    def test_provably_false_cfg_disables_items_and_inner_containers(self):
        for predicate in ('not(all())', 'all(feature = "x", any())',
                          'any(not(all()), all(feature = "x", any()))'):
            for wrapper in ('#[cfg(PREDICATE)] mod hidden { BODY }',
                            '#![cfg(PREDICATE)] BODY',
                            'mod hidden { #![cfg(PREDICATE)] BODY }'):
                with self.subTest(predicate=predicate, wrapper=wrapper):
                    body = ('const TEXT: &str = include_str!("../../b/fixture.txt"); '
                            '#[doc = include_str!("missing.md")] struct Hidden; '
                            '#[cfg(windows)] fn platform() {}')
                    source = wrapper.replace('PREDICATE', predicate).replace('BODY', body)
                    self.assertEqual(list(include_paths('a/src/lib.rs', source, directory='a')), [])
                    analysis = Analysis('a/src/lib.rs', source, 'a', True, True).run()
                    self.assertFalse(analysis.resolved_reads)
                    self.assertFalse(analysis.uncertainties)
                    self.assertFalse(has_platform_cfg(source))
        self.assertTrue(has_platform_cfg(
            '#[cfg(all(feature = "x", all()))] mod visible { #[cfg(windows)] fn f() {} }'))

    def test_manifest_relative_documentation_uses_each_compiling_member(self):
        for directory in ('a', ''):
            for documentation, expected in (('A portable library.', False),
                                             ('```rust\n#[cfg(windows)] fn f() {}\n```', True)):
                with self.subTest(directory=directory, documentation=documentation):
                    source = ('#![doc = include_str!(concat!(env!("CARGO_MANIFEST_DIR"), '
                              '"/README.md"))] pub fn f() {}')
                    root = directory + '/src/lib.rs' if directory else 'src/lib.rs'
                    readme = directory + '/README.md' if directory else 'README.md'
                    sources = {root: source, readme: documentation}
                    workspace = self.workspace(sources, {'a': (directory, [('lib', root)])})
                    compiled = workspace.compiled_sources(sources)
                    workspace.undeclared_reads(sources, compiled)
                    self.assertEqual(workspace.platform_crates(sources, compiled),
                                     {'a'} if expected else set())
                    self.assertFalse(workspace.uncertainties)
                    self.assertIn(readme, workspace.resolved_reads[root, 'a'])

    def test_shared_documentation_keeps_member_platform_results_separate(self):
        sources = {
            'a/src/lib.rs': '#[path = "../../shared.rs"] mod shared;',
            'b/src/lib.rs': '#[path = "../../shared.rs"] mod shared;',
            'shared.rs': '#![doc = include_str!(concat!(env!("CARGO_MANIFEST_DIR"), "/README.md"))]',
            'a/README.md': 'A portable library.',
            'b/README.md': '```rust\n#[cfg(windows)] fn f() {}\n```',
        }
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')]),
                                             'b': ('b', [('lib', 'b/src/lib.rs')])})
        compiled = workspace.compiled_sources(sources)
        self.assertEqual(compiled['compilers']['shared.rs'], {'a', 'b'})
        self.assertEqual(workspace.platform_crates(sources, compiled), {'b'})
        self.assertFalse(workspace.uncertainties)

    def test_selected_macro_arm_reports_literal_cross_crate_include(self):
        for matcher, argument in (('()', ''), ('(data)', 'data'), ('((data))', '(data)')):
            with self.subTest(matcher=matcher):
                sources = {
                    'a/src/lib.rs': ('macro_rules! fixture { ' + matcher
                                     + ' => { include_str!("../../b/fixture.txt") }; '
                                     '(other) => { "" }; } fixture!(' + argument + ');'),
                    'b/src/lib.rs': '',
                    'b/fixture.txt': 'fixture',
                }
                workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')]),
                                                     'b': ('b', [('lib', 'b/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                self.assertIn(('a/src/lib.rs', 'b/fixture.txt', 'a'),
                              workspace.undeclared_reads(sources, compiled))

        for name in ('include', 'include_str', 'include_bytes'):
            for prefix, argument, expected in (
                    ('(other) => { "" };', '', ['b/fixture.txt']),
                    ('() => { "" };', '', []),
                    ('($value:expr) => { "" };', 'data', []),
                    ('($($value:tt)*) => { "" };', '', []),
                    ('([data]) => { "" };', '(data)', ['b/fixture.txt'])):
                with self.subTest(name=name, prefix=prefix, argument=argument):
                    source = ('macro_rules! fixture { ' + prefix + ' (' + argument
                              + ') => { ' + name + '!("../../b/fixture.txt") }; } fixture!('
                              + argument + ');')
                    problems = set()
                    self.assertEqual(list(include_paths('a/src/lib.rs', source, directory='a',
                                                        sources=name == 'include', uncertainties=problems)),
                                     expected)
                    self.assertTrue(problems)

    def test_qualified_export_call_survives_unrelated_same_name_macro(self):
        for caller in ('a::fixture!();', '::a::fixture!();',
                       'use a::fixture as load; load!();'):
            with self.subTest(caller=caller):
                sources = {
                    'a/src/lib.rs': ('#[macro_export] macro_rules! fixture { () => { '
                                     'include_str!("../../b/fixture.txt") }; } mod other;'),
                    'a/src/other.rs': 'macro_rules! fixture { () => { "" }; }',
                    'a/src/main.rs': caller,
                    'b/src/lib.rs': '',
                    'b/fixture.txt': 'fixture',
                }
                workspace = self.workspace(sources, {
                    'a': ('a', [('lib', 'a/src/lib.rs'), ('bin', 'a/src/main.rs')]),
                    'b': ('b', [('lib', 'b/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                self.assertIn(('a/src/lib.rs', 'b/fixture.txt', 'a'),
                              workspace.undeclared_reads(sources, compiled))

    def test_qualified_export_call_does_not_invoke_private_same_name_macro(self):
        sources = {
            'a/src/lib.rs': ('#[macro_export] macro_rules! fixture { () => { '
                             'include_str!("../../b/fixture.txt") }; } mod other;'),
            'a/src/other.rs': ('macro_rules! fixture { () => { '
                               'include_str!("../../b/other.txt") }; }'),
            'a/src/main.rs': 'a::fixture!();',
            'b/src/lib.rs': '',
            'b/fixture.txt': 'fixture',
            'b/other.txt': 'other',
        }
        workspace = self.workspace(sources, {
            'a': ('a', [('lib', 'a/src/lib.rs'), ('bin', 'a/src/main.rs')]),
            'b': ('b', [('lib', 'b/src/lib.rs')])})
        compiled = workspace.compiled_sources(sources)
        self.assertEqual(workspace.undeclared_reads(sources, compiled),
                         [('a/src/lib.rs', 'b/fixture.txt', 'a')])

    def test_indented_doctest_is_scanned_beside_fenced_examples(self):
        for fence in ('```text\nordinary example\n```', '~~~rust\nfn example() {}\n~~~'):
            for indent in ('    ', '\t'):
                with self.subTest(fence=fence, indent=indent):
                    documentation = fence + '\n\n' + indent + '#[cfg(windows)]\n' + indent + 'fn f() {}'
                    self.assertTrue(has_platform_cfg('#![doc = ' + json.dumps(documentation) + ']'))

    def test_include_in_unmatched_macro_arm_stays_uncertain(self):
        for name in ('include', 'include_str', 'include_bytes'):
            with self.subTest(name=name):
                source = ('macro_rules! fixture { () => { "" }; (data) => { '
                          + name + '!(concat!("../../b/", "fixture.txt")) }; } fixture!();')
                problems = set()
                self.assertEqual(list(include_paths('a/src/lib.rs', source, directory='a',
                                                    sources=name == 'include', uncertainties=problems)), [])
                self.assertTrue(problems)

    def test_sibling_macro_definitions_do_not_share_confirmed_call_sites(self):
        sources = {
            'a/src/lib.rs': 'mod left; mod right;',
            'a/src/left.rs': 'macro_rules! fixture { () => { include_str!("../../b/first.txt") }; } mod child;',
            'a/src/right.rs': 'macro_rules! fixture { () => { include_str!("../../b/second.txt") }; }',
            'a/src/left/child.rs': 'fixture!();',
            'b/src/lib.rs': '',
            'b/first.txt': 'first',
            'b/second.txt': 'second',
        }
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')]),
                                             'b': ('b', [('lib', 'b/src/lib.rs')])})
        compiled = workspace.compiled_sources(sources)
        workspace.undeclared_reads(sources, compiled)
        self.assertNotIn('a/b/second.txt', workspace.resolved_reads['a/src/right.rs', 'a'])
        self.assertTrue(workspace.uncertainties)

    def test_foreign_path_source_uses_only_reachable_manifest_contexts(self):
        sources = {
            'a/src/lib.rs': '#[path = "../../b/src/shared.rs"] mod shared;',
            'a/src/leaf.rs': 'fn leaf() {}',
            'b/src/lib.rs': 'fn ordinary() {}',
            'b/src/shared.rs': 'include!(concat!(env!("CARGO_MANIFEST_DIR"), "/src/leaf.rs"));',
        }
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')]),
                                             'b': ('b', [('lib', 'b/src/lib.rs')])})
        compiled = workspace.compiled_sources(sources)
        self.assertIn('a', compiled['compilers']['b/src/shared.rs'])
        self.assertNotIn('b/src/leaf.rs', compiled['sources'])
        self.assertFalse(workspace.uncertainties)
        sources['b/src/lib.rs'] = 'mod shared;'
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')]),
                                             'b': ('b', [('lib', 'b/src/lib.rs')])})
        workspace.compiled_sources(sources)
        self.assertIn('A compiled source is unavailable for analysis', workspace.uncertainties)

    def test_disabled_generated_attributes_do_not_add_uncertainty(self):
        for attribute in ('derive(serde::Serialize)', 'custom::decorate'):
            with self.subTest(attribute=attribute):
                source = '#[cfg(any())] #[' + attribute + '] struct Hidden;'
                analysis = Analysis('a/src/lib.rs', source, 'a').run()
                self.assertFalse(analysis.uncertainties)
                active = Analysis('a/src/lib.rs', '#[' + attribute + '] struct Visible;', 'a').run()
                self.assertTrue(active.uncertainties)


class RustMacroScopeAndConversionTests(unittest.TestCase):
    setUp = RunFromMemberReadTests.setUp
    workspace = RunFromMemberReadTests.workspace

    def test_include_concat_does_not_create_a_working_directory_read(self):
        source = '#[test] fn f() { include_str!(concat!("..", "/..", "/b/fixture.txt")); }'
        analysis = Analysis('crates/a/src/lib.rs', source, 'crates/a', True, True).run()
        self.assertIn('crates/b/fixture.txt', analysis.resolved_reads)
        self.assertNotIn('b/fixture.txt', analysis.resolved_reads)

    def test_inner_cfg_disables_every_item_in_its_container(self):
        body = ('const FIRST: &str = include_str!("../../b/first.txt"); '
                'fn later() { include_str!("../../b/second.txt"); }')
        for source in ('#![cfg(any())] ' + body,
                       'mod disabled { #![cfg(any())] ' + body + ' }'):
            with self.subTest(source=source):
                self.assertEqual(list(include_paths('a/src/lib.rs', source, directory='a')), [])
                self.assertFalse(Analysis('a/src/lib.rs', source, 'a', True, True).run().resolved_reads)

    def test_path_conversions_preserve_branch_alternatives(self):
        for conversion in ('p.to_owned()', 'p.to_string()', 'p.into()', 'p.as_ref()',
                           'p.clone()', 'std::path::Path::new(p)',
                           'std::path::PathBuf::from(p)',
                           'std::path::Path::new(p).to_path_buf()'):
            with self.subTest(conversion=conversion):
                source = ('fn f(flag: bool) { let p = if flag { "../b/first.txt" } '
                          'else { "../c/second.txt" }; std::fs::read(' + conversion + '); }')
                analysis = Analysis('a/tests/read.rs', source, 'a', True, True).run()
                self.assertTrue({'b/first.txt', 'c/second.txt'} <= analysis.resolved_reads,
                                analysis.resolved_reads)

    def test_dependency_macro_uses_the_invoked_literal_arm(self):
        for argument, expected in (('', set()), ('data', {'c/fixture.txt'}),
                                   ('(data)', {'c/fixture.txt'}), ('other', set())):
            with self.subTest(argument=argument):
                sources = {
                    'a/src/lib.rs': ('#[macro_export] macro_rules! load { () => { "" }; '
                                     '(data) => { include_str!("../../c/fixture.txt") }; '
                                     '((data)) => { include_str!("../../c/fixture.txt") }; }'),
                    'b/src/lib.rs': 'a::load!(' + argument + ');',
                    'c/src/lib.rs': '', 'c/fixture.txt': '',
                }
                self.workspace(sources, {})
                packages = [
                    {'name': name, 'id': name,
                     'manifest_path': str(self.root / name / 'Cargo.toml'),
                     'dependencies': ([{'name': 'a'}] if name == 'b' else []),
                     'targets': [{'kind': ['lib'], 'name': name,
                                  'src_path': str(self.root / name / 'src/lib.rs')}]}
                    for name in ('a', 'b', 'c')]
                workspace = Workspace(self.root, {'packages': packages,
                                                   'workspace_members': ['a', 'b', 'c']})
                compiled = workspace.compiled_sources(sources)
                workspace.undeclared_reads(sources, compiled)
                self.assertEqual(set(workspace.dependency_macro_reads('b/src/lib.rs', 'b', sources)),
                                 expected)


class RustReviewReadResolutionTests(unittest.TestCase):
    setUp = RunFromMemberReadTests.setUp
    workspace = RunFromMemberReadTests.workspace

    def test_macro_use_is_a_builtin_attribute_for_parent_scope_expansion(self):
        from rust_parser import unit

        for attribute in ('macro_use', 'cfg_attr(all(), macro_use)'):
            parsed = unit('#[' + attribute + '] mod definitions;')
            self.assertFalse(parsed.generated(parsed.by_kind['mod_item'][0]))

    def test_dependency_glob_does_not_call_an_unrelated_private_macro(self):
        for definitions in (
                'mod hidden { macro_rules! load { () => { include_str!("../../b/data.txt") }; } }',
                'mod hidden;',
                'macro_rules! load { () => { include_str!("../../b/data.txt") }; }'):
            with self.subTest(definitions=definitions):
                sources = {
                    'a/src/lib.rs': 'use external::*; load!(); ' + definitions,
                    'a/src/hidden.rs': 'macro_rules! load { () => { include_str!("../../b/data.txt") }; }',
                    'b/src/lib.rs': '', 'b/data.txt': '',
                }
                workspace = self.workspace(sources, {
                    'a': ('a', [('lib', 'a/src/lib.rs')]),
                    'b': ('b', [('lib', 'b/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                self.assertTrue(workspace.uncertainties)
                self.assertFalse(any('b/data.txt' in reads for reads in workspace.resolved_reads.values()))

    def test_filesystem_branch_literals_require_each_destination(self):
        for expression in (
                'if flag { "../b/file.txt" } else { "../c/file.txt" }',
                'match flag { true => "../b/file.txt", false => "../c/file.txt" }'):
            with self.subTest(expression=expression):
                sources = {
                    'a/tests/read.rs': 'fn check(flag: bool) { std::fs::read(' + expression + ').unwrap(); }',
                    'b/src/lib.rs': '', 'b/file.txt': '',
                    'c/src/lib.rs': '', 'c/file.txt': '',
                }
                workspace = self.workspace(sources, {
                    'a': ('a', [('test', 'a/tests/read.rs')]),
                    'b': ('b', [('lib', 'b/src/lib.rs')]),
                    'c': ('c', [('lib', 'c/src/lib.rs')])}, reads={'a': ['b/file.txt']})
                compiled = workspace.compiled_sources(sources)
                self.assertIn(('a/tests/read.rs', 'c/file.txt', 'a'),
                              workspace.undeclared_reads(sources, compiled))
                self.assertTrue({'b/file.txt', 'c/file.txt'} <=
                                workspace.resolved_reads['a/tests/read.rs', 'a'])

    def test_documentation_change_selects_platform_sensitive_reader(self):
        sources = {
            'a/src/lib.rs': '#![doc = include_str!("../../docs/guide.md")]',
            'docs/guide.md': '```rust\n#[cfg(windows)] fn example() {}\n```',
        }
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')])},
                                   reads={'a': ['docs/guide.md']})
        compiled = workspace.compiled_sources(sources)
        self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
        repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
        self.assertTrue(platform_change(['docs/guide.md'], (), (), (), repo)[0])

    def test_filesystem_branch_literals_survive_a_local_binding(self):
        sources = {
            'a/tests/read.rs': 'fn check(flag: bool) { let path = if flag { "../b/file.txt" } '
                               'else { "../c/file.txt" }; std::fs::read(path).unwrap(); }',
            'b/src/lib.rs': '', 'b/file.txt': '', 'c/src/lib.rs': '', 'c/file.txt': '',
        }
        workspace = self.workspace(sources, {
            'a': ('a', [('test', 'a/tests/read.rs')]),
            'b': ('b', [('lib', 'b/src/lib.rs')]),
            'c': ('c', [('lib', 'c/src/lib.rs')])})
        compiled = workspace.compiled_sources(sources)
        workspace.undeclared_reads(sources, compiled)
        self.assertTrue({'b/file.txt', 'c/file.txt'} <= workspace.resolved_reads['a/tests/read.rs', 'a'])

    def test_parent_macro_visibility_depends_on_the_module_declaration_order(self):
        definition = 'macro_rules! load { () => { include_str!("../../b/data.txt") }; }'
        for root, visible in ((definition + ' mod caller;', True),
                              ('mod caller; ' + definition, False)):
            with self.subTest(visible=visible):
                sources = {'a/src/lib.rs': root, 'a/src/caller.rs': 'load!();',
                           'b/src/lib.rs': '', 'b/data.txt': ''}
                workspace = self.workspace(sources, {
                    'a': ('a', [('lib', 'a/src/lib.rs')]),
                    'b': ('b', [('lib', 'b/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                problems = workspace.undeclared_reads(sources, compiled)
                self.assertEqual(('a/src/lib.rs', 'b/data.txt', 'a') in problems, visible)

    def test_conditional_dependency_macro_does_not_resolve_a_read(self):
        sources = {
            'a/src/lib.rs': '#[cfg(feature = "alternate")] #[macro_export] macro_rules! fixture '
                            '{ () => { include_str!("../../c/file.txt") }; }',
            'b/src/lib.rs': 'a::fixture!();', 'c/src/lib.rs': '', 'c/file.txt': '',
        }
        self.workspace(sources, {})
        packages = [
            {'name': name, 'id': name, 'manifest_path': str(self.root / name / 'Cargo.toml'),
             'dependencies': ([{'name': 'a'}] if name == 'b' else []),
             'targets': [{'name': name, 'kind': ['lib'],
                          'src_path': str(self.root / name / 'src/lib.rs')}]}
            for name in ('a', 'b', 'c')]
        workspace = Workspace(self.root, {'packages': packages, 'workspace_members': ['a', 'b', 'c']})
        compiled = workspace.compiled_sources(sources)
        self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
        self.assertTrue(workspace.uncertainties)

    def test_dependency_macro_does_not_attribute_the_librarys_local_calls_to_its_caller(self):
        sources = {
            'a/src/lib.rs': '#[macro_export] macro_rules! fixture { () => { include_str!("data.txt") }; } '
                            'fixture!();',
            'a/src/data.txt': '', 'b/src/lib.rs': 'a::fixture!();', 'b/src/data.txt': '',
        }
        self.workspace(sources, {})
        packages = [
            {'name': name, 'id': name, 'manifest_path': str(self.root / name / 'Cargo.toml'),
             'dependencies': ([{'name': 'a'}] if name == 'b' else []),
             'targets': [{'name': name, 'kind': ['lib'],
                          'src_path': str(self.root / name / 'src/lib.rs')}]}
            for name in ('a', 'b')]
        workspace = Workspace(self.root, {'packages': packages, 'workspace_members': ['a', 'b']})
        compiled = workspace.compiled_sources(sources)
        self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
        self.assertEqual(workspace.resolved_reads['b/src/lib.rs', 'b'], {'b/src/data.txt'})

    def test_dependency_macro_reads_use_the_invocation_member_and_file(self):
        for qualifier, rename in (('a', None), ('renamed', 'renamed')):
            for argument, destination in (
                    ('"../../c/file.txt"', 'c/file.txt'),
                    ('concat!(env!("CARGO_MANIFEST_DIR"), "/../c/file.txt")', 'c/file.txt')):
                with self.subTest(qualifier=qualifier, argument=argument):
                    sources = {
                        'a/src/lib.rs': '#[macro_export] macro_rules! fixture { () => { include_str!('
                                        + argument + ') }; }',
                        'b/src/lib.rs': 'mod caller;',
                        'b/src/caller.rs': qualifier + '::fixture!();',
                        'c/src/lib.rs': '', 'c/file.txt': '',
                    }
                    self.workspace(sources, {})
                    packages = [
                        {'name': name, 'id': name,
                         'manifest_path': str(self.root / name / 'Cargo.toml'),
                         'dependencies': ([{'name': 'a', 'rename': rename}] if name == 'b' else []),
                         'targets': [{'name': name, 'kind': ['lib'],
                                      'src_path': str(self.root / name / 'src/lib.rs')}]}
                        for name in ('a', 'b', 'c')]
                    workspace = Workspace(self.root, {'packages': packages, 'workspace_members': ['a', 'b', 'c']})
                    compiled = workspace.compiled_sources(sources)
                    problems = workspace.undeclared_reads(sources, compiled)
                    self.assertTrue(any(read == destination and reader == 'b'
                                        for _, read, reader in problems), problems)
                    self.assertFalse(any(reader == 'a' for _, _, reader in problems), problems)


class RustPlatformReviewFixTests(unittest.TestCase):
    def test_explicit_rust_tag_overrides_other_fence_languages(self):
        from rust_parser import rust_doc_blocks

        for info in ('rust,sh', 'sh,rust', 'rust,text', 'text,rust'):
            with self.subTest(info=info):
                self.assertEqual(list(rust_doc_blocks('```' + info + '\n#[cfg(windows)]\n```')),
                                 ['#[cfg(windows)]'])
                self.assertTrue(has_platform_cfg(
                    '/// ```' + info + '\n/// #[cfg(windows)]\n/// fn f() {}\n/// ```'))

    def test_flat_macro_prefixes_report_operand_budget_uncertainty(self):
        from rust_parser import analyze

        source = 'const TEXT: &str = stringify!(' + '!' * 2000 + 'value);'
        problems = set()
        self.assertEqual(list(include_paths('a/src/lib.rs', source,
                                            uncertainties=problems)), [])
        self.assertTrue(problems)
        analysis = analyze('a/src/lib.rs', source, 'a', cwd_relative=True)
        self.assertTrue(analysis.uncertainties)
        self.assertFalse(analysis.resolved_reads)

    def test_nongenerating_attributes_require_builtin_resolution(self):
        from rust_parser import analyze

        for attribute in ('link(name = "m")', 'used', 'no_mangle',
                          'export_name = "entry"', 'link_name = "entry"',
                          'link_section = ".data"', 'automatically_derived',
                          'inline', 'doc = "description"', 'allow(dead_code)',
                          'unsafe(no_mangle)', 'unsafe(export_name = "entry")'):
            with self.subTest(attribute=attribute):
                source = '#[' + attribute + '] fn f() {}'
                analysis = analyze('a/src/lib.rs', source, 'a', cwd_relative=True)
                self.assertFalse(analysis.uncertainties)
                name = attribute.split('(')[0].split(' =')[0]
                if name != 'unsafe':
                    shadowed = analyze('a/src/lib.rs', 'use custom::' + name + '; ' + source,
                                       'a', cwd_relative=True)
                    self.assertIn('An attribute may generate items or read paths',
                                  shadowed.uncertainties)
        for declaration, attribute in (
                ('use custom::*;', 'inline'),
                ('mod attrs { pub use custom::inline; } use attrs::*;', 'inline'),
                ('', 'inline::decorate'), ('', 'doc::decorate'), ('', 'allow::decorate')):
            with self.subTest(declaration=declaration, attribute=attribute):
                analysis = analyze('a/src/lib.rs', declaration + '#[' + attribute + '] fn f() {}',
                                   'a', cwd_relative=True)
                self.assertIn('An attribute may generate items or read paths', analysis.uncertainties)

    def test_private_read_helpers_use_all_resolved_call_sites(self):
        from rust_parser import analyze

        helper = 'fn load(p: &str) { std::fs::read(p); } '
        for source in (helper + 'fn check() { load("../b/one"); load("../b/two"); }',
                       'fn check() { load("../b/one"); load("../b/two"); } ' + helper,
                       helper + 'fn middle(p: &str) { load(p); } '
                       'fn check() { middle("../b/one"); middle("../b/two"); }'):
            with self.subTest(source=source):
                analysis = analyze('a/src/lib.rs', source, 'a', cwd_relative=True)
                self.assertEqual(analysis.resolved_reads, {'b/one', 'b/two'})
                self.assertFalse(analysis.uncertainties)
        for prefix, caller in (('pub ', 'fn check() { load("../b/one"); }'),
                               ('pub(crate) ', 'fn check() { load("../b/one"); }'),
                               ('#[no_mangle] ', 'fn check() { load("../b/one"); }'),
                               ('#[unsafe(export_name = "entry")] ', 'fn check() { load("../b/one"); }'),
                               ('', 'fn check(p: &str) { load(p); }'),
                               ('', 'fn check() { unknown(load); }'),
                               ('', 'fn check() { load("../b/one"); } fn other(p: &str) { load(p); }'),
                               ('', 'fn check() { load("../b/one"); } fn other() { let f = load; }'),
                               ('', 'fn check() { load("../b/one"); } '
                                'struct Holder { load: fn(&str) } fn other() { let x = Holder { load }; }'),
                               ('', 'fn check() { load("../b/one"); } '
                                'fn other(p: &str) { other(p); load(p); }')):
            with self.subTest(prefix=prefix, caller=caller):
                analysis = analyze('a/src/lib.rs', prefix + helper + caller,
                                   'a', cwd_relative=True)
                self.assertTrue(analysis.uncertainties)


class SelectPlatformsInstallEventTests(unittest.TestCase):
    def test_parser_install_and_selector_use_a_temporary_virtual_environment(self):
        action = yaml.load((ACTION_DIR / 'action.yml').read_text(), Loader=yaml.BaseLoader)
        script = action['runs']['steps'][0]['run']
        self.assertIn('python3 -m venv --system-site-packages "$RUNNER_TEMP/select-platforms-venv"', script)
        self.assertIn('$pip_limit "$selector_python" -m pip install --timeout 30 --retries 2 '
                      '--only-binary=:all: --require-hashes', script)
        self.assertIn("pip_limit='timeout 120'", script)
        self.assertIn('"$selector_python" "$SCRIPT"', script)

    def test_virtual_environment_python_installs_and_runs_the_selector(self):
        import shutil

        action = yaml.load((ACTION_DIR / 'action.yml').read_text(), Loader=yaml.BaseLoader)
        script = action['runs']['steps'][0]['run']
        bash = shutil.which('bash')
        self.assertIsNotNone(bash)
        stub = '''
python3() {
  if [ "$1" = "-m" ] && [ "$2" = "venv" ] && [ "$3" = "--system-site-packages" ]; then
    printf '%s\\n' "VENV:$4"
    return 0
  fi
  printf '%s\\n' 'SYSTEM_PYTHON_USED'
  return 24
}
function /select-platforms-venv/bin/python {
  if [ "$1" = "-m" ] && [ "$2" = "pip" ]; then
    printf '%s\\n' 'ISOLATED_INSTALL'
    return "$INSTALL_STATUS"
  fi
  printf '%s\\n' 'ISOLATED_SELECTOR'
}
timeout() {
  printf '%s\\n' "LIMIT:$1"
  if [ "$TIMED_OUT" = 1 ]; then return 124; fi
  shift
  "$@"
}
'''
        for status, timed_out in (('0', '0'), ('23', '0'), ('0', '1')):
            with self.subTest(install_status=status, timed_out=timed_out):
                result = subprocess.run(
                    [bash, '--noprofile', '--norc', '-eo', 'pipefail', '-c', stub + script],
                    env={**os.environ, 'EVENT': 'pull_request', 'RUNNER_TEMP': '',
                         'INSTALL_STATUS': status, 'TIMED_OUT': timed_out},
                    capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('VENV:/select-platforms-venv', result.stdout)
                self.assertIn('LIMIT:120', result.stdout)
                self.assertEqual('ISOLATED_INSTALL' in result.stdout, timed_out == '0')
                if timed_out == '1':
                    status = '124'
                self.assertIn('ISOLATED_SELECTOR', result.stdout)
                self.assertNotIn('SYSTEM_PYTHON_USED', result.stdout)
                self.assertEqual('::warning::Parser installation failed' in result.stdout, status != '0')

    def test_parser_install_runs_only_for_pull_requests_and_keeps_failure_warning(self):
        import shutil

        action = yaml.load((ACTION_DIR / 'action.yml').read_text(), Loader=yaml.BaseLoader)
        script = action['runs']['steps'][0]['run']
        bash = shutil.which('bash')
        self.assertIsNotNone(bash)
        stub = '''
python3() {
  if [ "$1" = "-m" ]; then
    printf '%s\\n' 'INSTALL_ATTEMPT'
    return 23
  fi
  printf '%s\\n' 'SELECTOR_RAN'
}
'''
        for event in ('pull_request', 'push', 'workflow_dispatch', 'schedule', 'merge_group'):
            with self.subTest(event=event):
                result = subprocess.run(
                    [bash, '--noprofile', '--norc', '-eo', 'pipefail', '-c', stub + script],
                    env={**os.environ, 'EVENT': event}, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('SELECTOR_RAN', result.stdout)
                self.assertEqual('INSTALL_ATTEMPT' in result.stdout, event == 'pull_request')
                self.assertEqual('::warning::Parser installation failed' in result.stdout,
                                 event == 'pull_request')


class RustDiscardedIncludesAndConditionalDocsTests(unittest.TestCase):
    def test_discarded_include_arguments_are_not_resolved_reads(self):
        for wrapper in ('drop!(INCLUDE)', 'assert_eq!(drop!(INCLUDE), ())'):
            with self.subTest(wrapper=wrapper):
                source = ('macro_rules! drop { ($ignored:expr) => { () }; } '
                          'fn example() { ' + wrapper.replace(
                              'INCLUDE', 'include_str!("../b/data.txt")') + '; }')
                analysis = Analysis('a/build.rs', source, 'a').run()
                self.assertNotIn('b/data.txt', analysis.resolved_reads)

    def test_local_macros_discard_nested_include_arguments(self):
        for definition, invocation in (
                ('($ignored:expr) => { () };', 'drop!(INCLUDE)'),
                ('($($ignored:tt)*) => { () };', 'drop!(wrap!(INCLUDE))'),
                ('(keep) => { () }; ($ignored:expr) => { () };', 'drop!(INCLUDE)'),
                ('(INCLUDE) => { () }; ($used:expr) => { $used };', 'drop!(INCLUDE)')):
            for macro in ('include', 'include_str', 'include_bytes'):
                with self.subTest(definition=definition, macro=macro):
                    call = macro + '!("child.rs")'
                    source = ('macro_rules! drop { ' + definition.replace('INCLUDE', call)
                              + ' } fn example() { ' + invocation.replace('INCLUDE', call) + '; }')
                    problems = set()
                    self.assertEqual(list(include_paths('a/src/lib.rs', source,
                                                        sources=macro == 'include',
                                                        uncertainties=problems)), [])
                    self.assertFalse(problems)

    def test_blockquoted_rust_doctests_detect_platform_conditions(self):
        for quote in ('> ', '> > ', '>> ', '  > > '):
            for fence in ('```', '~~~'):
                with self.subTest(quote=quote, fence=fence):
                    documentation = '\n'.join(quote + line for line in (
                        fence + 'rust', '#[cfg(windows)]', 'fn example() {}', fence))
                    self.assertTrue(has_platform_cfg('#![doc = ' + json.dumps(documentation) + ']'))
                    text_documentation = documentation.replace(fence + 'rust', fence + 'text')
                    self.assertFalse(has_platform_cfg('#![doc = ' + json.dumps(text_documentation) + ']'))

    def test_conditional_doc_fragments_scan_separate_documents(self):
        for condition in ('feature = "guide"', 'doc'):
            for wrapper in ('cfg_attr(PRED, doc = DOC)',
                            'cfg_attr(all(), cfg_attr(PRED, doc = DOC))'):
                with self.subTest(condition=condition, wrapper=wrapper):
                    source = '\n'.join((
                        '#![' + wrapper.replace('PRED', condition).replace('DOC', '"```text"') + ']',
                        '#![' + wrapper.replace('PRED', 'not(' + condition + ')')
                        .replace('DOC', '"```rust"') + ']',
                        '#![doc = "#[cfg(windows)]\\nfn example() {}\\n```"]'))
                    self.assertTrue(has_platform_cfg(source))

        source = ('#![cfg_attr(feature = "guide", doc = "```text")]\n'
                  '#![cfg_attr(not(feature = "guide"), doc = "```text")]\n'
                  '#![doc = "#[cfg(windows)]\\nfn example() {}\\n```"]')
        self.assertFalse(has_platform_cfg(source))

    def test_conditional_doc_variant_budget_reports_uncertainty(self):
        from rust_parser import rust_platform_cfg

        source = '\n'.join('#![cfg_attr(feature = "guide' + str(index)
                           + '", doc = "Example")]' for index in range(6))
        problems = set()
        self.assertTrue(rust_platform_cfg(source, uncertainties=problems))
        self.assertIn('Rust documentation exceeded its analysis budget', problems)


class RustSelectorReviewRegressionTests(unittest.TestCase):
    setUp = RunFromMemberReadTests.setUp
    workspace = RunFromMemberReadTests.workspace

    def test_item_documentation_joins_attributes_and_comments_in_source_order(self):
        for fragments in (
                ('#[doc = "```rust"]', '#[doc = "#[cfg("]',
                 '#[doc = "windows)]"]', '#[doc = "fn example() {}"]', '#[doc = "```"]'),
                ('/// ```rust', '#[doc = "#[cfg("]', '/// windows)]',
                 '#[doc = "fn example() {}"]', '/// ```'),
                ('//! ```rust', '#![doc = "#[cfg("]', '//! windows)]',
                 '#![doc = "fn example() {}"]', '//! ```'),
                ('#[doc = "```rust"]', 'mod documented {', '//! #[cfg(',
                 '#![doc = "windows)]"]', '//! fn example() {}', '//! ```', '}'),
                ('#[cfg_attr(all(), doc = "```rust", doc = "#[cfg(",',
                 'doc = "windows)]", doc = "fn example() {}", doc = "```")]')):
            with self.subTest(fragments=fragments):
                self.assertTrue(has_platform_cfg('\n'.join((*fragments, 'fn documented() {}'))))
        self.assertFalse(has_platform_cfg(
            '#[doc = "```text"]\n#[doc = "#[cfg(windows)]"]\n#[doc = "```"]\nfn first() {}'))
        self.assertTrue(has_platform_cfg(
            '#[doc = "```text"] fn first() {}\n'
            '#[doc = "```rust\\n#[cfg(windows)]\\nfn example() {}\\n```"] fn second() {}'))

    def test_out_of_line_local_macro_does_not_invoke_library_export(self):
        for imports in ('', '#[macro_use] extern crate a;', 'use a::load;'):
            with self.subTest(imports=imports):
                sources = {
                    'a/src/lib.rs': '#[macro_export] macro_rules! load { () => { '
                                    'include_str!("../../b/data.txt") }; } '
                                    '#[macro_export] macro_rules! other { () => { "" }; }',
                    'a/tests/check.rs': imports + ' macro_rules! load { () => { "local" }; } mod child;',
                    'a/tests/child.rs': 'fn check() { load!(); }',
                    'b/src/lib.rs': '', 'b/data.txt': 'fixture',
                }
                workspace = self.workspace(sources, {
                    'a': ('a', [('lib', 'a/src/lib.rs'), ('test', 'a/tests/check.rs')]),
                    'b': ('b', [('lib', 'b/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                self.assertEqual(workspace.undeclared_reads(sources, compiled), [])
                self.assertNotIn('a/tests/child.rs', workspace.invocation_paths.get(
                    ('a', 'a/src/lib.rs'), {}).get('load', ()))
        for imports in ('', '#[macro_use(other)] extern crate a;'):
            with self.subTest(imports=imports):
                sources['a/tests/check.rs'] = imports + ' mod child;'
                workspace = self.workspace(sources, {
                    'a': ('a', [('lib', 'a/src/lib.rs'), ('test', 'a/tests/check.rs')]),
                    'b': ('b', [('lib', 'b/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                paths = workspace.invocation_paths['a', 'a/src/lib.rs']
                self.assertNotIn('a/tests/child.rs', paths.get('load', ()))
                self.assertIn('a/tests/child.rs', paths['uncertain', 'load'])
                self.assertTrue(workspace.uncertainties)
                self.assertIn(('a/src/lib.rs', 'b/data.txt', 'a'),
                              workspace.undeclared_reads(sources, compiled))
        for imports, child in (
                ('#[macro_use] extern crate a;', 'fn check() { load!(); }'),
                ('#[macro_use(load)] extern crate a;', 'fn check() { load!(); }'),
                ('', 'use a::load; fn check() { load!(); }'),
                ('', 'use a::load as chosen; fn check() { chosen!(); }')):
            with self.subTest(imports=imports, child=child):
                sources['a/tests/check.rs'] = imports + ' mod child;'
                sources['a/tests/child.rs'] = child
                workspace = self.workspace(sources, {
                    'a': ('a', [('lib', 'a/src/lib.rs'), ('test', 'a/tests/check.rs')]),
                    'b': ('b', [('lib', 'b/src/lib.rs')])})
                compiled = workspace.compiled_sources(sources)
                self.assertIn('a/tests/child.rs', workspace.invocation_paths[
                    'a', 'a/src/lib.rs']['load'])
                self.assertIn(('a/src/lib.rs', 'b/data.txt', 'a'),
                              workspace.undeclared_reads(sources, compiled))

    def test_private_helper_shared_context_indexes_have_linear_operation_count(self):
        from rust_parser import RustUnit

        pieces, spans, size = [], [], 0
        for index in range(24):
            prefix = 'mod child' + str(index) + ' { '
            body = 'fn helper' + str(index) + '() {} fn caller() { helper' + str(index) + '(); }'
            pieces.extend((prefix, body, ' }\n'))
            spans.append((size + len(prefix), size + len(prefix) + len(body),
                          'a/src/child' + str(index) + '.rs'))
            size += len(prefix) + len(body) + 3
        parsed = RustUnit(''.join(pieces))
        spans = tuple(spans)
        analyses = [Analysis(path, '', 'a', context=(parsed, low, high, spans))
                    for low, high, path in spans]
        visits = []

        class CountingNodes(list):
            def __iter__(self):
                for node in super().__iter__():
                    visits.append(node.id)
                    yield node

        parsed.nodes = CountingNodes(parsed.nodes)
        parsed.by_kind['call_expression'] = CountingNodes(parsed.by_kind['call_expression'])
        with patch.object(Analysis, 'in_file', autospec=True,
                          side_effect=Analysis.in_file) as in_file:
            for analysis in analyses:
                self.assertEqual(len(analysis.private_helper_calls()), 1)
        self.assertLessEqual(len(visits) + in_file.call_count, 4 * len(parsed.nodes))


class RustNestedMacroCaptureRegressionTests(unittest.TestCase):
    def test_nested_matcher_groups_keep_only_used_captures(self):
        for pattern, invocation in (
                ('(($used:expr), $ignored:expr)', 'choose!((KEEP), DROP)'),
                ('($ignored:expr; [$used:expr])', 'choose!(DROP; [KEEP])')):
            with self.subTest(pattern=pattern):
                source = ('macro_rules! choose { ' + pattern + ' => { $used }; } '
                          'fn example() { ' + invocation.replace(
                              'KEEP', 'include_str!("../b/kept.txt")').replace(
                              'DROP', 'include_str!("../b/dropped.txt")') + '; }')
                self.assertEqual(list(include_paths('a/lib.rs', source)), ['b/kept.txt'])
                analysis = Analysis('a/lib.rs', source, 'a').run()
                self.assertIn('b/kept.txt', analysis.resolved_reads)
                self.assertNotIn('b/dropped.txt', analysis.resolved_reads)


class RustContainerAndMacroArgumentRegressionTests(unittest.TestCase):
    def test_quote_end_closes_fence_before_following_doctest(self):
        for quote, outside in (('> ', ''), ('> > ', '> ')):
            for fence in ('```', '~~~'):
                with self.subTest(quote=quote, outside=outside, fence=fence):
                    documentation = '\n'.join((
                        quote + fence + 'text', quote + 'plain text',
                        outside + fence + 'rust', outside + '#[cfg(windows)]',
                        outside + 'fn example() {}', outside + fence))
                    self.assertTrue(has_platform_cfg('#![doc = ' + json.dumps(documentation) + ']'))

    def test_true_cfg_attr_disables_nested_false_cfg(self):
        for attribute in ('cfg_attr(all(), cfg(any()))',
                          'cfg_attr(all(), cfg_attr(not(any()), cfg(any())))'):
            with self.subTest(attribute=attribute):
                source = ('#[' + attribute + '] fn example() { '
                          'include_str!("../b/data.txt"); }')
                self.assertEqual(list(include_paths('a/lib.rs', source)), [])
                self.assertNotIn('b/data.txt', Analysis('a/lib.rs', source, 'a').run().resolved_reads)

    def test_local_macro_scans_only_transcribed_arguments(self):
        for wrapper in ('choose!(KEEP, DROP)', 'external!(choose!(KEEP, DROP))'):
            for macro in ('include', 'include_str', 'include_bytes'):
                with self.subTest(wrapper=wrapper, macro=macro):
                    source = ('macro_rules! choose { ($used:expr, $ignored:expr) => { $used }; } '
                              'fn example() { ' + wrapper.replace(
                                  'KEEP', macro + '!("../b/kept.txt")').replace(
                                  'DROP', macro + '!("../b/dropped.txt")') + '; }')
                    self.assertEqual(list(include_paths('a/lib.rs', source, sources=macro == 'include')),
                                     ['b/kept.txt'])
                    if macro != 'include':
                        analysis = Analysis('a/lib.rs', source, 'a').run()
                        self.assertIn('b/kept.txt', analysis.resolved_reads)
                        self.assertNotIn('b/dropped.txt', analysis.resolved_reads)

    def test_unmapped_local_macro_include_is_uncertain(self):
        source = ('macro_rules! choose { ($($value:expr),*) => { first!($($value),*) }; } '
                  'fn example() { choose!(include_str!("../b/data.txt")); }')
        problems = set()
        self.assertEqual(list(include_paths('a/lib.rs', source, uncertainties=problems)), [])
        self.assertTrue(problems)
        analysis = Analysis('a/lib.rs', source, 'a').run()
        self.assertNotIn('b/data.txt', analysis.resolved_reads)
        self.assertTrue(analysis.uncertainties)

    def test_include_named_parent_is_not_a_confirmed_lexical_path(self):
        for macro in ('include', 'include_str', 'include_bytes'):
            with self.subTest(macro=macro):
                source = 'fn example() { ' + macro + '!("../../b/link/../fixture.txt"); }'
                problems = set()
                self.assertEqual(list(include_paths('a/src/lib.rs', source,
                                                    sources=macro == 'include',
                                                    uncertainties=problems)), [])
                self.assertTrue(problems)
                if macro != 'include':
                    analysis = Analysis('a/src/lib.rs', source, 'a').run()
                    self.assertNotIn('b/fixture.txt', analysis.resolved_reads)
                    self.assertTrue(analysis.uncertainties)


class RustSelectorResourceRegressionTests(unittest.TestCase):
    setUp = RunFromMemberReadTests.setUp
    workspace = RunFromMemberReadTests.workspace

    def test_patch_scan_after_first_table_uses_bounded_memory(self):
        import tracemalloc
        from select_platforms import MANIFEST_SCAN_LIMIT, patch_tables_possible

        manifest = b'[workspace]\nmetadata.values = [\n' + b'0,\n' * 330000 + b']\n'
        self.assertLess(len(manifest), MANIFEST_SCAN_LIMIT)
        path = self.root / 'Cargo.toml'
        path.write_bytes(manifest)
        tracemalloc.start()
        try:
            possible = patch_tables_possible(path)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertFalse(possible)
        self.assertLess(peak, 4 * 1024 * 1024)

    def test_toml_top_level_code_preserves_line_boundaries(self):
        from select_platforms import toml_top_level_code

        for separator in ('\n', '\r\n', '\r', '\v', '\f', '\x1c', '\x1d',
                          '\x1e', '\x85', '\u2028', '\u2029'):
            with self.subTest(separator=separator):
                prefix = separator.join(('values = [', '  [1, 2],', ']', ''))
                self.assertEqual(toml_top_level_code(prefix + '  [workspace]'), prefix)
                self.assertEqual(toml_top_level_code(prefix), prefix)
        self.assertEqual(toml_top_level_code(''), '')
        self.assertEqual(toml_top_level_code('value = 1'), 'value = 1')
        self.assertEqual(toml_top_level_code('[workspace]'), '')

    def test_nested_scoped_use_groups_with_siblings_exceed_nesting_budget(self):
        from rust_parser import field, unit, use_bindings

        depth = 1100
        source = ('use std::' + 'nested::{' * depth + 'fs::read as load'
                  + ', sibling}' * depth + ';')
        parsed = unit(source)
        self.assertFalse(parsed.invalid)
        declaration, = parsed.by_kind['use_declaration']
        bindings = list(use_bindings(field(declaration, 'argument'), parsed))
        self.assertIn('Rust use bindings exceeded their nesting budget', parsed.uncertainties)
        self.assertLess(len(bindings), depth)
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertIn('Rust use bindings exceeded their nesting budget', analysis.uncertainties)

    def test_deep_qualified_path_does_not_abort_compilation_graph(self):
        source = ('fn example() { ' + 'segment::' * (sys.getrecursionlimit() + 100)
                  + 'item(); println!("hello"); }')
        sources = {'a/src/lib.rs': source}
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')])})
        compiled = workspace.compiled_sources(sources)
        self.assertEqual(compiled['compilers']['a/src/lib.rs'], {'a'})

    def test_private_helper_chain_requires_linear_work(self):
        def chain(count):
            return ''.join(f'fn h{i}() {{ h{i + 1}(); }}\n' for i in range(count)) + \
                f'fn h{count}() {{}}\n#[test] fn t() {{ h0(); }}\n'

        counts = {}
        for count in (400, 800):
            analysis = Analysis('a/tests/check.rs', chain(count), 'a', cwd_relative=True)
            steps = 0
            previous = sys.gettrace()

            def trace(frame, event, arg):
                nonlocal steps
                if frame.f_code.co_name == 'private_helper_calls':
                    if event == 'line':
                        steps += 1
                    return trace
                return None

            try:
                sys.settrace(trace)
                analysis.private_helper_calls()
            finally:
                sys.settrace(previous)
            counts[count] = steps
        self.assertLessEqual(counts[800], 3 * counts[400])

    def test_nested_cfg_attr_module_budget_reaches_the_workspace(self):
        depth = 24
        source = ''.join(f'#[cfg_attr(feature = "p{i}", path = "alt{i}")] mod m{i} {{ '
                         for i in range(depth))
        source += 'mod child;' + ' }' * depth
        sources = {'a/src/lib.rs': source}
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')])})
        workspace.compiled_sources(sources)
        self.assertIn('Rust path analysis exceeded its work budget', workspace.uncertainties)

    def test_qualified_path_expression_traversal_requires_linear_work(self):
        from rust_parser import RustUnit

        for count in (1200, 2400):
            with self.subTest(count=count):
                qualified = 'segment::' * count + 'item'
                parsed = RustUnit('fn example() { ' + qualified + '; }')
                self.assertFalse(parsed.invalid)
                node = max(parsed.by_kind['scoped_identifier'],
                           key=lambda node: node.end_byte - node.start_byte)
                visits = 0

                def counted_field(node, name):
                    nonlocal visits
                    visits += 1
                    return field(node, name)

                with patch('rust_parser.field', new=counted_field):
                    expression = parsed.expr(node)
                self.assertEqual(expression.value, qualified)
                self.assertLessEqual(visits, 8 * count)

    def test_qualified_path_text_uses_linear_memory(self):
        from rust_parser import RustUnit

        for count, segment in ((1200, 'segment::'), (2400, 'segment::'), (1200, 'segment::<T>::')):
            with self.subTest(count=count, segment=segment):
                qualified = segment * count + 'item'
                parsed = RustUnit('fn example() { ' + qualified + '; }')
                self.assertFalse(parsed.invalid)
                node = max(parsed.by_kind['scoped_identifier'],
                           key=lambda node: node.end_byte - node.start_byte)
                qualified = 'segment::' * count + 'item'
                self.assertEqual(parsed.path(node), qualified)
                stored = sum(len(text) for text in parsed.path_cache.values())
                self.assertLessEqual(stored, 4 * len(qualified))
                self.assertEqual(parsed.expr(node).value, qualified)
                stored = (sum(len(text) for text in parsed.path_cache.values())
                          + sum(len(expression.value) for expression in parsed.expressions.values()
                                if isinstance(expression.value, str)))
                self.assertLessEqual(stored, 8 * len(qualified))

    def test_qualified_path_analysis_requires_linear_work(self):
        def chain_type(count):
            return '::'.join('A<T>' for _ in range(count)) + '::C'

        sources = {
            'parameter type': lambda count: (
                'use std::path::Path;\nfn helper(p: ' + chain_type(count) + ') {}\n'
                '#[test] fn t() { helper(Path::new("x")); }\n'),
            'unread expression': lambda count: (
                '#[test] fn t() { ' + 'segment::' * count + 'item; }\n'),
            'turbofish expression': lambda count: (
                'fn helper() {}\n#[test] fn t() { ' + 'segment::<T>::' * count + 'item(); helper(); }\n'),
        }
        for label, source in sources.items():
            with self.subTest(source=label):
                counts = {}
                for count in (120, 240):
                    visits = 0

                    def counted_field(node, name):
                        nonlocal visits
                        visits += 1
                        return field(node, name)

                    with patch('rust_parser.field', new=counted_field):
                        Analysis('a/tests/check.rs', source(count), 'a', cwd_relative=True).run()
                    counts[count] = visits
                self.assertLessEqual(counts[240], 3 * counts[120])

    def test_deeply_nested_use_groups_do_not_exhaust_python_stack(self):
        for depth in (1100, 1400):
            with self.subTest(depth=depth):
                source = ('use std::' + '{' * depth + 'fs::read as load' + '}' * depth
                          + '; fn example() { load("../b/fixture.txt"); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertTrue('b/fixture.txt' in analysis.resolved_reads
                                or analysis.uncertainties)

    def test_replace_table_keeps_registry_dependent_edge(self):
        for text in ('[replace]\n"a:1.0.0" = { path = "a" }\n',
                     '["replace"]\n"a:1.0.0" = { path = "a" }\n',
                     "replace.'a:1.0.0' = { path = 'a' }\n",
                     '[ "replace" ]\n"a:1.0.0" = { path = "a" }\n',
                     "[ 'replace' ]\n'a:1.0.0' = { path = 'a' }\n",
                     'replace = { "a:1.0.0" = { path = "a" } }\n',
                     '"replace"."a:1.0.0" = { path = "a" }\n',
                     "'replace' = { 'a:1.0.0' = { path = 'a' } }\n"):
            with self.subTest(text=text):
                self.workspace({'a/src/lib.rs': '', 'b/src/lib.rs': '',
                                'Cargo.toml': text + '[workspace]\n'}, {})
                packages = [
                    {'name': name, 'id': name,
                     'manifest_path': str(self.root / name / 'Cargo.toml'),
                     'dependencies': ([{'name': 'a', 'source': 'registry+https://example.com/index'}]
                                      if name == 'b' else []),
                     'targets': [{'name': name, 'kind': ['lib'],
                                  'src_path': str(self.root / name / 'src/lib.rs')}]}
                    for name in ('a', 'b')]
                with patch('select_platforms.cargo_patch_sources',
                           return_value=[self.root / 'Cargo.toml']):
                    workspace = Workspace(self.root, {'packages': packages,
                                                       'workspace_members': ['a', 'b']})
                self.assertIn('b', workspace.dependents['a'])

    def test_computed_call_result_does_not_invoke_argument_closure(self):
        source = ('fn example() { let f = ({ |g: fn(&str)| |_: &str| () })'
                  '(|p: &str| { std::fs::read(p); }); f("../b/fixture.txt"); }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertNotIn('b/fixture.txt', analysis.resolved_reads)
        self.assertTrue(analysis.uncertainties)

    def test_package_include_does_not_add_registry_dependent_edge(self):
        self.workspace({'a/src/lib.rs': '', 'b/src/lib.rs': '',
                        'Cargo.toml': '[package]\ninclude = ["src/**"]\n[workspace]\n'}, {})
        packages = [
            {'name': name, 'id': name,
             'manifest_path': str(self.root / name / 'Cargo.toml'),
             'dependencies': ([{'name': 'a', 'source': 'registry+https://example.com/index'}]
                              if name == 'b' else []),
             'targets': [{'name': name, 'kind': ['lib'],
                          'src_path': str(self.root / name / 'src/lib.rs')}]}
            for name in ('a', 'b')]
        with patch.dict(os.environ, {'CARGO_HOME': str(self.root / 'home')}), \
                patch('select_platforms.cargo_patch_sources', return_value=[self.root / 'Cargo.toml']):
            workspace = Workspace(self.root, {'packages': packages, 'workspace_members': ['a', 'b']})
        self.assertNotIn('b', workspace.dependents['a'])

    def test_replace_comment_does_not_add_registry_dependent_edge(self):
        for text in ('# replace this later\n',
                     '[package]\ndescription = "replace"\n',
                     '[package]\ndescription = """\n[replace]\n"""\n',
                     'replacement = {}\n'):
            with self.subTest(text=text):
                self.workspace({'a/src/lib.rs': '', 'b/src/lib.rs': '',
                                'Cargo.toml': text + '[workspace]\n'}, {})
                packages = [
                    {'name': name, 'id': name,
                     'manifest_path': str(self.root / name / 'Cargo.toml'),
                     'dependencies': ([{'name': 'a', 'source': 'registry+https://example.com/index'}]
                                      if name == 'b' else []),
                     'targets': [{'name': name, 'kind': ['lib'],
                                  'src_path': str(self.root / name / 'src/lib.rs')}]}
                    for name in ('a', 'b')]
                with patch('select_platforms.cargo_patch_sources',
                           return_value=[self.root / 'Cargo.toml']):
                    workspace = Workspace(self.root, {'packages': packages,
                                                       'workspace_members': ['a', 'b']})
                self.assertNotIn('b', workspace.dependents['a'])

    def test_computed_callee_arguments_are_not_confirmed_reads(self):
        for callee in ('({ |_: &str| {} })',
                       '(if true { |_: &str| {} } else { |_: &str| {} })',
                       'Box::new(|_: &str| {})'):
            for argument in ('"../b/fixture.txt"', 'path'):
                with self.subTest(callee=callee, argument=argument):
                    source = ('fn example() { let path = "../b/fixture.txt"; '
                              + callee + '(' + argument + '); }')
                    analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                    self.assertNotIn('b/fixture.txt', analysis.resolved_reads)
                    self.assertTrue(analysis.uncertainties)

    def test_computed_callee_arguments_preserve_explicit_reads(self):
        for callee in ('({ |_: &str| {} })',
                       '(if true { |_: &str| {} } else { |_: &str| {} })',
                       'Box::new(|_: &str| {})'):
            for reads_first in (False, True):
                with self.subTest(callee=callee, reads_first=reads_first):
                    call = callee + '(p);'
                    read = 'std::fs::read(p);'
                    source = ('fn example() { let p = "../b/fixture.txt"; '
                              + (read + call if reads_first else call + read) + ' }')
                    analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                    self.assertIn('b/fixture.txt', analysis.resolved_reads)
                    self.assertIn('b/fixture.txt', analysis.reads)
                    self.assertTrue(analysis.uncertainties)

    def test_computed_callee_mutable_arguments_invalidate_paths(self):
        for path_type, initializer in (
                ('&str', '"../b/fixture.txt"'),
                ('String', 'String::from("../b/fixture.txt")'),
                ('std::path::PathBuf', 'std::path::PathBuf::from("../b/fixture.txt")')):
            for callee in (
                    '({ |_: &mut ' + path_type + '| {} })',
                    '(if true { |_: &mut ' + path_type + '| {} } else { |_: &mut ' + path_type + '| {} })',
                    'Box::new(|_: &mut ' + path_type + '| {})'):
                for argument in ('&mut p', '((&mut ((p))))',
                                 '&mut *(&mut p)', '&mut *&mut p', '&mut *(&mut (p))',
                                 '&mut *(&mut *(&mut p))', '&mut *(&mut *&mut (p))',
                                 '((&mut *((&mut ((p))))))'):
                    for reads_first in (False, True):
                        with self.subTest(path_type=path_type, callee=callee,
                                          argument=argument, reads_first=reads_first):
                            source = ('fn example() { let mut p = ' + initializer + '; '
                                      + ('std::fs::read(&p); ' if reads_first else '')
                                      + callee + '(' + argument + '); std::fs::read(p); }')
                            analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                            self.assertEqual('b/fixture.txt' in analysis.resolved_reads, reads_first)
                            self.assertTrue(analysis.uncertainties)

    def test_computed_callee_mutable_temporaries_preserve_paths(self):
        for argument in ('&mut p.clone()', '&mut String::from(p)', '&mut "temporary"',
                         '&mut { p }', '&mut (if true { p } else { "local.txt" })',
                         '&mut Some(p)?', '&mut ((p.clone()))', '&mut &p'):
            for callee in ('({ |_: &mut _| {} })',
                           '(if true { |_: &mut _| {} } else { |_: &mut _| {} })',
                           'Box::new(|_: &mut _| {})'):
                with self.subTest(argument=argument, callee=callee):
                    source = ('fn example() { let mut p = "../b/fixture.txt"; '
                              + callee + '(' + argument + '); std::fs::read(p); }')
                    analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                    self.assertIn('b/fixture.txt', analysis.resolved_reads)
                    self.assertTrue(analysis.uncertainties)

    def test_computed_callee_mutable_try_temporary_preserves_payload(self):
        source = ('fn example() { let p = Some("../b/fixture.txt"); '
                  '({ |_: &mut &str| {} })(&mut p?); std::fs::read(p.unwrap()); }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertIn('b/fixture.txt', analysis.resolved_reads)
        self.assertTrue(analysis.uncertainties)

    def test_computed_callee_mutable_fields_preserve_sibling_paths(self):
        for initializer, borrowed, sibling in (
                ('("../b/changed.txt", "../c/fixture.txt")', 'paths.0', 'paths.1'),
                ('(("../b/changed.txt", "../c/fixture.txt"),)', 'paths.0.0', 'paths.0.1'),
                ('Paths { first: "../b/changed.txt", second: "../c/fixture.txt" }',
                 'paths.first', 'paths.second')):
            for argument in ('&mut ' + borrowed, '((&mut ((' + borrowed + '))))'):
                for callee in ('({ |_: &mut &str| {} })',
                               '(if true { |_: &mut &str| {} } else { |_: &mut &str| {} })',
                               'Box::new(|_: &mut &str| {})'):
                    with self.subTest(initializer=initializer, argument=argument, callee=callee):
                        source = ('struct Paths { first: &\'static str, second: &\'static str } '
                                  'fn example() { let mut paths = ' + initializer + '; '
                                  + callee + '(' + argument + '); std::fs::read(' + borrowed
                                  + '); std::fs::read(' + sibling + '); }')
                        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                        self.assertNotIn('b/changed.txt', analysis.resolved_reads)
                        self.assertIn('c/fixture.txt', analysis.resolved_reads)
                        self.assertTrue(analysis.uncertainties)

    def test_computed_callee_mutable_places_invalidate_paths(self):
        for initializer, argument, read in (
                ('&mut "../b/fixture.txt"', '&mut *p', '*p'),
                ('["../b/fixture.txt"]', '&mut p[0]', 'p[0]')):
            with self.subTest(argument=argument):
                source = ('fn example() { let mut p = ' + initializer + '; '
                          '({ |_: &mut &str| {} })(' + argument + '); std::fs::read('
                          + read + '); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertNotIn('b/fixture.txt', analysis.resolved_reads)
                self.assertTrue(analysis.uncertainties)

    def test_cargo_config_include_requires_top_level_key(self):
        from select_platforms import patch_tables_possible

        cases = (
            ('include = "extra.toml"\n', True),
            ('  "include" = ["extra.toml"]\n[env]\n', True),
            ("# comment\n'include' = ['extra.toml']\n", True),
            ('[env]\nC_INCLUDE_PATH = "/usr/include"\n', False),
            ('C_INCLUDE_PATH = "/usr/include"\n', False),
            ('# include = "extra.toml"\n', False),
            ('[env]\ninclude = "extra.toml"\n', False),
            ('[env]\n"include" = "extra.toml"\n', False),
            ("[env]\n'include' = 'extra.toml'\n", False),
            ('include.extra = "extra.toml"\n', False),
            ('include_path = "extra.toml"\n', False),
            ('value = "include"\n', False),
            ('value = """\ninclude = "extra.toml"\n"""\n', False),
            ("value = '''\ninclude = 'extra.toml'\n'''\n", False),
            ('value = """\n[env]\n"""\ninclude = "extra.toml"\n', True),
            ('# [env]\ninclude = "extra.toml"\n', True),
            ('[[include]]\npath = "extra.toml"\n', True),
            ('[env]\nvalue = "set"\n  [[  include  ]] # extra\npath = "extra.toml"\n', True),
            ('\t[[\t"include"\t]]\npath = "extra.toml"\n', True),
            (" [[ 'include' ]]\npath = 'extra.toml'\n", True),
            ('# [[include]]\n', False),
            ('value = "[[include]]"\n', False),
            ('value = """\n[[include]]\n"""\n', False),
            ("value = '''\n[[include]]\n'''\n", False),
            ('[[env.include]]\npath = "extra.toml"\n', False),
            ('[[include.extra]]\npath = "extra.toml"\n', False),
            ('[[include_path]]\npath = "extra.toml"\n', False),
        )
        for name in ('config.toml', 'config'):
            path = self.root / name
            for text, expected in cases:
                with self.subTest(name=name, text=text):
                    path.write_text(text, encoding='utf-8')
                    self.assertEqual(patch_tables_possible(path), expected)
            with self.subTest(name=name, fallback='undecodable'):
                path.write_bytes(b'\xff')
                self.assertTrue(patch_tables_possible(path))
            with self.subTest(name=name, fallback='oversized'):
                path.write_text(' ' * 65, encoding='utf-8')
                with patch('select_platforms.MANIFEST_SCAN_LIMIT', 64):
                    self.assertTrue(patch_tables_possible(path))

    def test_patch_source_keys_after_multiline_arrays(self):
        from select_platforms import patch_tables_possible

        prefixes = (
            'x = [\n  [1, 2],\n]\n',
            'x = [\n  [\n    [1, 2],\n  ],\n]\n',
            'x = [\n  ["[", "]", "# ]"], # [\n]\n',
            "x = [\n  ['[', ']', '# ]'], # [\n]\n",
        )
        for name in ('Cargo.toml', 'config.toml', 'config'):
            path = self.root / name
            keys = ['replace = {}', '"replace" = {}', "'replace'.tool = {}"]
            if name != 'Cargo.toml':
                keys.extend(('include = []', '"include" = []', "'include' = []"))
            for prefix in prefixes:
                for key in keys:
                    with self.subTest(name=name, prefix=prefix, key=key):
                        path.write_text(prefix + key + '\n[tools]\n', encoding='utf-8')
                        self.assertTrue(patch_tables_possible(path))
                    for table in ('[tools]', '  [[tools]]'):
                        with self.subTest(name=name, prefix=prefix, key=key, table=table):
                            path.write_text(prefix + table + '\n' + key + '\n',
                                            encoding='utf-8')
                            self.assertFalse(patch_tables_possible(path))

    def test_replace_keys_require_top_level_scope(self):
        from select_platforms import patch_tables_possible

        for name in ('Cargo.toml', 'config.toml', 'config'):
            path = self.root / name
            for key in ('replace = true', '"replace" = true', "'replace' = true",
                        'replace.tool = true', '"replace".tool = true'):
                for table in ('[workspace.metadata.tools]', '[env]', '[[tools]]'):
                    with self.subTest(name=name, key=key, table=table):
                        path.write_text(table + '\n' + key + '\n', encoding='utf-8')
                        self.assertFalse(patch_tables_possible(path))
                with self.subTest(name=name, key=key, table=None):
                    path.write_text(key + '\n[workspace]\n', encoding='utf-8')
                    self.assertTrue(patch_tables_possible(path))
            for table in ('[replace]', '["replace"]', "[ 'replace' ]",
                          '[replace."tool:1.0.0"]'):
                with self.subTest(name=name, table=table):
                    path.write_text('[workspace]\n' + table + '\n', encoding='utf-8')
                    self.assertTrue(patch_tables_possible(path))

    def test_inline_module_attributes_are_not_runtime_reads(self):
        for attribute in ('#[path = "../b/fixture.rs"] mod child;',
                          '#![doc = "../b/fixture.rs"]'):
            with self.subTest(attribute=attribute):
                source = ('mod outer { ' + attribute +
                          ' fn example() { std::fs::read("../b/runtime.txt"); } }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertNotIn('b/fixture.rs', analysis.resolved_reads)
                self.assertIn('b/runtime.txt', analysis.resolved_reads)

    def test_computed_callee_reads_are_not_skipped(self):
        for call in ('Box::new(|| std::fs::read("../b/fixture.txt"))()',
                     '[|| std::fs::read("../b/fixture.txt")][0]()',
                     'Some(|| std::fs::read("../b/fixture.txt")).unwrap()()'):
            with self.subTest(call=call):
                source = 'fn example() { ' + call + '; }'
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertTrue('b/fixture.txt' in analysis.resolved_reads
                                or analysis.uncertainties)
        source = ('fn example() { let mut p = "../b/fixture.txt"; '
                  'Box::new(move |_: ()| { std::fs::read(p); })({ p = "local.txt"; }); }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertIn('b/fixture.txt', analysis.resolved_reads)
        source = ('fn example() { let p = "../c/unused.txt"; '
                  '({ let p = "../b/fixture.txt"; move || std::fs::read(p) })(); }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertTrue('b/fixture.txt' in analysis.resolved_reads or analysis.uncertainties)
        source = ('fn example() { let mut p = "../b/fixture.txt"; p.len(); '
                  '({ move |_: ()| { std::fs::read(p); } })({ p = "local.txt"; }); }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertTrue('b/fixture.txt' in analysis.resolved_reads or analysis.uncertainties)

    def test_external_dependency_with_member_name_keeps_external_macros(self):
        sources = {
            'a/src/lib.rs': '#[macro_export] macro_rules! fixture { () => { '
                            'include_str!("../../c/wrong.txt") }; }',
            'b/src/lib.rs': 'a::fixture!(include_str!("../../c/confirmed.txt"));',
            'c/src/lib.rs': '', 'c/wrong.txt': '', 'c/confirmed.txt': '',
        }
        self.workspace(sources, {})
        for dependency in (
                {'source': 'registry+https://example.com/index'},
                {'source': 'git+https://example.com/library'},
                {'source': None, 'path': str(self.root / 'elsewhere')},
                {'source': None, 'path': str(self.root / 'a')},
                {'source': None}):
            with self.subTest(dependency=dependency):
                packages = [
                    {'name': name, 'id': name,
                     'manifest_path': str(self.root / name / 'Cargo.toml'),
                     'dependencies': ([{'name': 'a', **dependency}] if name == 'b' else []),
                     'targets': [{'name': name, 'kind': ['lib'],
                                  'src_path': str(self.root / name / 'src/lib.rs')}]}
                    for name in ('a', 'b', 'c')]
                workspace = Workspace(self.root, {
                    'packages': packages, 'workspace_members': ['a', 'b', 'c']})
                local = dependency.get('source') is None and (
                    'path' not in dependency or Path(dependency['path']) == self.root / 'a')
                self.assertEqual('a' in workspace.dependency_libraries.get('b', {}), local)
                self.assertEqual('b' in workspace.dependents['a'], local)
                if not local:
                    compiled = workspace.compiled_sources(sources)
                    reads = workspace.undeclared_reads(sources, compiled)
                    self.assertIn(('b/src/lib.rs', 'c/confirmed.txt', 'b'), reads)
                    self.assertNotIn(('b/src/lib.rs', 'c/wrong.txt', 'b'), reads)

    def test_patched_registry_dependency_keeps_dependent_edge(self):
        for manifest, text in (
                ('Cargo.toml', '[workspace]\n[patch.crates-io]\na = { path = "a" }\n'),
                ('.cargo/config.toml', '[patch."https://example.com/library"]\n'
                                       'a = { path = "a" }\n'),
                ('Cargo.toml', '[workspace]\n["patch".crates-io]\na = { path = "a" }\n'),
                ('Cargo.toml', 'patch.crates-io.a = { path = "a" }\n[workspace]\n'),
                ('Cargo.toml', "[workspace]\n[ 'patch' . crates-io ]\na = { path = 'a' }\n"),
                ('Cargo.toml', '[workspace]\n["p\\u0061tch".crates-io]\na = { path = "a" }\n'),
                ('../.cargo/config.toml', '[patch.crates-io]\na = { path = "ws/a" }\n'),
                ('../home/config.toml', '[patch.crates-io]\na = { path = "ws/a" }\n'),
                ('.cargo/config.toml', 'include = "extra.toml"\n'),
                ('.cargo/config', 'include = ["extra.toml"]\n'),
                ('.cargo/config.toml', '[[include]]\npath = "extra.toml"\n'),
                ('.cargo/config', "[[ 'include' ]]\npath = 'extra.toml'\n"),
                ('../.cargo/config.toml', 'include = "extra.toml"\n'),
                ('../.cargo/config', 'include = ["extra.toml"]\n'),
                ('../home/config.toml', '"include" = "extra.toml"\n'),
                ('../home/config', "'include' = ['extra.toml']\n"),
                ('Cargo.toml', '[workspace]\n' + ' ' * 64)):
            with self.subTest(manifest=manifest, text=text):
                self.setUp()
                workspace_root = self.root / 'ws'
                self.workspace({'ws/a/src/lib.rs': '', 'ws/b/src/lib.rs': '',
                                'ws/' + manifest: text}, {})
                packages = [
                    {'name': name, 'id': name,
                     'manifest_path': str(workspace_root / name / 'Cargo.toml'),
                     'dependencies': ([{'name': 'a', 'source': 'registry+https://example.com/index'}]
                                      if name == 'b' else []),
                     'targets': [{'name': name, 'kind': ['lib'],
                                  'src_path': str(workspace_root / name / 'src/lib.rs')}]}
                    for name in ('a', 'b')]
                with patch.dict(os.environ, {'CARGO_HOME': str(self.root / 'home')}), \
                        (patch('select_platforms.MANIFEST_SCAN_LIMIT', 48)
                         if text == '[workspace]\n' + ' ' * 64 else nullcontext()):
                    workspace = Workspace(workspace_root, {
                        'packages': packages, 'workspace_members': ['a', 'b']})
                self.assertIn('b', workspace.dependents['a'])
        self.setUp()
        self.workspace({'ws/a/src/lib.rs': '', 'ws/b/src/lib.rs': '',
                        'ws/Cargo.toml': '[workspace]\n'}, {})
        with patch.dict(os.environ, {'CARGO_HOME': str(self.root / 'home')}):
            workspace = Workspace(self.root / 'ws', {
                'packages': [
                    {'name': name, 'id': name,
                     'manifest_path': str(self.root / 'ws' / name / 'Cargo.toml'),
                     'dependencies': ([{'name': 'a', 'source': 'registry+https://example.com/index'}]
                                      if name == 'b' else []),
                     'targets': [{'name': name, 'kind': ['lib'],
                                  'src_path': str(self.root / 'ws' / name / 'src/lib.rs')}]}
                    for name in ('a', 'b')],
                'workspace_members': ['a', 'b']})
        self.assertNotIn('b', workspace.dependents['a'])

    def test_unclosed_nonrust_fence_cannot_swallow_next_list_item(self):
        for marker in ('- ', '* ', '+ ', '1. ', '12) '):
            with self.subTest(marker=marker):
                indent = ' ' * len(marker)
                documentation = '\n'.join((
                    marker + 'first', indent + '```text', indent + 'plain text',
                    marker + 'second', indent + '```rust', indent + '#[cfg(windows)]',
                    indent + 'fn example() {}', indent + '```'))
                self.assertTrue(has_platform_cfg('#![doc = ' + json.dumps(documentation) + ']'))

    def test_workspace_passes_reuse_more_than_32_parsed_sources(self):
        import rust_parser
        sources = {'a/src/lib.rs': ''.join(f'mod child{index};' for index in range(70))}
        sources.update({f'a/src/child{index}.rs': f'pub fn child{index}() {{}}'
                        for index in range(70)})
        workspace = self.workspace(sources, {'a': ('a', [('lib', 'a/src/lib.rs')])})
        rust_parser._unit.cache_clear()
        self.addCleanup(rust_parser._unit.cache_clear)
        with patch('rust_parser.Parser', wraps=rust_parser.Parser) as parser:
            compiled = workspace.compiled_sources(sources)
            workspace.undeclared_reads(sources, compiled)
            repo = SimpleNamespace(workspace=workspace, compiled=compiled, tracked=list(sources))
            self.assertFalse(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])
        self.assertLessEqual(parser.call_count, 2 * len(sources))

    def test_macro_definition_includes_index_invocations_once(self):
        import rust_parser
        count = 60
        source = ('macro_rules! load { () => { (' + ','.join(
            f'include_str!("data{index}.txt")' for index in range(count))
            + ') }; } fn example() { ' + 'load!();' * 10 + ' }')
        visits = []
        original = rust_parser.macro_calls

        def counted(*args, **kwargs):
            for call in original(*args, **kwargs):
                visits.append(call[0].start)
                yield call

        with patch.object(rust_parser, 'macro_calls', side_effect=counted):
            self.assertEqual(set(include_paths('a/lib.rs', source)),
                             {f'a/data{index}.txt' for index in range(count)})
        self.assertLessEqual(len(visits), 4 * count)


class RustSelectorCfgAndMacroRegressionTests(unittest.TestCase):
    def test_doctest_macro_token_budget_keeps_platform_cfg_visible(self):
        from rust_parser import rust_platform_cfg

        code = 'fn main() { cfg!(' + 'any(' * 80 + 'windows' + ')' * 80 + '); }'
        source = '#![doc = ' + json.dumps('```rust\n' + code + '\n```') + ']'
        problems = set()
        self.assertTrue(rust_platform_cfg(source, uncertainties=problems))
        self.assertIn('Rust macro tokens exceeded their nesting budget', problems)
        self.assertTrue(has_platform_cfg(source))

    def test_doctest_use_binding_budget_keeps_platform_cfg_visible(self):
        from rust_parser import rust_platform_cfg

        depth = 300
        code = ('use std::{' + 'nested::{' * depth + 'item'
                + ', sibling}' * depth + ', assert as stringify};\n'
                'fn main() { stringify!(cfg!(windows)); }')
        documentation = '```rust\n' + code + '\n```'
        for source in ('#![doc = ' + json.dumps(documentation) + ']',
                       '\n'.join('//! ' + line for line in documentation.splitlines())):
            with self.subTest(source=source):
                self.assertTrue(has_platform_cfg(source))
                problems = set()
                self.assertTrue(rust_platform_cfg(source, uncertainties=problems))
                self.assertIn('Rust use bindings exceeded their nesting budget', problems)

    def test_html_comment_markers_in_code_conservatively_make_fences_ambiguous(self):
        from rust_parser import DOC_FENCE_AMBIGUOUS, rust_doc_blocks

        for prefix in ('`<!--`', '``<!--``', '``a ` <!-- b``', '`<!-- ~~~`',
                       '`<!-- \\`', '\\`literal`<!--`', '\\``<!--`',
                       '    <!--', '\t<!--', '     <!--',
                       '- item\n\n      <!--'):
            for fence in ('```', '~~~'):
                with self.subTest(prefix=prefix, fence=fence):
                    documentation = prefix + '\n\n' + fence + 'rust\nfn example() {}\n' + fence
                    self.assertIn(DOC_FENCE_AMBIGUOUS, list(rust_doc_blocks(documentation)))
                    self.assertTrue(has_platform_cfg(
                        '#![doc = ' + json.dumps(documentation) + ']'))

    def test_inline_code_cannot_close_an_html_comment_outside_the_span(self):
        from rust_parser import DOC_FENCE_AMBIGUOUS, rust_doc_blocks

        for prefix in ('`-->` <!--', '``-->`` <!--', '`<!--` <!--',
                       '`unclosed <!--', '``mismatched ` <!--',
                       '- item\n\n    <!--'):
            with self.subTest(prefix=prefix):
                documentation = prefix + '\n```text\n-->\n```rust\nfn example() {}\n```'
                self.assertIn(DOC_FENCE_AMBIGUOUS, list(rust_doc_blocks(documentation)))

    def test_block_quote_tab_html_comment_cannot_hide_rust_doctest(self):
        documentation = ('>\t <!--\n> ```text\n> -->\n'
                         '```rust\n#[cfg(windows)]\nfn example() {}\n```')
        self.assertTrue(has_platform_cfg('#![doc = ' + json.dumps(documentation) + ']'))

    def test_html_comment_fences_cannot_hide_rust_doctests(self):
        from rust_parser import DOC_FENCE_AMBIGUOUS, rust_doc_blocks

        for comment in ('<!--\n```text\n-->', '<!--\n~~~text\n-->',
                        '<!-- ```text -->', '<!--\n```text -->',
                        '<!-- first --><!-- ```text -->',
                        '<!-- first -->\n<!--\n~~~text\n-->'):
            with self.subTest(comment=comment):
                documentation = (comment + '\n```rust\n#[cfg(windows)]\nfn example() {}\n```')
                self.assertIn(DOC_FENCE_AMBIGUOUS, list(rust_doc_blocks(documentation)))
                self.assertTrue(has_platform_cfg('#![doc = ' + json.dumps(documentation) + ']'))
        documentation = ('```text\nplain\n```\n\n    let marker = "<!--";\n'
                         '    #[cfg(windows)]\n    fn example() {}')
        self.assertTrue(has_platform_cfg('#![doc = ' + json.dumps(documentation) + ']'))

    def test_closed_html_comments_before_rust_fences_are_unambiguous(self):
        from rust_parser import DOC_FENCE_AMBIGUOUS, rust_doc_blocks

        for comment in ('<!-- note -->', '<!-- note\n-->',
                        '<!-- first --><!-- second -->',
                        '<!-- first -->\n<!-- second\n-->',
                        '```text\n<!--\n```\n<!-- note -->'):
            for fence in ('```', '~~~'):
                with self.subTest(comment=comment, fence=fence):
                    documentation = comment + '\n' + fence + 'rust\nfn example() {}\n' + fence
                    self.assertNotIn(DOC_FENCE_AMBIGUOUS, list(rust_doc_blocks(documentation)))
                    self.assertFalse(has_platform_cfg(
                        '#![doc = ' + json.dumps(documentation) + ']'))

    def test_forwarded_macro_opacity_resolves_at_expansion_site(self):
        for prefix in ('', 'macro_rules! stringify { ($e:expr) => { "ignored" }; } '):
            for transcriber in ('stringify!($e)', 'std::stringify!($e); stringify!($e)'):
                with self.subTest(prefix=prefix, transcriber=transcriber):
                    code = (prefix + 'macro_rules! forward { ($e:expr) => { '
                            + transcriber + ' }; } '
                            'macro_rules! stringify { ($e:expr) => { $e }; } '
                            'fn main() { forward!(cfg!(windows)); }')
                    self.assertTrue(has_platform_cfg(code))
                    self.assertTrue(has_platform_cfg(
                        '#![doc = ' + json.dumps('```rust\n' + code + '\n```') + ']'))

    def test_backtick_heavy_doc_without_html_markers_uses_bounded_memory(self):
        import tracemalloc
        from rust_parser import rust_doc_blocks

        documentation = '`x` ' * 100000 + '\n```rust\nfn example() {}\n```'
        tracemalloc.start()
        try:
            blocks = list(rust_doc_blocks(documentation))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(blocks, ['fn example() {}'])
        self.assertLess(peak, 4 * 1024 * 1024)

    def test_backtick_heavy_doc_with_html_marker_uses_bounded_memory(self):
        import tracemalloc
        from rust_parser import DOC_FENCE_AMBIGUOUS, rust_doc_blocks

        documentation = '`x` ' * 99998 + '<!-- ~~~'
        tracemalloc.start()
        try:
            blocks = list(rust_doc_blocks(documentation))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertIn(DOC_FENCE_AMBIGUOUS, blocks)
        self.assertLess(peak, 4 * 1024 * 1024)

    def test_module_cfg_distinct_guards_use_bounded_search_memory(self):
        import tracemalloc
        import rust_parser

        guards = ''.join(f'#[cfg(feature = "feature{index}")]\n' for index in range(1000))
        for declaration, filename in (
                ('mod platform;', 'platform.rs'),
                ('#[cfg_attr(feature = "feature0", path = "alternate.rs")] '
                 'mod platform;', 'alternate.rs')):
            with self.subTest(declaration=declaration):
                source = guards + declaration
                rust_parser.unit(source)
                problems = set()
                expected = 'a/src/' + filename
                tracemalloc.start()
                try:
                    paths = list(module_paths('a/src/lib.rs', source,
                                              sources={expected: ''}, uncertainties=problems))
                    _, peak = tracemalloc.get_traced_memory()
                finally:
                    tracemalloc.stop()
                self.assertEqual(paths, [expected])
                self.assertFalse(problems)
                self.assertLess(peak, 6 * 1024 * 1024)

    def test_macro_forwarded_attribute_tokens_preserve_opacity(self):
        for transcriber, expected in (
                ('stringify!($hash $attribute)', False),
                ('std::stringify!($hash $attribute)', False),
                ('discard!($hash $attribute)', False),
                ('stringify!($hash $attribute); $hash $attribute fn platform() {}', True),
                ('$hash $attribute fn platform() {}', True)):
            for attribute in ('cfg(windows)', 'cfg_attr(windows, allow(dead_code))'):
                with self.subTest(transcriber=transcriber, attribute=attribute):
                    code = ('macro_rules! discard { ($($t:tt)*) => {}; } '
                            'macro_rules! forward { ($hash:tt $attribute:tt) => { '
                            + transcriber + ' }; } forward!(#[' + attribute + ']);')
                    self.assertEqual(has_platform_cfg(code), expected)
                    self.assertEqual(has_platform_cfg(
                        '#![doc = ' + json.dumps('```rust\n' + code + '\n```') + ']'), expected)

    def test_module_choices_yields_before_allocating_sibling_states(self):
        import tracemalloc
        from rust_parser import module_choices

        options = [(((f'feature{index}', True),), f'path{index}.rs')
                   for index in range(900)]
        choices = module_choices([('default.rs', options)])
        tracemalloc.start()
        try:
            self.assertEqual(next(choices), ('path0.rs',))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            choices.close()
            tracemalloc.stop()
        self.assertLess(peak, 4 * 1024 * 1024)

    def test_imported_macro_with_macro_use_attribute_keeps_definition(self):
        from rust_parser import RustUnit, macro_calls

        source = ('#[macro_use] mod definitions { #[macro_use] '
                  'macro_rules! fixture { () => { 1 }; } } fixture!();')
        parsed = RustUnit(source)
        invocation = next(call for call, _ in macro_calls(parsed)
                          if call.value == 'fixture')
        self.assertEqual(parsed.macro_definition_at(invocation),
                         parsed.by_kind['macro_definition'][0])

    def test_module_cfg_repeated_guards_do_not_exhaust_python_stack(self):
        for declaration, filename in (
                ('mod platform;', 'platform.rs'),
                ('#[cfg_attr(windows, path = "win.rs")] mod platform;', 'win.rs')):
            with self.subTest(declaration=declaration):
                source = '#[cfg(windows)]\n' * 1050 + declaration
                problems = set()
                expected = 'a/src/' + filename
                self.assertEqual(list(module_paths('a/src/lib.rs', source,
                                                  sources={expected: ''},
                                                  uncertainties=problems)), [expected])
                self.assertFalse(problems)

    def test_symlink_dependent_concat_is_not_a_resolved_read(self):
        for suffix in ('/link/../../b/data.txt', '/../b/link/../data.txt'):
            with self.subTest(suffix=suffix):
                source = ('fn example() { std::fs::read(concat!('
                          'env!("CARGO_MANIFEST_DIR"), "' + suffix + '")); }')
                analysis = Analysis('a/src/lib.rs', source, 'a', True, True).run()
                self.assertIn('A parent component may traverse a symbolic link', analysis.uncertainties)
                self.assertNotIn('b/data.txt', analysis.resolved_reads)

    def test_module_cfg_excludes_missing_default_file(self):
        for predicate in ('windows', 'not(unix)', 'feature = "alternate"'):
            with self.subTest(predicate=predicate):
                source = ('#[cfg(' + predicate + ')] #[cfg_attr(' + predicate
                          + ', path = "win.rs")] mod platform;')
                problems = set()
                self.assertEqual(list(module_paths('a/src/lib.rs', source,
                                                  sources={'a/src/win.rs': ''},
                                                  uncertainties=problems)), ['a/src/win.rs'])
                self.assertFalse(problems)

    def test_doctest_macro_arguments_detect_cfg_attributes(self):
        for attribute in ('cfg(windows)', 'cfg_attr(windows, allow(dead_code))',
                          'cfg_attr(all(), cfg(windows))'):
            for prefix in ('#', '#!'):
                with self.subTest(attribute=attribute, prefix=prefix):
                    code = 'example! { ' + prefix + '[' + attribute + '] fn platform() {} }'
                    self.assertTrue(has_platform_cfg('#![doc = ' + json.dumps('```rust\n' + code + '\n```') + ']'))

    def test_macro_argument_cfg_scan_preserves_opaque_arguments(self):
        for code in ('stringify!(#[cfg(windows)] fn platform() {})',
                     'macro_rules! discard { ($($t:tt)*) => {}; } '
                     'discard!(#[cfg(windows)] fn platform() {});',
                     'example!(stringify!(#[cfg(windows)] fn platform() {}));',
                     'example!(#[cfg_attr(any(), cfg(windows))] fn platform() {});'):
            with self.subTest(code=code):
                self.assertFalse(has_platform_cfg('#![doc = ' + json.dumps('```rust\n' + code + '\n```') + ']'))

    def test_module_cfg_keeps_reachable_missing_files_uncertain(self):
        source = ('#[cfg(feature = "enabled")] '
                  '#[cfg_attr(windows, path = "win.rs")] mod platform;')
        problems = set()
        self.assertEqual(list(module_paths('a/src/lib.rs', source,
                                          sources={'a/src/win.rs': ''},
                                          uncertainties=problems)), ['a/src/win.rs'])
        self.assertIn('A module file is unavailable for analysis', problems)

    def test_module_cfg_guards_include_enclosing_declarations(self):
        source = ('#[cfg(windows)] mod outer { '
                  '#[cfg_attr(windows, path = "win.rs")] mod platform; }')
        problems = set()
        self.assertEqual(list(module_paths('a/src/lib.rs', source,
                                          sources={'a/src/outer/win.rs': ''},
                                          uncertainties=problems)), ['a/src/outer/win.rs'])
        self.assertFalse(problems)

    def test_macro_lookup_work_does_not_scan_unrelated_bindings_per_call(self):
        import rust_parser
        count = 60
        source = ''.join(f'fn item{index}() {{ include_str!("data{index}.txt"); }}'
                         for index in range(count))
        parsed = rust_parser.RustUnit(source)
        with patch.object(parsed, 'macro_imported_bindings', wraps=parsed.macro_imported_bindings) as lookup:
            self.assertEqual(len(list(rust_parser.macro_calls(parsed))), count)
        self.assertLessEqual(lookup.call_count, 4 * count)


class FailClosedSelectionTests(unittest.TestCase):
    def test_unmatched_macro_context_records_an_uncertain_binding(self):
        import select_platforms
        source = 'fn example() { reader!(); }'
        invocation = next(call for call, _ in select_platforms.macro_calls(select_platforms.rust_unit(source))
                          if call.value == 'reader')
        workspace = object.__new__(Workspace)
        context = (select_platforms.rust_unit('fn other() {}'), 0, 0, [])
        with patch.object(Workspace, 'parent_contexts', return_value={'a/lib.rs': context}):
            binding = workspace.library_macro_binding(
                'a/lib.rs', 'a', invocation, 'library', {'sources': {'a/lib.rs': source}})
        self.assertEqual(binding, ('reader', False))

    def test_deeper_quoted_fence_stays_inside_open_fence(self):
        for fence in ('```', '~~~'):
            with self.subTest(fence=fence):
                documentation = '\n'.join((
                    '> ' + fence + 'rust', '> > ' + fence, '> #[cfg(windows)]',
                    '> fn example() {}', '> ' + fence))
                self.assertTrue(has_platform_cfg('#![doc = ' + json.dumps(documentation) + ']'))

    def test_quoted_prose_inside_fence_is_not_ambiguous(self):
        for quote in ('', '> '):
            for inner in ('> An example quote', '> ```rust'):
                with self.subTest(quote=quote, inner=inner):
                    documentation = '\n'.join((
                        quote + '```markdown', quote + inner, quote + '```'))
                    self.assertFalse(has_platform_cfg('#![doc = ' + json.dumps(documentation) + ']'))


class RustOutstandingReviewTests(unittest.TestCase):
    def test_associated_path_view_reads_only_when_used(self):
        for use, expected in (('std::path::PathBuf::as_path(&p);', set()),
                              ('std::fs::read(std::path::PathBuf::as_path(&p));',
                               {'b/data/x.txt'})):
            with self.subTest(use=use):
                source = ('fn example() { let p = std::path::PathBuf::from('
                          '"../b/data/x.txt"); ' + use + ' }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertEqual(analysis.resolved_reads, expected)
                self.assertEqual(analysis.reads, expected)
                self.assertFalse(analysis.uncertainties)

    def test_read_only_standard_reference_calls_preserve_paths(self):
        for crate in ('std', 'core'):
            for call in ('mem::size_of_val(&mut p)', 'mem::align_of_val(&mut p)',
                         'mem::discriminant(&mut p)', 'ptr::eq(&p, &p)',
                         'hint::black_box(&mut p)'):
                with self.subTest(crate=crate, call=call):
                    source = ('fn example() { let mut p = String::from("../b/data/x.txt"); '
                              + crate + '::' + call + '; std::fs::read(p); }')
                    analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                    self.assertEqual(analysis.resolved_reads, {'b/data/x.txt'})
                    self.assertFalse(analysis.uncertainties)

    def test_eager_macro_deep_boolean_chain_keeps_first_read(self):
        source = ('fn example() { assert!({ let marker = 0; '
                  + ' || '.join(['std::fs::read("../b/data.txt").is_ok()'] + ['false'] * 70)
                  + ' }); }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertIn('b/data.txt', analysis.resolved_reads)

    def test_reassigned_standard_method_pointer_uses_current_target(self):
        source = ('fn redirect(p: &String) -> String { format!("../b/{p}.txt") } '
                  'fn example() { let p = String::from("input"); '
                  'let mut callback: fn(&String) -> String = String::clone; '
                  'callback = redirect; std::fs::read(callback(&p)); }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertIn('b/input.txt', analysis.resolved_reads)
        self.assertFalse(analysis.uncertainties)

    def test_absolute_join_clears_manifest_lexical_parent(self):
        source = ('fn example() { let path = std::path::Path::new('
                  'env!("CARGO_MANIFEST_DIR")).join("/b/.."); '
                  'std::fs::read(path.parent().unwrap().join("input.txt")); }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertFalse(analysis.uncertainties)

    def test_standard_capacity_and_query_calls_preserve_mutably_borrowed_paths(self):
        for constructor, path_type, view, read in (
                ('String::from("../b/data/x.txt")', 'String', 'as_str', 'std::fs::read(p);'),
                ('std::path::PathBuf::from("../b/data/x.txt")', 'std::path::PathBuf',
                 'as_path', 'std::fs::read(p);'),
                ('vec!["../b/data/x.txt"]', 'Vec', 'as_slice',
                 'for path in p { std::fs::read(path); }')):
            for operation in ('reserve(&mut p, 64)', 'reserve_exact(&mut p, 64)',
                              'shrink_to_fit(&mut p)', 'shrink_to(&mut p, 64)',
                              'try_reserve(&mut p, 64)', 'try_reserve_exact(&mut p, 64)',
                              'capacity(&mut p)', view + '(&mut p)'):
                with self.subTest(path_type=path_type, operation=operation):
                    source = ('fn example() { let mut p = ' + constructor + '; '
                              + path_type + '::' + operation + '; ' + read + ' }')
                    analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                    self.assertIn('b/data/x.txt', analysis.resolved_reads)
                    self.assertFalse(analysis.uncertainties)

    def test_lexical_parent_ancestors_keep_first_item_exact(self):
        prefix = ('fn example() { let path = std::path::Path::new('
                  'env!("CARGO_MANIFEST_DIR")).join(".."); ')
        for lookup in ('next()', 'nth(0)'):
            with self.subTest(lookup=lookup):
                source = (prefix + 'std::fs::read(path.ancestors().' + lookup
                          + '.unwrap().join("b/data/x.txt")); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertIn('b/data/x.txt', analysis.resolved_reads)
                self.assertFalse(analysis.uncertainties)
        for use in ('std::fs::read(path.ancestors().nth(1).unwrap());',
                    'std::fs::read(path.ancestors().skip(1).next().unwrap());',
                    'std::fs::read(path.ancestors().last().unwrap());',
                    'for parent in path.ancestors() { std::fs::read(parent); }',
                    'inspect(path.ancestors());'):
            with self.subTest(use=use):
                analysis = Analysis('a/tests/check.rs', prefix + use + ' }',
                                    'a', cwd_relative=True).run()
                self.assertTrue(analysis.uncertainties)

    def test_eager_macro_deep_boolean_chain_keeps_shallow_read(self):
        source = ('fn example() { assert!({ let marker = 0; '
                  + ' || '.join(['false'] * 70 + ['std::fs::read("../b/data.txt").is_ok()'])
                  + ' }); }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertIn('b/data.txt', analysis.resolved_reads)

    def test_if_condition_writes_reach_else_with_let_bindings_scoped_to_success(self):
        for initial, condition, consequence in (
                ('local.txt', '{ p = "../b/fixture.txt"; p.is_empty() }',
                 '{ p = "local.txt"; }'),
                ('local.txt', 'let Some(alias) = { p = "../b/fixture.txt"; None }', '{}'),
                ('../b/fixture.txt', 'let Some(p) = Some("local.txt")', '{}')):
            with self.subTest(condition=condition):
                source = ('fn example() { let mut p = "' + initial + '"; p.len(); if '
                          + condition + ' ' + consequence + ' else { std::fs::read(p); } }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertIn('b/fixture.txt', analysis.resolved_reads)

        source = ('fn example() { let mut p = "local.txt"; '
                  'if let Some(p) = { p = "../b/fixture.txt"; None } {} '
                  'else { std::fs::read(p); } }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertIn('A condition may write an outer binding hidden by a let pattern',
                      analysis.uncertainties)

    def test_let_chain_failure_preserves_path_before_later_condition_write(self):
        source = ('fn example() { let mut p = "../b/fixture.txt"; p.len(); '
                  'if let Some(_) = None::<u8> && { p = "local.txt"; true } {} '
                  'else { std::fs::read(p); } }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertTrue('b/fixture.txt' in analysis.resolved_reads or analysis.uncertainties)

    def test_match_guard_writes_make_later_arm_analysis_uncertain(self):
        source = ('fn example() { let mut p = "local.txt"; match 0 { '
                  '_ if { p = "../b/fixture.txt"; false } => {}, '
                  '_ => { std::fs::read(p); } } }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertIn('A match guard may change bindings visible to later arms',
                      analysis.uncertainties)

    def test_zero_argument_method_function_candidates_are_indexed_once(self):
        visits = 0

        class CountingFunctions(dict):
            def values(self):
                nonlocal visits
                for function in super().values():
                    visits += 1
                    yield function

        count = 64
        source = (''.join(f'fn helper{index}() {{}}' for index in range(count))
                  + 'fn example() { ' + 'p.len();' * count + ' }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True)
        analysis.function_nodes = CountingFunctions(analysis.function_nodes)
        for call in analysis.by_kind['call_expression']:
            analysis.evaluate(analysis.unit.expr(call),
                              {'p': Value(text='local.txt', text_kind='string')})
        self.assertLessEqual(visits, 2 * len(analysis.function_nodes))
        self.assertFalse(analysis.uncertainties)

    def test_memory_reference_arguments_without_file_access_are_not_reads(self):
        for crate in ('std', 'core'):
            for operation in ('replace(&mut path, "../b/data/x.txt")',
                              'swap(&mut path, &mut other)', 'take(&mut path)'):
                with self.subTest(crate=crate, operation=operation):
                    source = ('fn example() { let mut path = "../b/data/old.txt"; '
                              'let mut other = "local.txt"; ' + crate + '::mem::'
                              + operation + '; }')
                    analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                    self.assertIn('A memory operation may write through a mutable reference',
                                  analysis.uncertainties)
                    self.assertFalse(analysis.reads)
                    self.assertFalse(analysis.resolved_reads)

    def test_escaped_cargo_paths_keys_make_configuration_uncertain(self):
        from select_platforms import patch_tables_possible

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ('config', 'config.toml'):
                for key in (r'"\u0070aths"', r'"\U00000070aths"'):
                    with self.subTest(name=name, key=key):
                        config = root / name
                        config.write_text(key + ' = ["../replacement"]\n', encoding='utf-8')
                        uncertainties = set()
                        self.assertTrue(patch_tables_possible(config, uncertainties))
                        self.assertIn('Cargo paths overrides may redirect workspace dependencies',
                                      uncertainties)

    def test_indented_literal_text_fence_does_not_consume_later_rust_fence(self):
        from rust_parser import rust_doc_blocks

        code = '#[cfg(windows)]\nfn example() {}'
        for container, continuation in (('', ''), ('> ', '> '), ('- item\n', '  '),
                                        ('> - item\n', '>   ')):
            for indent in ('    ', '        ', '\t\t'):
                for fence in ('```', '~~~'):
                    with self.subTest(container=container, indent=indent, fence=fence):
                        prefix = container if container.endswith('\n') else ''
                        documentation = (prefix + continuation + indent + fence + 'text\n'
                                         + continuation + indent + 'A literal fence\n'
                                         + continuation + '\n' + continuation + fence + 'rust\n'
                                         + '\n'.join(continuation + line for line in code.splitlines())
                                         + '\n' + continuation + fence)
                        self.assertIn(code, list(rust_doc_blocks(documentation)))
                        source = '\n'.join('/// ' + line for line in documentation.splitlines())
                        self.assertTrue(has_platform_cfg(source + '\npub fn documented() {}'))

    def test_inactive_cfg_attr_range_lookups_have_bounded_comparisons(self):
        from dataclasses import replace
        import rust_parser

        comparisons = 0

        class Offset(int):
            def __le__(self, other):
                nonlocal comparisons
                comparisons += 1
                return int(self) <= int(other)

            def __lt__(self, other):
                nonlocal comparisons
                comparisons += 1
                return int(self) < int(other)

            def __gt__(self, other):
                nonlocal comparisons
                comparisons += 1
                return int(self) > int(other)

        count = 200
        source = ''.join(
            f'#[cfg_attr(any(), doc = include_str!("hidden{index}.txt"))] '
            f'fn item{index}() {{ include_str!("visible{index}.txt"); }}\n'
            for index in range(count))
        parsed = rust_parser.RustUnit(source)
        original_tokens = rust_parser.tokens

        def counted_tokens(*args, **kwargs):
            return [replace(token, start=Offset(token.start), end=Offset(token.end))
                    for token in original_tokens(*args, **kwargs)]

        with patch.object(rust_parser, 'tokens', side_effect=counted_tokens):
            calls = list(rust_parser.macro_calls(parsed))
        self.assertEqual(len(calls), count)
        self.assertTrue(all(call.value == 'include_str' for call, _ in calls))
        self.assertTrue(all('visible' in arguments[0].value for _, arguments in calls))
        self.assertLess(comparisons, 80 * count)
        with patch.object(rust_parser, 'tokens', side_effect=AssertionError('index was rebuilt')):
            starts, ranges = rust_parser.inactive_cfg_attr_index(parsed)
        self.assertEqual(len(starts), count)
        self.assertEqual(len(ranges), count)

    def test_nested_inactive_cfg_attr_ranges_keep_live_macros(self):
        import rust_parser

        source = ('#[cfg_attr(any(), cfg_attr(any(), doc = include_str!("hidden.txt")))] '
                  'fn example() { include_str!("visible.txt"); }')
        calls = list(rust_parser.macro_calls(rust_parser.RustUnit(source)))
        self.assertEqual([arguments[0].value for _, arguments in calls], ['"visible.txt"'])

    def test_cargo_paths_overrides_make_platform_selection_uncertain(self):
        from select_platforms import patch_tables_possible

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ('config', 'config.toml'):
                for key in ('paths', '"paths"', "'paths'"):
                    with self.subTest(name=name, key=key):
                        config = root / name
                        config.write_text(key + ' = ["../replacement"]\n', encoding='utf-8')
                        self.assertTrue(patch_tables_possible(config))
                        with patch('select_platforms.cargo_patch_sources', return_value=[config]):
                            workspace = Workspace(root, {'packages': [], 'workspace_members': []})
                        self.assertTrue(workspace.uncertainties)
                        workspace.compiled_sources(())
                        compiled = workspace.compiled_sources(())
                        repo = SimpleNamespace(workspace=workspace, compiled=compiled)
                        self.assertTrue(platform_change(['a/src/lib.rs'], (), (), (), repo)[0])

    def test_move_closure_copy_writes_do_not_overwrite_outer_paths(self):
        for body in ('(move || { path = "local.txt"; })();',
                     'let mut change = move || { path = "local.txt"; }; change();',
                     'let mut alias = &mut path; (move || { *alias = "local.txt"; })();'):
            with self.subTest(body=body):
                source = ('fn example() { let mut path = "../b/fixture.txt"; '
                          + body + ' std::fs::read(path); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertTrue('b/fixture.txt' in analysis.resolved_reads or analysis.uncertainties)

    def test_stored_mutable_scalar_alias_writes_make_analysis_uncertain(self):
        for initial, assignment, use in (
                ('"local.txt"', '"../b/fixture.txt"', 'std::fs::read(path)'),
                ('0', '1', 'std::fs::read(format!("../b/{path}.txt"))')):
            with self.subTest(initial=initial):
                source = ('fn example() { let mut path = ' + initial
                          + '; let alias = &mut path; *alias = ' + assignment + '; ' + use + '; }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertTrue(analysis.uncertainties)

    def test_outer_write_before_shadowing_let_reaches_later_read(self):
        for block in ('{ path = "../b/fixture.txt"; let path = "local.txt"; }',
                      '{ let path = { path = "../b/fixture.txt"; "local.txt" }; }',
                      '{ path = "../b/fixture.txt"; let (path, _) = ("local.txt", 0); }'):
            with self.subTest(block=block):
                source = ('fn example() { let mut path = "local.txt"; ' + block
                          + ' std::fs::read(path); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertTrue('b/fixture.txt' in analysis.resolved_reads or analysis.uncertainties)

    def test_block_local_value_items_preserve_outer_paths(self):
        for item in ('const path: &str = "local.txt";',
                     'static path: &str = "local.txt";', 'fn path() {}'):
            with self.subTest(item=item):
                source = ('fn example() { let path = "../b/fixture.txt"; path.len(); '
                          '{ ' + item + ' } '
                          'std::fs::read(path); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertIn('b/fixture.txt', analysis.resolved_reads)

    def test_disabled_block_item_does_not_hide_outer_assignment(self):
        source = ('fn example() { let mut path = "local.txt"; '
                  '{ #[cfg(any())] const path: &str = "unused.txt"; '
                  'path = "../b/fixture.txt"; path.len(); } std::fs::read(path); }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertIn('b/fixture.txt', analysis.resolved_reads)

    def test_conditional_block_item_does_not_hide_outer_assignment(self):
        for item in ('const path: &str = "unused.txt";',
                     'static path: &str = "unused.txt";', 'fn path() {}'):
            with self.subTest(item=item):
                source = ('fn example() { let mut path = "local.txt"; '
                          '{ #[cfg(not(unix))] ' + item
                          + ' #[cfg(unix)] path = "../b/fixture.txt"; path.len(); } '
                          'std::fs::read(path); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertTrue('b/fixture.txt' in analysis.resolved_reads or analysis.uncertainties)

    def test_conditional_block_item_without_outer_binding_is_certain(self):
        for item in ('const helper: &str = "unused.txt";', 'fn helper() {}'):
            with self.subTest(item=item):
                source = ('fn example() { let path = "../b/fixture.txt"; '
                          '{ #[cfg(unix)] ' + item + ' } std::fs::read(path); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertIn('b/fixture.txt', analysis.resolved_reads)
                self.assertFalse(analysis.uncertainties)

    def test_unrelated_block_items_preserve_exact_block_result(self):
        for item in ('const OTHER: usize = 0;', 'fn other() {}'):
            with self.subTest(item=item):
                source = ('fn example() { let p = { ' + item
                          + ' concat!(env!("CARGO_MANIFEST_DIR"), "/../b/fixture.txt") }; '
                          'p.len(); std::fs::read(p); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertIn('b/fixture.txt', analysis.resolved_reads)

    def test_memory_reference_writes_make_analysis_uncertain(self):
        for crate in ('std', 'core'):
            for operation in ('replace(&mut path, "../b/fixture.txt")',
                              'swap(&mut path, &mut other)', 'take(&mut path)'):
                with self.subTest(crate=crate, operation=operation):
                    source = ('fn example() { let mut path = "local.txt"; '
                              'let mut other = "../b/fixture.txt"; ' + crate + '::mem::'
                              + operation + '; std::fs::read(path); }')
                    analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                    self.assertTrue(analysis.uncertainties)

    def test_filesystem_copy_records_its_source_read(self):
        for call, imports in (('std::fs::copy', ''),
                              ('copy_file', 'use std::fs::copy as copy_file;')):
            with self.subTest(call=call):
                source = (imports + ' fn example() { ' + call
                          + '("../b/fixture.txt", "../c/output.txt"); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertIn('b/fixture.txt', analysis.resolved_reads)
                self.assertFalse(analysis.uncertainties)

    def test_filesystem_copy_with_unbounded_query_source_is_uncertain(self):
        source = ('struct Fixture { path: &\'static str } '
                  'impl Fixture { fn count(&self) -> &str { self.path } } '
                  'fn example() { let p = "../b/fixture.txt"; p.len(); '
                  'let fixture = Fixture { path: p }; '
                  'std::fs::copy(fixture.count(), "local.txt"); }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertTrue(analysis.uncertainties)

    def test_filesystem_copy_requires_a_verified_callee(self):
        for setup, call in (
                ('let mut copy_file: fn(&str, &str) -> std::io::Result<u64> = std::fs::copy; '
                 'if flag { copy_file = |_, _| Ok(0); }', 'copy_file'),
                ('macro_rules! redirect { () => { use crate::replacement as std; }; } '
                 'redirect!();', 'std::fs::copy')):
            with self.subTest(call=call):
                source = ('fn example(flag: bool) { ' + setup + ' ' + call
                          + '("../b/fixture.txt", "../c/output.txt"); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertNotIn('b/fixture.txt', analysis.resolved_reads)
                self.assertNotIn('c/output.txt', analysis.resolved_reads)
                self.assertTrue(analysis.uncertainties)

    def test_filesystem_copy_consumes_destination_without_reading_it(self):
        source = 'fn example() { std::fs::copy("local.txt", "../c/output.txt"); }'
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertNotIn('c/output.txt', analysis.reads)
        self.assertNotIn('c/output.txt', analysis.resolved_reads)
        self.assertFalse(analysis.uncertainties)

    def test_set_current_dir_already_keeps_platform_selection_uncertain(self):
        for call in ('std::env::set_current_dir("../b")',
                     '{ use std::env::set_current_dir as change; change("../b") }'):
            with self.subTest(call=call):
                source = 'fn example() { ' + call + '; std::fs::read("fixture.txt"); }'
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertTrue(analysis.uncertainties)

    def test_process_id_reads_do_not_make_analysis_uncertain(self):
        for call in ('std::process::id()', '::std::process::id()',
                     '{ use std::process::id as pid; pid() }'):
            with self.subTest(call=call):
                source = 'fn example() { let value = ' + call + '; }'
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertFalse(analysis.uncertainties)
                self.assertFalse(analysis.reads)
        source = 'mod std {} fn example() { std::process::id(); }'
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
        self.assertTrue(analysis.uncertainties)

    def test_closure_invocation_without_captured_bindings_is_uncertain(self):
        for body in ('std::fs::read(path)', 'std::fs::read(format!("{path}"))',
                     '{ path = "../b/fixture.txt"; }'):
            with self.subTest(body=body):
                source = ('fn example() { let mut path = "local.txt"; '
                          'let mut read = || ' + body + '; path = "../b/fixture.txt"; read(); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True)
                closure, = analysis.unit.by_kind['closure_expression']
                call = next(node for node in analysis.unit.by_kind['call_expression']
                            if analysis.unit.text(field(node, 'function')) == 'read')
                analysis.evaluate(analysis.unit.expr(call), {'read': Value(function=closure)})
                self.assertTrue(analysis.uncertainties)

    def test_closure_declarations_do_not_require_outer_captures(self):
        for body in ('let p = "local.txt"; p.len();',
                     'let (p, _) = ("local.txt", 0); p.len();',
                     'let read = |p: &str| p.len(); read("local.txt");',
                     'if let Some(p) = Some("local.txt") { p.len(); }'):
            with self.subTest(body=body):
                source = ('fn example() { let p = "outer.txt"; '
                          'let read = || { ' + body + ' }; read(); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True)
                closure = min(analysis.unit.by_kind['closure_expression'],
                              key=lambda node: node.start_byte)
                call = next(node for node in analysis.unit.by_kind['call_expression']
                            if analysis.unit.text(field(node, 'function')) == 'read'
                            and node.start_byte > closure.end_byte)
                analysis.evaluate(analysis.unit.expr(call), {'read': Value(function=closure)})
                self.assertFalse(analysis.uncertainties)

    def test_closure_capture_ancestor_scan_obeys_work_budget(self):
        import rust_parser

        budget = 1024
        source = 'fn example() { let read = || ' + ' + '.join(['p'] * 200) + '; }'
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True)
        closure, = analysis.unit.by_kind['closure_expression']
        with patch('rust_parser.MAX_WORK_STEPS', budget), \
                patch('rust_parser.field', wraps=rust_parser.field) as fields, \
                patch.object(analysis, 'evaluate', return_value=rust_parser.UNKNOWN):
            analysis.invoke(closure, (), {})
        self.assertIn('Rust path analysis exceeded its work budget', analysis.uncertainties)
        self.assertLess(fields.call_count, 4 * budget)

    def test_closure_capture_shadowed_binding_lookups_obey_work_budget(self):
        import rust_parser

        source = ('fn example() { ' + 'let path = "local.txt"; ' * 2000
                  + 'let read = || { ' + 'path; ' * 2000 + '}; read(); }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True)
        closure, = analysis.unit.by_kind['closure_expression']
        call, = analysis.unit.by_kind['call_expression']
        analysis.evaluation_position = call.start_byte
        with patch('rust_parser.MAX_WORK_STEPS', 20000), \
                patch.object(analysis.unit, 'visible', wraps=analysis.unit.visible) as visible, \
                patch.object(analysis, 'evaluate', return_value=rust_parser.UNKNOWN):
            analysis.invoke(closure, (), {'path': Value(text='local.txt')})
        self.assertIn('Rust path analysis exceeded its work budget', analysis.uncertainties)
        self.assertLess(visible.call_count, 2000)

    def test_closure_capture_preserves_its_lexical_binding_after_shadowing(self):
        for shadow in ('let path = std::path::Path::new("..").join("b/fixture.txt");',
                       'let (path, _) = (std::path::Path::new("..").join("b/fixture.txt"), 0);'):
            with self.subTest(shadow=shadow):
                source = ('fn example() { let path = "local.txt"; '
                          'let read = || std::fs::read(path); ' + shadow + ' read(); }')
                analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True).run()
                self.assertTrue('b/fixture.txt' not in analysis.resolved_reads or analysis.uncertainties)

    def test_closure_writes_without_captured_parameters_are_uncertain(self):
        source = ('fn example(mut path: &str) { '
                  'let mut change = || { path = "../b/fixture.txt"; }; change(); }')
        analysis = Analysis('a/tests/check.rs', source, 'a', cwd_relative=True)
        closure, = analysis.unit.by_kind['closure_expression']
        call, = analysis.unit.by_kind['call_expression']
        analysis.evaluate(analysis.unit.expr(call), {'change': Value(function=closure)})
        self.assertTrue(analysis.uncertainties)


class AnalysisFailureTests(unittest.TestCase):
    def test_an_analysis_error_marks_the_analysis_uncertain(self):
        import contextlib
        import io

        from rust_parser import analyze

        output = io.StringIO()
        with patch.object(Analysis, 'run', side_effect=ValueError('unexpected shape')), \
                contextlib.redirect_stdout(output):
            analysis = analyze('a/build.rs', 'fn main() {}', 'a')
        self.assertTrue(analysis.uncertainties)
        self.assertIn('::warning file=a/build.rs::', output.getvalue())
        output = io.StringIO()
        with patch.object(Analysis, 'run', side_effect=ValueError('unexpected shape')), \
                contextlib.redirect_stdout(output):
            analyze('a/x,y:z.rs', 'fn main() {}', 'a')
        self.assertIn('::warning file=a/x%2Cy%3Az.rs::', output.getvalue())

    def test_an_include_evaluation_error_marks_the_include_uncertain(self):
        import contextlib
        import io

        uncertainties = set()
        output = io.StringIO()
        with patch.object(Analysis, 'evaluate', side_effect=ValueError('unexpected shape')), \
                contextlib.redirect_stdout(output):
            paths = list(include_paths('a/src/lib.rs', 'const X: &str = include_str!("x.txt");',
                                       directory='a', uncertainties=uncertainties))
        self.assertEqual(paths, [])
        self.assertIn('An include path cannot be evaluated', uncertainties)
        self.assertIn('::warning file=a/src/lib.rs::', output.getvalue())

    def test_byte_char_literals_keep_both_quotes(self):
        self.assertEqual(blank_literals("let a = b'x'; let c = 'y';"),
                         "let a = b' '; let c = ' ';")


if __name__ == '__main__':
    unittest.main()
