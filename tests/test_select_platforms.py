"""The platform-leg selector, run on a small git repository with a stand-in cargo."""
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
    def test_many_cfg_attr_paths_have_bounded_work(self):
        source = ''.join(f'#[cfg_attr(feature = "p{i}", path = "alt{i}")]\n' for i in range(25))
        source += 'mod outer { #[path = "child.rs"] mod child; }'
        previous = sys.gettrace()
        steps = 0

        def trace(frame, event, arg):
            nonlocal steps
            if frame.f_code.co_filename == str(SCRIPT) and event == 'line':
                steps += 1
                if steps > 100000:
                    raise AssertionError('Module path selection exceeded the work budget')
            return trace

        try:
            sys.settrace(trace)
            paths = list(module_paths('a/src/lib.rs', source))
        finally:
            sys.settrace(previous)
        expected = {'a/src/outer/child.rs'} | {f'a/src/alt{i}/child.rs' for i in range(25)}
        self.assertEqual(set(paths), expected)
        self.assertEqual(len(paths), len(expected))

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
        with patch('select_platforms._closing', wraps=select_platforms._closing) as closing:
            self.assertTrue(select_platforms._inline_glob_supplies(text, f'a{levels}::*', (), 'std'))
        self.assertLessEqual(closing.call_count, 4 * (levels + 1))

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
        starts = {'gate': "${{ !cancelled() && (needs.select.result != 'failure' || inputs.test-shards == 0)"}
        for name in ('build', 'lint', 'gate'):
            with self.subTest(job=name):
                job = GATE['jobs'][name]
                self.assertIn('select', job['needs'])
                self.assertEqual(job['strategy']['matrix']['os'], '${{ fromJSON(needs.select.outputs.os || inputs.os) }}')
                start = starts.get(name, "${{ !cancelled() && needs.select.result != 'failure'")
                self.assertTrue(job['if'].startswith(start), job['if'])

    def test_select_runs_only_with_select_os_select_tests_shards_an_archive_or_a_split_warm(self):
        select = GATE['jobs']['select']
        self.assertEqual(select['if'], "(inputs.select-os != '' && inputs.select-os != '[]') || inputs.select-tests"
                                       " || inputs.shard-members != '' || inputs.test-shards != 0"
                                       " || inputs.archive-command != '' || inputs.shard-archives || inputs.warm-split")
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


if __name__ == '__main__':
    unittest.main()
