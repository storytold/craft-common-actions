# artcraft-common-actions

<a href="https://sonarcloud.io/project/overview?id=storytold_craft-common-actions"><img alt="Scanned by SonarCloud" src="https://img.shields.io/badge/Scanned_by-SonarCloud-4b9fd5?style=flat-square&logo=sonarqubecloud&logoColor=white"></a>

Reusable GitHub Actions workflows and composite actions for Storyteller / ArtCraft desktop and web applications.

This repository unifies and eliminates duplicate CI/CD and release workflow definitions across the ArtCraft ecosystem into DRY, reusable GitHub Actions.

## Workflows Included

### 1. `release.yml`
Full multi-platform release pipeline for Craft apps:
- **macOS** (bundle, DMG, CLI, Developer ID codesign & notarization). Controlled by `macos-architectures` (JSON array of `aarch64`, `x86_64`, and/or `universal`; defaults to `'["universal"]'` so existing callers stay unchanged, and supports `'["aarch64","x86_64","universal"]'` or `'["aarch64","x86_64"]'`). Each listed architecture runs as its own job with its own Rust target and `release-macos-<arch>` cache key (during a 3-way bridge without `macos-split-build`, the `universal` leg still compiles both targets separately from the per-arch legs). The job defaults to the paid-plan `macos-15-xlarge` runner; pass `macos-runner: macos-15` to use the free runner available to public repositories in a free organisation. Pass `allow-fewer-assets: true` alongside `publish: true` when intentionally dropping release assets (such as the single transition release that removes `universal`), then remove it afterward.

For large applications, `macos-split-build: true` compiles each architecture on a separate
runner, then downloads the needed binaries into each macOS packaging/signing leg. This requires Cargo
packages named after `app-name` and `app-name-cli`, and a macOS packaging script accepting
`--skip-build`. Pass the Cargo features that script builds with as `macos-cargo-features`
(for example `heif`); the compile jobs do not read the script. The release profile, embedded fonts, contributor snapshot and build identity
are preserved. Compilation jobs receive no signing secrets; packaging still verifies
architectures, signs, notarizes and verifies the resulting artifacts. A failed
architecture build prevents draft creation and publication. Other callers keep the existing
single-job build by default.

The Rust build jobs restore their Cargo cache entry when one exists and save none by default.
Pass `save-cargo-cache: true` to save them. One release writes 1.2 to 1.7 GB per job, more than
the repository's 10 GB cache budget, so GitHub evicts the entries before the next release and
also evicts the pull request gate's entries. The FreeBSD jobs keep their own cache.

