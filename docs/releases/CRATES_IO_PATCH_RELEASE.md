# Crates.io patch release

Use this runbook for package-surface fixes after source history is safe.

## Core rule

Do not publish from a source repo that is missing the reviewed history for the
fix being published.

If the patch depends on reviewed swarm state that source does not yet contain,
repair source history first. Do not publish a crate from a source repo that is
missing the reviewed commit trail for the fix.

## Preconditions

Before preparing the patch:

- source `main` contains the relevant reviewed history,
- the fix is present in the source tree,
- no history catch-up PR is pending,
- no release tag is rewritten,
- trust-boundary wording remains intact.

For a README or image hotfix, inspect the crate README in source before
publishing.

## Versioning

Prefer synchronized public crate versions unless an explicit policy permits
facade-only patch releases.

Synchronized patch example:

```text
unsafe-review-core 0.3.2 -> 0.3.3
unsafe-review-cli  0.3.2 -> 0.3.3
unsafe-review      0.3.2 -> 0.3.3
```

Facade-only patching is allowed only when the release-prep PR documents why the
facade crate is the only published surface that changed.

For a coverage-instrument usability case, the current release (see
`policy/release-truth.toml`) is a pre-1.0
usability patch after a history-preserving swarm import. It is not
memory-safety proof, UB-free status, Miri-clean status, site-execution proof,
calibrated precision/recall, policy readiness, witness execution, automatic
comment release, or source-editing release.

## Validation

Before publish, run the corpus-validation subset in [RELEASE_READINESS.md](RELEASE_READINESS.md).

For synchronized public crate bumps:

```bash
cargo fmt --check
cargo check --workspace --all-targets --locked
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
cargo package -p unsafe-review-core --list
cargo package -p unsafe-review-cli --list
cargo package -p unsafe-review --list
cargo publish -p unsafe-review-core --dry-run
cargo publish -p unsafe-review-cli --dry-run
cargo publish -p unsafe-review --dry-run
```

For facade-only patches:

```bash
cargo fmt --check
cargo check --workspace --all-targets --locked
cargo clippy --workspace --all-targets --locked -- -D warnings
cargo test --workspace --locked
cargo package -p unsafe-review --list
cargo publish -p unsafe-review --dry-run
```

For README/image hotfixes, inspect packaged README content before publishing.

## Publishing via the crates-publish action

The primary publish path is the `crates-publish` GitHub Actions workflow
(`.github/workflows/crates-publish.yml`), dispatched manually from the Actions
tab on the **source/publish repo** (`EffortlessMetrics/unsafe-review`) — not the
swarm workbench. Publishing runs from source because that is the release repo and
because the workspace version bump lives on source `main` (the workflow's
version-match guard only passes where the crates are at the release version).
This workflow is owner-driven, `workflow_dispatch`-only, and must be dispatched
from `main`. It requires the `CARGO_REGISTRY_TOKEN` org secret (EffortlessMetrics
org-level, selected-repositories scope).

**One-time prerequisite (org admin):** the `CARGO_REGISTRY_TOKEN` org secret must
list `EffortlessMetrics/unsafe-review` under its selected repositories
(Org → Settings → Secrets and variables → Actions → `CARGO_REGISTRY_TOKEN` →
Repository access). Until that grant exists the workflow reaches its empty-secret
guard and fails fast; this is why historical releases used the manual fallback
below.

Typical sequence:

1. Prepare the candidate package proof on the exact unpublished source head:

   ```bash
   python .github/scripts/candidate_package_proof.py \
     --work-dir <previously-absent-scratch> \
     --out <package-proof.json> \
     --manifest-out <approved-candidate-manifest.json> \
     --expected-sha <40-hex-source-sha> \
     --expected-version <version>
   ```

   This builds the three `.crate` archives, resolves them in dependency order
   through a task-owned source replacement outside the checkout, compiles/tests
   the extracted packaged sources, installs the extracted facade into a clean
   prefix (including a space-containing path), and runs negative controls for a
   deliberately mismatched package version and tampered package source. It does
   not edit repository manifests or upload anything. The generated candidate
   manifest records exact archive/content digests and selects the merged source
   PR, independent non-author reviewer (`APPROVED` review on the exact PR head),
   and required check that the publisher will verify.
2. Commit the approved manifest and receipts (docs/receipts-only commits do not
   change package inputs; the publisher re-proves package-input equivalence
   between the qualified package source and the publish source). Cargo embeds
   the source commit in `.cargo_vcs_info.json`, so packaging identical Rust
   inputs from a different commit yields different archive bytes and checksums.
   The publisher therefore materializes the exact manifest
   `qualified_package_source_sha` in a task-owned Git worktree, packages all
   three `.crate` archives with the approved toolchain, and refuses unless
   their SHA-256 identities equal the approved manifest before any upload; real
   uploads run from that exact qualified worktree. Dispatch `crates-publish`
   with `dry_run=true`, the target `version`, `expected_source_sha` (the
   current main commit), `manifest_path` (repo-relative), and
   `manifest_sha256`. The workflow refuses if main advanced, checks out the
   exact SHA, verifies the source/tree/dependency/lockfile/package
   inventory/source digests, reads the live merged-PR independent review and
   required check evidence, and reproduces the approved archive identities.
   Dry-run never uploads and reports archive identity reproduction as distinct
   from an installation or consumer proof.
