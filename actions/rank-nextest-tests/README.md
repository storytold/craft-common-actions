# Rank Nextest tests

This action prepares a Rust-generated priority overlay for a shard's existing Nextest invocation. Its advisory output leaves all fixed required jobs and selection to the gate.

Pass the affected-check planner's versioned facts for the tested merge. Version 1 supplies `source` (`merge`, `base`, `tree`), `changed_paths`, `roots` (`package_id`, `path`, `relation`), `dependents` keyed by source Cargo package ID, and optional `evidence` (`binary_id`, `test_name`, `path`, `relation`). Root relations are `declared-input` and `changed-member`. Exact test relations are `changed-test`, `behavior-contract`, `owning-module` and `integration-neighbor`. The same selection plan should supply these checked relationships. This action does not parse the repository or infer test-to-function links.

Use the exact shard `cargo nextest list --message-format json` from the existing archive, filter and profile. The plan and inventory use the Cargo package IDs from the archive producer, even if the reader relocates the workspace. Keep the caller's ignored-test runs, fail-fast setting and resource controls.

Set `priority-cap` below fixed priorities that must start first. The maximum supported value is 30. Append a nonempty `tool-config` as the last `--tool-config-file craft-rank:/absolute/path` and keep the active profile. The generated default-profile config contains only priority overrides. The report includes every listed case and its selection eligibility. Ignored cases, cases outside the invocation filter and unproven test links have unset relevance and default queue behavior. Relevance is an ordinal score.

Build the locked CLI once with `cargo build --locked --manifest-path <action-path>/Cargo.toml` in the existing producer. Pass the current run's verified same-revision, platform-compatible binary with `ranker-executable`. The shard action uses that executable directly. A missing executable or invalid input keeps ordinary test ordering. A priority cap of zero bypasses the ranker.