`codegen-units` sets `CARGO_PROFILE_RELEASE_CODEGEN_UNITS` in every job that compiles the app
(macOS, Windows, Linux, riscv64, FreeBSD, web and server), for example `codegen-units: "16"`. It
overrides `[profile.release]` for every crate unless the app sets a per-package release override,
and leaves the app's LTO setting as it is. Left empty (the default), the app's own setting
applies, except on FreeBSD, which builds with 16 codegen units unless a value is given. The
FreeBSD Cargo cache keeps a separate entry for each value. A value that is not a whole number from
1 to 4294967295 fails each build job before it compiles.
- **Windows** (x64, ARM64 MSI installer with WiX v5, CLI, Azure Trusted Signing). After packaging, `actions/msi-lint` fails the build, and so the draft, when an MSI custom action can start PowerShell or another script host.
- **Linux** (x86_64, aarch64 AppImage, deb, rpm, tar.gz via nfpm)
- **Flatpak** (x86_64, aarch64 bundle generation)
- **FreeBSD** (FreeBSD 15.1-STABLE VM build & packaging for x86_64 and aarch64; aarch64 is cross-compiled in the same x86_64 VM and set by default through `freebsd-architectures`, see #39; `freebsd-host-build: true` compiles on a Linux runner and packages in the VM, see [`freebsd.yml`](#4-freebsdyml))
- **Arch Linux** (x86_64, aarch64 `.pkg.tar.zst` built via `makepkg` from release tarball, named by bundle id; set `has-arch: false` to skip)
- **WebAssembly** (wasm32-unknown-unknown with Trunk). The `web` job compiles the app and uploads
  `dist/` with the unoptimized wasm; the `web-optimize` job runs Trunk's `wasm-opt` calls with the
  same Binaryen release, updates the page's integrity values and runs `packaging/web/package.sh
  --skip-build`. Both jobs add swap, compressed in RAM (`actions/add-swap`). The `web` job keeps `wasm-opt` when the app
  does not build with Trunk, when its `wasm-opt` version is not known, when the build with
  `wasm-opt` deferred fails (a size check on the unoptimized wasm), or when a `post_build` hook
  renames, rewrites or precompresses the wasm; pass `web-defer-wasm-opt: false` to keep it there
  always (see `actions/defer-wasm-opt`)
- **Linux RISC-V 64** (cross-compilation for riscv64gc-unknown-linux-gnu, producing deb, rpm, and tar.gz via SHA256-verified nfpm; built on Ubuntu 24.04, so it sets `GLIBC_FLOOR=2.39` for the app's `nfpm.yaml` to declare, see #44)
- **Draft Release** (signs the Linux packages, computes and signs `SHA256SUMS.txt`, and publishes/updates draft GitHub Release; see [Linux package signing](#linux-package-signing))

Every build job sets `VERSION`, `BUILD_DATE` and `BUILD_SHA`, and the app's own
`<PREFIX>_VERSION`, `<PREFIX>_BUILD_DATE` and `<PREFIX>_BUILD_SHA`. The prefix is the one the app's
`packaging/env.sh` (or `packaging/common.sh`) reads in `VERSION="${<PREFIX>_VERSION:-...}"`, so a
new app needs no change here; without that line it is `app-name` in capitals (`craft-anything`:
`CRAFT_ANYTHING`).

#### Release regression checks

An app can set `macos-regression-manifest` to check its universal DMG before draft creation.
GitHub Actions validates the catalog before building, runs the app's checks on the packaging
worker, uploads the evidence, and verifies that the draft receives the tested DMG. The app
owns its test cases and fixtures. The shared Python runner executes the cases, records the
results, and makes the release decision. See [shared regression suites](docs/regression.md)
for the local command and the reusable quick and release matrix workflows.

#### Cutting a release

`scripts/cut_release.py <owner/app>` cuts a release without a version-bump pull request, so a
change of version strings never waits on the full CI of a pull request:

1. It takes the newest commit on main whose `CI` run for a push passed (`--commit` picks another;
   `--gate-workflow` names another workflow).
2. It commits the version bump there: `[workspace.package] version`, the internal path
   dependencies, and Cargo.lock's entries for the workspace's own packages. A repository with
   other files that name the version adds `packaging/set-version.sh <old> <new>`.
3. It merges that into `release` (main's version lines win) and pushes, which starts the app's
   `release.yml`.
4. It opens a pull request that brings the same bump to main, with auto-merge on where the
   repository allows it. The release doesn't wait for it.
5. With `--publish` it waits for `release.yml` and publishes the draft once every job passed and
   the draft has assets. Otherwise it stops after the push.

The version defaults to the next minor after the last published release (`--part patch`, or
`--version 1.2.3-rc.1`). `--dry-run` does everything but push. It needs git, cargo (to check
Cargo.lock) and an authenticated `gh` whose account may update `release`.

`scripts/release_train.py --all --skip figcraft,soundcraft --publish` runs it for many apps at once, in
parallel, with a log per app and a summary of what was published or stopped.

#### Caller Example:
```yaml
name: Release

on:
  push:
    branches: [release]
  workflow_dispatch:
    inputs:
      version:
        description: "Version override for a test run, e.g. 0.2.0-rc.1 (empty: Cargo.toml)"
        type: string
        default: ""

permissions:
  contents: write
  packages: write

concurrency:
  group: release-${{ github.ref }}
  cancel-in-progress: false

jobs:
  release:
    uses: storytold/craft-common-actions/.github/workflows/release.yml@main
    with:
      app-name: photocraft
      app-title: PhotoCraft
      version: ${{ inputs.version }}
    secrets:
      APPLE_CERTIFICATE: ${{ secrets.APPLE_CERTIFICATE }}
      APPLE_CERTIFICATE_PASSWORD: ${{ secrets.APPLE_CERTIFICATE_PASSWORD }}
      KEYCHAIN_PASSWORD: ${{ secrets.KEYCHAIN_PASSWORD }}
      APPLE_ID: ${{ secrets.APPLE_ID }}
      APPLE_PASSWORD: ${{ secrets.APPLE_PASSWORD }}
      APPLE_TEAM_ID: ${{ secrets.APPLE_TEAM_ID }}
      WINDOWS_CERTIFICATE: ${{ secrets.WINDOWS_CERTIFICATE }}
      WINDOWS_CERTIFICATE_PASSWORD: ${{ secrets.WINDOWS_CERTIFICATE_PASSWORD }}
      AZURE_TENANT_ID: ${{ secrets.AZURE_TENANT_ID }}
      AZURE_CLIENT_ID: ${{ secrets.AZURE_CLIENT_ID }}
      AZURE_CLIENT_SECRET: ${{ secrets.AZURE_CLIENT_SECRET }}
      AZURE_SIGNING_ENDPOINT: ${{ secrets.AZURE_SIGNING_ENDPOINT }}
      AZURE_SIGNING_ACCOUNT: ${{ secrets.AZURE_SIGNING_ACCOUNT }}
      AZURE_CERT_PROFILE: ${{ secrets.AZURE_CERT_PROFILE }}
      LINUX_SIGNING_KEY: ${{ secrets.LINUX_SIGNING_KEY }}
```

#### Linux package signing

With `LINUX_SIGNING_KEY` set in the repo's `release` environment and listed in the caller's
`secrets:` block, a release signs every Linux format with that OpenPGP key:

| Format | Signature | Checked by |
|---|---|---|
| `.rpm` | embedded (`rpmsign`) | `rpm -K`, dnf/zypper with `gpgcheck` |
| `.deb` | embedded `_gpgorigin` member (`debsigs`) and `<file>.asc` | `debsig-verify`, `gpg --verify` |
| `.pkg.tar.zst` | `<file>.sig` | pacman, `pacman-key --verify` |
| `.AppImage`, `.tar.gz`, `.zsync` | `<file>.asc` | `gpg --verify` |
| `.flatpak` | signed commit, public key embedded in the bundle, and `<file>.asc` | `flatpak install` checks the embedded key; authenticate it separately on first install |
| Flatpak OCI image | `<file>.oci.sig` for `ghcr.io/<repo>@<digest>` (manifest in `<file>.oci-manifest.json`) | Flatpak, from the remote's signature lookaside |
| everything in the release | `SHA256SUMS.txt.asc` | `gpg --verify SHA256SUMS.txt.asc` |

The release also carries the public key as `release-signing-key.asc`; publish its fingerprint
somewhere users can check it independently. On first install, compare that fingerprint with the key in the bundle: a bundle can contain an attacker-controlled key. Signed bundles omit the OCI update URL until the signature lookaside is deployed. Once it is live and the launcher configures it, set the `LINUX_OCI_SIGNATURES_READY` release environment variable to `1` in each app; subsequent stable bundles then include the OCI URL. Earlier bundles can be updated by installing a newer bundle. Signing is limited to builds from the `release` branch. The Flatpak bundle is signed when the app's
`packaging/linux/flatpak-bundle.sh` has been updated with `scripts/scaffold-flatpak-oci.sh`.

The workflow pushes the Flatpak OCI image itself: the app's `packaging/linux/flatpak-oci.sh` only
builds the layout. Every run except a pull request pushes `ghcr.io/<repo>:<version>-<arch>`; only a
stable version built from the `release` branch also moves `stable-<arch>`, whatever the app's copy
of the script does with `--push`. When `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` are configured
(e.g. as organization secrets), the job dual-pushes the OCI layout to `docker.io/storytold/<app>`
with the same version and stable architecture tags.

With `stage-flatpak-oci: true` the release run pushes nothing: each Flatpak job builds the OCI layout,
attaches its manifest to the draft (signed like the push path) and keeps the layout as the
`staged-flatpak-oci-<version>-<arch>` artifact. `publish-flatpak-oci.yml` pushes those layouts once the
release is published, so no `<version>-<arch>` tag appears and `stable-<arch>` does not move while
the release is a draft. Call it from the app's release workflow on `release` `published` (every
publication of a draft, prereleases included) and `released` (which also fires when a prerelease is
promoted to a release; for a stable draft both fire, and the caller's concurrency group runs the
second after the first, re-pushing the same digests) and on
`workflow_dispatch` with the tag, and skip the build jobs for those events:

```yaml
on:
  push:
    branches: [release]
  release:
    types: [published, released]
  workflow_dispatch:
    inputs:
      flatpak-oci-tag:
        description: "Push the staged Flatpak OCI images of this published release, e.g. v1.2.3 (empty: build)"
        type: string
        default: ""
jobs:
  release:
    if: github.event_name != 'release' && inputs.flatpak-oci-tag == ''
    uses: storytold/craft-common-actions/.github/workflows/release.yml@main
    with:
      stage-flatpak-oci: true
      # ...
  flatpak-oci:
    if: github.event_name == 'release' || inputs.flatpak-oci-tag != ''
    # A called workflow cannot widen the caller's token.
    permissions:
      contents: read
      packages: write
      actions: read
    uses: storytold/craft-common-actions/.github/workflows/publish-flatpak-oci.yml@main
    with:
      tag: ${{ github.event.release.tag_name || inputs.flatpak-oci-tag }}
    secrets:
      # Optional: also push to docker.io/storytold/<app>, as the release run does when given them.
      DOCKERHUB_USERNAME: ${{ secrets.DOCKERHUB_USERNAME }}
      DOCKERHUB_TOKEN: ${{ secrets.DOCKERHUB_TOKEN }}
```

It refuses a draft, takes the layouts from the newest successful release-workflow run on the
`release` branch at the tag's commit that staged them for that version (or the `run-id` input).
When the tag's commit does nothing but set the release's version in `Cargo.toml` and `Cargo.lock`,
the run can also be at the parent commit. That is the case for a release run with the `tag-commit` input:
the full SHA of a commit on top of the built one, which sets the release's version, and which
publishing the draft tags. The workflow waits up to 40 minutes for a release run still building that
commit, refuses a layout whose
manifest is not the one the release signed, and pushes with `--preserve-digests`; only a published
stable version that is the repository's latest release moves `stable-<arch>`, so retrying an older
release never moves it back. A release published with the workflow's `GITHUB_TOKEN` (the `publish` input)
fires no `release` event, which is why staging still refuses `publish`. The staged artifact
expires with the repository's artifact retention (90 days by default): publish before then, or
push to `release` again to rebuild the draft. An app that sets neither keeps pushing during the release run, as above.

The key must sign without a passphrase. Keep the primary key offline and store only a signing
subkey:

```sh
gpg --quick-add-key <primary-fingerprint> ed25519 sign 2y
gpg --armor --export-secret-subkeys <signing-subkey-fingerprint>! | gh secret set LINUX_SIGNING_KEY --env release
```

Without the secret the release is published unsigned, with a warning.

#### Automatic contributor credits (opt-in)

Apps using `contributors/contributors.json` and `contributors/people.toml` can refresh bundled
credits once before a release. The generator is supplied by this repository; apps do not need
their own refresh script or an application runtime dependency on Python.
Grant the caller workflow `contents: write` for release publishing and `packages: write` for
the shared packaging jobs, and keep the preparatory
`credits` job read-only with its job-level override. A called workflow cannot increase the
token permissions granted by its caller; see [reusable-workflow permissions](https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations#supported-keywords-for-jobs-that-call-a-reusable-workflow).
Call the preparatory workflow, then pass its output to the release workflow:

```yaml
permissions:
  contents: write
  packages: write

jobs:
  credits:
    permissions:
      contents: read
      pull-requests: read
    uses: storytold/craft-common-actions/.github/workflows/refresh-contributors.yml@main
  release:
    needs: credits
    permissions:
      contents: write
      packages: write
    uses: storytold/craft-common-actions/.github/workflows/release.yml@main
    with:
      app-name: effectcraft
      app-title: EffectCraft
      contributors-artifact: ${{ needs.credits.outputs.artifact-name }}
    # Include the app's existing signing secrets here.
```

The preparatory workflow checks out the app's full history and invokes
`$/actions/refresh-contributors`, so the generator comes from the same repository and commit
as the reusable workflow even when it is pinned or called from a fork. The generator runs
with `--repo` set to `github.repository` and a read-only `GH_TOKEN`, and validates that the resulting nonempty
`contributors/contributors.json` belongs to `github.sha`. It uploads that file only after a
successful refresh. The intermediate `contributor-snapshot-*` artifact stays outside the
`release-*` collection used for release assets and checksums, including on reruns.
Every source-build job installs the same artifact after checkout, including
FreeBSD before copying the workspace to its VM. Flatpak and Arch inherit the refreshed credits
from the Linux binaries. The generated snapshot is not committed or pushed back to the app.

An unsuccessful refresh or missing artifact blocks the release. Existing callers that omit
`contributors-artifact` keep their current behavior, permissions, and build paths.

The shared generator uses local Git text/binary statistics and GitHub-linked author/co-author
identities and merged PRs. A commit with no linked person is credited to the opener of the merged
PR that contains it, found through GitHub's commit-to-PR association, so squash, rebase and
merge-commit merges all count; it stays unattributed only when no single opener is known. Merge
commits count as commits.

AI agents and bots are never listed as people. GitHub links agent trailers such as
`noreply@anthropic.com` to accounts (`claude`, `codex`), and coding agents such as Copilot, Cursor or
Devin author commits themselves; both are credited in the snapshot's `models`, which apps show
under **About ▸ Models**. Agents are recognized only by their exact Git email or GitHub account
(`AGENT_EMAILS` and `AGENT_LOGINS` in the generator), never by name, so a person's work address at
an AI company is still a person. A recognized agent's model and version are read from its Git name
(`Claude Opus 5.5`, `GPT-6.1 Sol`, `DeepSeek V4.1 Flash`), using only the words those tables list for
that provider: Git names are free text that ends up in the apps, so any other word credits the
agent's default model instead. Unrecognized emails are skipped. Add a new agent or model word to
those tables. Other `[bot]` accounts, such as dependabot, are left out.

Name preferences are verified against the commits that introduced their values. A Git
email-linked author is trusted for consent only when GitHub reports a valid signature whose signer
matches that author; otherwise verification uses the authenticated opener of the merged PR that
contains the commit, however it was merged. An integration PR opened by someone with repository
write access that carries the person's own GitHub-linked commit, keeping its authorship, also
verifies it. Any other maintainer override requires a recorded `consent_source` and repository
write access. Public profile names are fetched only for verified
entries opting into synchronization. Co-authored commits count for each linked contributor and
model, so row totals can exceed repository totals. Generation replaces only the snapshot,
atomically after collection succeeds, and never edits `people.toml` or commits/pushes changes.
Name preferences and their consent checks use the captured Git commit, so concurrent local
edits cannot change the release snapshot. Uncommitted preferences are rejected before API
access with an instruction to commit or restore them, without logging their contents.

For a manual refresh, use Python 3.11+, Git and an authenticated `gh` CLI from a checkout of
this repository:

```sh
python3 actions/refresh-contributors/refresh_contributors.py --repo storytold/effectcraft --directory ../effectcraft
```

The target app checkout must contain full history and the intended release commit. Python
runs on the build machine; the app continues to embed the resulting JSON through its existing
Rust build code.

List every signing secret explicitly. The signing jobs run in the caller repo's `release` environment and read the values from there, but only for the names listed here: an unlisted name is empty. On the `release` branch the macOS and Windows jobs fail when their signing secrets are empty, rather than shipping unsigned builds.

macOS and Windows packages are signed by the app's packaging scripts, with the shared certificate import and signing script (see "macOS code signing" and "Windows code signing"). `release.yml` does not request `id-token` or `attestations`, so existing callers keep building as they do now.

Build provenance, a CycloneDX SBOM, and a Sigstore signature of the published files are a second job. Add it only in an app that is ready to grant those permissions. `release.yml` does not call `supply-chain.yml`.

```yaml
  supply-chain:
    needs: release
    if: github.ref == 'refs/heads/release'
    permissions:
      contents: write
      id-token: write
      attestations: write
      artifact-metadata: write
    uses: storytold/craft-common-actions/.github/workflows/supply-chain.yml@main
    with:
      version: ${{ needs.release.outputs.version }}
```

After a release that ran the extra job:

```sh
gh attestation verify PhotoCraft-1.2.3-macos-universal.zip --owner storytold
```

The command checks the signature and prints the repository and commit that built the file. The SBOM is attached to the draft release as `sbom.cyclonedx.json`.

`craft-fonts-ref` feeds the desktop builds. It defaults to the suite's craft-fonts pin, so one bump
here reaches every app's next release; set it only when an app needs another commit. Every desktop
build runs with `CRAFT_FONTS_DIR` and `CRAFT_FONTS_REQUIRED=1`: an app whose `build.rs` reads
craft-fonts fails the build instead of shipping without its fonts. The web build gets craft-fonts
too only with `web-craft-fonts: true`: each app's `build.rs` decides which fonts its web build
embeds (craft-fonts `docs/integration.md`), so opt in once that list fits the app's web size budget.

An app pins its craft-i18n commit in `craft-i18n.rev` at its root, one SHA (keep it LF with
`craft-i18n.rev text eol=lf` in `.gitattributes`). Its presence switches craft-i18n on: every
build job, here and in `freebsd.yml` and `windows-arm64.yml`, checks out craft-i18n at that SHA
and builds with `CRAFT_I18N_DIR` and `CRAFT_I18N_REQUIRED=1`. That fails only on a missing or
invalid craft-i18n checkout; a missing translation never blocks a build, pin bump or release
(storytold/craft-i18n#20). An app without `craft-i18n.rev` builds as before.

### 2. `packaging-lint.yml`
Lints all packaging configurations and metadata:
- `actionlint` for workflow syntax
- `shellcheck` for shell scripts and AppRun
- PowerShell parser validation for WiX helper scripts
- XML lint for WiX (`.wxs`, `.wxl`), macOS (`Info.plist`), and Linux AppStream metadata
- `desktop-file-validate`
- `appstreamcli validate`
- Flatpak manifest consistency checks
- FreeBSD dry run & embedded icons verification
- AppImage desktop integration and bundled CLI/MCP tests, when the caller provides
  `packaging/linux/apprun-test.sh` or `packaging/linux/apprun-cli-test.sh`. No app-local
  workflow job is needed; a failing script fails the shared lint job.
- `packaging/linux/postinst.sh` matches [`scripts/linux-postinst.sh`](scripts/linux-postinst.sh)
  byte for byte, once the app has adopted it (its copy carries the `Source:` line). That script is
  every app's deb/rpm postinst and postrm: it refreshes the desktop caches and, when a stable
  (not Nightly) package is installed or upgraded, adds the ArtCraft apt, dnf or zypper repository
  with the signing key it embeds, unless a source or `.repo` already names it. On rpm that runs
  in a background job after the transaction. The app build stamps `@ARTCRAFT_PACKAGE@` in
  the staged postinstall hook with the stable package's name, version, release and architecture.
  Unstamped RPM hooks, including postremove, only refresh caches. The worker requires `flock`
  and rechecks the signed package and existing repository before each import and publication.
  Zypper gets `autorefresh=1`. The key is embedded, so nothing is fetched while installing (on
  dnf, the job's one metadata refresh contacts the repository); it never replaces a file and
  never fails the install. To opt out, disable the source (`Enabled: no`, `enabled=0`) rather than delete it.

#### Caller Example:
```yaml
name: Packaging lint

on:
  push:
    branches: [main, release]
    paths: [".github/workflows/**", "packaging/**", "assets/app-icon/**"]
  pull_request:
    paths: [".github/workflows/**", "packaging/**", "assets/app-icon/**"]
  workflow_dispatch:

permissions:
  contents: read

concurrency:
  group: packaging-lint-${{ github.ref }}
  cancel-in-progress: true

jobs:
  lint:
    uses: storytold/craft-common-actions/.github/workflows/packaging-lint.yml@main
```

### 3. `windows-arm64.yml`
Cross-compiles ARM64 MSI on x64 Windows runner, then installs, verifies native ARM64 architecture (`0xAA64`), smoke tests the CLI, and uninstalls on a Windows 11 ARM64 runner.

`app-dir` stays a single display/shortcut/registration name. Set `install-relative-path`
separately for nested folders, for example `Programs/ArtCraft/PhotoCraft` below LocalAppData
with `install-scope: perUser`, or `ArtCraft/PhotoCraft` below ProgramFiles with
`install-scope: perMachine`. An empty scope retains the legacy installer defaults and
`is-per-user` behaviour. Explicit scope is passed to msiexec as well as used for path checks.
For the launcher's per-user-only installer, keep `is-per-user: true` to retain its shortcut,
registry and custom-folder checks. Path components are validated before starting msiexec.


#### Caller Example:
```yaml
name: Windows ARM64

on:
  push:
    branches: [main]
  pull_request:
    paths:
      - Cargo.toml
      - Cargo.lock
      - "**/Cargo.toml"
      - "**/build.rs"
      - .github/workflows/windows-arm64.yml
      - packaging/windows/**
  schedule:
    - cron: "41 4 * * 1"
  workflow_dispatch:

concurrency:
  group: windows-arm64-${{ github.ref }}
  cancel-in-progress: true

permissions:
  contents: read

jobs:
  windows-arm64:
    uses: storytold/craft-common-actions/.github/workflows/windows-arm64.yml@main
    with:
      app-name: wordcraft
      app-dir: WordCraft
```

### 4. `freebsd.yml`
Builds and runs workspace tests inside a FreeBSD 15 VM on a Linux runner.
Pull requests default to `x86_64`; pushes, schedules and manual runs retain both
`x86_64` and `aarch64`. Both boot a KVM-accelerated x86_64 VM; `aarch64` is
cross-compiled in it with the rustup toolchain that `rust-toolchain.toml` names, or
stable (rustup installs that release's `aarch64-unknown-freebsd` standard library,
and C code links against an arm64 sysroot built from `base.txz`). rustup publishes
that standard library from Rust 1.98.0 on, so a pinned toolchain must be 1.98.0 or later. Its
tests are built but not run, and its package check is skipped.

The release workflow builds FreeBSD for `freebsd-architectures`, which defaults to
`'["x86_64","aarch64"]'`; callers can narrow it, for example `'["x86_64"]'`. An app's
`packaging/freebsd/package.sh` must build with `CARGO_BUILD_TARGET`, read binaries
from `$CARGO_TARGET_DIR/$CARGO_BUILD_TARGET/release` and name its archive
`*-freebsd-<arch>.tar.gz` for each listed architecture: the guest's `uname -m` is
always `amd64`. On FreeBSD 15.1 a release also needs the version in the name,
`<app>-<version>-freebsd-<arch>.tar.gz` (for example `loopcraft-0.1.1-freebsd-x86_64.tar.gz`),
because the native package takes its name and version from it; a name without
`-<digits>.<digit>` after the app name, such as `v1.2.3`, fails the release job. The release job fails if an archive does not match its matrix
architecture. Apps without a `package.sh` use the built-in packager, which already
handles the cross target.

`freebsd-host-build: true` (default `false`) in `release.yml` compiles the programs on a Linux
runner. A `FreeBSD compile (<arch>)` job for each architecture runs `cargo build --release --locked`
for the packages `<app-name>` and `<app-name>-cli` with clang and lld against a FreeBSD sysroot
(`actions/freebsd-host-build`). The `FreeBSD <arch>` job then copies the programs into the VM and
packages them there with `packaging/freebsd/package.sh --skip-build`. Artifact and package names do
not change. On `x86_64` it first checks in the VM that both programs find their libraries and that
`<app-name>-cli --version` runs; the `aarch64` programs are not started. The input requires:

- Cargo packages named after `app-name` and `app-name-cli`, each with a program of the same name;
- a `packaging/freebsd/package.sh` that accepts `--skip-build` and then leaves the programs in the
  target folder unchanged; the job fails if it changes them. The compile job does not read Cargo
  features or compiler flags from that script.

The VM still installs the Rust toolchain, and the arm64 sysroot for `aarch64`: `package.sh` can run
`xtask`, and the native package takes its dependencies from the sysroot's packages. No Cargo cache
is restored or saved for these jobs. A failed compile job prevents the draft.

FreeBSD 15.1 releases include a native `.pkg` beside each architecture’s `.tar.gz`.
Both contain the same application build. The native package installs under
`/usr/local` and records the ports packages that supply its linked libraries.
The packager reads the archive's layout as follows. A single top-level directory
is stripped unless it is named `bin`, and the rest is installed under `/usr/local`.
If the result has a `bin/` directory, the tree is kept as it is. Otherwise it is
a flat archive: only `<app>`, `<app>-cli`, `*.desktop` files and `icons` are placed
in `bin`, `share/applications` and `share/icons`. Top-level `share`, `lib`,
`libexec`, `etc` and `include` directories are kept where they are. Documentation
and license files go in `share/doc/<app>`, including the `LICENSES/` directory.
File names must match in full, ignoring case. The base name is `README`,
`LICENSE`, `LICENCE`, `NOTICE`, `ATTRIBUTION`, `ATTRIBUTIONS`, `COPYING`,
`CHANGELOG`, `CHANGES`, `AUTHORS`, `CREDITS`, `THIRD-PARTY` or `THIRD_PARTY`.
An optional qualifier starts with a hyphen or underscore followed by LICENSE,
LICENCE, LICENSES, LICENCES, NOTICE, NOTICES, MIT, APACHE, BSD, GPL, LGPL,
AGPL, MPL, ISC, ZLIB, CC0, OFL, BSL, UNLICENSE or a digit. It can include
letters, digits, underscores, plus signs, hyphens and dotted version numbers.
The optional extension is `.txt`, `.md`, `.markdown`, `.rst`, `.adoc`, `.htm`,
`.html` or `.pdf`. For example, `LICENSE_APACHE-2.0.txt` is accepted;
`README-notes.md` and `LICENSE-MIT.sh` are rejected. Any other top-level entry, such as a helper binary, makes the
job fail with "unrecognized flat archive entry". For additional helper binaries,
data or symlinks, supply the installed layout with a top-level `bin/` directory.
An archive that nests its tree as `usr/local/bin/<app>` is not unpacked into the
prefix and fails with "unrecognized flat archive entry: usr" (or `local`); put
`bin/` at the archive's top level instead.
To declare additional runtime packages, such as a sound server or a library
loaded with `dlopen`, list their FreeBSD package names in
`packaging/freebsd/runtime-deps`, separated by whitespace. The packager also looks up declared packages in the target FreeBSD repository
when they are absent from the guest or ARM64 build cache.
With the runtime dependencies installed, use `pkg add ./<asset>.pkg` to install
the downloaded package and `pkg delete <name>` to remove it. The optional
x86_64 package check also builds and inspects the native package, except for a
validated tarball whose name has no version: the check accepts it, prints a message
and builds no package, whereas a release fails on such a name.

The shared nightly producer builds both FreeBSD formats whenever it builds the
Linux OpenPGP target. Both architectures are available as Actions artifacts.
Existing callers can remove the deprecated `freebsd-packages` input.
The shared signing workflow publishes both FreeBSD formats to GitHub Releases
for every app with the Linux OpenPGP signing target. The existing OpenPGP
signer verifies same-run provenance and signs both the FreeBSD tarball and the
native package for amd64 and arm64. Each download has a detached `.asc`
signature and a checksum in the release. The native nightly installs the
`<app>-nightly` command and uses the app's nightly profile. Like the Linux
nightly packages, it also installs the app's desktop entry, AppStream metainfo and
`assets/app-icon/<app>-nightly.png` (from `packaging/linux/ai.storyteller.<app>.desktop`
and `.metainfo.xml.in`), named `<App> Nightly` under the id the nightly window
reports, and without MIME types, so a nightly takes no file associations.

A program that reads its fonts from a folder holds the text `<app>-font-folder-id:` followed by the
16 lowercase hexadecimal digits in that folder's `id.txt`. For such a program the nightly build runs
`font-folder --packaged <folder> <program>` of the app's `xtask` package, on the machine that
compiles the program, to write the folder. The package installs it as `libexec/<app>-nightly/fonts`,
beside the program, and the licenses of the craft-fonts families as
`share/doc/<app>-nightly/OFL-<family>.txt`. Packaging fails when the build wrote no folder with
the program's id. The compile step also lists the SHA-256 of every file in the folder and of the
licenses. Packaging fails when a file is missing, changed or not on the list, before the files are
installed and again in the finished `.tar.gz` and `.pkg`. Other programs, for example with
`<app>-font-folder-id:embedded` or without the text, get no folder.

The optional `architectures` input overrides the check matrix with a JSON array,
for example `'["aarch64"]'` for a dedicated ARM check or
`'["x86_64","aarch64"]'` for an explicit full check. Existing callers need no
changes. A reusable workflow cannot install a schedule in its caller repository;
add a caller `schedule` if nightly coverage is desired. If branch protection requires
the ARM job by name, remove that required check when adopting the new PR default,
or explicitly request both architectures until that policy is approved. Main/release pushes and
manual runs keep their existing full coverage.

Both this workflow and the FreeBSD jobs in `release.yml` cache Cargo registry/git
data and compiled targets through `actions/freebsd-cargo-cache`. The exception is a
signed nightly build (`nightly-app` set): it disables the VM cache, skips the cache
restore and so never saves one. The VM starts
first; the action fingerprints its actual Rust compiler, FreeBSD kernel/userland,
architecture and installed package versions. Inputs (including font refs and
feature/test options), manifests, lockfiles, build scripts, Cargo configuration,
toolchain files and packaging scripts decide which cache is an exact match. When
there is no exact match, the action falls back to the most recent cache with the
same toolchain, configuration and profile, so a release that only bumps a version,
or a PR that touches a manifest, still restores compiled dependencies instead of
rebuilding them cold; Cargo's own fingerprints decide which of those artifacts
are still valid. Toolchain, configuration and profile changes start a new cache
without a fallback. In `release.yml` a change to the installed package versions starts a
new cache too. `freebsd.yml` passes `package-fallback: true`: its restore tries an entry for
the same packages first, then an entry saved before the FreeBSD package repository updated a
package. For the aarch64 cross build, the package archives fetched into its sysroot (passed as
`target-packages`, each with its SHA-256) count as installed packages too. After such a restore, the action deletes the build script output and fingerprint of
every dependency whose build script links anything (C code it compiled included) or prints a
path under `/usr/local`, so Cargo runs those build scripts again
and rebuilds the crates that depend on them. A run saves only when no entry for the same exact match was saved that
day (UTC), so a busy main keeps one entry per dependency fingerprint and day instead of one
per commit; later runs restore that entry and Cargo rebuilds only what changed since. The test and release workflows use separate profile
namespaces. The workflow-file pattern fingerprints the caller's configuration;
changes to the shared workflow that need a new namespace must bump the cache
action's version prefix.

Cache data is restored on the host and explicitly transferred to the guest's
`/var/tmp/craft-cargo` and `/var/tmp/craft-target`. Only registry/git data and
`debug`/`release` artifacts are saved, excluding incremental state, Cargo
credentials/config and Rust toolchains. A cross build passes its triple as `target`, and
its `target/<triple>/<profile>` output is saved and restored too: without it, the aarch64
release job kept only its build scripts and compiled everything else cold. `release.yml`
keys its cache on the inputs that change the FreeBSD build (app name, architecture,
craft-fonts ref and FreeBSD release), not on all its inputs: `contributors-artifact`
names the run, so a key that held it could never be restored, and a `dry-run` shares
the release's entry, so a dry run restores the cache a release saved and saves none. Non-PR runs save caches on a
best-effort basis, after a failed build too; PRs only restore. A run whose restore failed and whose build then failed saves
nothing. The build step stops when it has run for 260 minutes (the job's limit is 300 minutes in `release.yml` and 360 in `freebsd.yml`), and a step then kills the process groups of `cargo`
and `rustc` in the guest, linkers and build scripts included, so the save can copy what the build compiled; the next run continues from it. Restore, checkpoint and save
failures are non-blocking. In `freebsd.yml` the restore has a 20-minute time budget, the
checkpoint 10 minutes and the save step 25 minutes; `release.yml` keeps 10 minutes for each. A failed
restore discards partial guest data before building, and after it the checkpoint and the save
use only the compiled profiles that job exported from the guest: a restored profile on the
host is never copied back into the guest or saved unless the restore, including the
package-update step, finished. A failed checkpoint discards
the partial release profile before packaging. Required build/package steps reclaim
debug disk space independently of the optional checkpoint. GitHub's normal repository and branch cache access rules apply.
The VM's base image cache is separate from this Cargo cache. PR runs turn the VM action's
image and apt caches off (`disable-cache`), so they download the image each time and save no
entry; other runs restore and save it as before.

For package checks, debug artifacts are checkpointed on the host before freeing
guest disk space and loading the cached release profile. Release jobs keep their
compiled target until the cache has been copied out, copy only the release
archives back and upload them before attempting the optional cache save. Neither workflow copies the entire VM workspace back.
Cargo cache payloads are not size-pruned locally. GitHub manages compressed cache
storage and eviction under the repository's configured limits and applicable
organization/enterprise policies. Architectures, profiles and revisions share
that quota with other workflows.
Cache storage and transfer time should be monitored against repository quotas;
the first run is cold, and no fixed speed-up is assumed.

`craft-fonts-ref` (default: the same pin as `release.yml`; empty for none) makes the checkout
available to builds, default tests and custom tests through `CRAFT_FONTS_DIR`. Set
`require-craft-fonts: true` to also export `CRAFT_FONTS_REQUIRED=1` and fail before building if
the checkout is missing.
The application's build script validates its required font faces.

`host-build: true` (default `false`) compiles the workspace on the Linux runner instead of in the
VM, for workspaces whose build does not fit in the guest's memory and time. A `build on Linux` job for
each architecture runs `cargo build --workspace --all-targets --locked` with clang and lld against a
FreeBSD sysroot (`actions/freebsd-host-build`), with the runner's whole memory and compressed swap.
It stops the build after 180 minutes. The `x86_64` job uploads the tests as a nextest archive, and the
VM job only runs them, as `craft-test` and for at most 180 minutes. With `run-package-check` the VM job
then builds and checks the package as before, unless `test-vms` or `package-check-job` gives that
check a job of its own. The `aarch64` tests are built, not run, as in the VM.
With `host-build`:

- no Cargo cache is restored or saved;
- `cargo-test-extra-args` is split: Cargo's options go to `cargo nextest archive`, and
  `--no-fail-fast`, test names and the test harness options go to `cargo nextest run`. `--config`
  applies to the build only, so a configuration file or an `env` setting in it fails the job.
  `--doc`, `--no-run`, `--manifest-path`, `--target`, `--target-dir`, `--artifact-dir`, more than one
  test name before `--` and harness options that nextest lacks fail the job. `--manifest-path`,
  `--target`, `--target-dir` and `--artifact-dir` in `cargo-build-extra-args` fail it too;
- `test-runner` must be `nextest`, and `custom-test-command` must be empty;
- `architectures` must not list an architecture twice;
- the job fails if a workspace library has doc tests, because a Linux runner cannot run them for
  FreeBSD.

Three more inputs divide the work of `host-build` between jobs. Each is off by default, and setting
one without `host-build`, or together with `nightly-app`, fails the job:

- `test-vms` (default `1`, at most `4`) is the number of VMs that share the `x86_64` tests. All of them
  use the same nextest archive, and each test runs in one of them (`--partition hash:1/3`). With
  `test-vms: 3` the jobs are `FreeBSD 15 x86_64 (test 1/3)` to `(test 3/3)` instead of
  `FreeBSD 15 x86_64 (test)`. A value above 1 also gives the package check a job of its own. Without
  `--no-fail-fast`, a failed test stops only its own VM.
- `package-check-job: true` runs the package check in the job `FreeBSD 15 x86_64 (package)` beside the
  tests, so it also runs when a test fails. It does not start when the Linux build stopped before it
  had what the job needs: the test archive, or with `package-app` the programs. The test job keeps its
  name.
- `package-app: <app>` compiles the programs of the package on a Linux runner. The job
  `FreeBSD 15 x86_64 (compile the package on Linux)` builds the Cargo packages `<app>` and `<app>-cli`
  as `freebsd-host-build` in `release.yml` does, with 16 codegen units. The VM then runs
  `packaging/freebsd/package.sh --skip-build`. The script has to accept that option and leave the
  programs unchanged, or the job fails. Each archive has to contain both programs, unchanged or as
  `strip` without options leaves them, in any folder. The job fails when one is missing or when the
  archive has another ELF file with the name of a program. The Linux runner compiles with the default
  Cargo features, so `package-app` does not fit an app whose `package.sh` passes `--features` to Cargo.
  `packaging/env.sh` or `packaging/common.sh` has to set
  `VERSION`, and `package.sh` gets the version, date and commit of the compiled programs as
  `<PREFIX>_VERSION`, `<PREFIX>_BUILD_DATE` and `<PREFIX>_BUILD_SHA`. Without `package-app`,
  `package.sh` compiles the programs in the VM.

The VMs start when all Linux jobs have ended. A job that runs tests fails after them when the `x86_64`
`build on Linux` job failed, for example in a test of a procedural macro. A failed `aarch64` build or a
failed compile of the package does not fail the jobs that only run tests. A job that runs the tests and
then checks the package fails when `package-app` is set and the programs are missing. A branch rule that
has to stop on every failure needs the Linux jobs and the package job too.

`package-check-job` and `package-app` have no effect without `run-package-check`. With `skip-tests`, one
job checks the package, and `test-vms` and `package-check-job` have no effect. A branch rule that
requires `FreeBSD 15 x86_64 (test)` needs the new names when `test-vms` is above 1.

```yaml
    with:
      host-build: true
      run-package-check: true
      test-vms: 3
      package-app: vectorcraft
```

`nightly-unsigned.yml` compiles the FreeBSD nightly this way with `freebsd-host-build: true` (default
`false`). The `build on Linux` jobs then run only `cargo build --locked --release --bin <app>`, with
16 codegen units as in the VM and `build-jobs` compiles at a time (4 by default; the VM uses 2), and
write the font folder of a program that reads one. A VM job for each architecture packages the
program when both are compiled, and the `x86_64` one also starts it to check its version. For a
nightly, `cargo-build-extra-args` has no effect and the job does not look for doc tests. A caller that sets `nightly-app` and `host-build` in `freebsd.yml`
itself has to set `skip-tests` too.

Tests (default and custom) run as an ordinary user, `craft-test`, not root: root is never
refused a file, so a test that expects "permission denied" would fail. The build and packaging
stay root.

The default tests run under `test-runner`, which defaults to `nextest`. On `x86_64` the workflow
installs cargo-nextest 0.9.150 in the guest from its FreeBSD release archive, checked against a
pinned SHA-256, and puts it on `PATH` for custom test commands too. The tests run with
`cargo nextest run --workspace --locked --no-tests=warn`, which runs each test in a process of its
own. The doc tests then run with `cargo test --workspace --locked --doc`, unless
`cargo-test-extra-args` selects targets or names a test before `--`, or no selected workspace
member has a library with doc tests. The doc-test run adds `--exclude` for each selected library
whose `doctest` is off (`doctest = false`, or a `cdylib`, `staticlib` or `dylib` crate type).
Without `--no-fail-fast`, a failed nextest run stops before the doc tests. The doc tests get
`cargo-test-extra-args` unchanged. nextest gets the same arguments with Cargo's `-j`/`--jobs` as
`--build-jobs`, `--profile` as `--cargo-profile`, `--message-format` as `--cargo-message-format`,
`-q`/`--quiet` as `--cargo-quiet`, each `-v`/`--verbose` as `--cargo-verbose` (two for `-vv`), and
a `--test-threads` after `--` as nextest's own `--test-threads`. A test name before `--` goes to
nextest after `--`, ahead of the other test harness arguments, so `--exact` applies to it as it
does under `cargo test`. Extra arguments with `--doc` or `--no-run`, with more than one test name,
or with a test harness option other than `--exact`, `--ignored`, `--include-ignored`,
`--nocapture`, `--skip` and `--test-threads` run only `cargo test`. Set `test-runner: cargo-test`
for a single `cargo test --workspace --locked` run.

`cargo-build-extra-args` and `cargo-test-extra-args` accept whitespace-separated
arguments with shell-style quotes and escapes for values containing spaces.
Arguments are passed literally: shell commands, variable expansion and globbing
are not evaluated. Malformed quoting fails the invoked build or test step.

Use a multiline `custom-test-command` for separate test groups. It runs in a
separate `sh -eu` process whose failure stops the VM script before packaging.
Do not rely on `errexit` to catch nonfinal commands of an `&&` list followed by
other commands; write each required test command on its own line.

`run-package-check: true` requires `packaging/freebsd/package.sh` to exist and
succeed, then requires at least one readable `*-freebsd-<arch>.tar.gz` in
`dist/release` for each matrix architecture. Each archive is checked separately. The app's package script
retains responsibility for its required binaries, metadata and licence files.

With `run-package-check: true`, the `x86_64` job then checks the archives' shared libraries on a
FreeBSD base system. It downloads the guest release's `base.txz`, checks it against the release's
`MANIFEST`, extracts it into an empty root, and installs the packages listed in `runtime-packages`
there with `pkg -r`. The check runs [`ldd`](https://man.freebsd.org/cgi/man.cgi?query=ldd&sektion=1) on
regular ELF shared library files regardless of execute permission and on regular ELF executable
files with execute permission. One annotation lists each missing library, the files that need it,
and the package that holds it in the build guest ([`pkg which`](https://man.freebsd.org/cgi/man.cgi?query=pkg-which&sektion=8)),
for example `libasound.so.2 (package alsa-lib)`. A separate annotation lists ELF executables whose
libraries the check skipped because the files lack execute permission. With `runtime-library-check`
set to `fail` (the default), either finding produces an error and fails the job. With `warn`, either
finding produces a warning and allows the job to pass. The `off` setting skips the check.
If the package contains ELF executables but none of its ELF files can be checked because those
executables lack execute permission, the job fails in both `warn` and `fail` modes.
In `warn` and `fail` mode, the job fails when the check itself cannot finish: a failed download or
`MANIFEST` check, a failed package install, or a file that `ldd` cannot read.
If the release mirror returns HTTP 404 for `MANIFEST`, the check downloads both `MANIFEST` and
`base.txz` from [the FreeBSD archive](https://archive.freebsd.org/old-releases/amd64/amd64/).
`runtime-packages` takes package names separated by whitespace, for example `alsa-lib gtk3`; any
other word fails the job before the VM starts. `ldd` lists the libraries a binary links, not the
ones it opens with `dlopen(3)` at run time.

```yaml
    with:
      run-package-check: true
      runtime-packages: alsa-lib
```

#### Caller Example:
```yaml
name: FreeBSD

on:
  push:
    branches: [main]
  pull_request:
    paths:
      - Cargo.toml
      - Cargo.lock
      - "**/Cargo.toml"
      - .github/workflows/freebsd.yml
  workflow_dispatch:

concurrency:
  group: freebsd-${{ github.ref }}
  cancel-in-progress: true

permissions:
  contents: read

jobs:
  freebsd:
    uses: storytold/craft-common-actions/.github/workflows/freebsd.yml@main
    with:
      require-craft-fonts: true
```

### 5. `nix.yml`

Evaluates the repository's Nix flake across supported systems without building, validating flake evaluation and `Cargo.lock` synchronization.

`extra-args` defaults to `--no-build --all-systems`. It accepts whitespace-separated
arguments with shell-style quotes and escapes for values containing spaces.
Arguments are passed literally: shell commands, variable expansion and globbing
are not evaluated. Malformed quoting fails the check.

#### Caller Example:

```yaml
name: Nix

on:
  push:
    branches: [main]
    paths: ["flake.nix", "flake.lock", "nix/**", "Cargo.lock", ".github/workflows/nix.yml"]
  pull_request:
    paths: ["flake.nix", "flake.lock", "nix/**", "Cargo.lock", ".github/workflows/nix.yml"]
  workflow_dispatch:

permissions:
  contents: read

concurrency:
  group: nix-${{ github.ref }}
  cancel-in-progress: true

jobs:
  nix:
    uses: storytold/craft-common-actions/.github/workflows/nix.yml@main
```

### 6. `gate.yml`

The quality gate for an app's pull requests and pushes to main. It runs `command` (by default
`cargo xtask ci`) on each runner in `os`, after the suite's shared setup:

- the app and craft-fonts (at the suite's pin, with `CRAFT_FONTS_REQUIRED=1`) checked out without
  persisted credentials, and craft-i18n when the app has `craft-i18n.rev`;
- `packages` installed through `actions/install-apt-packages` on Linux legs (none when empty);
- an optional `setup-command` run from the repository root before the gate, for fetching pinned
  test data such as licensed corpora; its environment changes can be written to `$GITHUB_ENV`;
- with `cache-paths` and `cache-key`, those paths restored before `setup-command` and saved after
  it where the dependency cache saves, as one entry for every OS. Put the pins of what the setup
  fetches in `cache-key` (`psd-corpus-<commit>`), or keep them in a file and name it in
  `cache-key-files` (its hash joins the key), and let the setup skip a fetch whose files are
  already there;
- the channel from `rust-toolchain.toml`, or `toolchain`, with clippy, rustfmt and `targets`;
- prebuilt cargo tools from `tools` (by default `cargo-nextest@0.9.150`);
- `CARGO_PROFILE_DEV_DEBUG=line-tables-only` (set `dev-debug: ""` to keep the repository's
  profile), `dev-strip: true` (no debug info and stripped symbols in the test profile, for CI test
  builds; off by default) and the caller's `env`, `linux-env` and `windows-env` lines, each `KEY=VALUE`;
- a rust-cache dependency cache saved by the default branch by default; give each call of the
  workflow in one job a `cache-name` (`gate-<name>` entry) so the calls do not share one key; Pull requests only
  restore caches; callers may opt manual branch runs into branch-scoped writes with
  `cache-save-on-dispatch: true`. The restore prefix includes the canonical root `[profile]`
  table without the wasm-only profiles (names `web` or `wasm`, with or without a `-suffix`);
  dependency, version, comment and web-profile edits do not discard reusable dependency
  artifacts.
  rust-cache still keys on lockfiles, member manifests, toolchain and build environment, and
  Cargo validates restored fingerprints. Bump `cache-version` to start afresh;
- with `sccache: true`, sccache (through the GitHub Actions cache) for the workspace's own
  library crates, which rust-cache doesn't keep. It writes where the dependency cache saves and
  only reads elsewhere; set `SCCACHE_GHA_RW_MODE` in `env` to choose. On the cluster runners,
  which set `SCCACHE_WEBDAV_ENDPOINT`, sccache uses the shared cluster cache instead, under the
  key prefix `sccache/<cache-version>` that every repository shares. Two controls keep PR runs
  from writing: gate-setup sets `SCCACHE_WEBDAV_RW_MODE=READ_ONLY` wherever the dependency cache
  doesn't save (`SCCACHE_WEBDAV_RW_MODE` in `env` overrides it), and the cache server accepts
  writes only with the writer credential, which only the main-branch runner set holds. Test, binary and
  proc-macro crates aren't cacheable, so it mainly helps workspaces with many library crates.
  sccache's cache starts afresh when `cache-version` or any `Cargo.toml` or `build.rs` changes,
  because its key leaves out `--check-cfg`: a cached compile would replay its old
  `unexpected_cfgs` warnings after the expected cfgs change. It also can't see files a procedural
  macro reads without rustc tracking them (some asset-embedding macros): don't opt in while
  such files change often, or bump `cache-version` when they do. `SCCACHE_GHA_VERSION` in
  `env` sets the cache's version instead;

With `warm-command`, a default-branch run (or an opted-in manual run) adds a `cache warm (<os>)`
leg per runner beside the gate leg. It runs only that command, for example
`cargo test --workspace --no-run --locked`, and saves the `gate` dependency entry as soon as it
succeeds. The gate legs then only restore. Without it, the gate saves at the end of a green run,
so a main whose tests fail never saves and every pull request builds cold. Pull requests never
get the leg. Give the command the build the gate does (same features, profile and targets), since
the entry holds what that build compiled; the leg has the same setup, environment and
`setup-command` as the gate. With `archive-command` the build job saves the entry and no warm leg
runs.

Without `warm-split`, the warm leg is a job of its own (`warm-single`), with no concurrency group, so by default it cancels
nothing. With `cancel-superseded-warm: true`, push runs use the `warm-superseding` job instead,
under the same `cache warm (<os>)` name. Its jobs with `run_attempt` 1 share a group for the same
workflow ref, runner, `cache-name` and `cache-version`, and each arrival cancels the previous warm leg.
GitHub compares group names without case, so opted-in calls whose `cache-name` or `cache-version`
differ only in letter case share a group.
A canceled warm leg makes the caller's workflow run conclude `cancelled` even when every test leg
passes. GitHub orders the group by when each job reaches it, so an older push's warm leg that starts
later can cancel a newer one's. On a re-run, `warm-superseding` gets a per-attempt group and does
not cancel a warm leg. Scheduled and manual runs use the `warm-single` job, and the gate's test legs are
never canceled. With `warm-split`, the `cache warm (<os>)` merge legs follow the same rules: with the
input on, a first-attempt push merge leg cancels the merge leg of an older push on the same runner.
The `cache warm <k>/<N> (<os>)` legs have no shared group and cancel nothing.

With `test-shards`, `warm-command` and `warm-split: true`, the warm build runs as one
`cache warm <k>/<N> (<os>)` leg per shard, in parallel. Each leg runs `warm-command` with
`GATE_SHARD` and `GATE_SHARDS` set, so the command builds only what shard k builds. A warm leg
restores the `gate` entry, saves none, and uploads the files its build wrote in the target
directory, with the unit record its build appended to `CRAFT_CACHE_UNITS`, as the
`gate-warm-<os>-<namespace>-<k>` artifact (kept for one day). With `cache-name`, or when the
runner label holds a character other than letters, digits, `.`, `_` and `-`, the artifact is named
`gate-warm-~<hash>-<namespace>-<k>` instead, where `<hash>` is the first 40 hex digits of the
SHA-256 of the cache name, a NUL byte and the label. `<namespace>` is a random 32-digit hex value
that each call of the workflow makes once, so two calls in one run do not share artifact names. The archive also holds the recorded files directly in a
profile directory with their hard
links under `deps/` and `build/`, and every file of a `build/<package>/<hash>/` unit directory
that has a file newer than the build's start. Each artifact also records the commit and run ID
of the entry the leg restored (`.ci-cache-meta/commit` and `.ci-cache-meta/entry`, empty when
absent), the resolved craft-i18n and craft-fonts commits, its absolute target directory and the
build's start time. With `cache-workspace-crates`, it also holds the list of tracked files that are
modified after the leg's build, which the merge leg records with the entry. `Cargo.lock` must be committed. Neither `setup-command` nor the warm build
may change it. Each warm leg checks that `Cargo.lock` is unchanged after its build.
`warm-command` must build each workspace member with
the same features in every shard, since Cargo writes a member's profile-level file (for example
`target/debug/libfoo.rlib`) at one path for every feature set.

When every warm leg has passed, `cache warm (<os>)` requires one artifact for every shard, and
requires all legs to have restored the same entry and used the same external checkout commits
as the merge leg. It restores the newest entry, unpacks each leg's files over it
(actions/warm-merge; a `build/<package>/<hash>/` unit directory comes whole from one leg, the one
with the oldest copy that was built against the dependency copies kept, and a unit no leg built
against them is left out for Cargo to build again; any other file two legs wrote keeps the older copy, and a hard
link stays a link when its target came from the same archive; in a `build/` unit directory that a
leg packed, a restored file that no leg packed is removed), and saves one entry trimmed to the
legs' recorded units, without building. Unit paths in the records are moved to this leg's target
directory. The merge leg must restore the same commit as the warm legs, unless they restored
nothing and built every unit they use. With overlapping main runs, a merge leg whose base was
replaced passes and saves nothing; the next main run saves. A replacement must have workspace
run IDs in both entries, or dependency identities with the same key after removing any trailing
`-restored-<64 lowercase hex>` digest. When some warm legs restored nothing (for example after a
failed cache download) and the other legs agree on one entry, the merge leg also passes and saves
nothing. Other cache identity mismatches fail. The merge leg's setup uses
`actions/rust-cache`'s `save-mode: approved`, and the post step saves only after the merge leg's
`Save the cache entry` step has run.
The warm legs' artifacts are kept for one day, so rerunning the merge job after they expire
requires rerunning all jobs.

The command must build only shard k when `GATE_SHARD` is set, and record its units when
`CRAFT_CACHE_UNITS` is set. Every registry, source replacement and git source the workspace
resolves must also be configured for the merge job through checked-in Cargo configuration,
the `env` inputs or `setup-command`.
`cache warm (<os>)` does not run `warm-command`.

With `lint-command`, each runner in `os` also gets a `lint (<os>)` leg beside its `gate (<os>)`
leg. It has the same setup except `setup-command`, runs `lint-command` (fmt, clippy, other checks
that need no test build), and keeps a rust-cache entry of its own, since a check build's
dependencies are not the test build's. Clippy then runs beside the test build instead of before
it. Empty (the default) runs no lint legs, and the test legs keep their names:

```yaml
    with:
      lint-command: |
        cargo fmt --check
        cargo clippy --workspace --all-targets --locked -- -D warnings
      command: cargo nextest run --workspace --locked --profile ci
```

With `test-shards: N` (N > 0), each runner runs its tests as N legs, `test <k>/<N> (<os>)`, in
place of its `gate (<os>)` leg. The default, 0, runs one `gate (<os>)` leg per runner as described
above.

- Each shard leg has the gate leg's full setup, restores the gate's Rust cache entry, and runs
  `shard-command` (`windows-shard-command` on Windows), which builds and runs its share of the
  tests. The gate sets `GATE_SHARD` (1 to N), `GATE_SHARDS` (N) and `NEXTEST_PARTITION`
  (`hash:<GATE_SHARD>/<GATE_SHARDS>`) for it.
- Shard 1 saves the cache by the gate leg's rules; with `warm-command` the `cache warm (<os>)` leg
  saves instead. The other shards only restore.
- `lint (<os>)` and `cache warm (<os>)` still run once per runner.
- A `gate (<os>)` job passes only when every shard of that runner passed, so required checks keep
  their names. It waits for every shard leg; the shards themselves start at once.
- Each shard leg records its status in an artifact and a file named after the runner label
  (`gate-shard-<os>-<k>`), so a workflow run can hold one sharded gate call per runner label. A
  re-run replaces the status of every leg it runs.
- With `markdown-only-skips-tests: true`, a pull request whose changed files all end in `.md` runs
  no `build (<os>)` or shard legs, and `gate (<os>)` passes. A rename counts both names. A `.md` file
  under a `src/`, `tests/`, `benches/`, `examples/`, `fixtures/`, `testdata/`, `test-data/` or
  `test_data/` directory at any depth, a symbolic link and a submodule count as code and run the legs.
  So does a `.md` file that a `.rs` file reads with `include_str!` or `include_bytes!` (a crate README
  in `#![doc = include_str!("../README.md")]`, for example) or that a `build.rs` names. An include
  whose path is not a plain string literal counts as reading every changed file whose name appears in
  that `.rs` file. The
  `select-label` label, or a changed path that matches build setup or `select-paths`, runs the legs as usual.
  This shortcut does not apply to pushes or closed pull requests, which run the legs as usual. With
  `select-tests: true`, the test selection decides which tests run and this input has no effect. Set it only when no build step or test reads the repository's `.md`
  files. The default, false, turns off only this shortcut.

```yaml
    with:
      test-shards: 4
      shard-command: cargo nextest run --workspace --locked --profile ci --partition "$NEXTEST_PARTITION"
```

With `archive-command` as well, each runner builds its tests once instead of once per shard:

- A `build (<os>)` job runs `archive-command`, which writes a nextest archive to
  `$NEXTEST_ARCHIVE_FILE`, and uploads it as the `gate-archive-<os>` artifact (uncompressed: the
  archive is already zstd). Where the dependency cache saves, this job saves the `gate` entry.
- The shard legs wait for it, download the archive, restore no cache and build nothing:
  `shard-command` runs the tests from `$NEXTEST_ARCHIVE_FILE`
  (`cargo nextest run --archive-file "$NEXTEST_ARCHIVE_FILE" ...`). The lint legs never wait for
  the build job.
- Archive downloads time out after 15 minutes. A failed attempt is cleared and retried once;
  a failed retry fails the shard. The job timeout still applies.
- `after-archive-command` runs in the build job after the upload, for checks that need the build
  directory, such as doctests. The shards wait for the whole build job, its cache save included,
  so this command's time adds to the gate's wall time. `gate (<os>)` passes only when the build
  job passed too.
- `add-swap: true` requires `archive-command` and runs `actions/add-swap` before the Linux build
  writes the archive. The action creates a swap file when `/` has at least 22 GiB free and leaves
  20 GiB free. The file provides uncompressed disk swap when the action cannot enable zswap.
  Use disposable runners because the swap file and zswap settings persist after the job.
  A build that runs out of memory can end with "The hosted runner lost communication with the server" and no log.
- `test-shards` must be set: the shards are what run the archive.
- A failed build skips the shards of every runner in the call. Give each runner its own call to
  keep one runner's build failure from hiding another runner's test results.

```yaml
    with:
      test-shards: 4
      archive-command: cargo nextest archive --workspace --locked --archive-file "$NEXTEST_ARCHIVE_FILE"
      after-archive-command: cargo test --doc --workspace --locked
      shard-command: cargo nextest run --archive-file "$NEXTEST_ARCHIVE_FILE" --workspace-remap . --partition "$NEXTEST_PARTITION"
```

With `shard-archives: true` as well, each shard downloads only the test binaries it runs:

- The build job sets `$NEXTEST_ARCHIVE_DIR`, `$NEXTEST_ARCHIVE_NAME` (the `archive-file` input)
  and `$GATE_SHARDS` instead of `$NEXTEST_ARCHIVE_FILE`. `archive-command` writes shard k's archive
  to `$NEXTEST_ARCHIVE_DIR/<k>/$NEXTEST_ARCHIVE_NAME` for every k from 1 to `$GATE_SHARDS`, for
  example with `cargo nextest archive -E 'binary_id(=...) | ...'` per shard, and the build job
  fails if one is missing.
- Each archive is uploaded as `gate-archive-<os>-<k>`, and shard k downloads only that one. On
  the shard, `$NEXTEST_ARCHIVE_FILE` points at it as before.
- Which tests each shard runs is the caller's to decide and to record: a shard runs its archive
  without a partition. PhotoCraft balances the shards by recorded test times, splits binaries too
  heavy for one shard by test filter, and puts its plan into every archive (its
  `xtask/src/shards.rs`).
- At most 8 shards: the build job has one upload step per archive, since an upload step takes one
  artifact name. The select job rejects more.

```yaml
    with:
      test-shards: 4
      archive-command: cargo xtask ci archive
      shard-archives: true
      shard-command: bash scripts/ci-test-shard.sh
```

With `cache-workspace-crates: true`, the dependency entry also keeps the workspace crates'
compiled libraries and unit-test executables, so a change rebuilds only the crates it reaches:

- The entry rolls: the saving leg (the build job, else the warm leg or shard 1) writes an entry of
  its own each run, and every leg restores the newest one by its prefix. A fixed key would never be
  replaced, so its commit would fall ever further behind.
- A run's entry is named after the entry it restored (`<job>-crates-<os>-<arch>-<parent run id>-0`,
  from `.ci-cache-meta/entry`), so when overlapping runs restored the same entry and have the same
  lockfile and toolchain, only the first to finish saves: GitHub refuses a key that exists, and the
  later run logs one "Cache reservation failed" warning. Nothing restored gives `-0-0`; a cold build writes `-<run id>-<attempt>`.
