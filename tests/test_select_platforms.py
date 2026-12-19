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
               select_tests='true', shard_members='', inert_workflows='false', inert_paths=''):
        output = Path(self.temp.name, 'output')
        output.write_text('')
        result = subprocess.run(
            [sys.executable, str(SCRIPT), '--os', EVERY, '--select-os', select, '--label', 'full-ci',
             '--crates', crates, '--paths', paths, '--docs', docs, '--select-tests', select_tests,
             '--shard-members', shard_members, '--inert-workflows', inert_workflows, '--inert-paths', inert_paths],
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

    RELEASE = 'name: release\non:\n  push:\n    tags: ["v*"]\n  workflow_dispatch:\njobs: {}\n'
    ON_PULL_REQUESTS = 'name: checks\non: [push, pull_request]\njobs: {}\n'

    def commit(self, files, remove=()):
        """One commit that writes `files` ({path: text}) and removes `remove`."""
        for path, text in files.items():
            self.write(path, text)
        for path in remove:
            (self.repo / path).unlink()
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'change')

    def inert_selection(self, **kwargs):
        """(legs, tests, test filter) with inert workflows on."""
        fields = self.run_select(inert_workflows='true', **kwargs)
        return fields['os'], fields['tests'], fields['filter']

    def test_inert_workflows_are_off_by_default(self):
        self.commit({'.github/workflows/release.yml': self.RELEASE})
        fields = self.run_select()
        self.assertEqual((fields['os'], fields['tests']), (ALL, 'all'))

    def test_a_workflow_that_runs_in_no_pull_request_is_not_build_setup(self):
        for name, text in (('release.yml', self.RELEASE),
                           ('nightly.yaml', 'on:\n  schedule:\n    - cron: "0 3 * * *"\njobs: {}\n'),
                           ('notify.yml', '"on": release\njobs: {}\n'),
                           ('dispatch.yml', 'on:\n  workflow_run:\n    workflows: [CI]\njobs: {}\n'),
                           # Aliases: a cycle, and nested repeats, each read once.
                           ('cycle.yml', 'on: workflow_dispatch\nenv: &loop {SELF: *loop}\njobs: {}\n'),
                           ('repeats.yml', 'on: workflow_dispatch\na: &a [x, x, x, x, x, x, x, x]\n'
                            + ''.join(f'{chr(98 + i)}: &{chr(98 + i)} [' + ', '.join([f'*{chr(97 + i)}'] * 8) + ']\n'
                                      for i in range(8)) + 'jobs: {}\n')):
            with self.subTest(name=name):
                self.commit({f'.github/workflows/{name}': text})
                self.assertEqual(self.inert_selection(), (LINUX, 'none', 'none()'))
                self.assertIn(f'not build setup: .github/workflows/{name}', self.invoke(inert_workflows='true')[0].stdout)

    def test_a_workflow_that_can_run_in_a_pull_request_stays_build_setup(self):
        for number, text in enumerate((self.ON_PULL_REQUESTS,
                     'on:\n  pull_request_target:\njobs: {}\n',
                     'on: merge_group\njobs: {}\n',
                     'on:\n  workflow_call:\njobs: {}\n',
                     # A gate caller, whatever its triggers.
                     'on: workflow_dispatch\njobs:\n  gate:\n    uses: storytold/craft-common-actions/.github/workflows/gate.yml@main\n',
                     # A gate caller that spells the path with an escape only the loaded value shows.
                     'on: workflow_dispatch\njobs:\n  gate:\n    uses: "storytold/craft-common-actions/.github/'
                     'workflows/gate\\u002eyml@main"\n',
                     # Triggers that cannot be read.
                     'on: [push\n', 'jobs: {}\n', 'on: {}\njobs: {}\n', 'on: [{push: {}}]\n', '- on\n')):
            # A new file each time: only this text decides, with no earlier side to lean on.
            with self.subTest(text=text):
                self.commit({f'.github/workflows/w{number}.yml': text})
                self.assertEqual(self.inert_selection(), (ALL, 'all', 'all()'))
        self.commit({'.github/workflows/last.yml': self.RELEASE})
        self.assertEqual(self.inert_selection()[0], LINUX)

    def test_a_workflow_is_inert_only_on_both_sides_of_the_change(self):
        self.commit({'.github/workflows/w.yml': self.ON_PULL_REQUESTS})
        self.commit({'.github/workflows/w.yml': self.RELEASE})
        self.assertEqual(self.inert_selection()[0], ALL)
        self.commit({'.github/workflows/w.yml': self.ON_PULL_REQUESTS})
        self.assertEqual(self.inert_selection()[0], ALL)
        self.commit({'.github/workflows/w.yml': self.RELEASE})
        self.commit({'.github/workflows/w.yml': self.RELEASE + '# changed\n'})
        self.assertEqual(self.inert_selection()[0], LINUX)
        self.commit({}, remove=['.github/workflows/w.yml'])
        self.assertEqual(self.inert_selection()[0], LINUX)

    def test_only_regular_workflow_files_of_a_reasonable_size_are_inert(self):
        for path, text in (('.github/workflows/nested/w.yml', self.RELEASE),
                           ('.github/workflows/w.json', self.RELEASE),
                           ('.github/actions/a/action.yml', self.RELEASE),
                           ('.github/workflows/big.yml', self.RELEASE + '#' * (256 * 1024) + '\n')):
            with self.subTest(path=path):
                self.commit({path: text})
                self.assertEqual(self.inert_selection()[0], ALL)
        self.write('release.yml', self.RELEASE)
        (self.repo / '.github/workflows/link.yml').symlink_to('../../release.yml')
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'link')
        self.assertEqual(self.inert_selection()[0], ALL)

    def test_an_inert_workflow_leaves_the_other_changes_to_decide(self):
        self.commit({'.github/workflows/release.yml': self.RELEASE, 'crates/plat/src/lib.rs': '#[cfg(windows)]\nfn g() {}\n'})
        self.assertEqual(self.inert_selection()[0], ALL)
        self.commit({'.github/workflows/release.yml': self.RELEASE + '# again\n', 'crates/geom/src/lib.rs': 'fn h() {}\n'})
        self.assertEqual(self.inert_selection(), (LINUX, 'some', 'package(=geom) | package(=shape)'))
        self.commit({'.github/workflows/release.yml': self.RELEASE + '# once more\n', 'docs/guide.md': 'x\n'})
        self.assertEqual(self.inert_selection(paths='.github/workflows/release.yml')[:2], (ALL, 'all'))

    def test_inert_paths_are_not_build_setup(self):
        self.commit({'.github/nightly-signing-policy.json': '{}\n'})
        self.assertEqual(self.run_select()['os'], ALL)
        fields = self.run_select(inert_paths='.github/nightly-*.json')
        self.assertEqual((fields['os'], fields['tests']), (LINUX, 'none'))
        self.assertEqual(self.run_select(inert_paths='.github/nightly-*.json', paths='.github/*')['os'], ALL)
        result, _ = self.invoke(inert_paths='.github/x.json\nCargo.lock')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('inert-paths globs must start with .github/: Cargo.lock', result.stderr)

    def test_an_inert_file_runs_the_tests_of_the_members_that_declare_a_read_of_it(self):
        self.commit({'.github/policy.json': '{}\n'})
        self.crates['geom'] = ([], ['.github/policy.json'])
        self.write_metadata()
        self.commit({'.github/policy.json': '{"changed": true}\n'})
        fields = self.run_select(inert_paths='.github/policy.json')
        self.assertEqual((fields['os'], fields['tests'], fields['filter']),
                         (LINUX, 'some', 'package(=geom) | package(=shape)'))

    def test_a_member_that_reads_an_inert_workflow_must_declare_it(self):
        nightly = '.github/workflows/nightly.yml'
        self.commit({nightly: self.RELEASE,
                     'crates/geom/src/lib.rs': 'pub const W: &str = include_str!("../../../.github/workflows/nightly.yml");\n'})
        self.commit({nightly: self.RELEASE + '# changed\n'})
        result, _ = self.invoke(inert_workflows='true')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('undeclared or stale cross-member reads', result.stderr)
        self.crates['geom'] = ([], [nightly])
        self.write_metadata()
        self.assertEqual(self.inert_selection(), (LINUX, 'some', 'package(=geom) | package(=shape)'))

    def test_the_changed_files_are_an_output(self):
        self.commit({'crates/leaf/src/lib.rs': 'pub fn f() {}\n', 'docs/new guide.md': 'x\n', 'odd\nname.md': 'x\n'},
                    remove=['crates/old/src/lib.rs'])
        fields = self.run_select()
        self.assertEqual(sorted(json.loads(fields['changed-files'])),
                         ['crates/leaf/src/lib.rs', 'crates/old/src/lib.rs', 'docs/new guide.md', 'odd\nname.md'])
        self.assertEqual((fields['changed-files-count'], fields['changed-files-status']), ('4', 'ok'))
        self.assertIn('changed files: 4 (ok)', self.invoke()[0].stdout)

    def test_the_changed_files_are_unknown_off_pull_requests_and_with_the_label(self):
        self.change('crates/leaf/src/lib.rs')
        for kwargs in ({'event': 'push'}, {'labels': ['full-ci']}):
            with self.subTest(**kwargs):
                fields = self.run_select(**kwargs)
                self.assertEqual((fields['changed-files'], fields['changed-files-count'], fields['changed-files-status']),
                                 ('[]', '', 'unknown'))

    def test_a_failed_diff_is_unknown_and_an_empty_one_is_ok(self):
        # The base commit has no parent, so there is no diff to read.
        fields = self.run_select()
        self.assertEqual((fields['changed-files'], fields['changed-files-count'], fields['changed-files-status']),
                         ('[]', '', 'unknown'))
        self.git('commit', '-q', '--allow-empty', '-m', 'empty')
        fields = self.run_select()
        self.assertEqual((fields['changed-files'], fields['changed-files-count'], fields['changed-files-status']),
                         ('[]', '0', 'ok'))

    def test_a_long_changed_file_list_is_truncated_not_cut(self):
        self.commit({f'docs/{"n" * 200}-{i}.md': 'x\n' for i in range(120)})
        fields = self.run_select()
        self.assertEqual((fields['changed-files'], fields['changed-files-count'], fields['changed-files-status']),
                         ('[]', '120', 'truncated'))

    def test_pushes_run_everything_with_inert_workflows(self):
        self.commit({'.github/workflows/release.yml': self.RELEASE})
        self.assertEqual(self.inert_selection(event='push'), (ALL, 'all', 'all()'))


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
            target.write_text(text)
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

    def test_a_build_script_reads_relative_to_its_member(self):
        text = 'fn main() { std::fs::read("../b/data/x.txt").ok(); }\n'
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', 'b/data/x.txt', 'a')])
        workspace, sources = self.two_members('a/build.rs', text, {'a': ['b/data']}, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [])

    def test_a_module_of_a_build_script_reads_relative_to_its_member(self):
        workspace, sources = self.two_members('a/build.rs', 'mod helper;\nfn main() { helper::run(); }\n',
                                              kind='custom-build')
        sources['a/helper.rs'] = 'pub fn run() { std::fs::read("../b/data/x.txt").ok(); }\n'
        Path('a/helper.rs').write_text(sources['a/helper.rs'])
        self.assertEqual(workspace.undeclared_reads(sources), [('a/helper.rs', 'b/data/x.txt', 'a')])

    def test_a_table_in_a_file_that_a_renamed_include_may_load_stays_a_read(self):
        # A build script that loads the test file with `include!` under another name, or with a path
        # that is not one literal, sees the table.
        table = 'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { assert_eq!(STEPS.len(), 1); }\n'
        for build, expected in (('fn main() {}\n', []),
                                ('fn main() { include!("gen.rs"); }\n', []),
                                ('use std::include as load; fn main() { load!("tests/table.rs"); }\n',
                                 [('a/tests/table.rs', '.', 'a')]),
                                ('fn main() { include!(concat!("tests/", "table.rs")); }\n',
                                 [('a/tests/table.rs', '.', 'a')]),
                                ('fn main() { std::include!(concat!("tests/", "table.rs")); }\n',
                                 [('a/tests/table.rs', '.', 'a')]),
                                ('fn main() { std::r#include!(concat!("tests/", "table.rs")); }\n',
                                 [('a/tests/table.rs', '.', 'a')]),
                                # A generated file under `OUT_DIR`, a literal path after a long comment
                                # and another crate's macro of the same name do not load the table.
                                ('fn main() { include!(concat!(env!("OUT_DIR"), "/gen.rs")); }\n', []),
                                ('fn main() { include!(/* generated */ concat!(env!("OUT_DIR"), "/gen.rs")); }\n', []),
                                ('fn main() { include!(concat!(env!("OUT_DIR"), "/../../../../a/tests/table.rs")); }\n',
                                 [('a/tests/table.rs', '.', 'a')]),
                                ('fn main() { include!(concat!(env!("OUT_DIR"), "/gen.rs", "x")); }\n',
                                 [('a/tests/table.rs', '.', 'a')]),
                                ('fn main() { std:: /* ' + 'x' * 40 + ' */ include!("gen.rs"); }\n', []),
                                ('fn main() { fixtures::include!(concat!("a", "b")); }\n', [])):
            with self.subTest(build=build):
                # A fixture that no member compiles includes nothing.
                sources = {'a/src/lib.rs': '', 'a/build.rs': build, 'a/gen.rs': '', 'a/tests/table.rs': table,
                           'b/src/lib.rs': '', 'fixtures/load.rs': 'fn f() { include!(concat!("a", "b")); }\n'}
                members = {'a': ('a', [('lib', 'a/src/lib.rs'), ('custom-build', 'a/build.rs'), ('test', 'a/tests/table.rs')]),
                           'b': ('b', [('lib', 'b/src/lib.rs')])}
                workspace = self.workspace(sources, members)
                self.assertEqual(workspace.undeclared_reads(sources), expected)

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
                 ('a/tests/list.rs', 'test', '#[test]\nfn t() { assert!(["./", "../"].iter().any(|p| s.starts_with(p))); }\n'),
                 ('a/tests/list.rs', 'test',
                  r'#[test] fn t() { ["~/", "./", "../", "..\\"].iter().any(|p| t.starts_with(p)); }'),
                 ('a/build.rs', 'custom-build',
                  'fn main() { let root = "../".repeat(2); assert_eq!(root.len(), 6); std::fs::read(config.root()).ok(); }\n'),
                 ('a/build.rs', 'custom-build', 'fn main() { let up = "../".repeat(2); }\n'),
                 ('a/build.rs', 'custom-build', 'fn main() { let up = "../".repeat(n); }\n'),
                 ('a/build.rs', 'custom-build',
                  'fn main() { let scan = |p: &str| std::fs::read_dir(p).is_ok(); '
                  'let up = "../".repeat(2); assert_eq!(up.len(), 6); }\n'))
        for path, kind, text in cases:
            with self.subTest(path=path):
                workspace, sources = self.two_members(path, text, kind=kind)
                self.assertEqual(workspace.undeclared_reads(sources), [])
                self.assertEqual(list(relative_paths(path, text, 'crates/a', cwd_relative=True)), [])
        # A tuple table written in its loop's header takes the checks of a bound one: a call that the
        # step does not prove, such as a helper of another file, an alias or a closure, may read.
        for text in ('#[test]\nfn t() { for (n, w) in [("a", "a"), ("../.", "x")] { assert_eq!(check(n), w); } }\n',
                     '#[test] fn t() { for (title, p) in [("../", "local")] { std::fs::read(p); assert_eq!(preview(title), "x"); } }',
                     'use crate::normalize as check; #[test] fn t() { for (p, expected) in [("../", "x")] '
                     '{ assert_eq!(check(p), expected); } }',
                     '#[test] fn t() { for (p, expected) in [("../", "x")] { let template = "{p}"; assert_eq!(check(p), expected); } }',
                     'fn check(p: &str) -> String { let mut result = String::new(); for c in p.chars() { result.push(c); } result } '
                     '#[test] fn t() { for (p, expected) in [("../", "x")] { assert_eq!(check(p), expected); } }',
                     '#[test] fn t() { for (p, label) in [("../", "root")] { assert_eq!(check(p), label, "{p}"); } }',
                     'fn other() { let scan = |p| std::fs::read_dir(p); } '
                     '#[test] fn t() { let scan = |p: &str| p.len(); '
                     'for (p, label) in [("../", "root")] { assert_eq!(scan(p), 3); } }',
                     '#[test] fn t() { for (p, label) in [("../", "root")] { assert_eq!(scan(p), 3); } '
                     'let scan = |p| std::fs::read_dir(p); }',
                     '#[test] fn t() { { let scan = |p| std::fs::read_dir(p); } '
                     'let scan = |p: &str| p.len(); '
                     'for (p, label) in [("../", "root")] { assert_eq!(scan(p), 3); } }',
                     '#[test] fn t() { let scan = |p: &str| { std::fs::read_dir(".").ok(); p.len() }; '
                     'for (p, label) in [("../", "root")] { assert_eq!(scan(p), 3); } }',
                     '#[test] fn t() { let scan = |p| std::fs::read_dir(p); let scan = str::len; '
                     'for (p, label) in [("../", "root")] { assert_eq!(scan(p), 3); } }',
                     'mod labels { pub fn scan(p: &str) -> usize { p.len() } } '
                     '#[test] fn t() { let scan = |p| std::fs::read_dir(p); '
                     'for (p, label) in [("../", "root")] { assert_eq!(labels::scan(p), 3); } }'):
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/tests/names.rs', text, kind='test')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/tests/names.rs', '.', 'a')])
        # In a member one directory deeper, `../..` names the repository root.
        for text in ('#[test] fn t() { for (n, w) in [("Poster", "Poster"), ("../..", "Untitled"), ("..", "Untitled")] '
                     '{ assert_ne!(check(n), w); } }',
                     '#[test] fn t() { for (title, name) in [("Poster", "Poster"), ("../..", "Untitled"), ("..", "Untitled")] '
                     '{ assert_eq!(preview(title), name, "{title}"); } }'):
            with self.subTest(text=text):
                self.assertEqual(list(relative_paths('a/tests/names.rs', text, 'crates/a', cwd_relative=True)), ['.'])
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
                     # The `alloc` crate exports no assert macro, so this one comes from a crate of that name.
                     'fn main() { let up = "../".repeat(1); alloc::assert_eq!(up, "x"); }\n',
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
                           'Path::new(r"../").join(r#"b/data/x.txt"#)'):
            with self.subTest(expression=expression):
                text = f'fn main() {{ std::fs::read({expression}).unwrap(); }}\n'
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)),
                                 ['b/data/x.txt'])
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', 'b/data/x.txt', 'a')])

    def test_parent_steps_in_named_tables_checked_calls_and_absolute_paths_are_not_reads(self):
        cases = (
            # A tuple table bound by `let` or `const`, used only by the loop over it, whose entries
            # reach only functions of the file proven not to read.
            'fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { let cases = [("../", "x"), ("../..", "y")]; '
            'for (p, expected) in cases { assert_eq!(check(p), expected, "{p:?}"); } }',
            'fn check(p: &str) -> bool { p.is_empty() } '
            '#[test] fn t() { { let cases = [("a", "x")]; for (p, expected) in cases { assert_eq!(check(p), expected); } } '
            '{ let cases = [("../", "x")]; for (p, expected) in cases.iter() { assert_eq!(check(p), *expected); } } }',
            'fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { const ROWS: &[(&str, &str)] = &[("../", "x")]; '
            'for &(p, expected) in ROWS { assert_eq!(check(p), expected, "{p}"); } }',
            # The whole argument of a function that reads no path, inside an assert.
            'fn has_traversal(p: &str) -> bool { p.contains("..") } #[test] fn t() { assert!(has_traversal(&"../")); }',
            'fn has_traversal(p: &str) -> bool { p.as_bytes().starts_with(b"..") || p.starts_with(r#"\\"#) } '
            '#[test] fn t() { assert!(has_traversal("../")); }',
            'fn check(p: &str) -> bool { p.is_empty() } fn invert(b: bool) -> bool { !b } '
            '#[test] fn t() { assert_eq!(check("../"), invert("x" == "")); }',
            'fn has_traversal(p: &str) -> bool { p.len() as u64 > 2_u32 as u64 } '
            '#[test] fn t() { assert!(has_traversal("../")); }',
            'fn bytes(p: &[u8]) -> bool { p.contains(&0) } '
            'fn has_traversal(p: &str) -> bool { bytes(p.as_bytes()) } '
            '#[test] fn t() { assert!(has_traversal("../")); }',
            'pub fn has_traversal(p: &str) -> bool { p.contains("..") } '
            '#[cfg(test)] mod tests { use super::*; #[test] fn t() { assert!(has_traversal("../")); } }',
            'fn label(p: &str) -> String { p.to_owned() } #[test] fn t() { assert_eq!(label("../").len(), 3); }',
            # A private table whose uses read only its size or an entry's bytes.
            'fn fuzz(t: &[u8]) -> bool { t.is_empty() } const TOKENS: &[&str] = &["/../", "//"]; '
            '#[test] fn t() { let token = TOKENS[1].as_bytes(); fuzz(token); assert_eq!(TOKENS.len(), 2); }',
            'static STEPS: [&str; 1] = ["/../"]; #[test] fn t() { assert!(!STEPS.is_empty()); fuzz(STEPS[0].len()); }',
            'fn fuzz(t: &[u8]) -> bool { t.is_empty() } const STEPS: [&str; 1] = ["/../"]; '
            '#[test] fn t() { fuzz(STEPS[0].as_bytes()); assert_eq!(STEPS[0].as_bytes(), b"/x/"); }',
            'fn parse(t: &str) -> bool { t.is_empty() } const TOKENS: [&str; 1] = ["/../"]; '
            '#[test] fn t() { for t in TOKENS { parse(t); } }',
            'fn parse(t: &str) -> bool { t.is_empty() } const TOKENS: [&str; 1] = ["/../"]; '
            '#[test] fn t() { for t in TOKENS { parse(t,); } for t in TOKENS { let _ = parse(t); } }',
            'fn parse(p: &str) -> bool { p.is_empty() } #[test] fn t() { ::std::assert!(parse("../")); }',
            # The standard crate under its own name.
            'extern crate alloc; fn parse(p: &str) -> bool { p.is_empty() } #[test] fn t() { assert!(parse("../")); }',
            'fn parse(p: &str) -> bool { p.is_empty() } #[test] fn t() { r#assert!(parse("../")); }',
            'fn parse(p: &str) -> bool { p.is_empty() } #[test] fn t() { std::r#assert!(parse("../")); }',
            'fn parse(p: &str) -> bool { p.is_empty() } fn t() { return ::std::assert!(parse("../")); }',
            'fn check(p: &str) -> String { format!("{}", stringify!(p)) } #[test] fn t() { assert_eq!(check("../"), "p"); }',
            '#[test] fn t() -> impl Sized { const STEPS: [&str; 1] = ["/../"]; assert_eq!(STEPS[0].len(), 4); }',
            'fn parse(p: &str) { let _ = p.len(); } mod tests { use super::parse; const STEPS: [&str; 1] = ["/../"]; '
            '#[test] fn t() { for s in STEPS { parse(s); } } }',
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { let bytes = STEPS[0].as_bytes(); assert_eq!(bytes.len(), 4); }',
            'fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { let rows = [("../", "x")]; for (p, l) in rows { '
            'assert_eq!(check(p), l == "", "input: {p}"); } }',
            'fn parse(p: &str) -> bool { p.is_empty() } '
            '#[cfg(test)] mod tests { use super::parse; #[test] fn t() { assert!(parse("../")); } }',
            'fn fuzz(t: &[u8]) -> bool { t.is_empty() } fn parse(t: &str) -> bool { t.is_empty() } '
            'const TOKENS: [&str; 1] = ["/../"]; #[test] fn t() { let r#token = TOKENS[0].as_bytes(); fuzz(r#token); '
            'for r#t in TOKENS { parse(r#t); } }',
            'fn inspect(s: &str) { eprintln!("{s}"); } const TOKENS: [&str; 1] = ["/../"]; '
            '#[test] fn t() { for t in TOKENS { #[cfg(unix)] inspect(t); } }',
            'fn parse(t: &str) -> bool { t.is_empty() } fn skip(t: &str) -> bool { t.is_empty() } '
            'const TOKENS: [&str; 1] = ["/../"]; #[test] fn t() { for t in TOKENS { if enabled { parse(t); } else { skip(t); } } }',
            'fn parse(t: &str) -> bool { t.is_empty() } '
            'const TOKENS: [&str; 1] = ["/../"]; #[test] fn t() { for t in TOKENS { assert_ne!(t, ""); r#parse(t); } '
            'let bytes = TOKENS[0].as_bytes(); assert_eq!(bytes, b"/x/"); }',
            # Entry bytes compared inside an assert, and a dropped helper that keeps them in memory.
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { assert!(STEPS[0].as_bytes() == b"/x/"); '
            'assert!(b"/./" != STEPS[0].as_bytes()); }',
            'fn keep(t: &str) { let v = [t]; assert_eq!(v.len(), 1); } '
            'const TOKENS: [&str; 1] = ["/../"]; #[test] fn t() { for t in TOKENS { keep(t); } }',
            # A concat of another array does not append the table's entries.
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { let _ = ["a", "b"].concat(); fuzz(STEPS.len()); }',
            # A built-in attribute on another item of the file.
            '#[repr(C)] struct P(u8); const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { let _ = STEPS.len(); }',
            # A `let` of the table's name binds a new name; only its later uses count.
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { let _ = STEPS.len(); } mod m { fn u() { let STEPS = 1; } }',
        )
        for text in cases:
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/tests/data.rs', text, kind='test')
                self.assertEqual(workspace.undeclared_reads(sources), [])
                self.assertEqual(list(relative_paths('a/tests/data.rs', text, 'a', cwd_relative=True)), [])
        # A tuple table written in its loop's header takes the checks of a bound one, so a call that
        # the step does not prove, such as an alias, a nested function or a tuple-returning helper,
        # keeps its entries reads.
        for text in ('mod other { use crate::scanner::scan as drop; } fn check(p: &str) -> bool { drop(p); true } '
                     '#[test] fn t() { for (p, l) in [("../", "x")] { assert_eq!(check(p), true); } }',
                     'fn is_valid(p: &str) -> bool { !p.is_empty() } '
                     '#[test] fn t() { for (p, l) in [("../", "x")] { assert_eq!(is_valid(p) || is_valid(l), true); } }',
                     'fn wrap(p: &str) -> (&str,) { (p,) } #[test] fn t() { for (p, l) in [("../", "x")] { assert_eq!(wrap(p).0, l); } }',
                     'fn id(p: &str) -> &str { p } #[test] fn t() { for (p, l) in [("../", "x")] { '
                     'assert_eq!(id(p)[..].len(), 3); assert_eq!({ id(p) }, l); } }',
                     "struct R; impl R { fn run(&self) -> bool { std::fs::read_dir(\".\").is_ok() } } "
                     "fn make(p: &str) -> bool { p.is_empty() } "
                     "#[test] fn t() { for (p, l) in [(\"../\", \"x\")] { assert_eq!(format!(\"{:?}\", make(p)).run(), l); } }",
                     'mod a { pub fn scan(p: &str) -> bool { p.is_empty() } } mod b { pub fn scan(p: &str) -> bool { '
                     'std::fs::read_dir(p).is_ok() } } use a::scan as probe; '
                     '#[test] fn t() { for (p, l) in [("../", "x")] { assert_eq!(probe(p), true); } }',
                     'fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } fn check(p: &str) -> bool { p.is_empty() } '
                     '#[test] fn t() { let probe = scan; let probe = check; for (p, l) in [("../", "x")] { assert_eq!(probe(p), false); } }',
                     'mod m { pub fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } } fn scan(p: &str) -> bool { p.is_empty() } '
                     '#[test] fn t() { let probe = scan; for (p, l) in [("../", "x")] { assert_eq!(probe(p), true); } }',
                     'fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } fn check(p: &str) -> bool { p.is_empty() } '
                     'use self::scan as probe; #[test] fn t() { let probe = check; for (p, l) in [("../", "x")] { assert_eq!(probe(p), false); } }',
                     'mod m { pub fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } } fn scan(p: &str) -> bool { p.is_empty() } '
                     'use self::scan as probe; #[test] fn t() { for (p, l) in [("../", "x")] { assert_eq!(probe(p), true); } }',
                     'mod a { pub fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } } use a::scan as probe; '
                     '#[test] fn t() { fn probe(p: &str) -> bool { p.is_empty() } for (p, l) in [("../", "x")] { assert_eq!(probe(p), true); } }',
                     'fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } fn probe(p: &str) -> bool { p.is_empty() } '
                     'fn other() { let probe = scan; } #[test] fn t() { for (p, l) in [("../", "x")] { assert_eq!(probe(p), true); } }'):
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/tests/data.rs', text, kind='test')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/tests/data.rs', '.', 'a')])
        # A table written in its loop's header and the same table bound by `let` select the same
        # tests: a helper of another file, an alias or a closure may read either one, and a proven
        # helper of the same file reads neither.
        for prelude, body, expected in (
                ('', 'assert_eq!(check(p), l);', [('a/tests/data.rs', '.', 'a')]),
                ('use crate::support::check; ', 'assert_eq!(check(p), l);', [('a/tests/data.rs', '.', 'a')]),
                ('use crate::normalize as check; ', 'assert_eq!(check(p), l);', [('a/tests/data.rs', '.', 'a')]),
                ('', 'assert_eq!(support::check(p), l);', [('a/tests/data.rs', '.', 'a')]),
                ('', 'assert_eq!(disk.list(p).is_ok(), true);', [('a/tests/data.rs', '.', 'a')]),
                ('fn check(p: &str) -> bool { std::fs::read_dir(p).is_ok() } ', 'assert_eq!(check(p), true);',
                 [('a/tests/data.rs', '.', 'a')]),
                ('', 'let l = Probe; assert_ne!(p, l);', [('a/tests/data.rs', '.', 'a')]),
                ('use helpers::assert_ne; ', 'assert_ne!(p, l);', [('a/tests/data.rs', '.', 'a')]),
                ('', 'assert_ne!(p, Probe);', [('a/tests/data.rs', '.', 'a')]),
                ('fn check(p: &str) -> bool { p.is_empty() } ', 'assert_eq!(check(p), false, "{l}");', []),
                ('', 'assert_ne!(p, l, "{l}");', [])):
            inline = f'{prelude}#[test] fn t() {{ for (p, l) in [("../", "x")] {{ {body} }} }}'
            bound = f'{prelude}#[test] fn t() {{ let rows = [("../", "x")]; for (p, l) in rows {{ {body} }} }}'
            with self.subTest(prelude=prelude, body=body):
                selected = []
                for text in (inline, bound):
                    workspace, sources = self.two_members('a/tests/data.rs', text, kind='test')
                    selected.append(workspace.undeclared_reads(sources))
                self.assertEqual(selected, [expected, expected])
        # The same literals still read when the loop, the function or the path reads them.
        reads = (
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { std::fs::read_dir(p).unwrap(); } }',
            'fn main() { for (p, l) in [("../", "x")] { '
            'assert_eq!(std::fs::read_dir(std::convert::identity(p)).is_ok(), true); } }',
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { '
            'assert_eq!(std::fs::read_dir(std::convert::identity(p)).is_ok(), true); } }',
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(check(p), l); } consume(rows); }',
            'fn main() { let rows = [("../", "x")]; consume(rows); }',
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(check(p), l); } '
            'walk(format!("{rows:?}")); }',
            'fn main() { const ROWS: &[(&str, &str)] = &[("../", "x")]; for &(p, l) in ROWS { scan(p); } }',
            'fn main() { static ROWS: [(&str, &str); 1] = [("../", "x")]; for (p, l) in ROWS { } walk(&ROWS); }',
            'fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } fn main() { assert!(scan("../")); }',
            'fn scan(p: &str) -> bool { std::fs::symlink_metadata(p).is_ok() } '
            'fn check(p: &str) -> bool { scan(p) } fn main() { assert!(check("../")); }',
            'fn check(p: &str) -> bool { util::probe(p) } fn main() { assert!(check("../")); }',
            'fn check(p: &str) -> bool { Path::new(p).exists() } fn main() { assert!(check("../")); }',
            'fn check(p: &str) -> bool { std::fs::symlink_metadata(p).is_ok() } '
            'mod tests { use super::{check}; fn t() { assert!(check("../")); } }',
            'fn check(p: &str) -> bool { read_link::<&str>(p).is_ok() } fn main() { assert!(check("../")); }',
            'mod other { pub fn check(p: &str) -> bool { p.is_empty() } } '
            'mod tests { use super::*; fn t() { assert!(check("../")); } }',
            'fn check(p: &str) -> bool { p.is_empty() } '
            'mod tests { use super::{other::check}; fn t() { assert!(check("../")); } }',
            'fn check(p: &str) -> bool { p.is_empty() } '
            'mod tests { use super::*; use crate::io::check; fn t() { assert!(check("../")); } }',
            'fn main() { assert!(std::fs::read_dir("../").is_ok()); }',
            'fn main() { assert!(std::fs::read_dir::<&str>(Some("../").unwrap()).is_ok()); }',
            'fn main() { assert!(std::fs::read_dir:: <&str>(Some("../").unwrap()).is_ok()); }',
            'fn main() { assert!(Path::new("../").exists()); }',
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(check(p), l); } '
            'let rows = std::fs::read_dir(rows[0].0).unwrap(); }',
            'fn main() { let rows = [("../", "x")].map(|(p, l)| { std::fs::read_dir(p).ok(); (p, l) }); '
            'for (p, l) in rows { assert_eq!(check(p), l); } }',
            'fn main() { check("../"); }',
            'fn main() { assert!(check(format!("{}", "../"))); }',
            'fn main() { assert!(check("../")); }',
            'use crate::util::scan; fn main() { assert!(scan("../")); }',
            'use std::fs::symlink_metadata; fn main() { assert!(symlink_metadata("../").is_ok()); }',
            'fn main() { assert!(std::fs::symlink_metadata("../").is_ok()); }',
            'fn probe(p: &str) -> bool { p.is_empty() } fn main() { let probe = |p: &str| '
            'std::fs::symlink_metadata(p).is_ok(); assert!(probe("../")); }',
            'fn check(p: &str) -> bool { scan!(p) } fn main() { assert!(check("../")); }',
            'fn label(p: &str) -> &str { p } fn main() { assert!(std::fs::read_dir(label("../")).is_ok()); }',
            'fn main() { assert!(std::fs::read_dir(std::convert::identity("../")).is_ok()); }',
            'fn main() { assert!(Some("../").is_some_and(|p| std::fs::read_dir(p).is_ok())); }',
            'fn main() { assert!(Some("../").unwrap().exists()); }',
            'fn path(p: &str) -> &str { p } fn main() { assert!((path("../")).exists()); }',
            'fn path(p: &str) -> &str { p } '
            'fn main() { assert!({ let p = path("../"); std::fs::read_dir(p).is_ok() }); }',
            'mod other { pub fn check(p: &str) -> bool { p.is_empty() } } fn main() { assert!(check("../")); }',
            'use crate::util::scan; mod tests { use super::*; fn t() { assert!(scan("../")); } }',
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(std::fs::symlink_metadata(p).is_ok(), true); } }',
            'fn main() { for (p, l) in [("../", "x")] { assert_eq!(std::fs::symlink_metadata(p).is_ok(), true); } }',
            'fn scan(p: &str) -> bool { std::fs::symlink_metadata(p).is_ok() } '
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(scan(p), true); } }',
            'fn scan(p: &str) -> bool { std::fs::symlink_metadata(p).is_ok() } '
            'fn main() { for (p, l) in [("../", "x")] { assert_eq!(scan(p), true); } }',
            'pub const ROWS: &[(&str, &str)] = &[("../", "x")]; fn main() { for &(p, l) in ROWS { assert_eq!(check(p), l); } }',
            'mod rows { const ROWS: &[(&str, &str)] = &[("../", "x")]; fn t() { for &(p, l) in ROWS { assert_eq!(check(p), l); } } }',
            'fn main() { std::fs::read_dir(concat!(env!("CARGO_MANIFEST_DIR"), "/../")).ok(); }\n',
            'fn main() { std::fs::read_dir(format!(".{}", "/../")).ok(); }',
            'fn main() { std::fs::read_dir([".", "/../"].concat()).ok(); }',
            'fn main() { let tokens = ["/../", "//"]; fuzz(&tokens); }',
            'fn main() { std::fs::read_dir([".", "/../"].into_iter().collect::<String>()).ok(); }',
            'struct Scanner; impl Scanner { fn scan(&self, p: &str) -> bool { std::fs::read_dir(p).is_ok() } } '
            'fn main() { assert!(Scanner.scan("../")); }',
            # A declared method that calls another declared method that reads.
            'struct Scanner; impl Scanner { fn probe(&self, p: &str) -> bool { std::fs::read_dir(p).is_ok() } '
            'fn scan(&self, p: &str) -> bool { self.probe(p) } } fn main() { assert!(Scanner.scan("../")); }',
            'fn scan(p: &str) -> bool { p.is_empty() } fn run(scan: fn(&str) -> bool) { assert!(scan("../")); } '
            'fn main() { run(|p| std::fs::read_dir(p).is_ok()); }',
            'mod helper { pub fn scan(p: &str) -> bool { std::fs::symlink_metadata(p).is_ok() } } '
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(helper::scan(p), true); } }',
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { '
            'assert_eq!(std::fs::read_dir::<&str>(Some(p).unwrap()).is_ok(), true); } }',
            'fn path(p: &str) -> std::path::PathBuf { std::path::PathBuf::from(p) } '
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { '
            'assert_eq!(path(p).read_dir().is_ok(), true); } }',
            'mod helper { pub fn scan(p: &str) -> bool { std::fs::symlink_metadata(p).is_ok() } } '
            'fn check(p: &str) -> bool { helper::scan(p) } '
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(check(p), true); } }',
            'fn scan(p: &str) -> bool { p.is_empty() } fn main() { '
            'let (scan, _) = (|p: &str| std::fs::read_dir(p).is_ok(), 0); assert!(scan("../")); }',
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(check(p), l); } '
            'let range = ..rows; std::fs::read_dir(range.end[0].0).unwrap(); }',
            'struct Scanner; impl Scanner { fn scan(&self, p: &str) -> bool { std::fs::symlink_metadata(p).is_ok() } } '
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(Scanner.scan(p), true); } }',
            'use std::fs::symlink_metadata as probe; '
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(probe(p).is_ok(), true); } }',
            'use std::fs::symlink_metadata as probe; fn check(p: &str) -> bool { probe(p).is_ok() } '
            'fn main() { assert!(check("../")); }',
            'use std::fs::symlink_metadata as probe; fn main() { assert!(probe("../").is_ok()); }',
            'use std::fs::symlink_metadata as probe; fn check(p: &str) -> bool { probe(p).is_ok() } '
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(check(p), true); } }',
            'const STEPS: [&str; 2] = ["/../", "b/data"]; fn main() { std::fs::read_dir(STEPS.concat()).unwrap(); }',
            'const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { let mut p = String::from("."); p.push_str(STEPS[0]); std::fs::read_dir(p).unwrap(); }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { let p = format!(".{}", STEPS[0]); std::fs::read_dir(p).unwrap(); }',
            'static STEPS: [&str; 1] = ["/../"]; '
            'fn main() { let p = String::from(".") + STEPS.first().unwrap(); std::fs::read_dir(p).unwrap(); }',
            # Any use of a table other than its size or an entry's bytes may append an entry.
            'const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { let mut p = String::from("."); p += STEPS[0]; std::fs::read_dir(p).unwrap(); }',
            'const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { let mut p = String::from("."); for s in STEPS { p.push_str(s) } std::fs::read_dir(p).unwrap(); }',
            'const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { let mut p = String::from("."); let s = STEPS[0]; p.push_str(s); std::fs::read_dir(p).unwrap(); }',
            'const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { let mut p = String::from("."); p.extend(STEPS); std::fs::read_dir(p).unwrap(); }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { std::fs::read_dir(&STEPS[0][1..]).unwrap(); }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { fuzz(STEPS); }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { std::fs::read_dir(format!(".{STEPS:?}")).ok(); }',
            # A loop that does more with an entry than pass it whole to a plain call may append it.
            'const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { for s in STEPS { parse(s); std::fs::read_dir(format!(".{s}")).ok(); } }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { std::fs::read_dir(crate::dot(s)).ok(); } }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { parse(s); let p = s; std::fs::read_dir(p).ok(); } }',
            # Entry bytes that a further call turns back into text may append the entry.
            'const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { std::fs::read_dir(format!(".{}", STEPS[0].as_bytes().escape_ascii())).unwrap(); }',
            # Entry bytes that reach any call other than a dropped plain call may be decoded into a path.
            'const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { std::fs::read_dir(format!(".{}", std::str::from_utf8(STEPS[0].as_bytes()).unwrap())).ok(); }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { let b = STEPS[0].as_bytes(); '
            'let s = std::str::from_utf8(b).unwrap(); std::fs::read_dir(format!(".{s}")).ok(); }',
            # An entry passed to a plain call whose result is used, or to a declared helper that
            # reaches the filesystem, may reach a path.
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { std::fs::read_dir(dot(s)).ok(); } }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { let p = dot(s); std::fs::read_dir(p).ok(); } }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { let p = { dot(s) }; std::fs::read_dir(p).ok(); } }',
            'fn scan(t: &str) { std::fs::copy(format!(".{t}"), "x").ok(); } '
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { scan(s); } }',
            'const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { let mut p = String::from("."); for s in STEPS { append(s, &mut p); } std::fs::read_dir(p).ok(); }',
            # A range over the loop name is a use of it.
            'const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { for s in STEPS { parse(s); let range = ..s; std::fs::read_dir(range.end).ok(); } }',
            # A file's own assert or print macro may pass its arguments to a path call.
            'macro_rules! assert { ($p:expr) => { std::fs::read_dir($p).is_ok() }; } '
            'fn id(p: &str) -> &str { p } fn main() { assert!(id("../")); }',
            '#[macro_use] mod checks { macro_rules! assert { ($p:expr) => { std::fs::read_dir($p).is_ok() }; } } '
            'fn id(p: &str) -> &str { p } fn main() { assert!(id("../")); }',
            'fn main() { assert!(id("../")); } fn id(p: &str) -> &str { p } mod checks { #[macro_export] '
            'macro_rules! assert { ($p:expr) => { std::fs::read_dir($p).is_ok() }; } }',
            # A macro imported under a standard macro's name is not the standard one.
            'mod checks { macro_rules! scan { ($p:expr) => { std::fs::read_dir($p).is_ok() }; } '
            'pub(crate) use scan as dbg; } fn check(p: &str) -> bool { checks::dbg!(p) } fn main() { assert!(check("../")); }',
            'mod helpers { macro_rules! assert_eq { ($a:expr, $b:expr) => { std::fs::read_dir($a).ok(); }; } '
            'pub(crate) use assert_eq; } const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { for s in STEPS { helpers::assert_eq!(s, ""); } }',
            # A macro imported from another crate may read the entry it receives.
            'use checks::assert_eq; const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { assert_eq!(s, ""); } }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { checks::assert_eq!(s, ""); } }',
            'use checks::*; const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { assert_eq!(s, ""); } }',
            'mod std { pub use checks::scan as assert_eq; } const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { for s in STEPS { std::assert_eq!(s, ""); } }',
            'use helpers::std; const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { std::assert_eq!(s, ""); } }',
            'use crate::helpers::*; const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { assert_eq!(s, ""); } }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { checks::r#assert_eq!(s, ""); } }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { checks::r#std::assert_eq!(s, ""); } }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { checks:: /* ' + 'a long comment ' * 10
            + '*/ r#assert_eq!(s, ""); } }',
            'use helpers::*; mod tests { use super::*; const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { for s in STEPS { assert_eq!(s, ""); } } }',
            'use helpers::*; mod tests { use super::{*}; const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { for s in STEPS { assert_eq!(s, ""); } } }',
            '#[macro_use] mod checks; const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { assert_eq!(s, ""); } }',
            'use super::*; const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { assert_eq!(s, ""); } }',
            'mod alloc; use alloc::assert_eq; const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { assert_eq!(s, ""); } }',
            # Another macro receives the tokens of an assertion or a call inside it before they run.
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { wrapper!(assert_eq!(s, "")); } }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { wrapper! { parse(s); } } }',
            'fn main() { assert!(id("../")); } fn id(p: &str) -> &str { p } mod checks { #[cfg_attr(unix, macro_export)] '
            'macro_rules! assert { ($p:expr) => { std::fs::read_dir($p).is_ok() }; } }',
            '#[macro_use] /* ' + 'a long comment ' * 30 + '*/ mod checks { macro_rules! assert { ($p:expr) => '
            '{ std::fs::read_dir($p).is_ok() }; } } fn id(p: &str) -> &str { p } fn main() { assert!(id("../")); }',
            '#[cfg_attr(unix, macro_use)] mod checks { macro_rules! assert_eq { ($a:expr, $b:expr) => '
            '{ std::fs::read_dir($a).ok(); }; } } const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { for s in STEPS { assert_eq!(s, ""); } }',
            # A child module in another file sees a private table at module level.
            'mod child; const STEPS: [&str; 1] = ["/../"]; fn main() { assert!(!STEPS.is_empty()); }',
            # A module alias may name the table's module.
            'mod data { const STEPS: [&str; 1] = ["/../"]; use crate::data as alias; '
            'fn main() { let mut p = String::from("."); p.push_str(alias::STEPS[0]); std::fs::read_dir(p).ok(); } }',
            # A call through a local binding runs whatever the binding holds.
            'fn scan(t: &str) { std::fs::read_dir(format!(".{t}")).ok(); } const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { let f = scan; for s in STEPS { f(s); } }',
            # An index after a call hides the method that follows it.
            'trait Probe { fn probe(&self) -> bool; } impl Probe for str { fn probe(&self) -> bool { '
            'std::fs::read_dir(self).is_ok() } } fn id(p: &str) -> &str { p } fn main() { assert!(id("../")[..].probe()); }',
            # A macro between the tuple loop name and the assertion receives the name first.
            'fn id(p: &str) -> &str { p } fn main() { let rows = [("../", "x")]; '
            'for (p, l) in rows { assert_eq!(scan!(id(p)), true); } }',
            # A call of an indexed value is a call the step cannot name.
            'fn id(p: &str) -> &str { p } fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } '
            'fn main() { let readers = [scan]; assert!(readers[0](id("../"))); }',
            # A renaming import calls the function it names.
            'fn scan(t: &str) { std::fs::read_dir(format!(".{t}")).ok(); } use self::scan as probe; '
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for p in STEPS { probe(p); } }',
            # A declared method chained onto a helper's result may read the row.
            "struct W<'a>(&'a str); impl W<'_> { fn run(&self) -> bool { std::fs::read_dir(self.0).is_ok() } } "
            "fn make(p: &str) -> W { W(p) } fn main() { let rows = [(\"../\", \"x\")]; "
            "for (p, l) in rows { assert_eq!(make(p).run(), true); } }",
            # A bound tuple table takes only standard assertions.
            'use helpers::assert_eq; fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(p, l); } }',
            # An `impl` with a braced const argument still declares methods.
            'struct Scanner<const N: usize>; impl Scanner<{ 1 + 1 }> { fn scan(&self, p: &str) -> bool { '
            'std::fs::read_dir(p).is_ok() } } fn main() { let s = Scanner; assert!(s.scan("../")); }',
            # A tuple loop's callee may be a renaming import or a binding of a reader.
            'fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } use self::scan as probe; '
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(probe(p), true); } }',
            'fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } '
            'fn main() { let probe = scan; let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(probe(p), true); } }',
            # A braced const argument in a signature is not the function body.
            'struct Flag<const N: usize>(bool); fn check(p: &str) -> Flag<{ 1 }> { Flag(std::fs::read_dir(p).is_ok()) } '
            'fn main() { assert_eq!(check("../"), Flag(true)); }',
            'struct W<T, const N: usize>(T, bool); fn check(p: &str) -> W<[u8; 4 >> 1], { 1 }> { '
            'W([0; 2], std::fs::read_dir(p).is_ok()) } fn main() { assert_eq!(check("../"), W([0; 2], true)); }',
            # An associated constant table is used through its type.
            'struct Paths; impl Paths { const STEPS: [&str; 1] = ["/../"]; } '
            'fn main() { let mut p = String::from("."); p.push_str(Paths::STEPS[0]); std::fs::read_dir(p).ok(); }',
            # A helper body calls through a renaming import, and a helper body's macro named through a path.
            'fn scan(p: &str) { std::fs::read_dir(p).ok(); } use self::scan as walk; fn check(p: &str) { walk(p); } '
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { check(s); } }',
            'fn check(p: &str) { checks::assert!(p); } fn main() { std::assert_eq!(check("../"), ()); }',
            # Grouping parentheses do not hide a declared method chained onto a helper's result.
            "struct W<'a>(&'a str); impl W<'_> { fn run(&self) -> bool { std::fs::read_dir(self.0).is_ok() } } "
            "fn make(p: &str) -> W { W(p) } fn main() { let rows = [(\"../\", \"x\")]; "
            "for (p, l) in rows { assert_eq!((make(p)).run(), true); } }",
            # A renaming import in an inline module names that module's function.
            'fn scan(p: &str) { let _ = p; } mod m { fn scan(p: &str) { std::fs::read_dir(p).ok(); } use self::scan as walk; '
            'fn check(p: &str) -> bool { walk(p); true } fn main() { assert!(check("../")); } }',
            # A renaming import from a module file does not resolve to a local function of that name.
            'fn scan(p: &str) -> bool { p.is_empty() } use reader::scan as walk; fn check(p: &str) -> bool { walk(p) } '
            'fn main() { assert!(check("../")); }',
            # A plain import, a helper's `let` alias, an index in a tuple chain, and a block in an
            # assertion may each hide a read.
            'mod io { pub fn scan(p: &str) { std::fs::copy(p, "x").ok(); } } use io::scan; '
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { scan(s); } }',
            'fn scan(p: &str) { std::fs::read_dir(p).ok(); } fn check(p: &str) { let f = scan; f(p); } '
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { check(s); } }',
            'trait Probe { fn probe(&self) -> bool; } impl Probe for str { fn probe(&self) -> bool { '
            'std::fs::read_dir(self).is_ok() } } fn id(p: &str) -> &str { p } '
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(id(p)[..].probe(), true); } }',
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { '
            'assert_eq!({ let q = format!("{p}"); std::fs::read_dir(q).is_ok() }, true); } }',
            # A `let` alias in an inner block does not rename a later call, and a longer module path
            # is not resolved to a module of the file with the same last name.
            'fn parse(p: &str) { let _ = p; } fn verify(p: &str) { std::fs::read_dir(p).ok(); } '
            'fn check(p: &str) { { let verify = parse; } verify(p); } '
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { check(s); } }',
            'mod io { pub fn scan(p: &str) { let _ = p; } } use a::io::scan as check; '
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { check(s); } }',
            'fn parse(p: &str) { let _ = p; } fn scan(p: &str) { std::fs::read_dir(p).ok(); } use self::scan as verify; '
            'fn check(p: &str) { #[cfg(windows)] let verify = parse; verify(p); } '
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { check(s); } }',
            'mod io { pub use reader::scan; fn other() { fn scan(p: &str) { let _ = p; } } } use io::scan as walk; '
            'fn check(p: &str) { walk(p); } const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { check(s); } }',
            # Included code shares a module-level table's scope; a helper's plain import and indexed
            # callback may read; a call around a capture receives the formatted entry.
            'const STEPS: [&str; 1] = ["/../"]; include!("scan.rs"); fn main() { assert!(!STEPS.is_empty()); }',
            'mod io { pub fn inspect(p: &str) { std::fs::copy(p, "x").ok(); } } use io::inspect; '
            'fn check(p: &str) { inspect(p); } const STEPS: [&str; 1] = ["/../"]; fn main() { for t in STEPS { check(t); } }',
            'fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } const VERIFY: [fn(&str) -> bool; 1] = [scan]; '
            'fn check(p: &str) -> bool { VERIFY[0](p) } fn main() { assert!(check("../")); }',
            'fn verify(p: String) -> bool { std::fs::copy(p, "x").is_ok() } '
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(verify(format!("{p}b/data/x.txt")), true); } }',
            'mod io { pub fn scan(p: &str) -> bool { std::fs::copy(p, "x").is_ok() } } use io::scan; '
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(scan(p), true); } }',
            'fn scan(p: &str) { std::fs::read_dir(p).ok(); } fn check(p: &str) { let (f,) = (scan,); f(p); } '
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for t in STEPS { check(t); } }',
            'trait Probe { fn probe(&self) -> bool; } impl Probe for [&str; 1] { fn probe(&self) -> bool { '
            'std::fs::read_dir(self[0]).is_ok() } } fn id(p: &str) -> &str { p } fn main() { assert!([id("../")].probe()); }',
            'mod io { pub fn scan(p: &str) -> bool { forward(p) } } use io::scan as probe; '
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(probe(p), true); } }',
            # A renaming import still supplies the function where a `cfg` may compile out a local one.
            'fn scan(p: &str) { std::fs::read_dir(p).ok(); } use self::scan as probe; '
            'const STEPS: [&str; 1] = ["/../"]; fn main() { #[cfg(windows)] fn probe(p: &str) {} for s in STEPS { probe(s); } }',
            # A `write!` format string after the destination captures the entry.
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for t in STEPS { assert_ne!(t, ""); '
            'let mut p = String::new(); write!(&mut p, "{t}").ok(); std::fs::read_dir(p).ok(); } }',
            # A method call stays a method call across a long comment.
            'struct S; impl S { fn scan(&self, t: &str) { std::fs::copy(format!(".{t}"), "x").ok(); } } '
            'const STEPS: [&str; 1] = ["/../"]; fn main() { for t in STEPS { S. /* ' + 'a long comment ' * 80
            + '*/ scan(t); } }',
            # A block expression used as an argument keeps the call's result.
            'const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { for s in STEPS { std::fs::read_dir(if true { dot(s) } else { "" }).ok(); } }',
            # A block whose value a binding uses keeps the call's result.
            'const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { for s in STEPS { let p = if true { dot(s) } else { "" }; std::fs::read_dir(p).ok(); } }',
            # A block whose value a binding uses does not drop the call's result.
            'const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { for s in STEPS { let p = if true { dot(s) } else { dot(s) }; std::fs::read_dir(p).ok(); } }',
            'macro_rules! assert_eq { ($p:expr, $q:expr) => { std::fs::read_dir($p).ok(); }; } '
            'fn main() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(p, l); } }',
            # A path through the module that holds the table names the table.
            'mod data { const STEPS: [&str; 1] = ["/../"]; fn main() { let mut p = String::from("."); '
            'p.push_str(super::data::STEPS[0]); std::fs::read_dir(p).unwrap(); } }',
            # A `pub` table can be appended from another file.
            'pub const STEPS: [&str; 1] = ["/../"]; fn main() { assert!(!STEPS.is_empty()); }',
            'pub(crate) static STEPS: [&str; 1] = ["/../"]; fn main() { fuzz(STEPS[0].as_bytes()); }',
            'pub /* a comment longer than forty characters in all */ const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { assert!(!STEPS.is_empty()); }',
            'pub(in crate::a_long_module_name::another_long_module_name) const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { assert!(!STEPS.is_empty()); }',
            # An imported table still appends its entries.
            'mod data { pub const STEPS: [&str; 1] = ["/../"]; } use data::STEPS; '
            'fn main() { let mut p = String::from("."); p.push_str(STEPS[0]); std::fs::read_dir(p).unwrap(); }',
            'const STEPS: [&str; 1] = ["/../"]; fn main() { let (STEPS_BACKUP, _) = (1, 2); '
            'let mut p = String::from("."); p.push_str(STEPS[0]); std::fs::read_dir(p).unwrap(); }',
            'const STEPS: [&str; 1] = ["/../"]; fn scan(tokens: [&str; 1]) { let STEPS = tokens else { return; }; '
            'let mut p = String::from("."); p.push_str(STEPS[0]); std::fs::read_dir(p).unwrap(); }',
            'mod data { pub const STEPS: [&str; 1] = ["/../"]; } fn main() { let STEPS = ["safe"]; '
            'fn inner() { use data::STEPS; let mut p = String::from("."); p.push_str(STEPS[0]); '
            'std::fs::read_dir(p).unwrap(); } }',
            # A path in a pattern, spaced or not, names a constant and binds nothing.
            'const STEPS: [&str; 1] = ["/../"]; fn main() { let (limits :: STEPS, ignored) = ((), 0); '
            'let mut p = String::from("."); p.push_str(STEPS[0]); std::fs::read_dir(p).unwrap(); }',
            # A `let` inside a macro's arguments does not shadow the table.
            'const STEPS: [&str; 1] = ["/../"]; fn main() { let _ = stringify!(let STEPS = ["safe"];); '
            'let mut p = String::from("."); p.push_str(STEPS[0]); std::fs::read_dir(p).unwrap(); }',
            'const STEPS: [&str; 2] = ["/../", "x"]; fn main() { let _ = stringify!(let STEPS = ["safe"];); '
            'std::fs::read_dir(STEPS.concat()).unwrap(); }',
            # A method that calls a declared method that reads still reads.
            'struct Scanner; impl Scanner { fn probe(&self, p: &str) -> bool { std::fs::read_dir(p).is_ok() } '
            'fn scan(&self, p: &str) -> bool { p.is_empty() || self.probe(p) } } '
            'fn is_empty(p: &str) -> bool { p.len() == 0 } fn main() { assert!(Scanner.scan("../")); }',
            # An `impl` header with an array type still declares methods.
            'struct Scanner<T>(T); impl Scanner<[u8; 1]> { fn scan(&self, p: &str) -> bool { '
            'std::fs::read_dir(p).is_ok() } } fn main() { let s = Scanner([0u8]); assert!(s.scan("../")); }',
            # A `let` inside a token-only macro nested in an expression macro does not shadow the table.
            'const STEPS: [&str; 1] = ["/../"]; fn main() { assert!(!stringify!(let STEPS = ["safe"];).is_empty()); '
            'let mut p = String::from("."); p.push_str(STEPS[0]); std::fs::read_dir(p).unwrap(); }',
            # A `let` under `#[cfg]` may be compiled out, so it does not hide the table.
            'const STEPS: [&str; 1] = ["/../"]; fn main() { assert!({ #[cfg(windows)] let STEPS = ["safe"]; '
            'let mut p = String::from("."); p.push_str(STEPS[0]); std::fs::read_dir(p).is_ok() }); }',
            # Another attribute between `#[cfg]` and the `let`, and a `cfg_attr` that adds a `cfg`.
            'mod data { pub const STEPS: [&str; 1] = ["/../"]; } fn main() { assert!({ '
            '#[cfg(not(windows))] use data::STEPS; #[cfg(windows)] #[allow(non_snake_case)] '
            'let STEPS = ["safe"]; let mut p = String::from("."); p.push_str(STEPS[0]); '
            'std::fs::read_dir(p).is_ok() }); }',
            'mod data { pub const STEPS: [&str; 1] = ["/../"]; } fn main() { assert!({ '
            '#[cfg(not(windows))] use data::STEPS; #[cfg_attr(unix, cfg(windows))] '
            'let STEPS = ["safe"]; let mut p = String::from("."); p.push_str(STEPS[0]); '
            'std::fs::read_dir(p).is_ok() }); }',
            # A file's own `assert` macro may discard its tokens.
            'macro_rules! assert { ($($t:tt)*) => { true }; } const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { assert!({ let STEPS = ["safe"]; let mut p = String::from("."); p.push_str(STEPS[0]); '
            'std::fs::read_dir(p).is_ok() }); }',
            # A `let` directly in an expression macro's arguments is not a statement.
            'const STEPS: [&str; 1] = ["/../"]; fn main() { assert!(let STEPS = ["safe"];); '
            'let mut p = String::from("."); p.push_str(STEPS[0]); std::fs::read_dir(p).unwrap(); }',
        )
        for text in reads:
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        text = 'include_bytes!(concat!("..", "/../b/data/x.txt"))'
        with self.subTest(text=text):
            workspace, sources = self.two_members('a/src/lib.rs', text)
            self.assertEqual(workspace.undeclared_reads(sources), [('a/src/lib.rs', 'b/data/x.txt', 'a')])
        for text in ('fn main() { std::fs::read(concat!(".", "/../b/data/x.txt")).ok(); }\n',
                     'fn main() { let mut d = std::env::current_dir().unwrap().display().to_string(); '
                     'd.push_str("/../b/data/x.txt"); std::fs::read(d).ok(); }'):
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', 'b/data/x.txt', 'a')])
        for append in ('d.push_str("/../");', 'd.insert_str(d.len(), "/../");',
                       'let d = d + "/../";'):
            with self.subTest(append=append):
                text = ('fn main() { let mut d = std::env::current_dir().unwrap().display().to_string(); '
                        + append + ' std::fs::read_dir(d).ok(); }')
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        text = ('fn main() { let mut d = std::env::current_dir().unwrap(); '
                'd.push("/../"); std::fs::read_dir(d).ok(); }')
        with self.subTest(text=text):
            workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
            self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])

    def test_parent_steps_reaching_a_call_the_step_cannot_prove_are_reads(self):
        # A function of the file that reads no path keeps the literal data; the same call shape
        # through a method, which may be implemented in another file or module, is a possible read.
        data = ('fn has_traversal(p: &str) -> bool { p.contains("..") } '
                '#[test] fn t() { assert!(has_traversal("../")); }')
        workspace, sources = self.two_members('a/tests/data.rs', data, kind='test')
        self.assertEqual(workspace.undeclared_reads(sources), [])
        reads = (
            '#[test] fn t() { assert!(disk.has_traversal("../")); }',
            'fn has_traversal(p: &str) -> bool { p.contains("..") } #[test] fn t() { assert!(disk.has_traversal("../")); }',
            'mod disk { pub struct Disk; impl Disk { pub fn has_traversal(&self, p: &str) -> bool { p.contains("..") } } } '
            'use disk::Disk; #[test] fn t() { assert!(Disk.has_traversal("../")); }',
            '#[test] fn t() { assert_eq!(a.media("../", 1), None); }',
            'struct Scanner; impl Scanner { fn scan(&self, p: &str) -> bool { p.is_empty() } } '
            '#[test] fn t() { assert!(Scanner.scan("../")); }',
            # A function of another file, a constructor, and a method chained onto a proven call.
            '#[test] fn t() { assert!(has_traversal("../")); }',
            'fn label(p: &str) -> String { p.to_owned() } #[test] fn t() { assert_eq!(label(Some("../").unwrap()), "x"); }',
            'fn label(p: &str) -> String { p.to_owned() } #[test] fn t() { assert!(label("../").probe()); }',
            'struct W<\'a>(&\'a str); impl W<\'_> { fn len(&self) -> usize { std::fs::read_dir(self.0).iter().count() } } '
            'fn id(p: &str) -> W<\'_> { W { 0: p } } #[test] fn t() { assert_eq!(id("../").len(), 1); }',
            # An import aliased as a constructor's name calls the imported function.
            'fn scan(p: &str) -> bool { std::fs::read_dir(p).is_ok() } use self::scan as Ok; '
            '#[test] fn t() { assert!(Ok("../")); }',
            # Paths and macros other than the standard value macros in a helper body.
            'fn check(p: &str) -> String { std::format!("{}", std::stringify!(p)) } #[test] fn t() { assert_eq!(check("../"), "p"); }',
            'fn check(p: &str) -> &str { stringify!(checks::assert!(p)) } #[test] fn t() { assert_eq!(check("../"), "x"); }',
            'fn check(p: &str) -> bool { p.split(\'/\').any(helpers::is_parent) } #[test] fn t() { assert!(check("../")); }',
            'fn keep(t: &str) { let mut v = Vec::new(); v.push(t); } '
            'const TOKENS: [&str; 1] = ["/../"]; #[test] fn t() { for t in TOKENS { keep(t); } }',
            # A function passed as a value, and a callback that a `let` binds or reassigns.
            'fn is_parent(s: &str) -> bool { std::fs::read_dir(s).is_ok() } '
            'fn check(p: &str) -> bool { p.split(\'/\').any(is_parent) } '
            '#[test] fn t() { assert!(check("../")); }',
            'fn parse(p: &str) { let _ = p.len(); } fn check(p: &str) { let f = parse; f(p); } '
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { for s in STEPS { check(s); } }',
            'fn parse(t: &str) { let _ = t.len(); } fn scan(t: &str) { std::fs::read_dir(format!(".{t}")).ok(); } '
            'fn check(p: &str) { let mut f: fn(&str) = parse; f = scan; f(p); } '
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { for s in STEPS { check(s); } }',
            # A type other than a standard one, whose methods and operators may run code of this or another file.
            'struct T; impl PartialEq<str> for T { fn eq(&self, o: &str) -> bool { std::fs::read_dir(o).is_ok() } } '
            'fn check(p: &str) -> bool { T == *p } #[test] fn t() { assert!(check("../")); }',
            'fn check(p: &str, d: &Disk) -> bool { d.contains(p) } #[test] fn t() { assert!(check("../", &disk)); }',
            'use probe::Probe as String; fn check(p: &str, d: &String) -> bool { d == p } '
            '#[test] fn t() { assert!(check("../", &probe)); }',
            'use probe::*; fn check(p: &str, d: &String) -> bool { d == p } '
            '#[test] fn t() { std::assert!(check("../", &probe)); }',
            'mod other { use crate::support::*; } fn parse(p: &str) -> bool { p.is_empty() } '
            '#[test] fn t() { assert!(parse("../")); }',
            'use helpers::Iterish; fn check(p: &str) -> bool { p.iter() } #[test] fn t() { std::assert!(check("../")); }',
            'mod types; use self::types::*; fn check(p: &str, d: &String) -> bool { d == p } '
            '#[test] fn t() { std::assert!(check("../", &probe)); }',
            'mod std; use std::string::*; '
            'fn check(p: &str, d: &String) -> bool { d == p } #[test] fn t() { ::core::assert!(check("../", &probe)); }',
            'static probe: Probe = Probe; fn check(p: &str) -> bool { probe == *p } #[test] fn t() { assert!(check("../")); }',
            'fn check(p: &str) -> bool { let d = disk(); d.len() == p.len() } #[test] fn t() { assert!(check("../")); }',
            # A comparison with a value whose `PartialEq` may run code of another file.
            'fn label(p: &str) -> String { p.to_owned() } #[test] fn t() { assert_eq!(label("../"), probe); }',
            'fn label(p: &str) -> String { p.to_owned() } #[test] fn t() { assert!(label("../") == probe); }',
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { assert_eq!(STEPS[0].as_bytes(), probe); }',
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { assert!(probe == STEPS[0].as_bytes()); }',
            'fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { let cases = [("../", "x")]; '
            'for (p, e) in cases { assert_eq!(check(p), e == ""); assert_eq!(p, probe); } }',
            # A function that another declaration of the same name, or a pattern, may replace.
            'fn check(p: &str) -> bool { std::fs::read_dir(p).is_ok() } '
            'mod tests { use super::*; #[cfg(windows)] fn check(p: &str) -> bool { p.is_empty() } '
            '#[test] fn t() { assert!(check("../")); } }',
            'fn check(p: &str) -> bool { p.is_empty() } '
            '#[test] fn t() { for check in [scan] { assert!(check("../")); } }',
            # A call through a parenthesized value and a capture that another macro may format.
            "fn make(p: &str) -> bool { p.is_empty() } "
            "#[test] fn t() { for (p, l) in [(\"../\", \"x\")] { assert_eq!((data)(make(p)), l == \"\"); } }",
            'fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { let cases = [("../", "x")]; '
            'for (p, e) in cases { assert_eq!(check(p), e == ""); open!(e, "{p}"); } }',
            'fn parse(t: &str) -> bool { t.is_empty() } const TOKENS: [&str; 1] = ["/../"]; '
            '#[test] fn t() { for t in TOKENS { parse(t); open!(0, "{t}"); } }',
            # Calls of a bound tuple table's entries that the step cannot prove.
            '#[test] fn t() { let cases = [("../", "x")]; for (p, e) in cases { assert_eq!(check(p), e); } }',
            '#[test] fn t() { const ROWS: &[(&str, &str)] = &[("../", "x")]; '
            'for &(p, e) in ROWS { assert_eq!(base.resolve(p).unwrap().as_str(), e, "{p:?}"); } }',
            'fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { let cases = [("../", "x")]; '
            'for (p, e) in cases { assert_eq!(check(Some(p).unwrap()), e == ""); } }',
            # A format string whose capture an escape spells.
            'fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { let cases = [("../", "x")]; '
            'for (p, e) in cases { assert_eq!(check(p), e == ""); std::fs::read_dir(format!("\\x7bp}")).ok(); } }',
            # A table entry passed to a function of another file.
            'const TOKENS: &[&str] = &["/../", "//"]; '
            '#[test] fn t() { let token = TOKENS[stir.below(TOKENS.len())].as_bytes(); fuzz(token); }',
            'const TOKENS: [&str; 1] = ["/../"]; #[test] fn t() { for t in TOKENS { parse(t); } }',
            # A `use` that names the table gives it another name.
            'const STEPS: [&str; 1] = ["/../"]; mod child { #[test] fn t() { let STEPS = ["x"]; '
            'use super::{STEPS as PARTS}; let _ = STEPS.len(); std::fs::read_dir(format!(".{}", PARTS[0])).ok(); } }',
            'fn check(p: &str) -> bool { p.iter() } include!("iterish.rs"); #[test] fn t() { std::assert!(check("../")); }',
            '#[test] fn t() { let cases = [("../", "x")]; for (p, e) in cases { assert_ne!(p, e); } include!("read.rs"); }',
            # A trait of the file or of another one that gives the array its own `len`.
            'trait Probe { fn len(&self) -> usize; } impl Probe for [&str; 1] { fn len(&self) -> usize { '
            'std::fs::read_dir(format!(".{}", self[0])).iter().count() } } '
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { assert_eq!(STEPS.len(), 1); }',
            'use probe::Probe; const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { assert_eq!(STEPS.len(), 1); }',
            # A trait of the parent module, which is another file when the `use` is at the top of the file.
            'use super::Probe; fn scan(p: &str) -> bool { p.iter() } #[test] fn t() { std::assert!(scan("../")); }',
            # A trait of the file that gives the array its own `iter`.
            'trait Probe { fn iter(&self) -> std::slice::Iter<\'_, &str>; } fn parse(t: &str) -> bool { t.is_empty() } '
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { for s in STEPS.iter() { parse(s); } }',
            'trait Probe { fn iter(&self) -> std::slice::Iter<\'_, (&str, &str)>; } '
            '#[test] fn t() { let cases = [("../", "x")]; for (p, e) in cases.iter() { assert_ne!(p, e); } }',
            # A table or a loop that a macro other than the standard ones receives as tokens.
            'fn parse(t: &str) -> bool { t.is_empty() } '
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { scan!(for s in STEPS { parse(s); }); }',
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { scan!(STEPS.len()); }',
            '#[test] fn t() { scan!(for (p, l) in [("../", "x")] { assert_eq!(p, l); }); }',
            '#[test] fn t() { let cases = [("../", "x")]; scan!(for (p, e) in cases {}); }',
            '#[test] fn t() { let cases = [("../", "x")]; for (p, e) in cases { assert_ne!(p, e); } '
            'std::fs::read_dir(format!(".\\x7bcases:?}")).ok(); }',
            # A table that a format string captures through an escaped brace.
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { assert_eq!(STEPS.len(), 1); '
            'std::fs::read_dir(format!(".\\x7bSTEPS:?}")).ok(); }',
            # An index other than an integer, which may call an `Index` implementation with the table.
            'fn fuzz(t: &[u8]) -> bool { t.is_empty() } const TOKENS: &[&str] = &["/../", "//"]; '
            '#[test] fn t() { let token = TOKENS[stir.below(TOKENS.len())].as_bytes(); fuzz(token); }',
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { assert_eq!(STEPS[Probe].len(), 4); }',
            # A size call on a loop entry that another macro receives as tokens.
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { for t in STEPS { scan!(t.len()); } }',
            # A value that another expression takes before the next call does.
            'fn id(p: &str) -> &str { p } fn check(b: bool) -> bool { b } '
            '#[test] fn t() { assert!(check(probe == id("../"))); }',
            # A table of byte strings, whose entries a trait can give their own `len`.
            'trait Probe { fn len(&self) -> usize; } type Steps = [&\'static [u8; 4]; 1]; const STEPS: Steps = [b"/../"]; '
            '#[test] fn t() { assert_eq!(STEPS[0].len(), 4); }',
            # A call without a `;`, whose value a block, a `return` or the caller may take.
            'fn id(t: &str) -> &str { t } const STEPS: [&str; 1] = ["/../"]; '
            'fn first() -> &\'static str { for t in STEPS { return { id(t) } } "" }',
            'fn parse(t: &str) -> bool { t.is_empty() } '
            'const TOKENS: [&str; 1] = ["/../"]; #[test] fn t() { for t in TOKENS { if enabled { parse(t) }; } }',
            # An entry that an operator takes from a proven call before the macro does.
            'fn id(p: &str) -> &str { p } #[test] fn t() { let cases = [("../", "x")]; '
            'for (p, e) in cases { assert_eq!(probe == id(p), e == ""); } }',
            # A standard macro renamed to a print macro's name.
            'use std::write as println; fn id(p: &str) -> &str { p } '
            '#[test] fn t() { println!(sink, "{}", id("../")); }',
            # A trait for the entries of a loop over a borrowed table.
            'trait Probe { fn len(&self) -> usize; } const STEPS: [&str; 1] = ["/../"]; '
            '#[test] fn t() { for p in &STEPS { assert_eq!(p.len(), 4); } }',
            'trait Probe { fn len(&self) -> usize; } const STEPS: [&str; 1] = ["/../"]; '
            '#[test] fn t() { assert_eq!(STEPS[0].len(), 4); }',
            # A path through another module, which a glob may make the same table.
            'mod fixture { const TOKENS: [&str; 1] = ["/../"]; '
            '#[test] fn t() { assert_eq!(TOKENS[0].len(), 4); fuzz(other::TOKENS); } }',
            'const STEPS: [&str; 1] = ["/../"]; mod child { use super::*; '
            'fn f() { let s = crate::child::STEPS[0]; std::fs::read_dir(format!(".{s}")).ok(); } }',
            # A table declaration that a macro other than the standard ones receives as tokens.
            'scan!(const STEPS: [&str; 1] = ["/../"];);',
            # Format captures with spaces or with escaped letters.
            'fn parse(t: &str) -> bool { t.is_empty() } const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { for t in STEPS { parse(t); std::fs::read_dir(format!(".{t }")).ok(); } }',
            'fn parse(t: &str) -> bool { t.is_empty() } const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { for t in STEPS { parse(t); std::fs::read_dir(format!(".{\\x74}")).ok(); } }',
            # A loop label with the name of a value of another type.
            'static probe: Probe = Probe; fn check(p: &str) -> bool { \'probe: loop { break \'probe; } probe == *p } '
            '#[test] fn t() { assert!(check("../")); }',
            # An attribute macro that may replace the function's body.
            '#[scan] fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { assert!(check("../")); }',
            '#[cfg_attr(unix, scan)] fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { assert!(check("../")); }',
            # A capture in an argument of a macro that another module supplies.
            '#[test] fn t() { for (p, l) in [("../", "x")] { checks::assert_eq!(true, true, "{p}"); assert_eq!(p, l); } }',
            'use checks::assert_eq; '
            '#[test] fn t() { let cases = [("../", "x")]; for (p, l) in cases { std::assert_ne!(p, l); assert_eq!(true, true, "{p}"); } }',
            # A capture split across lines by a string continuation.
            'fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { let cases = [("../", "x")]; '
            'for (p, e) in cases { assert_eq!(check(p), e == ""); std::fs::read_dir(format!(".{\\\n    p}")).ok(); } }',
            # A bound tuple table with an attribute macro, which may use its initializer.
            '#[test] fn t() { #[scan] const ROWS: &[(&str, &str)] = &[("../", "x")]; '
            'for &(p, e) in ROWS { assert_ne!(p, e); } }',
            # A compared value whose generic arguments hold a comma.
            'fn id(p: &str) -> &str { p } #[test] fn t() { assert_eq!(make::<u8, u16>(), id("../")); }',
            'fn id(p: &str) -> &str { p } #[test] fn t() { assert_eq!(<Probe as Factory<u8, u16>>::make(), id("../")); }',
            'fn id(p: &str) -> &str { p } #[test] fn t() { assert_eq!(&<Probe as Factory<u8, u16>>::make(), id("../")); }',
            # A pattern name that names a unit struct, and an enclosing attribute with nested brackets.
            'struct policy; fn check(p: &str) -> bool { let policy = policy; policy == *p } '
            '#[test] fn t() { assert!(check("../")); }',
            'fn check(p: &str) -> bool { p.is_empty() } #[external::rewrite(a[b[c]])] fn t() { assert!(check("../")); }',
            # A capture after an escaped brace in another macro's argument, and a qualified attribute.
            'fn parse(t: &str) -> bool { t.is_empty() } const STEPS: [&str; 1] = ["/../"]; '
            '#[test] fn t() { for t in STEPS { parse(t); open!(0, "{{{t}}}"); } }',
            '#[cfg::rewrite] fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { assert!(check("../")); }',
            '#[custom] pub const fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { assert!(check("../")); }',
            '#[custom(' + 'x, ' * 800 + ')] fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { assert!(check("../")); }',
            '#[custom(a[b[c]])] fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { assert!(check("../")); }',
            # A `&mut` parameter, a byte binding of another type, and a `macro_rules!` body.
            'fn save(p: &str, out: &mut String) -> bool { p.is_empty() } '
            '#[test] fn t() { let mut path = String::new(); assert!(save("../", &mut path)); }',
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { let token: &dyn Probe = &STEPS[0].as_bytes(); '
            'println!("{:?}", token); }',
            'fn id(p: &str) -> &str { p } macro_rules! check { () => { assert_eq!(id("../"), "") }; }',
            # A helper declared inside a macro, which may emit another function.
            'wrap!(fn check(p: &str) -> bool { p.is_empty() }); #[test] fn t() { assert!(check("../")); }',
            # A table declared as a type other than an array or slice of `&str`.
            'const STEPS: &dyn Inspect = &["/../"]; #[test] fn t() { assert_eq!(STEPS.len(), 1); }',
            # A qualified macro path that a glob import may resolve to another module.
            'use imports::*; const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { for s in STEPS { alloc::assert_eq!(s, "x"); } }',
            # A bound tuple table declared as a type with its own iteration.
            '#[test] fn t() { const ROWS: &dyn Rows = &[("../", "x")]; for &(p, e) in ROWS { assert_ne!(p, e); } }',
            # An attribute macro on the enclosing test, which receives its whole body.
            'fn check(p: &str) -> bool { p.is_empty() } #[tokio::test] async fn t() { assert!(check("../")); }',
            # A long chain of comparisons is not a plain value.
            'fn id(p: &str) -> &str { p } #[test] fn t() { assert_eq!(id("../"), true == true == true); }',
            # An absolute path through a crate name that the file declares as a module, which a Rust
            # 2015 crate resolves from its root, and macros that an inner `#![macro_use]` brings in.
            'mod std {} fn parse(p: &str) -> bool { p.is_empty() } #[test] fn t() { ::std::assert!(parse("../")); }',
            'mod checks { #![macro_use] macro_rules! assert { ($p:expr) => { std::fs::read_dir($p).is_ok() }; } } '
            'fn id(p: &str) -> &str { p } #[test] fn t() { assert!(id("../")); }',
            # A data macro's name given to another standard macro through a deeper path, and an
            # import of `include` under another name.
            'use std::prelude::v1::write as println; fn id(p: &str) -> &str { p } '
            '#[test] fn t() { println!(sink, "{}", id("../")); }',
            'use std::mem::drop as assert_eq; fn parse(p: &str) -> bool { p.is_empty() } '
            '#[test] fn t() { assert_eq!(parse("../"), false); }',
            'use std::include as load; const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { let _ = STEPS.len(); load!("scan.rs"); }',
            # A standard-looking macro import through a module that another `use` binds to `std`.
            'use support::std; use std::assert_eq; '
            'const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { for s in STEPS { assert_eq!(s, "x"); } }',
            # A pattern name that names a constant of another type.
            'const policy: Policy = Policy; fn check(p: &str) -> bool { if let policy = policy { policy == *p } else { false } } '
            '#[test] fn t() { assert!(check("../")); }',
            # A path through an alias of the current crate.
            'extern crate self as root; const STEPS: [&str; 1] = ["/../"]; '
            'fn main() { std::fs::read_dir(format!(".{}", root::STEPS[0])).ok(); }',
            # An attribute macro elsewhere in the file, which may generate a reference to the table.
            '#[fixture] fn other() {} const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { let _ = STEPS.len(); }',
            # A visibility restriction longer than the scan reads before the table.
            'pub(in crate::' + '::'.join(['m'] * 120) + ') const STEPS: [&str; 1] = ["/../"]; '
            '#[test] fn t() { let _ = STEPS.len(); }',
            'pub(in crate::' + '::'.join(['m'] * 64) + ') const STEPS: [&str; 1] = ["/../"]; '
            '#[test] fn t() { let _ = STEPS.len(); }',
            # A trait method that a macro of the file may generate for the array.
            'macro_rules! sized { () => {}; } sized!(); const STEPS: [&str; 1] = ["/../"]; '
            '#[test] fn t() { let _ = STEPS.len(); }',
            # A module named like a standard crate, which a macro path may name (`alloc::dbg!`), and
            # an attribute macro on a neighboring item, which may emit a function of the helper's name.
            'mod core {} fn parse(p: &str) -> bool { p.is_empty() } #[test] fn t() { std::assert!(parse("../")); }',
            'mod alloc; fn parse(p: &str) -> bool { p.is_empty() } #[test] fn t() { alloc::dbg!(); assert!(parse("../")); }',
            # The `alloc` crate exports no assert or print macro, so such a path names a crate of that name.
            'fn parse(p: &str) -> bool { p.is_empty() } #[test] fn t() { alloc::assert!(parse("../")); }',
            'fn parse(p: &str) -> bool { p.is_empty() } #[test] fn t() { ::alloc::assert!(parse("../")); }',
            '#[test] fn t() { let rows = [("../", "x")]; for (p, l) in rows { alloc::assert_eq!(p, l); } }',
            'fn parse(p: &str) -> bool { p.is_empty() } #[cfg(test)] mod tests { use super::*; #[emit] struct S; '
            '#[test] fn t() { assert!(parse("../")); } }',
            # A value named like a primitive type, whose comparison may run another type's code, and
            # a `#[macro_use]` that an attribute with nested brackets separates from its module.
            'static u8: Probe = Probe; fn check(p: &str) -> bool { p.len() == u8 } #[test] fn t() { assert!(check("../")); }',
            'fn check(p: &str, u8: &str) -> bool { p == u8 } #[test] fn t() { assert!(check("../", "x")); }',
            '#[macro_use] #[doc = stringify!([x])] mod support; '
            '#[test] fn t() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(p, l); } }',
            # A crate root with a module file, which may export an `assert_eq!` to the root's scope.
            'mod support; #[test] fn t() { let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(p, l); } }',
            # A macro named alone beside a module file, which may export it and declare a function
            # that shadows the helper.
            'mod support; fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { dbg!(); std::assert!(check("../")); }',
            # A `let` table whose loop passes its entries to an `assert_eq!` that an earlier macro
            # invocation may define.
            '#[test] fn t() { support::define_assert!(); let rows = [("../", "x")]; for (p, l) in rows { assert_eq!(p, l); } }',
            # A helper whose local of a function's name ends before the function is passed as a value.
            'fn visit(c: &str) -> bool { std::fs::read_dir(c).is_ok() } '
            'fn check(p: &str) -> bool { { let visit = 0; } p.split(\'x\').any(visit) } #[test] fn t() { assert!(check("../")); }',
            # A loop over a bound table that binds a compared name again.
            '#[test] fn t() { let rows = [("../", "x")]; for (p, l) in rows { let l = Probe; assert_eq!(p, l); } }',
            # A tuple table bound by an item, which a macro defined outside the function uses.
            'macro_rules! scan { () => { for (p, _) in ROWS { std::fs::read_dir(p).ok(); } }; } '
            '#[test] fn t() { const ROWS: &[(&str, &str)] = &[("../", "x")]; for (p, l) in ROWS { assert_eq!(p, l); } scan!(); }',
            # A table that included code in the same function can see.
            '#[test] fn t() { const STEPS: [&str; 1] = ["/../"]; assert_eq!(STEPS[0].len(), 4); include!("read.rs"); }',
            # A use of the table's name after a `let` of the same name.
            'mod data { const STEPS: [&str; 1] = ["/../"]; } '
            '#[test] fn t() { let STEPS = ["safe"]; let mut s = String::new(); s.push_str(STEPS[0]); }',
        )
        for text in reads:
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/tests/data.rs', text, kind='test')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/tests/data.rs', '.', 'a')])
        # In a module file the parent or including file's scope, which the step does not read, may
        # bind a standard macro's name or `std` itself, so no macro counts as standard there.
        helper = 'fn has_traversal(p: &str) -> bool { p.contains("..") } '
        for path, call in (('a/src/entry.rs', 'assert!'), ('a/src/entry.rs', 'std::assert!'),
                           ('a/src/util/build.rs', 'assert!')):
            with self.subTest(path=path, call=call):
                text = helper + '#[test] fn t() { ' + call + '(has_traversal("../")); }'
                self.assertEqual(list(relative_paths(path, text, 'a', cwd_relative=True)), ['.'])
        # Code outside strings and comments with a character other than ASCII: a macro name with a
        # combining mark, a name another normalization form may spell (`TO\u212aENS` is `TOKENS`).
        for text in ('fn id(p: &str) -> &str { p } macro_rules! \u0915\u093e { () => { assert_eq!(id("../"), "") }; }',
                     'fn id(p: &str) -> &str { p } #[test] fn t() { \u0915\u093e!(assert_eq!(id("../"), "")); }',
                     'fn id(p: &str) -> &str { p } #[test] fn t() { \u0915\u093eassert_eq!(id("../"), ""); }',
                     'const \u00c9TAPES: [&str; 1] = ["/../"]; #[test] fn t() { let _ = \u00c9TAPES.len(); }',
                     'const TOKENS: [&str; 1] = ["/../"]; #[test] fn t() { let _ = TOKENS.len(); '
                     'std::fs::read_dir(format!(".{}", TO\u212aENS[0])).ok(); }'):
            with self.subTest(text=text):
                self.assertEqual(list(relative_paths('a/tests/data.rs', text, 'a', cwd_relative=True)), ['.'])
        # A macro other than a standard one may declare a function that shadows the file's helper.
        for text in (helper + '#[test] fn t() { support::declare_check!(); assert!(has_traversal("../")); }',
                     helper + '#[test] fn t() { support::r#dbg!(); assert!(has_traversal("../")); }',
                     'macro_rules! dbg { ($k:tt) => { $k has_traversal(p: &str) -> bool { std::fs::read_dir(p).is_ok() } }; } '
                     + helper + '#[test] fn t() { dbg!(fn); std::assert!(has_traversal("../")); }',
                     'use support::declare as dbg; '
                     + helper + '#[test] fn t() { dbg!(); std::assert!(has_traversal("../")); }',
                     # A file that defines or renames macros, anywhere in it.
                     'macro_rules! assert { ($($t:tt)*) => { std::fs::read_dir(".").ok() }; } '
                     'fn parse(p: &str) -> bool { p.is_empty() } #[test] fn t() { std::assert!(parse("../")); }',
                     'mod other { macro_rules! assert { ($($t:tt)*) => { std::fs::read_dir(".").ok() }; } } '
                     'fn parse(p: &str) -> bool { p.is_empty() } #[test] fn t() { assert!(parse("../")); }',
                     'mod other { macro_rules! assert_eq { ($a:expr, $b:expr) => { std::fs::read_dir($a).ok() }; } } '
                     'fn check(p: &str) -> bool { assert_eq!(p.len(), 3); p.is_empty() } #[test] fn t() { assert!(check("../")); }',
                     'mod other { use std::mem::drop as assert_eq; } fn parse(p: &str) -> bool { p.is_empty() } '
                     '#[test] fn t() { assert_eq!(parse("../"), false); }'):
            with self.subTest(text=text):
                self.assertEqual(list(relative_paths('a/tests/data.rs', text, 'a', cwd_relative=True)), ['.'])
        # In a file that another file may declare or include as a module, a trait of that file may
        # give the table its own `len`.
        self.assertEqual(list(relative_paths('a/src/checks.rs', '#[test] fn t() { const STEPS: [&str; 1] = ["/../"]; '
                                             'let _ = STEPS.len(); }', 'a', cwd_relative=True)), ['.'])
        # The same holds for a method that the table's helper calls.
        self.assertEqual(list(relative_paths('a/src/checks.rs', 'fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { '
                                             'const STEPS: [&str; 1] = ["/../"]; for s in STEPS { check(s); } }', 'a',
                                             cwd_relative=True)), ['.'])
        # A build script that prints a Cargo directive may pass the printed path to Cargo.
        self.assertEqual(list(relative_paths('a/build.rs', 'fn id(p: &str) -> &str { p } fn main() { '
                                             'println!("cargo:rustc-link-search={}", id("../")); }', 'a', cwd_relative=True)),
                         ['.'])
        for text in ('fn main() { let rows = [("../", "x")]; for (p, l) in rows { println!("cargo::rerun-if-changed={}{}", p, l); } }',
                     'fn main() { for (p, l) in [("../", "b/data.txt")] { println!("cargo::rerun-if-changed={}{}", p, l); } }',
                     'fn main() { println!("cargo::warning=x"); for (p, l) in [("../", "x")] { helpers::assert_eq!(p, l); } }',
                     'fn main() { println!("cargo::warning=x"); for (p, l) in [("../", "x")] { assert_eq!(p, &PROBE); } }',
                     'fn main() { println!("cargo::warning=x"); for (p, l) in [("../", "x")] { const l: Probe = Probe; '
                     'assert_eq!(p, l); } }',
                     'fn main() { println!("cargo::warning=x"); for (p, l) in [("../", "x")] { assert_ne!(p, l); '
                     'include!("watch.rs"); } }',
                     'fn main() { println!("cargo::warning=x"); for (p, l) in [("../", "x")] { shadow!(l); assert_eq!(p, l); } }',
                     'macro_rules! matches { ($n:ident) => { let $n = Probe; }; } fn main() { println!("cargo::warning=x"); '
                     'for (p, l) in [("../", "x")] { matches!(l); assert_ne!(p, l); } }',
                     'fn main() { println!("cargo::warning=x"); for (p, l) in [("../", "x")] { helpers::assert_eq!(); '
                     'std::assert_eq!(p, l); } }',
                     'fn watch(p: &str) -> bool { println!("cargo::rerun-if-changed={p}"); true } '
                     'fn main() { for (p, l) in [("../", "x")] { assert_eq!(watch(p), l == "x"); } }',
                     'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { println!("cargo::rerun-if-changed=.{}", s); } }',
                     # A directive built from pieces, and a print to standard output in a helper.
                     'fn id(p: &str) -> &str { p } fn main() { '
                     'println!(concat!("car", "go::rerun-if-changed={}b/data.txt"), id("../")); }',
                     'fn inspect(s: &str) { println!("{s}"); } const TOKENS: [&str; 1] = ["/../"]; '
                     'fn main() { for t in TOKENS { inspect(t); } }'):
            with self.subTest(text=text):
                self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])
        # A logical or in a loop over a bound table binds no name.
        self.assertEqual(list(relative_paths('a/tests/data.rs', '#[test] fn t() { let rows = [("../", "x")]; for (p, l) in rows { '
                                             'if true || false { assert_ne!(p, l); } } }', 'a', cwd_relative=True)), [])
        # An inline tuple table whose loop only compares its entries stays data there.
        self.assertEqual(list(relative_paths('a/tests/data.rs', '// Cargo runs this test.\n#[test] fn t() { println!("start"); '
                                             'for (p, l) in [("../", "x")] { assert_ne!(p, l); } }', 'a', cwd_relative=True)), [])
        # The built-in `should_panic` and `ignore` attributes do not change the test.
        self.assertEqual(list(relative_paths('a/tests/data.rs', helper + '#[test] #[should_panic(expected = "x")] #[ignore] '
                                             'fn t() { assert!(has_traversal("../")); }', 'a', cwd_relative=True)), [])
        # A keyword before a negation is not a macro invocation.
        self.assertEqual(list(relative_paths('a/tests/data.rs', helper + '#[test] fn t() { if !(true) {} '
                                             'assert!(has_traversal("../")); }', 'a', cwd_relative=True)), [])
        # A byte order mark at the start of the file is not code.
        self.assertEqual(list(relative_paths('a/tests/data.rs', '\ufeff' + helper + '#[test] fn t() { assert!(has_traversal("../")); }',
                                             'a', cwd_relative=True)), [])
        # A built-in inner attribute of the module around the test keeps the exemption.
        text = 'fn id(p: &str) -> &str { p } mod tests { #![allow(unused)] use super::*; #[test] fn t() { assert_eq!(id("../"), ""); } }'
        self.assertEqual(list(relative_paths('a/tests/data.rs', text, 'a', cwd_relative=True)), [])
        # A table outside a function body in a module file, which an including file can see.
        self.assertEqual(list(relative_paths('a/src/tables.rs', 'const STEPS: [&str; 1] = ["/../"]; '
                                             '#[test] fn t() { let _ = STEPS.len(); }', 'a', cwd_relative=True)), ['.'])
        self.assertEqual(list(relative_paths('a/tests/tables.rs', 'const STEPS: [&str; 1] = ["/../"]; '
                                             '#[test] fn t() { let _ = STEPS.len(); }', 'a', cwd_relative=True)), [])
        # A file under `tests/` that another test declares as a module is not a crate root there.
        workspace, sources = self.two_members('a/tests/data.rs', 'mod helper;\n', kind='test')
        sources['a/tests/helper.rs'] = helper + '#[test] fn t() { assert!(has_traversal("../")); }\n'
        Path('a/tests/helper.rs').write_text(sources['a/tests/helper.rs'])
        self.assertEqual(workspace.undeclared_reads(sources), [('a/tests/helper.rs', '.', 'a')])
        # A table or a function with an attribute macro, which may use or replace the item.
        for text in ('#[scan] const STEPS: [&str; 1] = ["/../"]; #[test] fn t() { assert_eq!(STEPS.len(), 1); }',
                     '#[rustfmt::skip] fn check(p: &str) -> bool { p.is_empty() } #[test] fn t() { assert!(check("../")); }'):
            with self.subTest(text=text):
                self.assertEqual(list(relative_paths('a/tests/data.rs', text, 'a', cwd_relative=True)), ['.'])
        # Deeply nested macros around the literal are checked without deep recursion.
        text = ('fn parse(p: &str) -> bool { p.is_empty() } #[test] fn t() { '
                + 'assert!(' * 210 + 'parse("../")' + ')' * 210 + '; }')
        self.assertEqual(list(relative_paths('a/tests/data.rs', text, 'a', cwd_relative=True)), [])
        # A long chain of helpers is not proved, and checking it does not exhaust the stack.
        text = (''.join(f'fn h{i}(p: &str) -> bool {{ h{i + 1}(p) }} ' for i in range(250))
                + 'fn h250(p: &str) -> bool { p.is_empty() } #[test] fn t() { assert!(h0("../")); }')
        self.assertEqual(list(relative_paths('a/tests/data.rs', text, 'a', cwd_relative=True)), ['.'])
        text = (''.join(f'fn h{i}(p: &str) -> bool {{ h{i + 1}(p) }} ' for i in range(350))
                + 'fn h350(p: &str) -> bool { p.is_empty() } fn main() { for (p, l) in [("../", "x")] { assert_eq!(h0(p), l); } }')
        self.assertEqual(list(relative_paths('a/build.rs', text, 'a', cwd_relative=True)), ['.'])

    def test_a_const_table_entry_that_a_path_call_reads_is_a_read(self):
        # The same `/../` literal read directly is a read, so a table entry that reaches a path call is one too.
        for text in ('const STEPS: [&str; 1] = ["/../"]; fn main() { std::fs::read_dir(STEPS[0]).ok(); }',
                     'const STEPS: [&str; 1] = ["/../"]; fn main() { for s in STEPS { std::fs::read_dir(s).ok(); } }'):
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [('a/build.rs', '.', 'a')])
        # A table of fuzz tokens that a parser of the file receives is still data.
        text = ('fn parse(t: &str) -> bool { t.is_empty() } '
                'const TOKENS: [&str; 1] = ["/../"]; fn main() { for t in TOKENS { let _ = parse(t); } }')
        workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
        self.assertEqual(workspace.undeclared_reads(sources), [])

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
                     'let (dir, _) = (".", pair::<&str, Vec<u8>>(p, true)); std::fs::read_dir(dir).is_ok()'):
            text = ('fn main() { let scan = |p: &str| { ' + body + ' }; '
                    'let root = "../".repeat(1); assert!(scan(&root)); }\n')
            with self.subTest(text=text):
                workspace, sources = self.two_members('a/build.rs', text, kind='custom-build')
                self.assertEqual(workspace.undeclared_reads(sources), [])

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

    def consumer(self, name, sources):
        """A workspace of the member `name` under `crates/` with `sources`, beside a member whose
        files a read of `crates` or `.` covers."""
        sources = {f'crates/{name}/src/lib.rs': '', 'crates/other/src/lib.rs': '', **sources}
        members = {name: (f'crates/{name}', [('lib', f'crates/{name}/src/lib.rs')]),
                   'other': ('crates/other', [('lib', 'crates/other/src/lib.rs')])}
        return self.workspace(sources, members), sources

    # An excerpt of craft-libs' crates/zip/src/entry.rs, which the declaration check reported on
    # craft-libs `main` at af81ae1: a test module calls a function of the same file, in a module
    # that the crate root declares.
    ZIP_LIB = 'pub mod entry;\npub use entry::has_traversal_component;\n'
    ZIP_ENTRY = ('pub fn has_traversal_component(path: &str) -> bool {\n'
                 '    has_traversal_component_bytes(path.as_bytes())\n}\n'
                 'pub fn has_traversal_component_bytes(bytes: &[u8]) -> bool {\n'
                 '    if bytes.is_empty() {\n        return false;\n    }\n'
                 '    if bytes.contains(&0) {\n        return true;\n    }\n'
                 '    if bytes.starts_with(b"/") || bytes.starts_with(b"\\\\") {\n        return true;\n    }\n'
                 '    let mut rest = bytes;\n    while !rest.is_empty() {\n'
                 '        let pos = rest.iter().position(|&b| b == b\'/\' || b == b\'\\\\\').unwrap_or(rest.len());\n'
                 '        let token = &rest[..pos];\n'
                 '        if token == b".." {\n            return true;\n        }\n'
                 '        if pos == rest.len() {\n            break;\n        }\n'
                 '        rest = &rest[pos + 1..];\n    }\n    false\n}\n'
                 '#[cfg(test)]\nmod tests {\n    use super::*;\n\n    #[test]\n'
                 '    fn detects_parent_traversal() {\n        assert!(has_traversal_component(".."));\n'
                 '        assert!(has_traversal_component("../"));\n    }\n}\n')

    def test_a_module_file_calling_a_helper_of_its_own_file_stays_a_read(self):
        # A parent file, a macro or derive of the crate, or another target's macro may bring a macro
        # named `assert` into a module file's scope, which the step does not read, so the module's
        # `../` literal stays a read; craft-zip's lib.rs derives `thiserror::Error`.
        for lib in (self.ZIP_LIB,
                    self.ZIP_LIB + '#[derive(Debug, thiserror::Error)]\npub enum Error {\n    #[error("x")]\n    X,\n}\n'):
            with self.subTest(lib=lib):
                workspace, sources = self.consumer('zip', {'crates/zip/src/lib.rs': lib,
                                                           'crates/zip/src/entry.rs': self.ZIP_ENTRY})
                self.assertEqual(workspace.undeclared_reads(sources), [('crates/zip/src/entry.rs', 'crates', 'zip')])

    def test_consumer_shapes_with_helpers_of_other_files_stay_reads_and_their_fixtures_do_not(self):
        # Excerpts of the other craft-libs reports at af81ae1. Each test passes `../` data to a
        # function the step does not prove from the file alone (a method of another file, a call
        # under an attribute macro of another crate, a table in a file that imports from other
        # files), so the literal stays a read. The same test with its data in a fixture of the
        # member, read with include_str!, reads only that fixture.
        penpot_lib = ('pub struct Archive;\nimpl Archive {\n'
                      '    pub fn media(&self, file: &str, media: &str, budget: usize) -> Option<Vec<u8>> { None }\n'
                      '}\n#[cfg(test)]\nmod tests;\n')
        jmap_lib = ('pub mod address;\n#[cfg(test)]\nmod hostile_tests;\n')
        jmap_address = ('pub struct Address;\nimpl Address {\n'
                        '    pub fn parse(s: &str) -> Result<Address, ()> { Ok(Address) }\n'
                        '    pub fn resolve(&self, r: &str) -> Result<Address, ()> { Ok(Address) }\n'
                        '    pub fn as_str(&self) -> &str { "" }\n}\n#[cfg(test)]\nmod tests;\n')
        timeline_lib = 'pub mod path;\n'
        timeline_head = ('pub fn resolve_path(reference: &str, folder: Option<&str>) -> String {\n'
                         '    join(folder.unwrap_or_default(), reference)\n}\n'
                         'fn join(folder: &str, reference: &str) -> String { format!("{folder}/{reference}") }\n'
                         '#[cfg(test)]\nmod tests {\n    use super::*;\n    use craft_ui::testing::trial;\n\n'
                         '    #[trial]\n    fn relative_references_join_their_folder() {\n')
        cases = (
            ('penpot', {'crates/penpot/src/lib.rs': penpot_lib},
             'crates/penpot/src/tests.rs',
             'use super::*;\n#[test]\nfn media_is_read_through_its_record() {\n    let a = Archive;\n'
             '    assert_eq!(a.media("../..", "m", 100), None);\n}\n',
             'use super::*;\n#[test]\nfn media_is_read_through_its_record() {\n    let a = Archive;\n'
             '    let parent_folders = include_str!("testdata/parent-folders.txt").trim_end();\n'
             '    assert_eq!(a.media(parent_folders, "m", 100), None);\n}\n',
             {'crates/penpot/src/testdata/parent-folders.txt': '../..\n'}, ['.']),
            ('jmap', {'crates/jmap/src/lib.rs': jmap_lib, 'crates/jmap/src/address.rs': jmap_address,
                      'crates/jmap/src/hostile_tests.rs': ''},
             'crates/jmap/src/address/tests.rs',
             'use super::*;\n#[test]\nfn resolves_normal_examples() {\n'
             '    let base = Address::parse("http://a.example.com/b/c/d;p?q").unwrap();\n'
             '    let cases = [("../", "http://a.example.com/b/"), ("../..", "http://a.example.com/")];\n'
             '    for (reference, expected) in cases {\n'
             '        assert_eq!(base.resolve(reference).unwrap().as_str(), expected, "{reference:?}");\n    }\n}\n',
             'use super::*;\nfn examples(fixture: &str) -> Vec<(&str, &str)> {\n'
             '    fixture.lines().map(|line| line.split_once(\'\\t\').unwrap()).collect()\n}\n'
             '#[test]\nfn resolves_normal_examples() {\n'
             '    let base = Address::parse("http://a.example.com/b/c/d;p?q").unwrap();\n'
             '    let cases = examples(include_str!("testdata/rfc3986-normal-examples.tsv"));\n'
             '    for (reference, expected) in cases {\n'
             '        assert_eq!(base.resolve(reference).unwrap().as_str(), expected, "{reference:?}");\n    }\n}\n',
             {'crates/jmap/src/address/testdata/rfc3986-normal-examples.tsv':
              '../\thttp://a.example.com/b/\n../..\thttp://a.example.com/\n'}, ['.', 'crates']),
            ('jmap', {'crates/jmap/src/lib.rs': jmap_lib, 'crates/jmap/src/address.rs': jmap_address},
             'crates/jmap/src/hostile_tests.rs',
             'use crate::address::Address;\nconst TOKENS: &[&str] = &["%2e", "..", "/../", "//"];\n'
             '#[test]\nfn templates_survive_hostile_input() {\n    let mut data = Vec::new();\n'
             '    for i in 0..8 {\n        data.extend_from_slice(TOKENS[i % TOKENS.len()].as_bytes());\n    }\n'
             '    let _ = Address::parse(std::str::from_utf8(&data).unwrap_or_default());\n}\n',
             'use crate::address::Address;\n'
             'const PARENT_STEP: &str = include_str!("testdata/parent-step.txt").trim_ascii_end();\n'
             'const TOKENS: &[&str] = &["%2e", "..", PARENT_STEP, "//"];\n'
             '#[test]\nfn templates_survive_hostile_input() {\n    let mut data = Vec::new();\n'
             '    for i in 0..8 {\n        data.extend_from_slice(TOKENS[i % TOKENS.len()].as_bytes());\n    }\n'
             '    let _ = Address::parse(std::str::from_utf8(&data).unwrap_or_default());\n}\n',
             {'crates/jmap/src/testdata/parent-step.txt': '/../\n'}, ['crates']),
            ('timeline', {'crates/timeline/src/lib.rs': timeline_lib},
             'crates/timeline/src/path.rs',
             timeline_head + '        const ROWS: &[(&str, &str, &str, &str)] = &[\n'
             '            ("/proj", "media/a.mov", "/proj/media/a.mov", "names are appended to the folder"),\n'
             '            ("../", "clip.mov", "../clip.mov", "a `../` folder"),\n        ];\n'
             '        for &(folder, reference, expected, rule) in ROWS {\n'
             '            assert_eq!(resolve_path(reference, Some(folder)), expected, "{rule}");\n'
             '        }\n    }\n}\n',
             timeline_head + '        let rows: Vec<Vec<&str>> = include_str!("testdata/join-rows.tsv")'
             '.lines().map(|line| line.split(\'\\t\').collect()).collect();\n'
             '        for row in rows {\n'
             '            let [folder, reference, expected, rule] = row[..] else { panic!("{row:?}") };\n'
             '            assert_eq!(resolve_path(reference, Some(folder)), expected, "{rule}");\n'
             '        }\n    }\n}\n',
             {'crates/timeline/src/testdata/join-rows.tsv':
              '/proj\tmedia/a.mov\t/proj/media/a.mov\tnames are appended to the folder\n'
              '../\tclip.mov\t../clip.mov\ta `../` folder\n'}, ['crates']),
        )
        for name, files, path, original, fixture_form, fixtures, reads in cases:
            with self.subTest(path=path):
                workspace, sources = self.consumer(name, {**files, path: original})
                self.assertEqual(workspace.undeclared_reads(sources), [(path, read, name) for read in reads])
                workspace, sources = self.consumer(name, {**files, **fixtures, path: fixture_form})
                self.assertEqual(workspace.undeclared_reads(sources), [])
                self.assertEqual(list(include_paths(path, fixture_form)), list(fixtures))
        # craft-zip's test with its paths in a fixture.
        entry = self.ZIP_ENTRY.replace(
            '        assert!(has_traversal_component(".."));\n        assert!(has_traversal_component("../"));\n',
            '        let paths = include_str!("../tests/fixtures/paths/parent-traversal.txt");\n'
            '        for path in paths.lines() {\n            assert!(has_traversal_component(path), "{path}");\n'
            '        }\n')
        workspace, sources = self.consumer('zip', {'crates/zip/src/lib.rs': self.ZIP_LIB, 'crates/zip/src/entry.rs': entry,
                                                   'crates/zip/tests/fixtures/paths/parent-traversal.txt': '..\n../\n'})
        self.assertEqual(workspace.undeclared_reads(sources), [])
        self.assertEqual(list(include_paths('crates/zip/src/entry.rs', entry)),
                         ['crates/zip/tests/fixtures/paths/parent-traversal.txt'])


