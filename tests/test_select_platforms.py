"""The platform-leg selector, run on a small git repository with a stand-in cargo."""
from pathlib import Path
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
        bin_dir = Path(self.temp.name, 'bin')
        bin_dir.mkdir()
        self.write_metadata()
        cargo = bin_dir / 'cargo'
        cargo.write_text(f'#!/bin/sh\ncat "{self.temp.name}/metadata.json"\n')
        cargo.chmod(0o755)
        self.path = f'{bin_dir}:{os.environ["PATH"]}'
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
        self.write(path, (self.repo / path).read_text() + '// changed\n' if (self.repo / path).exists() else 'new\n')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'change')

    def invoke(self, event='pull_request', labels=(), crates='', paths='', docs='', select=SELECT,
               select_tests='true', shard_members=''):
        output = Path(self.temp.name, 'output')
        output.write_text('')
        result = subprocess.run(
            [sys.executable, str(SCRIPT), '--os', EVERY, '--select-os', select, '--label', 'full-ci',
             '--crates', crates, '--paths', paths, '--docs', docs, '--select-tests', select_tests,
             '--shard-members', shard_members],
            cwd=self.repo, capture_output=True, text=True,
            env={**os.environ, 'PATH': self.path, 'EVENT': event, 'LABELS': json.dumps(list(labels)),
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
        # b/c/x.rs is the target only where shared.rs compiles as an ordinary module, and only
        # #[path] loads it here, so no member reads b/c/x.rs.
        contexts = self.workspace.compile_contexts(sources)
        self.assertEqual(contexts['b/src/shared.rs'], {'a': {'c/x.rs'}, 'b': {'c/x.rs'}})
        self.assertEqual(self.workspace.undeclared_reads(sources), [])

    def test_a_file_only_path_loads_has_no_ordinary_module_targets(self):
        sources = {'a/src/lib.rs': '#[path = "shared.rs"] mod shared;', 'a/src/shared.rs': 'mod inner;',
                   'a/src/inner.rs': '', 'a/src/shared/inner.rs': ''}
        for path, source in sources.items():
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(source)
        contexts = self.workspace.compile_contexts(sources)
        self.assertEqual(contexts['a/src/shared.rs'], {'a': {'a/src/inner.rs'}})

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

    def test_raw_path_attributes_are_not_manifest_relative_reads(self):
        for hashes in ('', '#', '##'):
            with self.subTest(hashes=hashes):
                source = ('const D: &str = env!("CARGO_MANIFEST_DIR");\n'
                          f'#[path = r{hashes}"../b/x.rs"{hashes}] mod x;')
                self.assertEqual(list(relative_paths('a/src/lib.rs', source, 'a')), [])
                self.assertEqual(list(module_paths('a/src/lib.rs', source)), ['a/b/x.rs'])


class ModulePathTests(unittest.TestCase):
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


class GateSelectJobTests(unittest.TestCase):
    def test_every_job_reads_its_legs_from_the_select_job_or_os(self):
        for name in ('build', 'lint', 'gate'):
            with self.subTest(job=name):
                job = GATE['jobs'][name]
                self.assertIn('select', job['needs'])
                self.assertEqual(job['strategy']['matrix']['os'], '${{ fromJSON(needs.select.outputs.os || inputs.os) }}')
                self.assertTrue(job['if'].startswith("${{ !cancelled() && needs.select.result != 'failure'"), job['if'])

    def test_select_runs_only_with_select_os_select_tests_shards_or_an_archive(self):
        select = GATE['jobs']['select']
        self.assertEqual(select['if'], "(inputs.select-os != '' && inputs.select-os != '[]') || inputs.select-tests"
                                       " || inputs.shard-members != '' || inputs.test-shards != 0"
                                       " || inputs.archive-command != '' || inputs.shard-archives")
        inputs = GATE['on']['workflow_call']['inputs']
        self.assertEqual(inputs['select-os']['default'], '[]')
        self.assertEqual((inputs['select-tests']['type'], inputs['select-tests']['default']), ('boolean', 'false'))
        self.assertEqual(inputs['shard-members']['default'], '')
        checkout = next(s for s in select['steps'] if 'actions/checkout' in s.get('uses', ''))
        self.assertEqual(checkout['with']['fetch-depth'], '2')
        # select-tests alone checks out the pull request and runs the selection.
        runs = "(inputs.select-os != '' && inputs.select-os != '[]') || inputs.select-tests"
        self.assertEqual(checkout['if'], f"github.event_name == 'pull_request' && ({runs})")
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
