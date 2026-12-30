"""Resolve GitHub Action `uses:` references to pinned commits via `.github/workflows/actions.lock`."""
from functools import lru_cache
from pathlib import Path
import re

import yaml

ROOT = Path(__file__).resolve().parents[1]
LOCKFILE = ROOT / '.github/workflows/actions.lock'
ACTION_NAME = re.compile(r'^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+$')
COMMIT_SHA = re.compile(r'^[0-9a-f]{40}$')
LOCKED_COMMIT = re.compile(r'^sha1-([0-9a-f]{40})$')
VERSION_TAG = re.compile(r'^v\d+(?:\.\d+)*$')


@lru_cache(maxsize=1)
def load_lockfile():
    return yaml.load(LOCKFILE.read_text(), Loader=yaml.BaseLoader)


def resolve_pinned_commit(uses, *, workflow=None):
    """Return the 40-character commit SHA pinning `uses`, or None if it is not pinned.

    Accepts either an inline 40-character commit SHA (`owner/repo@<sha>`) or a version tag
    (`owner/repo@vX.Y.Z`) listed under this workflow in `.github/workflows/actions.lock`.
    Composite action files need inline SHAs because callers use their own lockfiles.
    """
    if '@' not in uses:
        return None
    action, ref = uses.rsplit('@', 1)
    if not ACTION_NAME.fullmatch(action):
        return None
    if COMMIT_SHA.fullmatch(ref):
        return ref
    if not workflow or not workflow.startswith('.github/workflows/') or not VERSION_TAG.fullmatch(ref):
        return None
    owner_repo = '/'.join(action.split('/')[:2]).lower()
    key = f'{owner_repo}@{ref}'
    lock = load_lockfile()
    if key not in lock.get('workflows', {}).get(workflow, []):
        return None
    entry = lock.get('dependencies', {}).get(key)
    if not entry or entry.get('ref') != ref:
        return None
    match = LOCKED_COMMIT.fullmatch(entry.get('commit', ''))
    return match.group(1) if match else None


def resolve_pinned_ref(uses, *, workflow=None):
    """Return `action@<40-char-sha>` if `uses` is pinned directly or through `actions.lock`."""
    commit = resolve_pinned_commit(uses, workflow=workflow)
    if commit is None:
        return None
    action = uses.rsplit('@', 1)[0]
    return f'{action}@{commit}'