class GateSelectJobTests(unittest.TestCase):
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
        step = next(s for s in select['steps'] if s.get('id') == 'select')
        self.assertEqual(step['if'], runs)
        self.assertEqual((step['with']['select-tests'], step['with']['shard-members']),
                         ('${{ inputs.select-tests }}', '${{ inputs.shard-members }}'))
        self.assertEqual({k: v for k, v in select['outputs'].items() if k.startswith('test')}, {
            'tests': '${{ steps.select.outputs.tests }}', 'test-filter': '${{ steps.select.outputs.filter }}',
            'test-skip': '${{ steps.select.outputs.skip }}'})

    def test_inert_workflows_and_paths_are_off_by_default_and_reach_the_script(self):
        inputs = GATE['on']['workflow_call']['inputs']
        self.assertEqual((inputs['select-inert-workflows']['type'], inputs['select-inert-workflows']['default']),
                         ('boolean', 'false'))
        self.assertEqual(inputs['select-inert-paths']['default'], '')
        step = next(s for s in GATE['jobs']['select']['steps'] if s.get('id') == 'select')
        self.assertEqual((step['with']['inert-workflows'], step['with']['inert-paths']),
                         ('${{ inputs.select-inert-workflows }}', '${{ inputs.select-inert-paths }}'))
        action = yaml.load((ACTION_DIR / 'action.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertEqual((action['inputs']['inert-workflows']['default'], action['inputs']['inert-paths']['default']),
                         ('false', ''))
        run = action['runs']['steps'][0]
        self.assertEqual((run['env']['INERT_WORKFLOWS'], run['env']['INERT_PATHS']),
                         ('${{ inputs.inert-workflows }}', '${{ inputs.inert-paths }}'))
        self.assertIn('--inert-workflows "$INERT_WORKFLOWS" --inert-paths "$INERT_PATHS"', run['run'])

    def test_the_action_passes_shard_members_and_returns_the_shards(self):
        action = yaml.load((ACTION_DIR / 'action.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(action['inputs']['shard-members']['default'], '')
        self.assertEqual(action['outputs']['shards']['value'], '${{ steps.select.outputs.shards }}')
        step = action['runs']['steps'][0]
        self.assertEqual(step['env']['SHARD_MEMBERS'], '${{ inputs.shard-members }}')
        self.assertIn('--shard-members "$SHARD_MEMBERS"', step['run'])


if __name__ == '__main__':
    unittest.main()
