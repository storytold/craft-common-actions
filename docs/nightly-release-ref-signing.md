# Release-ref nightly signer source (Windows, Linux and macOS, one release)

This is a separate source implementation, not activation or release qualification.
The existing stable `release.yml`, legacy candidate v1/v2 policy parsers, signing adapter and public
pruning behavior are unchanged. No production policy is installed by this repository.
PhotoCraft's prepared callers remain literally disabled until reviewed promotion.

## Policy v3: one release for every admitted platform

Live admission now requires `craft-nightly-release-policy/v3`. It keeps every v2
field except `platform`, `unsigned_artifact_name` and `windows_publisher_subject`,
which move into a per-platform map:

```json
"platforms": {
  "windows-x86_64": {"unsigned_artifact_name": "nightly-unsigned-windows-x86_64",
                     "trust": {"publisher_subject": "<exact Authenticode subject>"}},
  "macos-aarch64":  {"unsigned_artifact_name": "nightly-unsigned-macos-aarch64",
                     "trust": {"apple_team_id": "<stable's ten-character team>"}},
  "linux-x86_64":   {"unsigned_artifact_name": "nightly-unsigned-linux-x86_64",
                     "trust": {"fingerprint": "2B76741B414AAD6CD33E631213A005C0B9D7C3ED"}}
}
```

The producer caller must request the same three platforms in the one run the signer
admits, for example:

```yaml
uses: storytold/craft-common-actions/.github/workflows/nightly-unsigned.yml@<reviewed SHA>
with:
  platforms: '["windows-x86_64","linux-x86_64","macos-aarch64"]'
```

`platforms` is validated once (`select-platforms`): a non-empty JSON array of
distinct supported IDs, never a bare string.

The map's keys must equal the photocraft targets admitted in `nightly-apps.json`.
A nightly release carries every admitted platform or nothing: one failed or skipped
platform job stops publication for that night, Windows included. v1 and v2 stay
valid for authenticated history only (`craft-nightly-release-publication/v1`);
new releases record `craft-nightly-release-publication/v2` with one
`craft-nightly-signing/v3` receipt per platform. Requests become
`craft-nightly-release-request/v2` with an exact `artifacts` map, one producer
artifact per platform, each re-read live and bound to its platform's kind.

Platform plug-ins live in `scripts/nightly_release_platforms.py` (Windows, macOS)
and `scripts/nightly_release_linux.py` (Linux). Each signs one validated payload
in its own protected job, receives only its own secrets, and is re-verified
keylessly before a receipt exists. The trust value is the identity native
verification must report; a plug-in's claim alone is never accepted.

Producer (`nightly-unsigned.yml`, main): the caller lists `platforms`
(default `["windows-x86_64"]`). `nightly-identity` computes the plan of the run (version,
build date and asset names) once, and every build job uses that plan. The seal steps and
the attest jobs compute the plan again from the current stable release and refuse a
difference. macOS builds on `macos-15` with
`bash packaging/macos/nightly.sh --arch aarch64`, no secrets or environment, runs
the inventory and the ad-hoc `--version` smoke there, then hands off the ZIP as
`<asset>.unsigned.zip` to a fresh Ubuntu attester. The x86_64 app is compiled on
`macos-15` too (`compile-macos-intel`, with `nightly.sh --arch x86_64` under Rosetta
and cargo running natively). `build-macos-intel` then requires the plan and the ZIP that
were compiled, runs the inventory and the smoke, and seals the ZIP on `macos-15-intel`.

If any build or attest job fails, use "Re-run all jobs". The release signer requires every
admitted platform's artifact from one attempt of one producer run. After "Re-run failed
jobs", the build and attest jobs stop at their first step, unless `git-sources` or
`select-platforms` ran again too. The FreeBSD packages are built before
`attest-linux-packages` refuses such a rerun.

Signer (`nightly-release.yml`, release branch):

