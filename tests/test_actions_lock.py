"""Verify the actions.lock resolution helper used by pin-check tests."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from actions_lock import resolve_pinned_commit, resolve_pinned_ref


class ActionsLockHelperTests(unittest.TestCase):
    def test_accepts_inline_commit_sha_and_locked_tags(self):
        sha = '3d3c42e5aac5ba805825da76410c181273ba90b1'
        self.assertEqual(resolve_pinned_commit(f'actions/checkout@{sha}'), sha)
        self.assertEqual(
            resolve_pinned_commit('actions/checkout@v7.0.1', workflow='.github/workflows/ast-grep.yml'),
            sha,
        )
        self.assertEqual(
            resolve_pinned_ref('actions/cache/restore@v5.1.0'),
            'actions/cache/restore@caa296126883cff596d87d8935842f9db880ef25',
        )
        self.assertEqual(
            resolve_pinned_ref('Swatinem/rust-cache@v2.9.3', workflow='.github/workflows/release.yml'),
            'Swatinem/rust-cache@d1527c8f67ef9af357290475d4af4b0fab8f12e0',
        )

    def test_rejects_unpinned_branch_floating_or_unlisted_refs(self):
        for bad in (
            'actions/checkout@main',
            'actions/checkout@v7',
            'actions/checkout@v999.0.0',
            'actions/checkout',
            'not-an-action@v1.0.0',
        ):
            with self.subTest(uses=bad):
                self.assertIsNone(resolve_pinned_commit(bad))
        self.assertIsNone(
            resolve_pinned_commit(
                'determinatesystems/nix-installer-action@v23',
                workflow='.github/workflows/ast-grep.yml',
            )
        )


if __name__ == '__main__':
    unittest.main()
