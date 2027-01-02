"""actions/gate-setup, the setup every gate.yml job shares: pinned actions, and a dependency cache
that only the shared rust-cache action keys."""
from pathlib import Path
import re
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
SETUP = yaml.load((ROOT / 'actions/gate-setup/action.yml').read_text(), Loader=yaml.BaseLoader)
STEPS = SETUP['runs']['steps']
OWN = 'storytold/craft-common-actions/actions/'
# First-party actions in storytold/craft-common-actions are always referenced at @main.
OWN_ACTION_REV = 'main'
CACHE = f'{OWN}rust-cache@{OWN_ACTION_REV}'


class PinTests(unittest.TestCase):
    def test_every_action_is_pinned_to_a_commit(self):
        for s in STEPS:
            if 'uses' in s:
                with self.subTest(uses=s['uses']):
                    if s['uses'].startswith(OWN):
                        self.assertTrue(s['uses'].endswith('@main'))
                    else:
                        self.assertRegex(s['uses'], r'@[0-9a-f]{40}$')

    def test_first_party_actions_share_one_reviewed_revision(self):
        names = set()
        for s in STEPS:
            if s.get('uses', '').startswith(OWN):
                name, revision = s['uses'][len(OWN):].split('@')
                self.assertEqual(revision, OWN_ACTION_REV, name)
                names.add(name)
        self.assertEqual(names, {'checkout-craft-i18n', 'install-apt-packages', 'rust-cache', 'restore-mtimes'})


class CacheTests(unittest.TestCase):
    def test_restores_through_the_shared_action_only(self):
        calls = [s for s in STEPS if s.get('uses') == CACHE]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['with']['cache-version'], '${{ inputs.cache-version }}')
        self.assertEqual(calls[0]['with']['save-if'], '${{ inputs.cache-save }}')
        self.assertEqual(calls[0]['with']['cache-on-failure'], 'false')
        for s in STEPS:
            with self.subTest(step=s.get('name', s.get('uses'))):
                self.assertNotRegex(s.get('uses', ''), r'^[^/]+/rust-cache@')

    def test_steps_before_the_cache_do_not_add_cargo_home_or_a_wrapper_to_the_key(self):
        cache = next(i for i, s in enumerate(STEPS) if s.get('uses') == CACHE)
        for s in STEPS[:cache]:
            # Conservative source guard, not shell data-flow analysis.
            self.assertNotIn('CARGO_HOME', s.get('run', ''), s.get('name', s.get('uses')))
            self.assertNotIn('RUSTC_WRAPPER', s.get('run', ''), s.get('name', s.get('uses')))
        install = next(s for s in STEPS if s.get('name') == 'Install Rust')
        # Replacing rustup with an action that exports CARGO_HOME needs a cache-contract review.
        self.assertNotIn('GITHUB_ENV', install['run'])

    def test_mtimes_are_restored_only_for_a_restored_workspace_entry(self):
        restore = next(s for s in STEPS if s.get('uses', '').startswith(f'{OWN}restore-mtimes@'))
        self.assertEqual(restore['with'], {'mode': 'restore'})
        self.assertEqual(restore['if'], "inputs.runtime-only != 'true' && inputs.rust-cache == 'true' "
                                        "&& inputs.cache-workspace-crates == 'true' "
                                        "&& inputs.cold-build != 'true'")
        self.assertGreater(STEPS.index(restore), next(i for i, s in enumerate(STEPS) if s.get('uses') == CACHE))

    def test_runtime_only_skips_build_steps_and_uses_runtime_inputs(self):
        self.assertEqual(SETUP['inputs']['runtime-only']['default'], 'false')
        for step_name in ('Check out craft-fonts', 'Check out craft-i18n', 'Free disk space',
                          'Install Linux build dependencies', 'Install Rust', 'Install sccache', 'Use sccache'):
            step = next(s for s in STEPS if s.get('name') == step_name)
            self.assertIn("inputs.runtime-only != 'true'", step['if'], step_name)
        rt_deps = next(s for s in STEPS if s.get('name') == 'Install Linux runtime dependencies')
        self.assertIn("inputs.runtime-only == 'true'", rt_deps['if'])
        self.assertEqual(rt_deps['with']['packages'], '${{ inputs.runtime-packages }}')
        tools_step = next(s for s in STEPS if s.get('name') == 'Install cargo tools')
        self.assertIn("inputs.runtime-only == 'true'", tools_step['with']['tool'])


class CallerEnvironmentTests(unittest.TestCase):
    def test_dev_codegen_units_are_validated_and_exported(self):
        caller_env = next(s for s in STEPS if s.get('name') == 'Caller environment')
        self.assertIn("inputs.dev-codegen-units != ''", caller_env['if'])
        self.assertEqual(caller_env['env']['DEV_CGU'], '${{ inputs.dev-codegen-units }}')
        self.assertIn('CARGO_PROFILE_DEV_CODEGEN_UNITS=$DEV_CGU', caller_env['run'])
        # Fail closed on a typo instead of exporting a value Cargo would reject.
        self.assertIn('^[1-9][0-9]*$', caller_env['run'])


if __name__ == '__main__':
    unittest.main()