| Job | Runner | Environment / secrets | Role |
| --- | --- | --- | --- |
| validate | windows-latest | none | admits once, downloads each platform's exact artifact ID into `.unsigned/<platform>`, runs trusted `gh attestation verify` per payload |
| sign-windows | windows-latest | `release`: PFX/Azure names | unchanged Authenticode route |
| sign-macos | macos-15 | `release`: the six stable `APPLE_*`/`KEYCHAIN_PASSWORD` names | app-owned `packaging/macos/nightly-sign.sh` from the protected checkout (including any app-specific helpers and entitlements), `codesign --options runtime --timestamp`, `notarytool submit --apple-id --password --team-id --wait` (Accepted only), `stapler staple`; 5400 s budget |
| verify-macos | macos-15 | none | keyless: thin arm64, `Identifier=ai.storyteller.photocraft.nightly`, Developer ID authority, exact team, hardened runtime, secure timestamp, `codesign --verify --strict --deep`, `stapler validate`, Gatekeeper `source=Notarized Developer ID` from the reviewed team |
| smoke-macos | macos-15 | none, contents read only | after the digest equals verify-macos's output, runs the app’s `nightly-verify.sh` and, for an optional CLI, the shared `nightly_macos_smoke.py` version check |
| sign-linux | ubuntu-22.04 | `release`: `LINUX_SIGNING_KEY` in the sign step only | stable OpenPGP detached `<asset>.asc`, tar bytes unchanged |
| verify-linux | ubuntu-22.04 | none | keyless gpgv against the reviewed source key, bound to the policy fingerprint |
| publish | windows-latest | none | runs unless the workflow is cancelled (`!cancelled()`); requires every admitted platform's jobs to succeed, rechecks each per-platform bundle digest and receipt, verifies Windows natively, binds macOS to verify-macos's exact digest, attests every final asset and publishes one release |

The macOS route copies stable's: same `release` environment, same secret names,
same Apple ID + app-specific password notarization (not an API key). The nightly
bundle ID differs (`ai.storyteller.photocraft.nightly`) but the team must be
stable's. Final ZIPs are created without resource forks or extended attributes so
a Launcher extractor cannot break the seal.

The producer checkout must provide PhotoCraft’s `packaging/macos/nightly.sh`.
The protected release checkout must provide `packaging/macos/nightly.sh`,
`nightly-sign.sh`, `nightly-verify.sh` and `import-cert.sh`. Apps opting into
`nightly-cli: true` must first update their reviewed signers and verifiers to
preserve and sign the CLI. The shared verifier additionally requires its exact
team, hardened runtime and signature.
The reviewed v3 policy must carry the Apple team and the caller must list the
macOS target it builds.

## Trust boundaries

- `nightly-unsigned.yml` is reusable only. A credentialless main compiler preserves
  the existing Git-dependency guard, builds `package.ps1 -Nightly -BuildOnly`, and
  smokes only in that compiler job. The Intel macOS app is smoked in the equally
  credentialless `build-macos-intel`. A fresh Ubuntu attester has no app checkout,
  platform secrets, payload execution or cache. It recomputes the exact source/run
  identity and hashes the payload against the independent compiler-job output.
- `nightly-release.yml` is reusable only and serializes the entire PhotoCraft signer
  with a constant group, `queue: max`, and cancellation off. Actual official repo,
  branch `release`, and `workflow_dispatch` context are mandatory in every job.
  The app caller's concurrency group must remain distinct from the callee's group.
  Live admission requires explicit role-scoped release policy v2. Reviewed
  `manual_actors` grant manual producer/signer/rerun authority; a separate
  `automatic_signer_actors` list grants only the first signer attempt for an
  authenticated first scheduled producer. Neither list implicitly trusts bots.
  No real actor allowlist is installed here.