- The saved entry holds only the build units the run's build used, when the build records them
  (Cargo's JSON messages in the file `CRAFT_CACHE_UNITS` names; see `actions/cache-trim`). Without
  a record, rust-cache trims by package name, which keeps older builds of every package still in the
  lockfile: after a dependency update the entry grows by the old builds.
- `cache-max-size` (default `15`) caps the gigabytes the recorded units may hold on disk. Over
  the cap, the saving leg removes recorded executables, largest first: integration tests,
  benchmarks and examples before unit-test harnesses and binaries. The next run links the removed
  ones again. Libraries and build scripts stay. An empty value sets no cap.
- `cache-drop-executables` (default empty) names packages, separated by spaces or commas, whose
  executables the saving leg leaves out of the entry before the cap applies. It suits packages that
  depend on nearly the whole workspace, such as the app shell and the binaries: almost every change
  rebuilds their test executables anyway, so keeping them only costs cache space and restore time.
  Their libraries and build scripts stay.
- With `cache-replace: true`, a `cache replace` job in gate.yml deletes the rolling entries that
  the new one replaced as soon as the saving job ends: the `build (<os>)` job or the
  `cache warm (<os>)` leg, or every gate leg where neither runs. It deletes only this call's
  rolling entries (`<cache-version>-rust-<cache job>-crates-<os>-<arch>`) created before the run
  started, and only for an OS whose rolling entry was saved during the run, so a run whose save
  failed or was refused deletes nothing. The job sets no permissions and inherits the caller's
  token, so grant the gate call `actions: write`; without it the job warns and deletes nothing:

```yaml
  gate:
    permissions:
      contents: read
      actions: write
    uses: storytold/craft-common-actions/.github/workflows/gate.yml@main
    with:
      cache-workspace-crates: true
      cache-replace: true
```

- The caller keeps one entry per family with `actions/cache-prune` in a job of its own that holds
  `actions: write` (of gate.yml's jobs, only `cache replace` can hold it). With `cache-replace`, this
  job deletes the plain and content-keyed entries and any rolling entry the gate job missed. The step runs with
  `continue-on-error`, so a failed prune warns instead of failing the run:

```yaml
  cache-prune:
    name: cache prune
    if: github.event_name != 'pull_request' && github.ref == 'refs/heads/main'
    runs-on: ubuntu-24.04
    timeout-minutes: 120
    permissions:
      actions: write
    steps:
      - uses: storytold/craft-common-actions/actions/cache-prune@main
        continue-on-error: true
        with:
          watch: true
          watch-minutes: 110
          saving-jobs: |
            ^gate( / build \(.*\))?$
```

- "Re-run failed jobs" re-runs a failed build job, which saves a new entry, but not the watch job,
  which succeeded in the first attempt. A workflow of its own on `workflow_run` (the CI workflow,
  `completed`, branch main) with one job that holds `actions: write` and runs
  `actions/cache-prune` once removes the replaced entry after every attempt.

- A cold build (`cold-build: true`) restores no rolling entry, so the old entry stays in the cache
  while the new one is saved, and the two can push the repository past its 10 GB cache limit.
  `clear-rolling-on-save` deletes the old entries of `rolling-family` once the saving job's
  `save-step` (`Post Setup` in gate.yml's legs) starts. Only entries created before the run
  started are deleted, so an entry another run saved meanwhile stays. The step then exits 1 unless
  the save step succeeds and the cache list shows the new entry. A save that is canceled or fails
  after the deletion leaves the branch without a rolling entry, and the next run builds cold. When
  a step before the save failed (rust-cache then saves nothing), or the job failed or was canceled
  before its save step, nothing is deleted and the step fails. A job that succeeds without a save
  step also deletes nothing and fails the step. The expression must match one job only, so name the leg's OS when the
  gate runs on several. `rolling-family` is required. The step deletes nothing and fails when the
  run's `github.ref` is not `ref` (the default branch when `ref` is empty) or when `cache-save` is
  not `true`, so pass the saving job's own `cache-save` value. List the saving job's
  `continue-on-error` steps in `tolerated-steps`; a failure of any other step before the save
  deletes nothing. When the save step had already finished when the step first saw it, the step
  deletes only after the cache list shows the new entry. When the save step was still running, the
  step deletes first, and a save that then lists no new entry leaves the branch with only the
  rolling entries that other runs saved after this run started. In either case only this step fails, so use "Re-run all jobs" to save the entry again. Run this step without `continue-on-error`,
  so that "Re-run failed jobs" runs it again beside the re-run saving job. When the saving job is
  not part of the re-run attempt, the latest earlier attempt that ran it decides the result: the
  step passes when its save step succeeded and the cache list shows its exact entry, even if a
  step before the save failed. If its exact entry is missing, an entry of `rolling-family` created
  after its save step finished also counts, but only when no non-tolerated step before the save
  failed. This fallback passes because the family holds a newer entry; it does not prove that the
  earlier job wrote one. `watch-minutes` counts
  from the saving job's start, so give the caller job a `timeout-minutes` that also covers the
  wait before that job starts:

```yaml
  cold-cache-clear:
    name: cold cache clear
    if: github.event_name == 'schedule'
    runs-on: ubuntu-24.04
    timeout-minutes: 200
    permissions:
      actions: write
    steps:
      - uses: storytold/craft-common-actions/actions/cache-prune@main
        with:
          clear-rolling-on-save: '^gate / cache warm \(ubuntu-'
          rolling-family: v2-rust-gate-crates-Linux-x64
          cache-save: true
          tolerated-steps: Trim the cache entry to this build
          watch-minutes: 160
```

- After the restore, `actions/restore-mtimes` gives every tracked file an old mtime and touches
  the files that differ from the commit the entry was built from (`.ci-cache-meta/commit`, saved
  with the entry), so Cargo's fingerprints see those as changed. It also touches the tracked files
  that were modified when the entry was recorded (`.ci-cache-meta/modified`) and every tracked file
  in the folder of a `.gitattributes` that changed, subfolders included. A change of the
  `.gitattributes` in the root therefore rebuilds all workspace crates. The craft-fonts and
  craft-i18n checkouts keep old mtimes while they are at the commits recorded with the entry.
  Without a marker, when that commit cannot be fetched, or when the entry was built in another
  checkout path (`.ci-cache-meta/checkout`: a cluster runner's `/home/runner/_work/...` against a
  GitHub-hosted runner's `/home/runner/work/...`), every source stays new and Cargo rebuilds all
  workspace crates, whose outputs hold their checkout's absolute path (`env!("CARGO_MANIFEST_DIR")`).
- `cold-build: true` restores nothing and builds everything, and where the cache saves it writes a
  fresh entry. Run it on a schedule as the safety net for the restored mtimes; it also starts the
  rolling entry afresh, which drops artifacts of older toolchains and lockfiles.
- The lint legs keep their usual entry. An app job restores the rolling entry with
  `actions/rust-cache`'s `cache-workspace-crates: "true"`.
- `lint-cache: false` runs the lint legs without a dependency cache (they restore and save
  nothing), which frees about 1 GB per OS of the repository's cache budget for slower lint legs.

With `select-os`, a pull request runs those legs (macOS and Windows, say) only when it can change
platform behaviour; pushes, schedules and manual runs still run every leg. A `select legs` job
(`actions/select-platforms`) compares the merge commit with its first parent and runs every leg
when a changed file is

- in a workspace crate whose `.rs` files or `Cargo.toml` hold a `cfg` naming `windows`, `unix`,
  `target_os`, `target_vendor` or a `windows`/`unix` `target_family` (or a crate in
  `select-crates`), or in any crate that depends on one (`cargo metadata --no-deps`);
- part of the build setup (`.github/`, `Cargo.lock`, the root `Cargo.toml`, `rust-toolchain`,
  `.cargo/`, `.config/`) or matches `select-paths`;
- outside every workspace crate and not documentation (`*.md`, `docs/`, `LICENSE*`).

With `select-inert-workflows: true`, a changed workflow that cannot run in the pull request is not
build setup: a `.github/workflows/<name>.yml` (or `.yaml`) whose triggers, before and after the
change, include none of `pull_request`, `pull_request_target`, `merge_group` and `workflow_call`,
and that does not call `gate.yml`, such as a release, schedule, `workflow_dispatch` or `workflow_run`
workflow. `select-inert-paths` names more files under `.github/` that no build or test reads, such
as a signing policy. Such a file counts as documentation: it runs only the tests of the crates that
declare a read of it (a crate that reads it must declare the read), and no `select-os` leg. In a
workspace whose root is itself a package, that package owns `.github/`, so, as for documentation,
an inert file also runs the root package's tests, and its `select-os` legs when it has platform
code or depends on a crate that does. A workflow that cannot be read that way (not a regular
file, over 256 KiB, not valid YAML, no readable triggers) stays build setup, and so does a path that
matches `select-paths`. Every other change under `.github/` (actions, scripts, a workflow that runs
on pull requests) still runs every leg, and pushes still run every leg. Both are off by default.

```yaml
    with:
      select-os: '["windows-latest"]'
      select-inert-workflows: true
      select-inert-paths: |
        .github/nightly-signing-policy.json
```

A pull request labelled `select-label` (`full-ci` by default) runs every leg. The label is read
when the run starts: after adding it, push or re-run from a new event (a manual run of the
branch) to get the other legs. Legs that are not selected don't appear in the checks; a platform
problem they would have caught shows up in the next push to main, which runs every leg.

```yaml
    with:
      os: '["ubuntu-latest","windows-latest","macos-latest"]'
      select-os: '["windows-latest","macos-latest"]'
```

With `select-tests: true`, the `select legs` job also selects the tests a pull request needs, by
the rules of `actions/select-platforms` (below): the crates that own a changed file or declare a
read of it, and every crate that depends on them. The build and gate legs get `GATE_TESTS` (`all`,
`some` or `none`), `GATE_TEST_FILTER` (a nextest filterset) and `GATE_TEST_SKIP` (the crates whose
tests do not run); the lint leg does not. Pushes, schedules, manual runs and the `select-label` label run every test.

With `test-shards`, `shard-members` names each shard's crates, one line per shard in shard order:
crate names separated by spaces, `(rest)` for every crate no other line names, or `(always)` for a
shard that runs on every event, such as one that runs the checks that are not tests. Shards that
split one crate's tests repeat its line. Shards must be split by crate: each shard's command runs
only the tests of the crates on its line, which the leg gets as `GATE_SHARD_MEMBERS` (`(rest)` and
`(always)` lines pass through unchanged). A shard that also runs other crates' tests, or splits the
whole workspace with `NEXTEST_PARTITION`, is skipped when those crates change. `NEXTEST_PARTITION`
counts every shard (`hash:<k>/<N>`), so shards that repeat one line must not pass it unchanged: with
the lines `app-ui`, `app-ui` and `app-engine`, the `app-ui` tests that hash to bucket 3 would never
run. Those shards pass their own partition over the group instead, `hash:1/2` and `hash:2/2` here. A crate on one line
only runs all its tests on that shard, so its command omits `NEXTEST_PARTITION` or passes
`hash:1/1`: passed unchanged, `hash:3/5` would run about a fifth of `app-engine`'s tests. A pull request then runs only the shards that test a
selected crate, and the `(always)` shards. The `select legs` log lists the other shards and why,
and `gate (<os>)` passes on the shards that ran. The step fails when a line names a crate that is
not a workspace member (checked on pull requests only, since other events do not read the
workspace), when a crate is on two different lines, when a crate is in no shard and no
line is `(rest)`, and when the line count differs from `test-shards`.

```yaml
    with:
      select-tests: true
      test-shards: 5
      shard-command: cargo xtask ci shard
      shard-members: |
        app-ui
        app-ui
        app-engine
        (rest)
        (always)
```

Set `artifact-name` and `artifact-path` to upload outputs after the command and lockfile checks pass.
Only the unsharded test/build leg uploads, never lint, cache-warm, or test-shard legs. Each OS uses
`<artifact-name>-<matrix.os>`; missing files fail, retention is one day, and empty defaults do nothing.
Callers must choose distinct names for different feature configurations or producer jobs.

After the gate, the job fails if `Cargo.lock` changed. Legs run with `fail-fast: false`; each has
`timeout-minutes` (default 150). A job only some apps need, such as a web build or a Windows-only
check, can be a second call with its own `command`, `os`, `tools` and `targets`, and its own
`cache-version` so its cache (another profile or target) doesn't share the main gate's key:

```yaml
  web:
    uses: storytold/craft-common-actions/.github/workflows/gate.yml@main
    with:
      cache-version: v1-web
      os: '["ubuntu-24.04"]'
      targets: wasm32-unknown-unknown
      craft-fonts-ref: ""
      tools: trunk@0.21.14
      command: packaging/web/package.sh
```

`setup-command` is also passed through the environment, then run with Bash from the checkout root.
Use it for caller-specific test inputs whose contents are pinned and verified by the caller's
fetcher. For example, a corpus-enabled workspace can fetch its locked corpus before running the
gate and export `CRAFT_PSD_CORPUS` through `$GITHUB_ENV`; a failed fetch stops the job before tests.

#### Main CI turn

The turn is off by default (`main-ci-interval-minutes: 0`): every push to the default branch runs
its whole CI at once and none is superseded, so every commit on main has a CI result. The nightly
signer admits only a commit whose own main CI run succeeded, so a turn that skips commits leaves
most nightlies without one. With a positive interval, on a push to the default branch, a `main CI turn` job runs first, on `ubuntu-24.04`, and every other
job waits for it (actions/main-ci-turn):

- One run of the calling workflow does its work at a time. It runs to the end; a newer push never
  cancels it.
- When it ends, the run for the newest tip of the default branch starts, at least
  `main-ci-interval-minutes` after the previous start. A gate run counts as ended once
  every `gate (<os>)` job has its result and only `cache warm` legs are still running; those legs
  finish beside the next run. With `warm-split`, when the next run's warm legs restore the entry
  before these legs save theirs, the next run's `cache warm (<os>)` merge leg saves nothing.
- A run that GitHub still reports as in progress, although every job in it ended more than 15
  minutes ago, does not hold the turn.
- A newer push cancels the turn of an older run that is still waiting, through the turn job's
  concurrency group, so that run concludes cancelled and skips every leg. The working run's turn
  has already ended, so the group does not reach it.
- An older run whose turn starts only after the newer run's turn has ended is outside the group's
  reach; the turn sees the newer run and skips every leg itself. Only this run concludes success: its
  `main CI turn` job passes with a `Main CI superseded` notice and a job summary line, its `Start
  main CI` step is skipped, and the workflow's `main-ci-turn` output is `superseded`.
- When no newer run will test anything (the tip did not start this workflow, or its turn was
  cancelled by an older turn that joined the group after it), the run tests its own commit and the
  summary says so.
- A run waiting for its turn does not count as working, so waiting runs never block each other. A
  second run of the same commit leaves it to the first. A re-run of all jobs waits behind a waiting
  turn instead of cancelling it, and tests its commit even when it is no longer the tip; it waits
  only for the working run, not the interval.
- Two gate calls in one workflow need different `os` or `cache-name`, or their turns cancel each
  other.
- When GitHub cannot be read, or after 300 minutes of waiting, the run starts anyway and the job
  summary says why.

Pull requests, schedules and manual runs skip the turn and run as before. A repository that needs
the turn anyway (runner capacity over a result for every commit) opts in with an interval:

```yaml
    uses: storytold/craft-common-actions/.github/workflows/gate.yml@main
    with:
      main-ci-interval-minutes: 60
```

The turn reads the workflow's runs and jobs with the run's `GITHUB_TOKEN`. In a public repository
`contents: read` is enough for public repositories. The turn job inherits the caller's permissions,
so a private repository's caller can grant `actions: read`. If the run or job API is unreadable,
the summary explains why CI proceeds without waiting. The turn polls about once a minute. API
usage varies with the run history, active runs, and job pages it needs to inspect.

An app's own jobs outside the gate do not wait for the gate's turn. To have them wait and skip
with it, call `main-ci-turn.yml` with the same interval and gate each job on it; the wait happens
on a GitHub-hosted runner, never on the job's own runner. A second call in the same workflow needs
its own `key`:

```yaml
  turn:
    uses: storytold/craft-common-actions/.github/workflows/main-ci-turn.yml@main
    with: { interval-minutes: 60 }
  test-without-heif:
    needs: turn
    if: ${{ !cancelled() && needs.turn.result != 'cancelled' && needs.turn.outputs.run != 'false' }}
```

#### Caller Example:
```yaml
name: CI

on:
  push:
    branches: [main]
  pull_request:
  workflow_dispatch:

permissions:
  contents: read

# A newer push to a PR branch cancels its older run. Every push to main gets its own run and, with the
# default main-ci-interval-minutes (0), tests its commit at once: no main commit is superseded.
concurrency:
  group: ci-${{ github.event_name == 'pull_request' && github.ref || github.run_id }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}

jobs:
  gate:
    # Tracks @main so suite-wide CI fixes reach every app without a PR in each repository.
    uses: storytold/craft-common-actions/.github/workflows/gate.yml@main
    with:
      packages: >-
        pkg-config libxkbcommon-dev libwayland-dev libx11-dev libxcb1-dev libxcursor-dev
        libxrandr-dev libxi-dev libfontconfig1-dev libfreetype-dev mesa-vulkan-drivers
```

Concurrency belongs to the caller: a reusable workflow cannot set it for the run.

The gate default and sharded SonarCloud coverage pin cargo-nextest to **0.9.150**, which fixes
[GHSA-vc25-qg58-w57c](https://github.com/nextest-rs/nextest/security/advisories/GHSA-vc25-qg58-w57c).
A caller overriding `tools` must also update its own nextest pin; changing the shared default
cannot override it. Set a required minimum at the top of the caller's `.config/nextest.toml`,
keeping its existing profiles and test groups:

```toml
nextest-version = "0.9.150"
```

A `recommended` minimum only warns; it does not enforce this requirement. The minimum-version
check does not upgrade a developer's installed executable, and can be explicitly overridden.
Do not enable experimental run recording or rerun untrusted portable recordings with an
affected version. Ordinary compiled test archives used by coverage are a different feature.

An app that also checks Windows on main, on manual runs and on pull requests labelled `full-ci`,
with per-OS environment and a shorter Windows gate (PDFCraft's call):

```yaml
jobs:
  gate:
    uses: storytold/craft-common-actions/.github/workflows/gate.yml@main
    with:
      os: ${{ (github.event_name != 'pull_request' || contains(github.event.pull_request.labels.*.name, 'full-ci')) && '["ubuntu-24.04","windows-latest"]' || '["ubuntu-24.04"]' }}
      craft-fonts-ref: 3d9ab3a132ed0eff457e424226a435a901da30d3
      packages: >-
        libxkbcommon-dev libwayland-dev libx11-dev libxrandr-dev libxi-dev libgl1-mesa-dev
        libgtk-3-dev qpdf poppler-utils
      tools: cargo-nextest@0.9.150,cargo-deny@0.20.2
      linux-env: PDFCRAFT_ORACLES_REQUIRED=1
      windows-env: PDFCRAFT_REQUIRE_WINRES=1
      # Windows checks what differs by platform: the build (with resources) and the tests.
      windows-command: |
        cargo clippy --workspace --all-targets --locked -- -D warnings
        cargo test --workspace --locked
```

### 7. `ast-grep.yml`

Structural lint with [ast-grep](https://ast-grep.github.io/), driven by the app's own
[`sgconfig.yml`](https://ast-grep.github.io/reference/sgconfig.html): CI and a local
`ast-grep scan` read the same rules. The rule tests in its `testConfigs` run first
(`ast-grep test --skip-snapshot-tests`), so a rule that stopped matching what it should fails
before it judges the code. The scan parses without building, so it takes seconds and can run on
every pull request next to the gate.

Findings show up as annotations on the pull request; a failing scan also lists every finding as
`file:line` in the log, since GitHub shows only the first few annotations of a step. An
error-severity finding fails the job. With `shared-rules` set, the shared rules are scanned even when
the repository's own scan finds something, and the job fails if either scan does. ast-grep is pinned
and its download checked against a SHA256 kept in the action, since its releases publish none; pass
`sha256` with another `version`.

The rules of [RFC-0018](https://github.com/storytold/craft-contrib/blob/main/rfcs/0018-cli-conventions.md)
(Craft CLI conventions) are kept here, so an app does not copy them. `shared-rules` names the sets to
apply, separated by spaces; each set's own rule tests run before the scan, and the scan uses the same
paths as the app's own config:

| Set | Rules |
|---|---|
| `rfc-0018` | `args-os` (no `std::env::args()`, rule 1.5), `clap-error-message` and `clap-error-message-variable` (no string passed to clap's `Command::error`, rule 2.2) |
| `rfc-0018-string-error` | `string-error` (no `Result<_, String>`, rule 2.2). It is a separate set because most apps return `Result<_, String>` somewhere today: an app turns it on once it has none left |

An app with no rules of its own passes `config: ""`:

```yaml
jobs:
  ast-grep:
    uses: storytold/craft-common-actions/.github/workflows/ast-grep.yml@main
    with:
      config: ""
      shared-rules: rfc-0018
      paths: apps/photocraft-cli
```

With a `config` as well, both run. Existing callers that pass only `config` and `paths` are unchanged. A
rule that is only specific to one app stays in that app's `sgconfig.yml`.

#### Caller Example:
```yaml
jobs:
  ast-grep:
    uses: storytold/craft-common-actions/.github/workflows/ast-grep.yml@main
```

With the config and rules elsewhere, scanning only some paths:

```yaml
jobs:
  ast-grep:
    uses: storytold/craft-common-actions/.github/workflows/ast-grep.yml@main
    with:
      config: lint/sgconfig.yml
      paths: apps crates
```

### 8. `changed-paths.yml`

Whether a run's changes touch any of `paths` (bash globs, one per line; `*` also matches `/`), or
its pull request carries `label`. Its `matched` output (`'true'`/`'false'`) lets an app run an
expensive job, such as a Windows gate leg, only when it can matter. Pull requests compare GitHub's
merge commit with its first parent, so only the pull request's own changes count; pushes compare
`before` with the pushed commit; any other event, a new branch, or a `before` that can't be fetched
matches. The checkout is two commits deep, a blobless partial clone that checks out only `.github`
and the root-level files.

To let adding the label start the job, list `labeled` in the caller's `pull_request` types and keep
that workflow's concurrency group separate from the main gate's, so a label never cancels it.

#### Caller Example:
```yaml
jobs:
  windows-scope:
    uses: storytold/craft-common-actions/.github/workflows/changed-paths.yml@main
    with:
      label: full-ci
      paths: |
        crates/wincolor/*
        crates/ui-egui/*
  gate-windows:
    needs: windows-scope
    if: needs.windows-scope.outputs.matched == 'true'
    uses: storytold/craft-common-actions/.github/workflows/gate.yml@main
    with:
      os: '["windows-latest"]'
      windows-command: cargo test -p my-windows-crate
```

### 9. `git-sources.yml`

Fails unless the app builds only from what its `Cargo.lock` names, and every git dependency in it
comes from `github.com/storytold`: `Cargo.lock` exists and is up to date with the manifests
(`cargo metadata --locked`), and neither `.cargo/config.toml` nor the legacy `.cargo/config`
replaces, patches or overrides a source (none of that shows up in `Cargo.lock`). It reports every
problem it finds. This replaces the "Git dependencies come from storytold" job apps carried in
their own `ci.yml`, `nix.yml` or `release.yml`; `working-directory` points it at a workspace that
isn't the repository root.

#### Caller Example:
```yaml
jobs:
  git-sources:
    uses: storytold/craft-common-actions/.github/workflows/git-sources.yml@main
  release:
    needs: git-sources
    uses: storytold/craft-common-actions/.github/workflows/release.yml@main
```

### 10. `house-rules.yml`

Fails unless `AGENTS.md` carries the shared agent rules from
[storytold/craft-contrib](https://github.com/storytold/craft-contrib) unchanged: one `craft-agents`
block holding `standards/app-agents.md` (RFC-0072). The block names the commit it was copied from and
the SHA-256 of the bytes inside it. The check loads `standards/app-agents.md` at that commit, requires
the commit to be on `main`, and compares the normalized bytes. An edited block, or a commit that is not
on `main`, fails. An intact older commit warns only when the normalized file changed on `main`. A
source that cannot be read fails as "could not check". The RFC-0006 `craft-house-rules` blocks are
retired: a file that still carries them fails and is moved with
`python3 actions/house-rules/house_rules.py write-agents --directory <app> --source <craft-contrib>`.
`rust` only applied to the retired blocks; it is still accepted, so callers need no change.

When the repository has a root `ACCESSIBILITY.md`, the same workflow also checks its `craft-accessibility`
block (RFC-0086): the shared `standards/app-accessibility.md` between `<!-- craft-accessibility:start source=... sha256=... -->`
and `<!-- craft-accessibility:end -->`, with the same digest, commit-on-`main` and older-revision rules. The text after the
end marker is the repository's own section and is not checked. Without the file the step passes. Write the block with
`python3 actions/house-rules/accessibility_block.py write --directory <app> --source <craft-contrib>`.

The caller is only the workflow call. The reusable workflow checks the app out and checks
craft-contrib out at `main` with full history.

#### Caller Example:
```yaml
jobs:
  house-rules:
    uses: storytold/craft-common-actions/.github/workflows/house-rules.yml@main
    with:
      rust: true
```

### 11. `docker-build.yml`

Builds one image per entry in `platforms`, pushes every platform by digest to each repository in
`images`, then joins those digests into a single multi-arch manifest per repository. It logs in only
where an image needs it: `ghcr.io` through the workflow token, `docker.io` when Docker Hub images
are listed (using `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN`), and `dhi.io` when `dhi-login: true`
and the Docker Hub secrets are provided.

Both craft web images publish this way. `font-preview-service` fetches its font sources into the
build context first, so it passes a `pre-build-command`; `artcraft-services` builds one platform on a
larger runner, passes `build-args` and a GHA layer cache, and sets `free-disk: true` because the Rust
release build needs the space.

#### Caller Example:
```yaml
name: Docker publish

on:
  push:
    branches: [main]
    tags: ["v*"]
  workflow_dispatch:

permissions:
  contents: read
  packages: write

concurrency:
  group: docker-publish-${{ github.ref }}
  cancel-in-progress: true

jobs:
  publish:
    uses: storytold/craft-common-actions/.github/workflows/docker-build.yml@main
    with:
      images: |
        ghcr.io/storytold/artcraft-services
        docker.io/storytold/artcraft-services
      platforms: '[{"platform":"linux/amd64","runner":"github-ubuntu-64core"}]'
      dockerfile: build/service_cpu.Dockerfile
      build-args: |
        GIT_SHA=${{ github.sha }}
      free-disk: true
      cache-from: type=gha
      cache-to: type=gha,mode=max
    secrets: inherit
```

The caller owns triggers, concurrency and `packages: write`; a called workflow cannot raise its
owner's permissions. Tags default to the branch name, the semver tag and `latest` on the default
branch, and the `tags` input replaces those metadata-action rules. `timeout-minutes` (default 60)
bounds each platform build; the manifest merge has its own 15-minute limit.

### 12. App-side jobs as shared workflows

Jobs that an app used to write out in its own workflows. Each file's header comment has a caller
example; the caller keeps its triggers, concurrency and the `if` that decides when the job runs.

- `pr-lint.yml`: gate.yml's lint leg (`lint-command`) alone on one open pull request, from a
  `workflow_dispatch` with the pull request's number. It lints the head merged with the newest base
  and reports the result as a commit status (`status-context`, default `lint`) on the head. The
  base commit is picked once, at the start of the run, and every job checks the same merge.
  When the pull request changes code that compiles for Windows and never for Linux, such as an item
  under `#[cfg(windows)]`, a `check (windows)` job beside the lint runs `cargo check --all-targets` for
  `x86_64-pc-windows-msvc` on the crates with the change, and the commit status fails if it fails or
  does not run. It runs on a Linux runner. It is an additional check and no replacement for a full
  Windows build: it compiles one set of features, and it leaves out build scripts, proc macros and
  workspaces below the top one. `system-checks` names the systems (default `windows`): `windows macos` also
  checks macOS-only code, on a macOS runner, and an empty value turns the checks off. The Windows
  check uses `actions/windows-cross-build` and so accepts the license of the Microsoft files.
- `nightly-check.yml`: an app's Nightly packaging suites without a feed run: its Python suite,
  `bash -n` and shellcheck of its nightly shell scripts, and its PowerShell suites on Windows.
- `nightly-macos.yml`: builds the unsigned macOS Nightly (`packaging/macos/nightly.sh`) for
  aarch64 and x86_64 on Apple silicon runners, checks each zip with
  `packaging/macos/nightly-verify.sh --expect unsigned` on a Mac of its own architecture and keeps it
  for seven days (`<app-name>-nightly-macos-<arch>-unsigned`). `nightly.sh --arch x86_64` runs under
  Rosetta. Two more artifacts stay for seven days: the x86_64 zip before its check
  (`<app-name>-nightly-macos-x86_64-unchecked-<attempt>`), and, when cargo wrote one, its report of
  the time each crate took (`<app-name>-nightly-macos-<arch>-timings-<attempt>`). With
  `build-stages: true` (default `false`), a job for each architecture first runs
  `nightly.sh --stage libraries` and hands its target folder over as the artifact
  `<app-name>-nightly-macos-<arch>-libraries`. The artifact stays for one day.
  Each build job restores the artifact by ID from its matching libraries job, then runs
  `nightly.sh --stage link-package`. If the libraries job fails, its build job fails too. The build
  job also fails if its architecture, toolchain, app commit or craft-fonts commit is not that of the
  libraries job, for example because `craft-fonts-ref` names a branch that moved. Rerun all jobs then.
  The app's script must take both stages. `timeout-minutes` (180) applies to each of these jobs.
- `cache-prune.yml`: `actions/cache-prune` after each main CI attempt; with `refill-workflow`, it
  also starts that workflow on main when main has lost its cache entry (`refill-key-pattern`).
- `cold-cache-clear.yml`: beside a nightly cold gate.yml run, deletes the old rolling crates entry
  as the build starts saving its new one (`actions/cache-prune` `clear-rolling-on-save`).
- `release-rpm-smoke.yml`: installs a release run's Linux RPMs on Fedora, Rocky Linux and openSUSE
  (x86_64 and aarch64) under Xvfb and runs the caller's `check-script` in each container.

## Download a nightly web build

Apps with a working web packager can opt in by setting `web-packages: true` on
the unsigned caller and adding `web` to `package_formats` in the protected
Linux OpenPGP signer policy. Existing callers do not build or require web ZIPs.
Set the caller’s `trunk-version` to the same version as its stable web workflow.
Verify that the extracted site launches before enabling the format. The producer
checks the archive paths and entry point, then includes any missing licence
notices from the pinned craft-fonts checkout. Once enabled, the web ZIP is
required for publication alongside the native assets.
If web packaging fails, repair it and rerun the entire unsigned workflow so
all required artifacts and attestations come from the same attempt.

The app’s GitHub prerelease then includes `<app>-<nightly-version>-web-wasm32.zip`.
Extract the ZIP and serve the directory containing `index.html` over HTTP.
The release includes the ZIP’s detached `.asc` signature and its digest in
`SHA256SUMS.txt`. Each app supplies `packaging/web/package.sh`, the same
packager used for stable web releases.

## Composite Actions

Individual actions are also available for composing custom pipelines:

- `actions/checkout-craft-fonts`: Checks out `storytold/craft-fonts` at a designated ref.
- `actions/checkout-craft-i18n`: Checks out `storytold/craft-i18n` at the caller's `craft-i18n.rev`, if any, and sets `CRAFT_I18N_DIR` and `CRAFT_I18N_REQUIRED=1`.
- `actions/resolve-version`: Slices version from `packaging/env.sh` and validates format.
- `actions/freebsd-host-build`: Prepares an Ubuntu runner to build a Rust workspace for FreeBSD without a VM: installs clang and lld, makes a sysroot in `/var/tmp/craft-freebsd`, installs or updates the channel `rust-toolchain.toml` names (else `stable`) with the target, and sets `CARGO_BUILD_TARGET` and the linker, C compiler and pkg-config variables for later steps. `base.txz` is checked against the release's `MANIFEST`, the package catalog against the signing key `base.txz` ships, and each package against the catalog. Inputs: `arch` (`x86_64` or `aarch64`), `release` (for example `15.1`) and `packages`, all required, and `test-args`, which the outputs `archive-args`, `run-args` and `doc-args` split between `cargo nextest archive`, `cargo nextest run` and `cargo test --doc` as JSON arrays (`doc-args` is `null` when the arguments select targets or a test).
- `actions/windows-cross-build`: Prepares an x86-64 Ubuntu runner to compile Rust programs, tests and C or C++ code for `x86_64-pc-windows-msvc`, and to run Clippy for that target. It installs clang, lld, llvm and nasm, puts the pinned Windows SDK and C runtime in `/var/tmp/craft-windows` (on a GitHub-hosted runner) with `xwin`, and sets the `x86_64-pc-windows-msvc` variables for the linker, the C and C++ compiler, their flags and the archiver, and `LIB`, for later steps. The action runs `rust-channel/install.sh` to install or update the channel named in `rust-toolchain.toml` or the legacy `rust-toolchain` file. If the checkout has neither file, the action uses `stable`. A file that names a path or a custom toolchain causes an error. It then adds the target and Clippy to the toolchain that `rustc` resolves to in the checkout. `xwin` and Microsoft's package manifest are checked against pinned SHA-256 checksums, and each SDK and runtime package against that manifest. Using the action accepts the [license](https://go.microsoft.com/fwlink/?LinkId=2086102) of the Microsoft files. Pushes to the default branch, scheduled runs, and runs started by hand on the default branch save the SDK in the Actions cache (about 70 MB). Other runs only restore it. While the cache has no entry, each job downloads the SDK. In a run that saves the SDK, let one job run the action before jobs that run in parallel. On a self-hosted runner the SDK goes in `$RUNNER_TEMP/craft-windows`, so jobs on runners that share a machine do not use the same files. That path can contain only letters, digits and `/._@+-`, and only runners with the same path share a cache entry. The path is part of the compiler flags: a job that continues another job's build compiles the C and C++ code again if the path is different. The debug C runtime (`/MDd`) is not installed. The action has no inputs. Check out the repository at the workspace root before running the action. The action reads the toolchain from that root. Pass `--target` to Cargo. A Windows job then runs the archive with `cargo nextest run --archive-file`, and needs the checkout for `--workspace-remap`. Paths that `env!` stores in a test at compile time are those of the Linux runner. Doc tests cannot go in the archive.

  ```yaml
  - uses: storytold/craft-common-actions/actions/windows-cross-build@main
  - run: cargo clippy --locked --target x86_64-pc-windows-msvc --all-targets -- -D warnings
  - run: cargo nextest archive --locked --target x86_64-pc-windows-msvc --archive-file tests.tar.zst
  ```
- `actions/freebsd-package`: Builds a `pkg(8)` package beside each FreeBSD 15.1 release tarball inside the FreeBSD guest (see `freebsd.yml`). Inputs: `arch` (`x86_64` or `aarch64`, required); `package-check` (default `false`; `true` lets a CI check accept a validated tarball whose name has no version, without building a package); `nightly-app`, `nightly-version` and `nightly-date` (empty by default; with `nightly-app` set it first builds the isolated nightly command and profile, and the package and tarball are copied to `.craft-nightly/output/`); `nightly-compile` (default `false`; `true` only compiles the nightly program on this Linux runner, after `actions/freebsd-host-build`, and writes it to `.craft-nightly/output/`, with a tar archive of its font folder, font licenses and their SHA-256 list when the app has one); `nightly-program` (empty by default; a folder outside the checkout with the files that `nightly-compile` wrote in another job for the same version and architecture, which the guest packages instead of compiling one).
- `actions/install-wix`: Installs WiX toolset and UI/Util extensions.
- `actions/install-nfpm`: Installs `nfpm` with strict SHA256 checksum verification.
- `actions/install-linux-deps`: Installs Linux system build libraries, nfpm, and Xvfb with the X11 libraries an app loads when it opens a window, so that a packaging script can start the packaged app. The script starts `Xvfb` and sets `DISPLAY` itself. The action does not install `xauth`, which `xvfb-run` needs. Tested by `test-install-linux-deps.yml`.
- `actions/system-code`: Names the systems whose own code a change touches, for `pr-lint.yml`. It compares `HEAD` with `base` and looks for changed lines that compile for a system in `systems` (`windows`, `macos`) and never for x86-64 Linux: items, statements, blocks and files under such a `cfg`, and the dependency tables of such a `[target.'cfg(...)']`. A place where only comments or spaces change does not count. The output `matrix` lists those systems, each with its `runner` and its `command`: the `cargo check` of the crates that have the change, with the features that the conditions of the changed code name. Windows-only code in a build script or a proc macro is left out, because the Windows check runs on Linux. Changes in a workspace below the top one, in an included file whose name does not end in `.rs`, and of the targets or features in a manifest are not found. The command is one run with all of those features, so code that needs one of them to be off is not compiled. Needs Python 3.11 or newer.
- `actions/install-apt-packages`: Installs the given Ubuntu packages and keeps the downloaded `.deb` files in the Actions cache, so later runs skip the package download. Every run still updates the package indexes. By default only pushes to the default branch save the cache, and PRs restore it. `cache: false` (default `true`) neither restores nor saves the Actions cache. The other actions and workflows here install Ubuntu packages through this action or its `install.sh`, which takes the package names as arguments. `install-riscv64-cross` uses its own script. FreeBSD VM jobs are also an exception because `step-security/freebsd-vm` installs QEMU itself. Jobs with a short timeout set shorter limits in the step's `env`. `APT_NETWORK_TIMEOUT` defaults to 300 seconds for each index update attempt and the first two package download attempts. `APT_NETWORK_LAST_TIMEOUT` defaults to 600 seconds for the third package download attempt. Before the first attempt, the script waits once for cloud-init to finish, for at most `APT_NETWORK_TIMEOUT` seconds. Both values must be positive decimal integers without leading zeros. For an app's CI:

  ```yaml
  - uses: storytold/craft-common-actions/actions/install-apt-packages@main
    with:
      packages: pkg-config libxkbcommon-dev libwayland-dev mesa-vulkan-drivers
  ```
- `actions/configure-apt-mirrors`: Points the runner's Ubuntu archive sources at a mirror list that reaches beyond ubuntu.com, with the mirrors that answer first: the image's own mirrors (azure.archive, archive and security.ubuntu.com, or ports.ubuntu.com on arm), then `mirrors.edge.kernel.org` and `mirrors.dotsrc.org` (amd64) or `mirrors.dotsrc.org` and `ftp.tu-chemnitz.de` (arm). A mirror goes behind the other answering mirrors for the rest of the job if it runs out of time (10 seconds) before sending 3 MiB of the release's universe package index. A missing index file leaves it in place. `install-apt-packages` runs it before every download attempt, with `--lead-was-slow` after an attempt that ran out of time, which moves the first mirror the same way. Run it before a plain `apt-get update`. A job whose Harden-Runner policy blocks egress must allow those hosts on port 443.
- `actions/install-riscv64-cross`: Installs Ubuntu ports RISC-V multiarch and cross-compilers. amd64 and riscv64 come from one pair of mirrors serving the same snapshot: Ubuntu's own (archive, security and ports.ubuntu.com), then `mirrors.dotsrc.org` for both, then `mirrors.edge.kernel.org` with `ftp.tu-chemnitz.de` (ports); the image's own Ubuntu sources are disabled in that job. Each Multi-Arch: same package installed on the runner is pinned to the newest version both architectures have when an upload has reached only one of them, which can move an installed package back a version. It makes up to three attempts using the timeout settings documented under `actions/install-apt-packages`. Each attempt updates the indexes and downloads the packages if the update succeeds. After a failed attempt, the other pairs come first. A job whose Harden-Runner policy blocks egress must allow those hosts on port 443.
- `actions/install-trunk`: Installs Trunk for WebAssembly builds.
- `actions/install-wasm-bindgen`: Builds the wasm-bindgen release named in the app's `Cargo.lock` with patched copies of walrus 0.27.3 and id-arena 2.3.0 that use less memory, and puts it on `PATH`, where Trunk prefers it to its own download. It takes one to two minutes. The output is the same as the released binary's, apart from the walrus version in the `producers` section. VectorCraft's 403 MB wasm needs 8 GB with it and 21 GB with the released binary. When the build fails, or the release does not use walrus 0.27, it warns and Trunk downloads the released binary. `release.yml`'s `web` job and the nightly web build run it.
- `actions/add-swap`: For a Linux job that needs more memory than the runner has. Adds a swap file of up to 16 GiB, leaving 20 GiB free on `/`, and turns on zswap with a pool of up to 40% of RAM, so that swapped memory stays compressed in RAM. It warns and adds the plain swap file where the kernel has no zswap. Use it once per job, on a runner that is discarded after the job: it does not remove the swap file or restore the zswap settings. `release.yml`'s `web` and `web-optimize` jobs run it, and so does `gate.yml`'s Linux `build` job with `add-swap: true`.
- `actions/defer-wasm-opt`: Moves a Trunk build's `wasm-opt` from `release.yml`'s `web` job to its `web-optimize` job. `mode: prepare` exports `DEFER_WASM_OPT_BUILD`, a command that runs the packaging command with a `wasm-opt` stand-in on `PATH` and runs it again with Trunk's own `wasm-opt` when deferral cannot be used; `finish` hands `dist/` over for upload; `replay` runs the recorded calls with the Binaryen release Trunk would have downloaded (checked against its published SHA-256) and updates the integrity values; `check-names` checks the packaged file names.
- `actions/draft-release`: Collects artifacts, signs the Linux packages when given `signing-key`, calculates (and signs) SHA256 checksums unless `checksums: "false"`, and publishes/updates draft GitHub release. Set `retain: "true"` and `checksums: "false"` when a platform workflow adds assets to a shared draft whose `SHA256SUMS.txt(.asc)` is owned by another workflow. With `checksums: "true"` the action refuses staged `SHA256SUMS.txt` or `SHA256SUMS.txt.asc` files and symlinks, since it generates both. `allow-published: "true"` requires `retain: "true"`, so updating a published release never deletes its assets. The action stops before it creates or changes a release when the lookup of the release or of its tag fails, and when the tag already exists on another commit than the release's. When adding assets to a published release, it skips the tag lookup if `tag-commit` is unset or matches the run's commit.
- `actions/import-signing-key`: Imports an ASCII-armored OpenPGP signing key into a private `GNUPGHOME` and exports `GNUPGHOME`, `SIGNING_FPR` and `SIGNING_PUBKEY`; an empty key does nothing.
- `actions/import-macos-certificate`: Imports a Developer ID Application certificate into a private temporary keychain and exports `MACOS_SIGN_IDENTITY` and `MACOS_KEYCHAIN` (see "macOS code signing").
- `actions/packaging-lint`: Steps for packaging linter.
- `actions/msi-lint`: Fails when a built MSI has a script custom action (JScript, VBScript), or a custom action whose program or arguments name a script host (PowerShell, `cmd`, `wscript`, `cscript`, `mshta`, `rundll32`, `regsvr32`), looking in its `Target`, the property, file name or binary its program comes from (a binary by its name and by the version resource of its stream), every property value (a `[#File]` reference counts as the file's name), and the registry, file and folder searches whose result an action or property uses (a prerequisite check that only reads PowerShell's key passes); a script file (`.bat`, `.cmd`, `.vbs`, `.js`, `.ps1`, ...) or `%ComSpec%` counts too. Reads the MSI's tables and binary streams; nothing in it runs. `msi-glob` defaults to `dist/release/*.msi`; none matching is a warning. Tested by `test-msi-lint.yml`.
- `actions/windows-install-policy`: Builds and checks metadata-only Windows installer fixtures, or checks an existing MSI against the caller's installation policy (see "Windows installation policy").
- `actions/setup-windows-signing`: Exports the shared Authenticode signing script (`CRAFT_SIGN_SCRIPT`) for the app's packaging step (see "Windows code signing").
- `actions/ast-grep`: Installs a pinned ast-grep, runs the caller's rule tests and scans with its `sgconfig.yml` and the shared RFC-0018 rule sets it names in `shared-rules` (see `ast-grep.yml`).
- `actions/cli-package-check`: Reads the file list of a Linux or FreeBSD package (a tar archive, a `.pkg`, a `.deb` or an `.rpm`) and fails unless it installs the bash, zsh and fish completions and a man page for the CLI and for each subcommand, as RFC-0018 rules 1.9 and 2.7 ask. `subcommands` lists the subcommands; `binary` is a built CLI whose `--help` "Commands:" block is added to them. It reads the list only, so it runs after the app's package step on any runner with `tar` and `python3`; a `.deb` also needs `dpkg-deb` and an `.rpm` needs `rpm` on the runner:

  ```yaml
  - uses: storytold/craft-common-actions/actions/cli-package-check@main
    with:
      package: dist/photocraft-0.24.0-linux-x86_64.tar.gz
      cli: photocraft-cli
      subcommands: convert info run batch droplet commands mcp serve
  ```
- `actions/export-app-build-env`: Sets the app's own `<PREFIX>_VERSION`, `<PREFIX>_BUILD_DATE` and `<PREFIX>_BUILD_SHA` for the steps after it, with the prefix its `packaging/env.sh` reads (or `env-prefix`); its `names` output lists them for a VM's `envs`.
- `actions/release-codegen-units`: Checks `release.yml`'s `codegen-units` input and, when it is set, exports `CARGO_PROFILE_RELEASE_CODEGEN_UNITS` for the rest of the job; an empty value exports nothing. A value that is not a whole number from 1 to 4294967295 fails the step. Run it before the Rust cache step, since rust-cache keys on `CARGO_*` variables.
- `actions/check-git-sources`: The check `git-sources.yml` runs, for a job that has already checked out the app. When `cargo` is rustup's, the check first installs or updates `RUSTUP_TOOLCHAIN`, else the channel `rust-toolchain.toml` names, else rustup's default, else `stable`; if that fails or takes more than two minutes, it prints a warning. `cargo metadata --locked` then runs with the first of that toolchain, rustup's default and `stable` that is installed. The check fails when none is, when `actions/rust-channel` does not accept the toolchain file, or when cargo takes longer than `metadata-seconds` (default `300`). cargo runs in an empty folder outside the checkout, so no setting of the checkout's Cargo config applies to it, `[registries]` included. The check reads the config files from the workspace up to the top of the checkout, and fails on one that replaces, patches or overrides a source or includes another file. It also fails when `working-directory` is outside the checkout, also through a link, and when `cargo`, `rustup` or `rustc` would run from the checkout. `allowed-prefix` changes where git dependencies may come from (default `git+https://github.com/storytold/`).
- `actions/check-repin-holds/check_repin_holds.py`: Fails when the app's root `Cargo.lock` pins a craft-libs revision that is on hold for the app. `actions/gate-run` runs it before every gate command on Linux, so no app calls it. A craft-libs change that apps must prepare for adds a hold to `repin-holds.toml` in the root of craft-libs, in the same pull request, so every revision with the change has the hold and an older one does not:

  ```toml
  [[hold]]
  id = "artcraft-theme-id"
  pr = 9481
  apps = ["photocraft", "vectorcraft"]
  reason = "What changes, and what the app must do first."
  ```

  The app lifts it in its root `Cargo.toml`, in the pull request that moves the pin and makes the app ready, by naming the test that shows it:

  ```toml
  [workspace.metadata.craft-libs.lifted-holds]
  artcraft-theme-id = "a_saved_medium_grey_stays_grey"
  ```

  The check fails when that test is not in the app's Rust files, is ignored, is inside a function or a macro instead of directly in a module, or is under a `#[cfg]` that is not known to hold in a test build on Linux (a `#[cfg_attr]` that adds `test` counts under the same rule): `test`, `unix` and `not(target_arch = "wasm32")` hold, `windows` does not, and a `feature` or a value that is not a plain string is not known. It passes over a file that leads outside the checkout, is larger than 16 MiB or is not UTF-8. It reads each file on its own, so it does not see a `#[cfg]` on the `mod` line in another file. So it shows that the test is there, not that it ran: the review of the app's pull request must ask for the line of the Linux gate's log in which the test passed, and the review of a hold must check the names of its apps. On a runner whose Python is older than 3.11 the check only warns, so a gate there does not enforce a hold. It also fails when it cannot read the revision or its hold file, or when the root `Cargo.lock` or `Cargo.toml` leads outside the checkout, is larger than 16 MiB or is not valid. An app with no craft-libs in `Cargo.lock` makes no request, any other one or two per gate command. Locally: `GITHUB_TOKEN=$(gh auth token) python3 actions/check-repin-holds/check_repin_holds.py --directory <app> --app photocraft`.
- `actions/check-pins`: Fails when a git dependency commit the checkout pins is not merged into that dependency's integration branch. It reads every tracked `Cargo.lock` (`source = "git+...#<sha>"` in `[[package]]` and `[[patch.unused]]`), every dependency with a `git` URL in a tracked `Cargo.toml` (`[dependencies]`, `[dev-dependencies]`, `[build-dependencies]`, their `[target.<cfg>.*]` forms, `[workspace.dependencies]`, `[patch.<source>]` and `[replace]`), and the Rust string constants `extra-rev-files` names, one `path:CONSTANT=owner/repo` per line (a constant typed `&str` or `&'static str`, `str` also written as a `core::primitive` or `std::primitive` path, the type or `str` also in parentheses, its literal plain (with escapes decoded) or raw; the literal may be on a later line than the declaration; declarations in comments and string literals, declarations with no value, declarations in a `macro_rules!` rule's matcher or with a metavariable (`$rev`) as the value in its template and constants of other types are skipped). Every pin must be a full commit hash (40 lowercase hexadecimal digits): a `rev` or constant that is a branch, a tag, an abbreviated hash or any other text, a `git` dependency with no `rev` (one with a `branch`, a `tag` or neither), and a `Cargo.lock` source whose commit is not a full hash each fail the step and are not looked up on GitHub, even when `Cargo.lock` records a full commit for that dependency; the other pins are still checked. For each repository and commit it reads the branch's tip and asks GitHub's compare API for `<tip>...<commit>`, and the commit passes when the status is `identical` or `behind`. `integration-branches` (`owner/repo=branch` items, comma- or newline-separated) names the branch; the default is `storytold/egui=next,storytold/winit=craft/0.30.13,storytold/harfbuzz=rust-subset-15.0.0`, and any other repository uses its default branch. A failing commit is reported as `<file>: <owner>/<repo>@<sha10> is not on <branch>`, followed by `(head of open <repo>#<n>: merge it first, then pin its merge commit)` when it is the head of an open pull request into that branch, or `(head of open <repo>#<n>, which targets <base>, not <branch>)` when no such pull request is found and one into another branch is. Every pin is compared before any pull request is looked up. The step also fails on a pin whose URL is not a GitHub https or ssh URL, a named constant that is not in its file, a file it reads that is larger than 16 MiB or leads outside the checkout (a symbolic link, say), an `integration-branches` value that names two branches for one repository, a named branch the repository does not have, a GitHub request that fails three times (sleeping at most 15 seconds in all between attempts), and a request GitHub rate-limits for longer than that sleep. After a rate limit, a branch or compare request to the same GitHub API sleeps until the limit resets when that fits in the request's 15 seconds and fails without being sent otherwise, and a pull request lookup is skipped until the limit resets. `github-token` defaults to `github.token` and is sent only to `https://api.github.com` (a redirect to another origin is not followed); a token with a space, a line break or a character outside printable ASCII fails the step when there are pins to check. A checkout with pins needs `GITHUB_API_URL` to be `https://api.github.com`, so the step fails on GitHub Enterprise Server. `directory` (default `.`) is the checkout to read, inside the workspace, the `path` given to `actions/checkout` when there is one; failures in a checkout other than the workspace are reported as error annotations without a file. It needs a full checkout (a tracked `Cargo.toml` or `Cargo.lock` missing from a sparse checkout fails the step) and a `python3` of 3.11 or newer (Ubuntu 24.04 has 3.12; Ubuntu 22.04 has 3.10).

  ```yaml
  jobs:
    pins:
      runs-on: ubuntu-latest
      steps:
        - uses: actions/checkout@v4
          with:
            persist-credentials: false
        - uses: storytold/craft-common-actions/actions/check-pins@main
          with:
            extra-rev-files: |
              crates/craft/src/egui_fork.rs:REV=storytold/egui
              crates/craft/src/egui_fork.rs:WINIT_REV=storytold/winit
  ```
- `actions/rust-cache`: The gate's rust-cache dependency cache, with the key formula in one place. It hashes the canonical root `[profile]` table, then rust-cache keys on the lockfile, member manifests, toolchain, environment, OS and architecture (see "Gate cache reuse"). `save-if` defaults to `false`, so it restores without writing, and only an accepted `true` writes: an empty, whitespace-only or unrecognized value (for example the text of an expression rather than its value) restores only; `job` selects the entry to use, which is the calling job unless an app's own job names the gate's (`job: gate`); `align-environment` keeps the `CARGO_HOME` a toolchain action exports out of the key, and refuses a cargo home other than `~/.cargo`. A self-hosted runner whose `CARGO_HOME` is a crate cache of its own (the cluster runners' node cache) names that directory in `CRAFT_RUNNER_CARGO_HOME`; when the job's `CARGO_HOME` is that directory, with or without `align-environment`, rust-cache gets a job-private directory instead, so it never restores into, prunes or saves the runner's cache, and the entry holds only the target directory. Those fixed-key entries are keyed apart from GitHub-hosted legs' entries. On Linux the rolling entry (`cache-workspace-crates`) is shared across runner kinds, so a `main` run on the cluster saves the entry pull requests on GitHub-hosted runners restore: rust-cache reaches the checkout and its cargo home through links in `/tmp/craft-rust-cache/<owner>/<repo>`, the same paths on both kinds, and the job builds with `CARGO_HOME=/tmp/craft-rust-cache/<owner>/<repo>/cargo` for the rest of the job, a link to its real cargo home (`~/.cargo` hosted, the runner's crate cache on the cluster), because Cargo keeps a restored dependency fresh only when its source path is spelled the same. Cargo resolves a relative path in that cargo home's `config.toml` from the parent of `CARGO_HOME`, so in such a job it resolves from `/tmp/craft-rust-cache/<owner>/<repo>`, not from the real cargo home's parent; write absolute paths there. A job whose link in that directory is taken by another job on the same machine, whose `CARGO_TARGET_DIR` is outside the checkout, or whose checkout is not five levels below `/` (the archive stores paths relative to it), keeps its own paths. A `CARGO_HOME` the job sets itself is still refused with `align-environment`. A `CARGO_TARGET_DIR` outside the checkout (such as a short `D:\t` on Windows) is passed to rust-cache as a relative path, so it still restores and saves. A failed job saves nothing unless `cache-on-failure: true`: a job that fails before its test build would otherwise leave a half-filled entry that rust-cache never replaces. `cache-workspace-crates: "true"` uses a rolling entry that also keeps the workspace crates' compiled libraries and unit-test executables: it restores the newest entry under the job's prefix and, where `save-if` allows, saves an entry of the run's own, named after the entry it restored (`<job>-crates-<os>-<arch>-<parent run id>-0`, so a second child of one entry is refused), since rust-cache never replaces an existing key; a saving leg also gets `CRAFT_CACHE_UNITS` for `actions/cache-trim`; `restore: "false"` skips the restore. With `save-mode: approved`, rust-cache's post step saves only when a later step of the job has written `CRAFT_CACHE_SAVE_APPROVED=true` to `GITHUB_ENV`; the key and paths are still the ones this call computed. Pair it with `actions/restore-mtimes`. Use it instead of calling `rust-cache` directly, so a job cannot drift from the gate's key:

  ```yaml
  - uses: storytold/craft-common-actions/actions/rust-cache@main
    with:
      cache-version: v2 # Match the gate call; bump both together.
      job: gate
      align-environment: true
  ```
- `actions/cache-trim`: For a leg that saves the dependency cache (gate.yml runs it). Trims the target directory's build units (`<profile>/build/<package>/<hash>/`, Cargo's unit layout) using the build's record in `CRAFT_CACHE_UNITS`, before rust-cache's post step saves. `actions/rust-cache` sets `CRAFT_CACHE_UNITS` in a leg that saves; the build appends Cargo's JSON messages to it: run cargo with `--message-format json-render-diagnostics` (nextest: `--cargo-message-format json-render-diagnostics`), which keeps the diagnostics readable on stderr, and append the stdout lines that start with `{"reason":`. Record every cargo command of the leg, the one that builds a cargo-alias tool included. When an unrecorded unit was built in this job (a file newer than the start time actions/rust-cache writes beside the record), the trim keeps it and warns with the unit name. It still removes unrecorded units from earlier jobs, so an incomplete record does not save all restored units. An unrecorded command that used one of those restored units will rebuild it on the next run. Without a record it changes nothing. `max-size` caps the gigabytes the kept units hold on disk: over it, recorded executables in unit directories are removed, largest first, integration tests, benchmarks and examples before unit-test harnesses and binaries; an executable with another hard link (a copy in the profile directory) is not removed, and libraries and build scripts stay. `drop-executables` names packages (spaces or commas) whose recorded executables are removed before the cap applies, for packages nearly every change rebuilds; their libraries and build scripts stay. A `max-size` that is not a positive number fails the step with an error and trims nothing. A trim that fails warns and exits 1; gate.yml runs it with `continue-on-error`, since the failure leaves a usable cache.
- `actions/rust-channel`: Names the toolchain, targets and components a job installs: those of the checkout's `rust-toolchain.toml` (`channel`, `targets`, `components`) when it has one, merged with the caller's `targets` and `components`, else the caller's `toolchain` (default `stable`). As in rustup, the older `rust-toolchain` is read too, before `rust-toolchain.toml` in a folder that has both, and parent folders are searched when the working directory has neither. The file's `channel` must be `stable`, `beta`, `nightly` or a version, with an optional date and host, and its targets and components plain names; the action fails on any other value and on `path`. The caller's inputs are passed on as they are. Pass its outputs to the toolchain action (`toolchain`, `targets`, `components`) right after the checkout. rustup runs cargo with the file's channel, so a job that installs `stable` beside a file that names another release would make rustup fetch that release without the job's targets. Apps without the file get what they asked for. release.yml and windows-arm64.yml use it.
- `actions/cache-prune`: For a caller job with `permissions: actions: write`. Deletes a branch's cache entries that no run will restore again: all but the newest rolling `cache-workspace-crates` entry per job, OS and architecture; and of the other rust-cache entries, and of `<name>-<sha256>` entries for the names in `content-keys`, each older entry once nothing has used it since the newest of its family was created. A job's rolling entry also replaces its plain rust-cache entries for the same OS and architecture (the ones written before the job turned `cache-workspace-crates` on), each once nothing has used it since the newest rolling entry was created; a plain entry never replaces a rolling one. Other entries (apt packages, tool caches) stay. Families leave out the environment and lockfile hashes, so a toolchain or lockfile update replaces the old entry; two jobs sharing one key name with different toolchains or environments would count as one family. `watch: true` runs beside the run's jobs and prunes each time one of `saving-jobs` (regular expressions on the jobs API's names, matching the skipped job's name too) finishes, ending when none is queued or running, once the cache list shows an entry created after the last one started (at most three more 30-second polls), or after `watch-minutes`, with one more pass; `dry-run: true` only lists. A failed pass warns and the next one tries again; a failure that stops the script warns and exits 1, so run it with `continue-on-error: true`. `clear-rolling-on-save` (a regular expression naming the one job that saves the rolling entry) is for a cold build instead: when that job's `save-step` (default `Post Setup`) starts, it deletes the `rolling-family` entries (required) created before the run started, then exits 1 unless the step succeeds and the new entry is listed, waiting at most `watch-minutes` from that job's start. It deletes nothing and fails on a run whose `github.ref` is not `ref` or when `cache-save` is not `true`; `tolerated-steps` lists the saving job's steps whose failure does not stop the deletion; see the cold-build note under the dependency cache above. `replace-rolling` (`<cache-version>-rust-<cache job>`, as gate.yml's `cache replace` job passes it) deletes only that job's rolling entries created before the run started, for each OS and architecture whose family holds an entry created since, and nothing else; it fails on a run whose `github.ref` is not `ref`, and an HTTP 403 from the cache API warns and exits 1.
- `actions/prune-gate-archives`: For a caller job with `permissions: actions: write`. Lists or permanently deletes non-expired run artifacts matching `prefixes` (default `gate-archive-,gate-shard-,gate-build-`), reporting `deleted-count` and `freed-bytes`. `dry-run: true` (the default) lists; pass `dry-run: 'false'` explicitly to delete. Any other value fails before artifact access. For HTTP 401/403 the action reports a notice and stops without failing the caller.
  Run cleanup only after **all** downstream jobs and workflows that download these artifacts have finished, including separate workflows. After deletion, a partial rerun that needs those archives cannot reuse them; rerun the producer jobs together with their consumers, or rerun the full gate to recreate the archives. Use `dry-run: true` to confirm the target run and prefixes before enabling deletion.
- `actions/restore-mtimes`: For a `cache-workspace-crates` entry. `mode: record`, in the job that saves the entry, writes the commit it was built from, its checkout path, the commits of the craft-i18n and craft-fonts checkouts and the tracked files that are modified in the three checkouts to `.ci-cache-meta`, which the entry keeps. `mode: restore` gives old mtimes only to tracked paths present in the working tree and touches tracked files in the working tree that differ from the recorded commit or were modified when the entry was recorded. When a `.gitattributes` is among them, it touches every tracked file in that folder and its subfolders, because Git can check them out with other line endings while their blobs stay the same. With `modified-lists`, a directory that holds one folder with such a list (`modified`) for each other job that built a part of the entry, `mode: record` adds their paths. The directory may also hold a single `modified` file directly. A missing tracked path makes the nearest existing directory above it new, up to but excluding the checkout root. Paths behind a symbolic link or a Windows junction are left alone. The folders and tracked paths of the external checkouts get old mtimes only while they are at the recorded commits. Without a commit marker, when the commit cannot be fetched, when the commit, checkout or modified-files marker is damaged, or when the entry was built in another checkout path, it changes nothing and Cargo rebuilds every workspace crate. The same applies once to an entry without a list of modified files, which an earlier version saved. It runs on Linux, macOS and Windows and needs Python 3.7 or later.
- `actions/build-stage-handover`: Lets one job continue a Cargo build that another job of the same run began. It runs on Linux, macOS and Windows. Both jobs run `mode: prepare` from the workspace root after checkout and toolchain setup. It refuses a target or build folder reported by Cargo if it already holds a build. It records the inputs of the build: `target` (the Rust target triple, empty for the host), the output of `rustc -vV`, and the commit of each Git checkout in the workspace, except those inside the target folder or Cargo's build folder. It then gives the workspace files and folders one old file time. The first job can also continue a build from a cache entry: it restores the entry, sets the file times with `actions/restore-mtimes`, and runs `prepare` with `restored-build: true`, which accepts the existing build, leaves the file times as they are and records them. `mode: restore` sets the recorded times in the second job, so an output of the cache entry that the first job did not build again is still out of date there. Steps of the second job that write workspace files must run after `mode: restore`; otherwise it can give a changed file an old time, and Cargo does not compile it again. `mode: save` takes `name` and `path`. It uploads the folder and the recorded inputs for one day, preserves the folder's permissions and file times, and returns `artifact-id`. `mode: restore` takes that `artifact-id` and `path` after `prepare` in the second job. It fails if the ID is missing, the folder already exists, the artifact is gone, the two jobs recorded different inputs, or the second job still has recorded file times from `prepare` with `restored-build: true` or from an earlier restore. The artifact does not hold the registry and Git folders of the Cargo home: Cargo downloads what is missing there, or the second job restores it from a cache of its own. `actions/rust-cache` with `cache-workspace-crates` can change `CARGO_HOME` on Linux. For example, `CARGO_HOME` stays the same when the target folder is outside the checkout. If the first job uses it, the second job needs it too, with `restore: false` and without `save-if`. The runner needs Python 3 for prepare and restore, and zstd for save and restore. Rerun all jobs after a day, or if a Rust release appeared or a checked-out branch or tag moved after the first job. The action does not compare files that no commit holds, uncommitted changes to tracked files, the environment, or the paths of the checkout, Cargo home, and target folder. Both jobs need the same ones. If only the first job changes a tracked file, Cargo can reuse the output built from that change in the second job. Every local source file must be inside the workspace. The action leaves out any Cargo build folder (`build.build-dir`) outside `path`.
- `actions/gate-setup`: The setup a `gate.yml` job runs after its checkout: craft-fonts and craft-i18n, the caller's environment, Linux packages, the Rust toolchain and cargo tools, the dependency cache through `actions/rust-cache` (with `actions/restore-mtimes` for `cache-workspace-crates`), sccache, and the caller's setup command and its cache. It takes `gate.yml`'s inputs plus which parts a job needs; other workflows have no use for it.
- `actions/main-ci-turn`: The wait `gate.yml` and `main-ci-turn.yml` run before main CI (see "Main CI turn" under `gate.yml`). Run it in a job named `main CI turn` on a GitHub-hosted runner, followed by a step named `Start main CI` with `if: steps.<id>.outputs.run == 'true'`; other runs read both names. Outputs `run` (`false` when superseded), `decision` and `reason`.
- `actions/time-budget`: Warns when the job it runs in has used more than a share of its time limit, and fails the job instead with `fail: true` (see "Job time limits").
- `actions/gate-run`: Runs one of `gate.yml`'s commands with bash; with `timeout-minutes`, GNU `timeout` stops the command after that many minutes, and the log lists the processes still running a minute before. On Linux it first runs `actions/check-repin-holds/check_repin_holds.py`.
- `actions/select-platforms`: The legs a pull request needs, for `gate.yml`'s `select-os` (see `gate.yml`); an app job that runs its own platform legs can call it after a `fetch-depth: 2` checkout and read its `os`, `platform` and `reason` outputs. With `select-tests: true` it also selects the tests: `tests` (`all`, `some` or `none`), `filter` (a nextest filterset) and `skip` (the members whose tests do not run). A pull request runs the tests of the crates that own a changed file, of the crates that declare a read of it, and of every crate that depends on those by any dependency kind; the build setup, `paths`, a crate's own `Cargo.toml` or a non-documentation file outside the crates (`docs` adds documentation globs) runs every test, and documentation outside the crates alone runs none unless a crate declares a read of it. A documentation file inside a crate's directory, such as its README, selects that crate like any other file in it. The step's log lists the skipped crates and the reason. With `shard-members` (one line per test shard, as `gate.yml` takes it) it also writes `shards`, a JSON array of the shards that run. On a pull request it also writes the changed files it compared (the merge commit against its first parent, renames as a removal and an addition): `changed-files`, a JSON array, with `changed-files-count` and `changed-files-status` (`ok`; `truncated` when the array would pass 20,000 characters; `unknown` for other events, the label or a failed diff, with `[]`), so a later job need not fetch the merge parents itself; treat anything but `ok` as "run everything". Pass the filter to `cargo nextest run --workspace ... -E "$filter"`, so the build stays the whole workspace and only the run is narrowed. A crate whose build or tests read another crate's files declares them in its `Cargo.toml`:

  ```toml
  [package.metadata.craft]
  reads = ["crates/cms/profiles"]
  ```

  The same step fails when a crate's sources name a path into another crate's directory (an `include!`/`include_str!`/`include_bytes!` or `#[path]` path, a `../` literal in a file that uses `CARGO_MANIFEST_DIR`, or a `../` literal that names a tracked file in a build script or test code, which Cargo runs from the crate's directory; test code is a file under `tests/` or `benches/`, a file with a `#[test]`, `#[cfg(test)]` or path-qualified test attribute such as `#[tokio::test]`, and the files that test roots and `#[cfg(test)] mod` declarations name; a read of the repository root is declared as `"."`) that `reads` does not cover, or a path to documentation outside every crate (`*.md`, `docs/`, `LICENSE*` and the `docs` globs) that `reads` does not cover, or when a declared path matches no tracked file. A change to a file in a root package runs every test, except documentation, which runs the root package's tests and the crates that declare reading it. A crate's sources include the files its `#[path]` modules and literal `include!` calls name, in any crate, and the files those name in turn. A crate whose tests read the files of every crate (a source audit that walks the tree from the root) sets `reads-every-member = true` in the same table; its own tests then run for a change in any crate (the crates that depend on it are not selected for that change), and the step does not check its reads of other member crates' files. Its reads of documentation outside every crate, and of the root package's documentation when the crate is not the root package, still need `reads` entries. The step cannot see such a walk, so the crate declares it by hand. A literal of parent steps alone (`"../"`, `"/../"`) does not count as a read when it is test data: a row of a tuple table, inline or bound by `let`, `const` or `static` inside a function, that only one `for` loop uses and only as an argument inside an `assert_eq!`, `assert_ne!`, `debug_assert_eq!`, `debug_assert_ne!` or print macro (the loop body must bind no name (`let`, `for`, `match`, `if let`, `while`, a closure, a local item, or a macro other than the standard assert, print and value ones, which may expand to a binding), an entry must be the whole macro argument or the whole argument of proven functions that are each the whole argument of the next, a value compared with an entry must be a plain value or another entry, and a capture must be in the macro's own format string, whether the table is inline or bound; for a bound table, the file must also not use `include!`, the binding must carry only built-in attributes and a declared type must be an array or slice of `&str` tuples); the whole argument of a call inside one of those macros or `assert!` or `debug_assert!`, when every call around it is a proven function, the outermost call, followed only by methods listed below without arguments, is the whole macro argument after any `&` or `!`, and the value it is compared with in `assert_eq!` or `assert_ne!` is a plain value; or, in a file that does not use `CARGO_MANIFEST_DIR` or `include!` (under any name), a `"/../"` entry of a `const` or `static` table of string literals (not byte or C strings), declared as an array or slice of `&str`, that is not `pub` and carries no attribute but the built-in ones listed below, when every use of the table is a `len` or `is_empty` call on it, a `len` or `is_empty` call on one entry indexed by an integer literal (`STEPS[0]`) whose result no further call, field or index uses, an `as_bytes` call on one such entry whose bytes are the whole argument of an assert or print macro (compared only with a plain value), one side of an `==` or `!=` with a plain value in one, or the only argument of a statement that calls a proven function, drops its result and ends with `;`, directly or through a `let` name, untyped or typed as a byte slice, used only that way (`let token = TOKENS[0].as_bytes(); fuzz(token);`), or a `for` loop whose body passes each entry only as the whole argument of an assert or print macro or as the only argument of such statements, such as `for t in TOKENS { parse(t); }` (each `len`, `is_empty` or `as_bytes` call counts only in a crate root that declares no method of that name and imports nothing from another file, since a trait can give the array, an entry or a reference to one its own method; every reference of the table's name counts, also one through another module's path such as `other::TOKENS`; a use of the table's name after a `let` of the same name counts as a use of the table; a table outside a function body counts only in a crate root that declares no module in another file, since a child module or an including file can see it). A proven function is a free function of the same file, called by its name alone, that is not an associated function, carries no attribute but the built-in lint, `inline`, `must_use`, `cold`, `doc`, `cfg`, `test`, `should_panic`, `ignore` and `repr` ones, whose name the file mentions only to declare it, call it unqualified, call a path that ends in it, name a method or field, or import it with `use super::name;` or `use self::name;` (so no `let`, parameter, pattern or other import binds it), and every declaration of which in the file (a `cfg` may remove any one) has parameters and a return type that are strings, byte slices, numbers, `bool` or `char`, owned or behind a shared reference (not `&mut`; the file must declare or import nothing under those names, import only items of the current module, items of the parent module from inside an inline module, and standard-library paths, since an imported trait can add a method, and not use `include!`), and a body that names no type, constant or constructor (no identifier that starts with a capital letter), no `::` path and no item, uses only standard assert and value macros, passes no function of the file as a value, and calls only proven functions and the methods `len`, `is_empty`, `as_bytes`, `as_str`, `contains`, `starts_with`, `ends_with`, `iter`, `chars`, `bytes`, `position`, `any`, `all`, `unwrap_or`, `is_ascii_alphabetic`, `split`, `trim` and `to_owned`, none of which the file declares. A proof stops, and the call counts as a possible read, after 64 functions. A plain value is a string literal, a `bool`, a number, a proven call, or one `==` or `!=` of two of them. An item around the literal or entry, such as the test function, with an attribute other than the built-in ones (`#[tokio::test]`) keeps the read, since an attribute macro receives the whole item, and so does code inside a `macro_rules!` body or a helper declared inside another macro's arguments, an attribute the step cannot read whole, or any of these exemptions in a file whose code outside strings and comments holds a non-ASCII character, since Rust also takes combining marks into names and treats each normalization form of a name as the same name. A file that invokes a macro other than the standard ones, defines or imports a macro, puts an attribute other than the built-in ones on any item, declares or imports an item named `std`, `core` or `alloc`, or binds a value or parameter under a primitive type's name (`static u8: Probe`) holds no proven function, since such a macro may declare a function that shadows the file's helper. Any other call or value, such as a method that another file or module may implement (`assert!(disk.list("../").is_ok())`), a constructor such as `Some`, an imported or aliased name, a function of another file, or a value whose `PartialEq` may be another file's, counts as a possible read. In a file that invokes `print!` or `println!`, or whose text holds `cargo` in any letter case, none of these exemptions apply (tuple tables bound by `let`, `const` or `static`, `"/../"` tables, and literals inside an assert or print macro, alone or as a call's argument), and a tuple table written inline in its loop's header counts only when the loop body also prints nothing and calls no function, since a build script prints Cargo directives (`cargo::rerun-if-changed=`) to standard output, also ones built from pieces, and a printed path may reach Cargo. In a file that another file may declare or include as a module, a method call inside a proven function's body counts as a possible read, since a trait of that file may supply the method. In a file that declares a module in another file (`mod support;`), a macro named alone does not count as a standard assert or print macro for the proven calls, the helper bodies the step reads, the tables bound by `let`, `const` or `static`, or the `"/../"` tables, since that module may export a macro of the same name. An assert or print macro around the literal or the table's use still counts there when it is named through `std` (`std::assert!`). A string in a tuple table's loop body or a `"/../"` table's loop body that spells a character with a hexadecimal or Unicode escape (`"\x7b"`) or continues onto the next line with a trailing `\`, holds a capture with spaces (`"{t }"`), or that another macro may format, keeps the table's entries reads, and so does, for either kind of table, a use inside the arguments of a macro other than the standard assert and print macros, an `.iter()` or `.into_iter()` loop in a file that declares a method of that name or imports from another file, or, for a `"/../"` table, such a string anywhere in the file. An assert or print macro that the file defines with `macro_rules!` where the invocation can see it, exports with `#[macro_export]`, or imports under that name from an item of another name, does not count as one unless the invocation names it through `std` or `core` and the file declares or imports nothing named `std`, `core` or `alloc`. For a `"/../"` table entry and for the whole argument of a call inside the macro, the invocation must also name the macro alone or through `std` or `core` (the `alloc` crate exports no assert or print macro), the file must not import a macro of that name from outside the standard library, glob-import anything but `self::*` or `super::*` in an inline module, or take macros with `#[macro_use]` (also through `cfg_attr`) from a module file or a crate or with an inner `#![macro_use]`, and neither the macro nor a plain call that receives an entry may sit inside the arguments of any other macro. The step does not read macro definitions in other files, such as a `macro_rules!` that a parent module defines before `mod child;`, so in a file that is not a crate root (the member's `build.rs`, `src/lib.rs`, `src/main.rs`, a file in `src/bin/`, or a file directly under `tests/`, `benches/` or `examples/`), or that another file declares or includes as a module (any file, when a file that a member compiles imports `include!` under another name or passes it anything but one string literal or `concat!(env!("OUT_DIR"), "...")` with no `..` in the second literal), no macro counts as an assert, print or value macro for these exemptions, since that file's scope, which the step does not read, may also bind `std` itself.
- `actions/house-rules`: The check `house-rules.yml` runs; it also checks the `craft-accessibility` block of `ACCESSIBILITY.md` when that file exists (`accessibility_block.py`, RFC-0086). `source` is a checkout of craft-contrib with `main` history (refresh `origin/main` before checking; the local `main` ref is used only when `origin/main` is absent, never `HEAD`); `require-rust` applied only to the retired house-rules blocks and is ignored.
- `actions/sonar-lcov`: The step `sonarcloud.yml` runs on `lcov.info` after either Rust coverage path. Records whose `SF:` paths name the same file once `..` is resolved (a source that two crates compile through `#[path]`) are merged into one, with line, function and branch counts summed and `LF`/`LH`, `FNF`/`FNH` and `BRF`/`BRH` recounted. Counts above 2147483647 are lowered to 2147483647. Other records are written back byte for byte. SonarCloud's Rust sensor keeps only one record per file and reports `Duplicate file`, and it reports `Number format error` for a count that does not fit a 32-bit integer and drops that line's coverage. A report it cannot parse fails the step and is left unchanged.
- `actions/mysql-test-fixture`: The step `sonarcloud.yml` runs when `mysql-test-url-env` is set. Uses the MySQL server and client that the hosted Ubuntu runner image provides to start a socket-only test database: fresh data in a `/tmp/mysql-fixture.*` directory (not `RUNNER_TEMP`, which Ubuntu's mysqld AppArmor profile does not allow it to write), socket `/tmp/mysql.sock`, `--skip-networking` and `--mysqlx=OFF`. It takes an optional `expected-mysql-version` input (`major.minor`, for example `8.4`) and logs the `mysqld --version` line. When the input is omitted, the fixture uses the runner image's installed MySQL and does not check its version. When it is set, the fixture fails, naming the version found and the version expected, if the image ships a different major.minor, so a pinned runner image change cannot pass silently. Fails also when the image has no `mysqld` or `mysql`, or when the socket path already exists. `test-mysql-test-fixture.yml` runs three smoke jobs. `smoke` runs on `ubuntu-latest` (pins `8.4`) and `ubuntu-24.04` (pins `8.0`); `smoke-default` runs on `ubuntu-24.04` with the input omitted, which covers the default path that a caller takes when it does not pin a version. Each job starts the fixture and checks that it accepts a write and a read over the socket and that TCP is disabled. The pinned `smoke` jobs first confirm that a deliberately wrong expected version (`9.9`) fails before any data is written.

### Verified release archives

Add another tool by calling `actions/verified-tool-download` in an existing Linux job or composite.
No central tool list needs updating. The action needs Bash, curl, Python 3 and GNU coreutils. On GitHub.com,
the shared callers use `$/actions/verified-tool-download` to load it at their own commit
(Actions Runner 2.336.0 or newer). Callers in other repositories use a full reviewed commit SHA.

For example, to use the existing ast-grep Linux x86-64 pin, replace `REVIEWED_SHA` with the full
commit SHA that contains the download action:

```yaml
- id: tool
  uses: storytold/craft-common-actions/actions/verified-tool-download@REVIEWED_SHA
  with:
    tool: ast-grep
    version: '0.50.0'
    asset: app-x86_64-unknown-linux-gnu.zip
    url: https://github.com/ast-grep/ast-grep/releases/download/0.50.0/app-x86_64-unknown-linux-gnu.zip
    sha256: 0fd3f489639abb8465a914b74b8779171577582318d8a940d00399f59dba81c5
- shell: bash
  env:
    ARCHIVE: ${{ steps.tool.outputs.archive }}
  run: unzip -q "$ARCHIVE" ast-grep -d "$RUNNER_TEMP"
```

Keep the SHA-256 of the exact asset in reviewed source. The cache key includes the tool,
version, asset, runner OS and architecture, digest, and the layout of the cache directory
relative to the workspace. Runners with different absolute paths can share an archive when
their relative layouts match. The action checks the digest on a restore
and downloads from the official HTTPS URL on a miss or bad restore, with HTTPS redirects only.
Set `retry-download: 'true'` to use packaging lint's bounded download retries. The caller owns
extraction and installation. Trunk and actionlint overrides without a reviewed pin use their
existing checksum downloads and bypass this cache.

Caching is optional. The standard Actions cache uses the job's runtime authentication in the
caller repository, so no extra secret is needed. Only pushes to that repository's default branch
can save a verified archive. If the cache is unavailable, the official download still works.
For runners that block egress, allow the release and redirect hosts plus the GitHub cache
endpoints, as in [`packaging-lint.yml`](.github/workflows/packaging-lint.yml).

## Storytold Organization Hosting

This repository is hosted at `storytold/craft-common-actions` for all Storytold / ArtCraft craftapps.

## App-specific packaging checks

Keep app-specific packaging assertions in the caller repository and pass their
Bash script to `packaging-lint.yml` with
`extra-checks-script: packaging/check-app-specific.sh`. It runs after the shared
lint action, with the checkout and lint tools available. A missing or failing
requested script fails the job. Linux static lint does not replace native Windows
installer probes; those belong in a shared workflow here as well.

An app's `.github/workflows/` only calls this repository's workflows at `@main`,
with inputs and secrets: no caller jobs with their own `runs-on`/`steps`. App-specific
checks (fuzzing, corpora, web builds, installer probes) become shared workflows or
inputs here. Jobs that apps still run themselves move here without being dropped:
an app removes one only once a shared workflow runs it.

## Windows installation policy

An app with `packaging/windows/install-policy.json` checks its installer with:

```yaml
jobs:
  windows-install-policy:
    uses: storytold/craft-common-actions/.github/workflows/windows-install-policy.yml@main
```

It installs WiX 5.0.2 and the extensions the policy lists, builds metadata-only MSIs (plain-text
payloads) for x86, x64 and ARM64 from the app's own WiX sources, and checks their scope, folders,
upgrade identity, registry entries and wizard. Nothing is installed and the app isn't built. Paths in
the policy are relative to the packaging directory (`packaging-directory`, default
`packaging/windows`), and the icon to the app root two levels above it. An app's
`test-legacy-fixture.ps1` there runs first, if it has one.

An app whose own script install-tests its MSI with stub binaries (install, upgrade, repair,
uninstall) names it in `msi-install-test-script`, relative to the repository root:

```yaml
jobs:
  windows-install-policy:
    uses: storytold/craft-common-actions/.github/workflows/windows-install-policy.yml@main
    with:
      msi-install-test-script: packaging/windows/test-msi.ps1
```

A second job, `Windows MSI install test (stub binaries)`, then installs the same WiX 5.0.2 with the UI
and Util extensions on a fresh `windows-latest` runner and runs the script with `pwsh` from the
repository root. That shell is elevated and the runner is thrown away afterwards, so the script may
install per-machine. Its temporary folder (`TEMP` and `TMP`) is `$RUNNER_TEMP/msi-install-test`, and
when the job fails the `.log` files under it (the script's `msiexec /l*v` logs, if it writes them
under the temporary folder) are uploaded as the `msi-install-test-logs-<attempt>` artifact. Without
the input the job is skipped. The script builds its own MSI: nothing here builds the app.

This checks an app's own installer against its own policy. It is for MSIs from the caller's own
build, or for this repository's fixtures, and is not a general inspector for third-party MSI
packages. To check the MSI an app's packaging job just built, that job uses the action with
`msi-path`:

```yaml
- uses: storytold/craft-common-actions/actions/windows-install-policy@main
  with:
    msi-path: dist/MyApp-x64.msi
```

The reusable workflow runs the action from its own repository and commit (`uses: $/...`), so the
two always match: a caller that calls the workflow `@main` gets the action at the same `main`
commit, and one that pins the workflow to a commit gets the action from that commit. A job that
uses the action directly picks its own revision; use the same one as the workflows it calls. The
fixture test in this repository runs the local action on both fixtures, and also calls the
reusable workflow on one of them, then reads that job's log to check that the action was the copy
downloaded at the workflow's commit and the installer came from the caller's checkout. There the
workflow and the caller are the same commit; the first app to move to the workflow is what
confirms the pairing across repositories.

The build defines `Version`, `DisplayVersion`, `BinDir` (the policy's `payloads`) and `IconPath`.
Anything else the app's WiX reads goes in the policy's `wixVariables`: a literal value, or a
placeholder the build creates, `@folder [file ...]`, `@bitmap WIDTHxHEIGHT` or `@rtf`:

```json
"wixVariables": { "DocsDir": "@folder", "BannerBmp": "@bitmap 493x58", "HasCli": "1" }
```

Optional policy keys; nothing here knows about particular apps:

| Key | Meaning | Default |
| --- | --- | --- |
| `suiteFolder` | Folder that groups the suite's apps under Program Files and the per-user programs folder | `ArtCraft` |
| `skipsLicencePage` | The wizard goes straight from Welcome to the install folder; the checker verifies that routing in both directions | `false` |
| `mode` | Only `dualScope` (the wizard offers per-user or per-machine) is checked; a per-user-only installer keeps its own check for now | `dualScope` |

When an app moves to the shared workflow it replaces only its `windows-install-policy` job, and keeps
the pre-signing check in its `package.ps1` until its packaging calls the shared checker.

The test workflow builds two made-up apps in `tests/fixtures/windows-install-policy` (one with its
own wizard, one with the WiX UI wizard) and checks that mismatched or incomplete policies fail. Its
call of the reusable workflow also passes the WiX UI fixture's `test-msi.ps1`, which installs that
app to a custom folder, upgrades it, checks the folder is kept, and uninstalls it.

## macOS code signing

Every app used to carry its own copy of `packaging/macos/import-cert.sh`, and the copies drifted:
some still wrote the signing certificate to a predictable temporary path. `import-macos-certificate`
is the maintained version, so a fix lands once.

Replace the app's import step with the action. It sets the same
`MACOS_SIGN_IDENTITY` and `MACOS_KEYCHAIN` variables that `package.sh` already reads:

```yaml
- uses: storytold/craft-common-actions/actions/import-macos-certificate@main
  with:
    certificate: ${{ secrets.APPLE_CERTIFICATE }}
    certificate-password: ${{ secrets.APPLE_CERTIFICATE_PASSWORD }}
    keychain-password: ${{ secrets.KEYCHAIN_PASSWORD }}
```

The certificate and keychain go in a fresh private directory with an unpredictable name. The
decoded bundle is deleted as soon as it is imported, and a failed import also deletes the keychain.
Without a certificate it only warns and exits successfully, so unsigned test builds still work.

The shared `release.yml` imports the certificate with this action, so an app's own
`packaging/macos/import-cert.sh` is no longer run and can be deleted. It calls the action as
`$/actions/import-macos-certificate`, from the workflow's own repository and commit: an app that
calls `release.yml@main` gets main's action, and one that pins `release.yml` to a commit signs with
that commit's action.

## Egress policy

Linux jobs using StepSecurity's Harden-Runner can block outbound connections outside their
allow lists. Jobs that run the same operations for every caller use fixed lists where audit
data is available. Jobs with too few recorded runs stay in audit mode.

The shared lists draw on audit logs from 11 November to 28 December 2026. They also cover
fallback hosts such as the FreeBSD archive and the mirrors that `configure-apt-mirrors` can
select, plus optional Docker Hub publication from the Flatpak jobs.

Jobs that run caller commands or build caller code default to `audit`. Set `egress-policy`
to `block` and use `allowed-endpoints` for extra hosts your app needs. These inputs apply to
the following jobs.

- The build, lint, gate and cache jobs in `gate.yml`
- The Linux builds in `freebsd.yml`, `nightly-unsigned.yml`, `docker-build.yml` and `nix.yml`
- The Linux, Flatpak, Arch, FreeBSD, RISC-V, web, web-optimize and server builds in `release.yml`
- The synthetic job in `nightly-check.yml`, and the lint and system check jobs in `pr-lint.yml`

```yaml
    uses: storytold/craft-common-actions/.github/workflows/gate.yml@main
    with:
      egress-policy: block          # default audit
      allowed-endpoints: >          # on top of the shared list
        getartcraft.com:443
```

Jobs that can block list GitHub and its API explicitly so checkout and API calls can run
even when StepSecurity's GitHub domain lookup fails. Publishing jobs also list the upload
or registry hosts they use.

If a non-wildcard host cannot resolve at startup, [Harden-Runner's agent](https://github.com/step-security/agent/blob/v0.18.2/agent.go#L163-L175)
can revert its rules and leave the job running without egress blocking. Check the job
annotations for resolution errors, including typos in `allowed-endpoints`.

Windows and macOS legs always audit. When a job fails under `block`, find the refused host in
Harden-Runner's report for the run (the insights link its post-step prints), then add it to the
caller's `allowed-endpoints` when the app needs it, or to the shared list when every app does.

`tests/test_harden_runner_egress.py` checks the policy on Linux jobs that use Harden-Runner.
Each job that always audits needs a documented reason in the test.

## Job time limits

Limits live on executable jobs in these reusable workflows, since caller jobs
using `uses` cannot set `timeout-minutes`.

| Work | Limit (minutes) |
| --- | ---: |
| Packaging lint | 15 |
| Windows installation policy | 10 |
| Windows MSI install test | 20 |
| Release version / draft publication | 10 |
| Release macOS builds (`macos-build`, `macos`) | 300 |
| Release Windows build | 180 |
| Release Linux, Flatpak, RISC-V and server builds | 90 |
| Release web build (cargo and wasm-bindgen) | 120 |
| Release web-optimize (wasm-opt and packaging) | 45 |
| Release FreeBSD | 300 |
| Release FreeBSD compile on Linux (`freebsd-host-build`), per architecture | 180 |
| Standalone FreeBSD build, test and optional package | 360 |
| Standalone FreeBSD build on Linux (`host-build`), per architecture | 240 |
| Windows ARM64 package / install | 180 / 30 |
| CI gate, per leg (`timeout-minutes` input) | 150 |
| Changed paths | 5 |
| Git sources | 5 |
| Docker build, per platform / manifest merge | 60 / 15 |
| SonarCloud, including coverage (`timeout-minutes` input) | 150 |

A gate that hangs (a test deadlocked, a process waiting on a window) would run until the job
timeout, and GitHub only reports the job as cancelled. Pass `gate-timeout-minutes`, a few minutes
below `timeout-minutes` (for example 70 with `timeout-minutes: 85`), and the gate command is
stopped at that time instead (GNU `timeout`, then killed 30 s later). The leg fails with a
`Gate timed out` error, and a log group lists the processes still running one minute before the
deadline. The default, 0, sets no limit of its own. Windows legs use Git Bash's `timeout`.
With `test-shards`, `shard-gate-timeout-minutes` sets a lower limit for the test shards only, so a
hung shard ends early while the build job keeps the time a cold build needs. Its default, 0, uses
`gate-timeout-minutes`.

A job that gets a little slower with every merge gives no sign until the day it reaches its limit.
`actions/time-budget` warns before that, when a job has used more than `percent` (default `50`) of
its `limit-minutes`. Run it as the last step of an app's own job:

```yaml
jobs:
  tests:
    runs-on: ubuntu-latest
    timeout-minutes: 45
    steps:
      # ...the job's own steps...
      - uses: storytold/craft-common-actions/actions/time-budget@main
        if: ${{ !cancelled() }}
        with:
          limit-minutes: 45 # The same number as timeout-minutes
          fail: ${{ github.event_name == 'schedule' }} # Default false: warn only
```

GitHub gives a step no way to read its job's limit, so a change to `timeout-minutes` changes
`limit-minutes` too. The time counts from the job's start and leaves out post steps, such as a cache
save. A job that is canceled at its limit does not run the step. The step asks the GitHub API for
the job's start once, or up to three times when a request fails. It then warns and passes if it
still has no answer, also with `fail: true`. It needs Python 3.7 or newer in the job, access to
`api.github.com:443`, and `actions: read` in a private repository. An invalid input fails the step.
The `minutes` output holds the time the job has run, and is empty when the time was not checked.

The gate commands, the caller's `setup-command` and the `check-git-sources` action run with
`HTTP_TIMEOUT=60` unless the caller's `env` sets another value. Cargo's default transport for git
dependencies has no timeout, so a stalled connection would leave cargo at
`Updating git repository` until the job timeout. With this setting cargo ends a transfer that
receives under 10 bytes per second for 60 seconds and retries it, up to `CARGO_NET_RETRY` (10)
times. `CARGO_HTTP_TIMEOUT` and `http.timeout` in a Cargo config file take precedence over it. The
SonarCloud, release, nightly, FreeBSD and Windows workflows set `HTTP_TIMEOUT: 60` for all their
jobs and keep cargo's default number of retries.

From Rust 1.101 cargo fetches git dependencies with the `git` command by default and passes it no
timeout. The gate commands, the caller's `setup-command` and the `check-git-sources` action set
`CARGO_NET_GIT_FETCH_WITH_CLI=false`, which keeps cargo's own transport, unless the caller's `env`
sets another value. `sonarcloud.yml`, `freebsd.yml` and `windows-arm64.yml` set it from their input
`cargo-git-fetch-with-cli` (a boolean, default `false`), because a reusable workflow does not get the
`env` of the workflow that calls it. `windows-diagnose.yml` and the git dependency checks of the
release and nightly workflows always set it to `false`. The variable takes precedence over
`net.git-fetch-with-cli` in a Cargo config file, so a repository that needs the `git` command, for
its credentials or configuration, sets `CARGO_NET_GIT_FETCH_WITH_CLI=true` in `gate.yml`'s `env`
input and passes `cargo-git-fetch-with-cli: true` to those three workflows. `HTTP_TIMEOUT` does not
end a stalled fetch of the `git` command. Over HTTPS the limit in the next paragraph does; a fetch
over SSH has no limit.

The `git` command, which `actions/checkout` runs too, has no limit of its own for a stalled
transfer. The reusable workflows with a checkout, except the release, nightly and Flatpak image
ones, set `GIT_HTTP_LOW_SPEED_LIMIT: 10000` and `GIT_HTTP_LOW_SPEED_TIME: 60`: git gives up on a
transfer that stays under 10,000 bytes per second for 60 seconds, and `actions/checkout` tries a
failed fetch again, three times in all. The limit starts once the connection is set up; a server
that never finishes the TLS handshake ends the attempt after curl's own 300 seconds. A caller's own
jobs, outside these workflows, need the two variables in their `env`.

SonarCloud callers whose instrumented workspace tests exceed the 150-minute
default can pass a larger `timeout-minutes` under the calling job's `with`. This
changes the job's time budget without dropping tests or coverage. Pass
`fonts-ref` at the app's tested craft-fonts commit when its tests need those
fonts. The pinned fonts are available both when compiling the test archive and
when running tests; a requested font pin also sets `CRAFT_FONTS_REQUIRED=1`
so missing embedded fonts fail explicitly. Use `linux-test-packages` to install additional Ubuntu runtime packages on test shards and single-job coverage runs. Callers with `scripts/fetch-pdf-test-fonts.py` can also pass
`pdf-test-fonts: true` to provision their pinned PDF fixtures outside the checkout
and set `CRAFT_PDF_TEST_FONT_DIR` before archive compilation and either test runner. Fixture provisioning
failures stop that job and prevent the dependent scan. The scan still needs to finish and pass its quality gate.

Pass `archive-build-env` to set environment variables for the instrumented coverage build only: the
sharded test archive, or the single-job `cargo llvm-cov` build. Give newline-separated `NAME=value`
lines, for example `VECTORCRAFT_EMBED_FONTS=1` so the test binaries compile their fonts in, as the
app's gate does, instead of reading them from a folder that the shard runners lack. Each name must be
a shell identifier outside the reserved names the workflow itself uses (`__craft_archive_*`,
`GITHUB_*`, `RUNNER_*`, `PATH`, the variables the workflow's own `env` sets, such as `HTTP_TIMEOUT`, and the step's own
variables, such as `PROPTEST_RNG_SEED`), and a malformed line or a reserved
name fails the build. Blank lines are skipped. Test shards do not receive these variables, because
the point is compile-time configuration; the single-job `cargo llvm-cov` path runs its tests in the
same step, so its tests do see them. The default is empty.

Pass `mysql-test-url-env: <NAME>` when the tests need a database, naming the environment
variable the tests read their test database URL from (for example
`mysql-test-url-env: ARTCRAFT_TEST_DATABASE_URL`). It starts
`actions/mysql-test-fixture` on the hosted Ubuntu test runners (the shard jobs and the
single-job coverage job) before the tests run: a MySQL with fresh data in a directory under `/tmp`,
reached only through the Unix socket `/tmp/mysql.sock`. The fixture passes
`--skip-networking` and `--mysqlx=OFF`, so it opens no TCP listener, and it does not start the
system service or read any production configuration. The named variable is exported for the
test steps as `mysql://root@localhost/coverage_test?socket=/tmp/mysql.sock&ssl-mode=DISABLED`,
and the fixture creates the empty `coverage_test` database that URL selects;
the name must be an uppercase environment variable name. The default is empty, so existing
callers are unchanged.
If the runner image lacks `mysqld` or `mysql`, or the socket path already exists, the job fails
rather than skipping the database tests. The daemon is left for the hosted runner to remove with the job.

Sharded Rust coverage continues after test failures when the shard produced coverage profiles, so
SonarCloud can still analyse the code. Each shard reports its test outcome in the job summary;
failing tests also produce a warning annotation pointing to the test log. A green coverage job
therefore does not mean all tests passed. If a shard produces no profiles, its summary records
that the scan cannot include it and the shard fails. Runner errors also fail the shard.

The sharded test archive holds the whole `OUT_DIR` of each workspace package that has a build
script and a test binary. Nextest alone archives only the files directly in it, and neither archives
the `OUT_DIR` of a package without a test binary. The workflow sets
`profile.default.archive.include` for this, so a caller that sets that key in `.config/nextest.toml`
keeps its own list, and the folders inside an `OUT_DIR` are then archived only if that list names them.

Callers with Python tooling can pass both `python-coverage-source` (a source directory)
and `python-coverage-script` (the test script). The scan job runs that script under
pinned coverage.py in an isolated virtual environment and writes `python-coverage.xml`.
Both paths must be inside the checkout and contain no commas or glob characters.
The environment contains only coverage.py and the runner’s Python standard library;
caller coverage configuration is ignored so parallel-data settings cannot hide the report.
Set `sonar.python.coverage.reportPaths=python-coverage.xml` in the caller's Sonar
configuration and classify its test files as tests. The script runs in full, but
is omitted from the production coverage report. Missing inputs or
report generation stop the job before the scan. Failed tests do not: the scan still runs, and a
failure step after it fails the job, as Rust and JavaScript/TypeScript test failures do. Empty
inputs leave existing callers unchanged.
This step requires the Sonar token, so token-independent CI should also run the tests.

SonarCloud needs the `SONAR_CLOUD_PAT` or `SONAR_TOKEN` secret. Without one, the instrumented
tests, coverage and scan do not run, because those jobs depend on the token. The job summary says
so, and what the job concludes depends on the event and on `sonar-required`:

- Untrusted runs are summary-only, and the workflow decides that itself. It does not rely on GitHub
  withholding secrets from forks. A run is trusted when its event runs trusted code (`push`,
  `workflow_dispatch`, `workflow_run`, `merge_group` or `schedule`), or when it is a
  `pull_request` whose head repository is this repository. Every other run is untrusted by
  default: a pull request from a fork, a pull request with no head repository, and any event not
  on that list. An untrusted run starts no shard matrix, build, test or scan, even when a token is
  present, and the token is not checked. The job writes a summary saying analysis did not run
  because the run is not from a trusted origin, emits a notice and succeeds, whatever
  `sonar-required` is. The check is not evidence of a scan.
- Dependabot runs never receive Actions secrets, even from this repository, only Dependabot
  secrets. This covers Dependabot pull requests and pushes alike; the actor is the only guard. A
  Dependabot run with no token writes a summary saying analysis did not run because of that,
  succeeds with a notice, and is never failed by `sonar-required`.
- Pushes, same-repository pull requests, manual dispatches, `workflow_run`, `schedule` and
  `merge_group` events with no token
  (Dependabot's runs are covered above). With `sonar-required: false` (the default, for
  migration) the job succeeds with a warning annotation and a summary saying analysis did not
  run, so the check is not evidence of a scan.
  With `sonar-required: true` the job fails and names the missing secret. Set it to `true` once
  the caller's token is provisioned.

`sonar-required` is one migration switch with two effects. `true` requires the token on trusted
runs, as above, and enforces the quality gate: the scan passes `-Dsonar.qualitygate.wait=true`, so
it waits for the SonarCloud quality gate and a failed gate fails the scan step, so the job fails.
`false` (the default) passes no quality-gate argument, so the gate is not enforced. Both effects
flip together, per caller, when the caller's token is provisioned.

Rust LCOV preparation is fatal: if `sonar-lcov` cannot rewrite `lcov.info`, the job fails and the
scan does not run, so no coverage records are silently dropped. This is intended. A caller whose
current `lcov.info` fails to parse turns red after this change, because the report would otherwise
be scanned with coverage silently dropped.

Workspaces run their tests as four parallel `cargo nextest` partitions by
default. One job builds the instrumented test archive; each partition runs from
that archive, merges its own raw profiles into one sparse `.profdata` with the
rustup `llvm-profdata`, and uploads that plus a small test-exit-status file; the scan job merges the shard
profiles and exports them with `llvm-cov`. A raw profile that `llvm-profdata`
cannot read (for example one cut short by a test process that crashed while
writing it) fails its shard and is named in an error annotation, rather than
reaching the scan. Pass `shards: 1` to keep the single `cargo llvm-cov` job.
Sharded runs skip doctests, because nextest does not run them.
The instrumented archive build and the unsharded `cargo llvm-cov` path default to two
parallel rustc jobs (`build-jobs`, 1–4). A cold llvm-cov workspace build can otherwise
start enough jobs to exhaust a hosted runner and shut it down mid-compile (exit 143).
Both paths also add a 16 GiB swap file (on `/mnt`, or `$RUNNER_TEMP` when `/mnt` is not
writable) before compiling, and print `free -h` before and after.
Each shard links the build job's target directory to its extracted copy of the
archive, so tests that run a workspace binary through
`env!("CARGO_BIN_EXE_<name>")` find it as they do in the gate.
Ordinary test failures still allow coverage and static analysis to upload, but then
fail the scan job. Missing shard status also fails closed; a green analysis job
must not conceal failed tests. The single-shard Rust path is unchanged.

The scan job frees unused runner SDKs before either Rust coverage path. The archive build
frees them in the background, so the build starts at once. Sharded
coverage merges and removes the shard profiles before extracting the test archive, then
releases the compressed archive and temporary binaries as they are consumed.
Disk-space snapshots in the logs show headroom before cleanup and aggregation.

The new limits leave headroom over sampled Craft app job timings. The release
FreeBSD limit and the ARM64 install limit are retained, the standalone FreeBSD
limit is 360 minutes, and the ARM64 package limit is 180 minutes. Treat these as initial limits, review
successful cold builds after rollout and lower them when the evidence supports it.
These are per-job limits, not a total workflow duration or spend budget.

## SonarCloud scanner entry point (`sonarcloud-scan.yml`)

`sonarcloud-scan.yml` is a small reusable scanner for a caller that runs its tests and coverage in
its own jobs. It authenticates without a stored secret: the run's GitHub OIDC identity is exchanged,
immediately before the scan, for a short-lived token bound to one SonarCloud project. It does not
replace `sonarcloud.yml`, which is unchanged and keeps its token contract. A caller opts in by
calling this workflow explicitly.

Inputs:

- `project-key` (required): the project. The token must be bound to it, or the job fails before the scan.
- `organization` (default `storytold`): the organization. The token must belong to it.
- `coverage-artifact` (default empty): the name of an artifact this same run uploaded. Empty scans without coverage.
- `lcov-path` (default `lcov.info`): the report's path inside that artifact, passed as `sonar.rust.lcov.reportPaths`. Used only when `coverage-artifact` is set, and then the file must exist.
- `cpd-exclusions` (default `**/i18n/**`): passed on the scanner command line, which replaces the same key in `sonar-project.properties`. Repeat any exclusions that file holds.
- `qualitygate-wait` (default `false`): passed explicitly either way, so `sonar-project.properties`
  cannot silently enable it. When `true`, the scan waits for the quality gate and a red gate fails the job.

There are no secrets. The workflow declares no `secrets` input. Do not pass `secrets: inherit`:
the entry point needs none, and inheriting would hand this job's caller every secret the caller holds
for no benefit. Pass no `secrets:` block at all.
Its only grants are on its one job: `contents: read` and `id-token: write`. The calling job must grant
both, or GitHub refuses the call:

```yaml
jobs:
  sonarcloud:
    permissions:
      contents: read
      id-token: write
    uses: storytold/craft-common-actions/.github/workflows/sonarcloud-scan.yml@main
    with:
      project-key: storytold_example
      coverage-artifact: coverage
```

Trust: `push`, `workflow_dispatch`, `workflow_run`, `merge_group`, `schedule`, and a `pull_request`
from this repository are trusted. A fork pull request, a pull request with no head repository, any
other event, and every Dependabot run are summary-only. They request no token, check out no code and
scan nothing, and the job succeeds with a summary that says so. Summary-only runs are not evidence of a scan.

Repository-wide trust is accepted. A SonarCloud token is bound to a project, not to a workflow, so any
workflow in a repository that requests `id-token: write` can obtain a token for that repository's
project. This entry point does not narrow that: the boundary is the repository's own workflows.

Coverage: the producer must upload the artifact in the same run, because this job may read only that
run's artifacts. Do not call this entry point from `workflow_run` with a `coverage-artifact`; it checks out
the default branch and cannot see the triggering run's artifact. The workflow does not rewrite LCOV.
The producer must prepare it, as the `sonar-lcov` action does for `sonarcloud.yml`, before upload.
The report is copied to `coverage-reports/` and never written over the checked-out source.

Before the first CI scan of a project, turn off Automatic Analysis for it in SonarCloud. Two analyses of
one project would otherwise race, and the gate would not describe the code a pull request changed.

The gate stays advisory until its outcome is calibrated: `qualitygate-wait` defaults to `false`. The
scan still runs and uploads, and the job does not read the gate. Set `qualitygate-wait: true` on a
project only after its gate has been calibrated. Until then, a red gate is information, not a failed job.

Egress: the job runs `harden-runner` in `audit` mode during the pilot. The destinations of a live OIDC run
are not yet observed, and a block policy built from a guessed list would fail the scan on its first
missing host. The candidate `allowed-endpoints` list in the workflow is the set to promote to
`egress-policy: block`, after an audit run has confirmed the real destinations.

Licences: `SonarSource/sonarqube-auth-action` and `SonarSource/sonarqube-scan-action` identify LGPL-3.0,
and the scan step uses StepSecurity's distribution of the scan action. This is a pending governance
disposition. No licence exception exists yet, and this entry point does not claim one.

Status: the workflow is covered by `tests/test_sonarcloud_scan.py`, which checks its permissions,
pins, trust decision, binding check, input and report checks, and the absence of stored secrets. No
live OIDC exchange, upload or gate wait has yet been run against SonarCloud.

## Windows code signing

Every app used to carry its own copy of `packaging/windows/sign.ps1`, and the copies drifted: some
lacked the SHA-256 pin on the Azure Trusted Signing client. `setup-windows-signing` ships the
maintained version, so a fix lands once.

Signing happens inside the app's `package.ps1` (it signs the executable before the MSI
is built, then the MSI), so the action does not sign anything itself. It makes the shared script
available and the packaging script calls it with the signing secrets in its own environment, so the
secrets never pass through the action:

```yaml
- uses: storytold/craft-common-actions/actions/setup-windows-signing@main
  with:
    product-name: PhotoCraft   # signtool /d; /du defaults to the repository's GitHub URL
- run: ./packaging/windows/package.ps1 -Arch x64
  shell: pwsh
  env:
    WINDOWS_CERTIFICATE: ${{ secrets.WINDOWS_CERTIFICATE }}
    # ... the other WINDOWS_* and AZURE_* secrets
```

```powershell
# in package.ps1, where it used to call sign.ps1
& $env:CRAFT_SIGN_SCRIPT dist/app.exe dist/App.msi
```

The script prefers a PFX (`WINDOWS_CERTIFICATE`) and falls back to Azure Trusted Signing. Before
loading the Trusted Signing client it checks the downloaded package against a pinned SHA-256;
upgrading the client means changing the version and hash together. With neither kind of secret it
warns and leaves the files unsigned. A job that builds unsigned output on purpose sets
`CRAFT_ALLOW_UNSIGNED=1` in the packaging step's environment, and the script prints a notice instead
of the warning; `windows-arm64.yml` does this. Any other non-empty value fails the script.

A nightly signer passes `-Required`: missing signing material is then an error instead of unsigned
output, whatever `CRAFT_ALLOW_UNSIGNED` says, and every signed file must carry a valid Authenticode
signature. `-Required -CheckOnly` checks that signing material is configured and signs nothing.
`-CheckBuildEnvironment` is for a compilation step, which must run without signing credentials: it
fails when `WINDOWS_CERTIFICATE`, `WINDOWS_CERTIFICATE_PASSWORD` or one of the six `AZURE_*` signing
values is set.

The shared `release.yml` and `windows-arm64.yml` run this action before `package.ps1`, with the
app's `app-title` as the product name (`windows-arm64.yml` falls back to `app-dir`), so
`CRAFT_SIGN_SCRIPT` is always set there. Both call it as `$/actions/setup-windows-signing`, so the
script comes from the same commit as the workflow. An app switches by making `package.ps1` call it
instead of its own `sign.ps1`, then deletes its copy; until then nothing changes for it.

## Testing workflow failure paths

With Python 3 and PyYAML installed, run:

```sh
python3 -m unittest discover -s tests -v
```

GnuPG signing fixtures need local Unix sockets for their temporary agents. They
report an explicit skip when a local sandbox denies socket creation or binding;
the same restriction remains a failure on GitHub Actions. Other GPG errors are
not skipped, and the hosted suite exercises the real protected-key fixture.

The suite also runs on macOS with a `timeout` command on `PATH`. `tests/gnu_tools.py` stands in for
other Linux tools that macOS does not have. Four tests fail there and name what they need when it is
not installed: `dpkg-deb` (two tests), an `rsync` that compares the nanoseconds of file times, and
bash 4.4 or newer. `tests/test_shell_portability.py` reports shell in the workflows, actions and
scripts that the tools of macOS run differently, and lists the form to use instead.

`tests/test_artifact_outputs.py` reports a job or action output that takes the name of an artifact from
a step output and gives it also when the upload failed. Such an output has to read the `artifact-id` of
the upload step first, as the top of the test shows. The `outcome` of an upload step with
`if-no-files-found: error` is enough too. The test does not check a name that contains no step output,
such as `contributor-snapshot-${{ github.run_id }}`.

The tests execute the FreeBSD run template under the host's POSIX shell with
fixture build/test commands and real tar archives. They cover failures in each
custom test group, default build/test failures, missing/corrupt packages and font
environment propagation. They do not replace native FreeBSD caller runs.

### Gate cache reuse

The gate cache key includes the canonical root `[profile]` table, including per-package
profile overrides. Dependency and version edits no longer change the restore prefix;
`rust-cache` still keys on the lockfile, toolchain, environment and member manifests,
and Cargo validates restored fingerprints. The first run after adopting this key
is cold.

Only the default branch saves by default. A caller may set
`cache-save-on-dispatch: true` for repeated manual integration testing. This permits
`workflow_dispatch` runs to save a cache scoped by GitHub to that branch, never a
pull-request run. Use this selectively to avoid storage churn; sibling branches cannot
restore each other's caches. Do not pass the input until this workflow change has landed.

`gate.yml` gets its key formula from `actions/rust-cache`, and an app job that builds the same
workspace restores the gate leg's entry with the same action rather than copying the formula. Name
the producing job (`job: gate`); the action forms the entire profile-and-job fragment, and rust-cache
adds no further job id to that shared key. Pass the same `cache-version` literal as the gate call
(`v2` in the example), bump both together, leave `save-if` off, and set `align-environment: true` when
the job installs Rust with an action that
exports `CARGO_HOME`. rust-cache hashes every `CARGO*`, `CC*`, `CFLAGS*`, `CXX*`, `CMAKE*` and
`RUST*` variable it can see, and the exported `CARGO_HOME` is not part of the build, so an unaligned
job computes a different key and restores nothing. The job must otherwise build with the same
`CARGO_*`/`RUST*` values as the gate leg. Changing a toolchain or setup-action pin is a cache-contract
change: compare both legs' actual hashed environments and keys again. Do not call the action from an app until this lands on
`@main`; an app's pull request can only follow this one.
