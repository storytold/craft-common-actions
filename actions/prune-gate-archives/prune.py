"""Deletes non-expired gate artifacts matching configured prefixes for a workflow run."""

import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_PREFIXES = ("gate-archive-", "gate-shard-", "gate-build-")


def parse_prefixes(raw):
    """Parse a comma-separated prefix string into a tuple of non-empty prefixes."""
    if not raw:
        return ()
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def format_bytes(size):
    """Format a byte count into a human-readable string."""
    if size >= 10**9:
        return f"{size / 1e9:.2f} GB"
    if size >= 10**6:
        return f"{size / 1e6:.2f} MB"
    if size >= 10**3:
        return f"{size / 1e3:.2f} KB"
    return f"{size} B"


def write_outputs(deleted_count, freed_bytes):
    """Write action outputs to GITHUB_OUTPUT when available."""
    out_path = os.environ.get("GITHUB_OUTPUT")
    if out_path:
        with open(out_path, "a", encoding="utf-8") as out:
            out.write(f"deleted-count={deleted_count}\n")
            out.write(f"freed-bytes={freed_bytes}\n")


class Api:
    """Minimal GitHub REST API client for listing and deleting run artifacts."""

    def __init__(self, repo, token, url=None):
        self.repo = repo
        self.token = token
        self.url = (url or os.environ.get("GITHUB_API_URL") or "https://api.github.com").rstrip("/")

    def request(self, method, path):
        req = urllib.request.Request(
            f"{self.url}{path}",
            method=method,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "craft-common-actions-prune-gate-archives",
            },
        )
        with urllib.request.urlopen(req, timeout=60) as response:
            body = response.read()
        return json.loads(body) if body else None

    def list_artifacts(self, run_id):
        """Return all artifacts for a workflow run across all pages."""
        items = []
        page = 1
        while True:
            path = f"/repos/{self.repo}/actions/runs/{run_id}/artifacts?per_page=100&page={page}"
            data = self.request("GET", path) or {}
            batch = data.get("artifacts", [])
            items.extend(batch)
            if len(batch) < 100:
                return items
            page += 1

    def delete_artifact(self, artifact_id):
        """Delete an artifact by ID; returns True if deleted, False if already gone (404)."""
        try:
            self.request("DELETE", f"/repos/{self.repo}/actions/artifacts/{artifact_id}")
            return True
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return False
            raise


def select_artifacts(artifacts, prefixes):
    """Return non-expired artifacts whose name starts with any of `prefixes`."""
    if not prefixes:
        return []
    selected = []
    for artifact in artifacts:
        if artifact.get("expired"):
            continue
        name = artifact.get("name", "")
        if any(name.startswith(prefix) for prefix in prefixes):
            selected.append(artifact)
    return selected


def prune_run_artifacts(api, run_id, prefixes, dry_run=False, totals=None):
    """List and delete matching non-expired artifacts for `run_id`.

    Returns `(deleted_count, freed_bytes)`.
    """
    artifacts = api.list_artifacts(run_id)
    targets = select_artifacts(artifacts, prefixes)
    deleted_count = 0
    freed_bytes = 0

    for artifact in targets:
        artifact_id = artifact["id"]
        name = artifact.get("name", "<unknown>")
        size = int(artifact.get("size_in_bytes") or 0)
        if dry_run:
            print(f"would delete {name} (id={artifact_id}, {format_bytes(size)})")
            continue
        if api.delete_artifact(artifact_id):
            print(f"deleted {name} (id={artifact_id}, {format_bytes(size)})")
            deleted_count += 1
            freed_bytes += size
            if totals is not None:
                totals["deleted"] = deleted_count
                totals["freed"] = freed_bytes
        else:
            print(f"already gone {name} (id={artifact_id})")

    if dry_run:
        would_free = sum(int(a.get("size_in_bytes") or 0) for a in targets)
        print(f"dry-run: {len(targets)} artifact(s) would be deleted ({format_bytes(would_free)})")
    else:
        print(f"pruned {deleted_count} artifact(s), freed {format_bytes(freed_bytes)}")
    return deleted_count, freed_bytes


def main():
    env = os.environ
    token = env.get("GH_TOKEN", "").strip()
    repo = env.get("PRUNE_REPO", "").strip()
    run_id = env.get("PRUNE_RUN_ID", "").strip()
    raw_prefixes = env.get("PRUNE_PREFIXES")
    prefixes = parse_prefixes(raw_prefixes) if raw_prefixes is not None else DEFAULT_PREFIXES
    dry_run_value = env.get("PRUNE_DRY_RUN")
    if dry_run_value not in ("true", "false"):
        print("::error::prune-gate-archives: dry-run must be 'true' or 'false'; skipping artifact cleanup")
        write_outputs(0, 0)
        return 1
    dry_run = dry_run_value == "true"

    if not token or not repo or not run_id:
        print("::notice::prune-gate-archives: missing token, repository, or run-id; skipping")
        write_outputs(0, 0)
        return 0

    api = Api(repo, token)
    totals = {"deleted": 0, "freed": 0}
    try:
        deleted_count, freed_bytes = prune_run_artifacts(
            api, run_id, prefixes, dry_run=dry_run, totals=totals
        )
    except urllib.error.HTTPError as error:
        if error.code in (401, 403):
            print(
                f"::notice::prune-gate-archives: skipping artifact cleanup "
                f"(HTTP {error.code}: {error.reason}); token lacks permission (e.g. fork PR)"
            )
            write_outputs(totals["deleted"], totals["freed"])
            return 0
        print(f"::warning::prune-gate-archives failed: HTTP {error.code} {error.reason}")
        write_outputs(totals["deleted"], totals["freed"])
        return 1
    except Exception as error:  # noqa: BLE001 - report unexpected errors cleanly
        print(f"::warning::prune-gate-archives failed: {error!r}")
        write_outputs(totals["deleted"], totals["freed"])
        return 1

    write_outputs(deleted_count, freed_bytes)
    return 0


if __name__ == "__main__":
    sys.exit(main())