- A fresh Windows validator snapshots candidate quality before reading artifact
  metadata, then downloads only the authenticated producer run/attempt/artifact.
  Trusted patched `gh attestation verify` must exit successfully; its private new
  stdout file is parsed, never downloaded verification JSON or a boolean claim.
- A fresh Windows signer alone uses the existing `release` environment. It checks
  admission before the sole leaf step exports the existing PFX/Azure values. The
  tooling checkout supplies the shared `sign.ps1`; shared existing ZIP/PE/inventory,
  mandatory configuration, adapter and native verification helpers handle data.
  No payload or main compiler/package script is executed beside keys.
- A fresh Windows publisher has no release environment/platform keys. It checks
  the independently hashed signed handoff, revalidates admission and native
  signatures, attests the actual final bytes, and exclusively creates a new nightly
  tag/draft/release. It never overwrites, deletes, prunes or repairs an existing tag.
  Only after the packet publisher returns through every guard, asset, timestamp
  and final-ref check can a local receipt I/O failure become a warning. Callback
  confirmation of a public PATCH alone is insufficient: uncertain publication,
  post-public verification failures and non-I/O bugs remain fatal. A valid v2
  ownership receipt is written to `ownership.pending.json`, flushed, fsynced and
  closed before atomic promotion to `ownership.json`. Failed write, flush, fsync,
  close or promotion supplies no canonical ownership or pruning authority.
  The workflow uploads only the canonical filename; a missing receipt warns.
  Only this finalized-ownership upload step tolerates artifact-service failures,
  so bookkeeping cannot fail an otherwise verified publication. Every publish
  step has its own time bound and the job budget exceeds their sum, so a slow
  upload times out as a tolerated step instead of cancelling the job. Verification and
  publication steps remain fatal. The publish step writes no `GITHUB_OUTPUT`
  after the release is public, so output I/O cannot fail it. This lets the
  hosted execution finish successfully and the unchanged success-only historical
  checks authenticate the nightly on a later run, even if its local receipt is
  missing. No pending file becomes trusted history. Existing failed runs or runner
  loss remain manual, release-manager-reviewed recovery; restoring a local receipt
  cannot change hosted conclusions or authorize recreating an existing release.

Shared tooling must match the actual immutable defining workflow revision. A small
fixed-purpose Git reader verifies actual checkout HEADs and reads the policy from
the committed protected release blob, not mutable/untracked worktree JSON. Its
Git process inherits no signing credentials or external Git configuration. The
legacy native command allowlist is not widened. Bridge outputs are confined to
the job workspace or runner temporary directory; traversal, internal symlinks,
unexpected metadata keys and unsafe asset basenames refuse before writes. Git
blob IDs retain Git's SHA-1 protocol format explicitly as compatibility hashing,
not as an artifact/signature primitive; artifact digests remain SHA-256.
Independent job outputs bind
finite metadata inventories and payload bytes across fresh runners. Transport ZIP,
unsigned package and final signed ZIP digests have distinct fields and roles.

## Role-scoped actor policy

`craft-nightly-release-policy/v2` requires both bounded, case-normalized actor
lists; normalized overlaps refuse. Reviewed `manual_actors` intentionally grant
both producer and signer manual authority. An automatic-only identity must never
be unioned into that list or the unsigned caller's `manual-actors` input.

| Authenticated role/event | Required authority |
|---|---|
| Producer `schedule`, attempt 1 | Valid current actor; existing schedule exemption |
| Producer manual dispatch or any producer rerun | `manual_actors` only |
| Signer dispatch, attempt 1, for a first scheduled producer | `manual_actors` or `automatic_signer_actors` |
| Signer attempt 1 for a manual/rerun producer, or any signer rerun | `manual_actors` only |

The validator authenticates the producer before applying an automatic signer
grant, and retained requests enforce the same rule. Missing producer proof denies
an automatic-only actor. A bot login does not identify which editable main
workflow transported the request; every independently inadmissible request still
refuses. Original initiators never substitute for current rerun actors.