3. Once the dry run is clean and publication is authorized, dispatch again with
   `dry_run=false` and the same exact inputs. The single helper
   `.github/scripts/crates_publish.py` publishes only missing components in
   core -> CLI -> facade order, verifies any existing version's registry
   checksum against the approved archive before skipping, polls sparse-index
   visibility with bounded backoff between components, stops on conflicting or
   unverifiable content, and checks registry state before retrying an ambiguous
   upload response. Only all-three matching state produces a complete
   publication receipt (`## crates-publish completed`). Installed smoke from
   crates.io remains a separate post-publication check.

The helper's deterministic negative controls run with:

```bash
python .github/scripts/test_crates_publish.py
```

The manual sequence below is the break-glass fallback for cases where the
workflow cannot be dispatched (e.g. network issues, secret unavailability, or
emergency hotfix from a local clone). It bypasses the helper's candidate and
resume guard, so it requires an explicit owner decision and must still follow
the exact approved candidate manifest/content identities.

## Publish (break-glass manual fallback)

Publish dependency crates first when bumping all public crates:

```bash
cargo publish -p unsafe-review-core
cargo publish -p unsafe-review-cli
cargo publish -p unsafe-review
```

Then smoke the installed crate from crates.io:

```bash
cargo install unsafe-review --version 0.5.0 --locked --root target/install-published-0.5.0
target/install-published-0.5.0/bin/unsafe-review --version
target/install-published-0.5.0/bin/unsafe-review doctor
target/install-published-0.5.0/bin/unsafe-review repo --help
target/install-published-0.5.0/bin/unsafe-review repo --root fixtures --include '**/*.rs' --list-files
target/install-published-0.5.0/bin/unsafe-review repo --root fixtures/raw_pointer_alignment --format markdown --out target/unsafe-review-published-0.5.0-repo.md --timeout-seconds 300
rm -rf target/unsafe-review-published-0.5.0-fixture target/unsafe-review-published-0.5.0-smoke
cp -R fixtures/raw_pointer_alignment target/unsafe-review-published-0.5.0-fixture
mkdir -p target/unsafe-review-published-0.5.0-fixture/.unsafe-review/candidates
target/install-published-0.5.0/bin/unsafe-review candidate import docs/examples/manual-candidates/textdecoder-sab.json --out target/unsafe-review-published-0.5.0-fixture/.unsafe-review/candidates/R4R2-S001.json
target/install-published-0.5.0/bin/unsafe-review first-pr --root target/unsafe-review-published-0.5.0-fixture --diff target/unsafe-review-published-0.5.0-fixture/change.diff --out-dir target/unsafe-review-published-0.5.0-smoke
cargo run --locked -p xtask -- check-first-pr-artifacts target/unsafe-review-published-0.5.0-smoke
target/install-published-0.5.0/bin/unsafe-review explain <card-id>
target/install-published-0.5.0/bin/unsafe-review context <card-id> --json
target/install-published-0.5.0/bin/unsafe-review support
```

Verify crates.io and docs.rs rendering for every published crate. For
package-surface hotfixes, verify the rendered package page or API content that
motivated the patch.

## Receipt and mirror

After publication:

1. Record a source publication receipt with source commit, tag, crates.io
   versions, docs.rs status, install smoke, repo help/list-files/status smoke,
   first-pr smoke, manual candidate smoke, explain/context smoke, support smoke,
   known limits, and trust boundary.
2. Mirror release metadata back to `unsafe-review-swarm` following
   [`docs/contributing/SWARM_MIRROR.md`](../contributing/SWARM_MIRROR.md)
   (squash PR, advance the `policy/source-sync.toml` checkpoint, apply the
   CHANGELOG `Unreleased` -> dated convention; do not wholesale-copy CHANGELOG).
3. Do not import source badge counts into swarm badge endpoints unless a
   separate source-of-truth policy explicitly says to do so.

## Release-truth mapping

Each release transition updates exactly one authority record in
[`policy/release-truth.toml`](../../policy/release-truth.toml) with its proof
artifact. The standalone `cargo run --locked -p xtask -- check-release-truth`
checker stays unwired; this table is the paper integration. Tag creation and
GitHub Release publication each require a separate explicit go.

`public_source_commit` is recorded when the source promotion commit is known
(release prep, before tag creation) so the tag proof reads a current value;
the synchronization row re-verifies it against the receipt.

| Transition | Release-truth field(s) | Required proof artifact | Explicit-go gate |
|---|---|---|---|
| Crate publication | `[crates_io] version`, `unsafe_review_core`, `unsafe_review_cli`, `unsafe_review` | crates.io index entries at the release version plus the `crates-publish` workflow run summary (dry-run and publish runs); on the break-glass manual fallback, the source publication receipt recording the crates.io versions | — |
| Tag creation | `[tag] exists`, `[tag] target` | Source tag listing showing `v<current>` exists and points at `public_source_commit` | Separate explicit go before creating the tag |
| GitHub Release publication | `[github_release] exists`, `[github_release] published_at` | GitHub Release page for `v<current>` with its published timestamp | Separate explicit go before publishing the Release |
| Installed smoke | `installed_smoke_receipt` | Installed-binary smoke receipt (SHA-256 of the installed CLI plus the smoke outputs recorded in the publication receipt) | — |
| Source/swarm synchronization | `public_source_commit`, `[workbench]` (`workspace_version` is recorded as-is and must not be bumped to match the release) | Source publication receipt plus the swarm mirror PR advancing the `policy/source-sync.toml` checkpoint | — |

## Boundary

A crates.io patch release does not prove memory safety, UB-free status,
Miri-clean status, site execution, witness success, calibrated precision/recall,
or policy readiness. It does not execute witnesses, post comments, edit source,
or enforce blocking policy by default.