Old successful history keeps its exact committed `craft-nightly-release-policy/v1`
fieldset, policy digest and reviewed broad manual-list semantics. It does not gain
an automatic list. Live v1 refuses; neither a missing field nor an old schema
silently selects v2. Request, signing and publication record versions do not change:
their policy digests already bind the explicit policy version and lists.

Before activation, Photo's non-authorizing policy example must declare v2 with
`manual_actors: []` and `automatic_signer_actors: []`, leaving every unresolved real
value null and every prepared caller literally off. A real dispatcher identity
requires separate explicit review; this source installs none. No workflow input,
token/secret scope, release environment or schedule is changed by this split.

## Candidate contract and deliberate limits

`craft-nightly-candidate-policy/v3` requires exact-C latest applicable required
workflows/jobs/check identities and fixed reviewed debt fingerprints. C may be
behind current main M only with verified ancestry, and must strictly advance the
previous authenticated publication P; equal P/C refuses as already up to date.
The release execution's own SHA is never substituted with C. A required-workflow
shape whose fewest possible revalidation reads exceed the 640-read candidate
budget refuses at contract time, before any provider read. That estimate is
`FIXED_READS` (20: the Sonar snapshot, gate and latest rereads, ancestry reads and
the two closing Sonar reread pairs) plus the per-workflow reads, so the workflows
may use at most 620 reads; a shape whose workflow reads alone total 640 refuses.
Sonar rereads bracket the final workflow freshness pass, so a workflow rerun
during the first Sonar rereads and a Sonar change during the freshness reads are
both refused. Any resource can still change after its own last read (for example
a workflow rerun during the closing Sonar rereads); publication-time revalidation
narrows that window but does not remove it. Workflow-run `path`
values may use GitHub's documented `path@branch` spelling only for the run's own
branch; any other suffix refuses, and receipts and requests keep the bare path.

Sonar admission requires coherent latest main-C revision/SCM at read boundaries,
complete paginated scoped branch issues with counts and end reread, a same-analysis
gate and exact debt. Profiles, rules, effective scanner configuration and warnings
are trusted as resolved: configuration changes can hide issues. This is not a
scanner inventory or warning-free proof. An explicitly unrelated PR CE task may
be ignored; ambiguous/failed applicable main CE state and races refuse.

Vanished debt needs both automatic analysis-driven CLOSED/FIXED lifecycle evidence
and independently qualified exact-C source-fingerprint absence. Real normalization
is not qualified here, so disappearance currently refuses; it is not treated as a
fix. Retained snapshots are fixed to C, but current implementation conservatively
refuses once the latest Sonar analysis advances beyond C because historical issue
search is unqualified. Snapshotting early reduces, but does not solve, starvation.
Unmeasured coverage is not passing coverage. Main CI/application code and resolved
mutable CI dependencies remain trusted, not a frozen test implementation.

## Validation and activation separation

`nightly-release-no-key.yml` only checks out source and runs synthetic Python unit
suites. It has contents-read only, no environment, secrets, OIDC, attestation writes,
workflow calls, producer compilation or native signing. It can run on the task
source branch/PR without invoking the release workflow or any release environment.
It is not a live provider/cryptographic/native contract qualification.

Local checks: `python3 -m unittest discover -s tests -p 'test_nightly*.py' -v` and
`python3 -m unittest discover -s tests -p test_publish_nightly.py -v`.
Static tests check the workflow boundaries; actionlint is a separate check.
actionlint 1.7.12 predates GitHub's April 2026 `job.workflow_repository/workflow_sha`
and May 2026 `concurrency.queue` features. Local lint excludes only those exact
outdated-schema diagnostics; shellcheck and pyflakes are not run. Current syntax
references are [job context](https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#job-context)
and [larger queues](https://github.blog/changelog/2026-05-07-github-actions-concurrency-groups-now-allow-larger-queues/).
Hosted validation, including actual queue retention/displacement, remains separate.

Before activation: independently install real reviewed release/candidate policy;
qualify provider completeness/lifecycle/hash behavior, exact hosted attestation and
rerun/actor/substitution semantics, gh format/version and native tools; review the
entire environment-reaching executable closure against previous trusted release;
qualify actual existing ref/protection/approval behavior and independent Windows
signature/install/launch/isolation/update/uninstall/rejection acceptance. Production
signing/publishing and pruning remain off. No Windows result supplies Mac/Linux
coverage. No source CI result supplies these missing acceptance results.

Promote identical signer-owned files/policy/adapter only in an already-intended,
reviewed stable release sync. Release pushes can start/update stable drafts or
refuse published versions. An urgent repair instead needs one explicitly authorized
maintenance push with those consequences understood; no dummy bump or CI bypass.
Pausing must work through existing workflow controls without a release push. This
source change authorizes no release push/build/dispatch/signing/activation/settings
or secrets changes. Shared signing identity incidents can affect stable trust too;
reconcile the shared identity/credentials and affected outputs, not just one nightly.

## Linux x86_64 plug-in

`scripts/nightly_release_linux.py` plugs Linux into the multi-platform v3 signer
with the stable OpenPGP route, not a new scheme. Policy trust is
`{"fingerprint": "<full uppercase primary>"}`; for PhotoCraft that is the stable
ArtCraft Linux Release Signing Key, primary
`2B76741B414AAD6CD33E631213A005C0B9D7C3ED` (signing subkey
`568DC1F68F8FAECC797F3C7B006DAF6BB0EF334E`). The protected release checkout
must contain exactly that one public key at `.github/nightly-linux-signing-key.asc`.

- Producer: `nightly-unsigned.yml` `build-linux` (ubuntu-22.04, no secrets,
  environment or OIDC) runs only when the caller's `platforms` list includes
  `linux-x86_64`. It builds `bash packaging/linux/nightly.sh --arch x86_64`,
  inventories and smokes the GUI in the compiler job, and hands off
  `photocraft-<v>-linux-x86_64-nightly.unsigned.tar.gz`; `attest-linux` attests
  it on a fresh runner.
- `sign-linux` (ubuntu, `release` environment): guard first, then the single sign
  step receives `LINUX_SIGNING_KEY`. The plug-in inventories the tarball as data
  before importing the key (links, CLI, install hooks or a non-x86_64 GUI refuse),
  signs a detached ASCII-armored `<asset>.asc` in a private temporary keyring,
  and re-verifies keylessly. Tar bytes never change (`BYTES_MAY_BE_UNCHANGED`).
  The only published support file is `<asset>.asc` (it is the feed v2
  `signature` row). No in-release key export is shipped: trust is the reviewed
  key, and every recorded support file must be a public asset for later
  history checks.
- `verify-linux` (fresh, keyless): exact two-file inventory and size/SHA-256
  bindings, data-only tar inventory, and gpgv against the reviewed source key with
  one good SHA-2 binary signature bound to the primary fingerprint. Verification
  refuses to run with `LINUX_SIGNING_KEY` present.

Tests (`tests/test_nightly_release_linux.py`) use real GnuPG with throwaway keys
of the stable shape and the published stable key/signature as fixtures. They are
not a hosted run, a production-key signature or Launcher install proof.

## First nightlies before a stable release

An app that has not published a stable release can have an explicit
`initial_nightly_version` in its reviewed `nightly-apps.json` registry row.
The release-ref producer and signer derive the same nightly version from that
record, and record its distinct initial-version provenance in the publication
plan. It is not a stable release or a Cargo version fallback. Subsequent
nightlies retain the initial version until a published stable version exists;
then normal stable-base selection takes precedence. Remove the initial registry
entry after the first stable release. All ordinary candidate, artifact, signing,
and publication requirements remain unchanged.
