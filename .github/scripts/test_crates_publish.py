#!/usr/bin/env python3
"""Deterministic negative controls for the crates-publish helper.

Publisher controls mock commands, Git history, GitHub evidence, and registry
responses at the helper boundary; no network, Cargo upload, or credential is
used. A separate real-Cargo regression builds minimal package archives from
two commits with identical package inputs to prove they differ because Cargo
embeds the commit SHA in `.cargo_vcs_info.json`, and that publishing must
reproduce archives from the exact qualified package source commit.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("crates_publish.py")
WORKFLOW = Path(__file__).resolve().parents[1] / "workflows" / "crates-publish.yml"
SPEC = importlib.util.spec_from_file_location("crates_publish_under_test", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

HEAD = "a" * 40
QUALIFIED = "b" * 40
PR_HEAD = "c" * 40
MERGE = "d" * 40
TREE = "e" * 40
QUALIFIED_TREE = "f" * 40
VERSION = "0.6.0"
REVIEWER = "EffortlessSteven"
REQUIRED_CHECK = "Unsafe Review Rust Result"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeRunner:
    def __init__(self, root: Path):
        self.root = root
        self.head = HEAD
        self.trees = {HEAD: TREE, QUALIFIED: QUALIFIED_TREE, PR_HEAD: TREE, MERGE: TREE}
        self.ancestors = {
            HEAD: {HEAD, QUALIFIED, PR_HEAD, MERGE},
            QUALIFIED: {QUALIFIED},
            PR_HEAD: {PR_HEAD},
            MERGE: {MERGE, PR_HEAD, QUALIFIED},
        }
        self.diffs = {}
        self.missing_commits = set()
        self.status = ""
        self.listings = {}
        self.dirty_listings = {}
        self.publish_script = {}
        self.registry = None
        self.calls = []
        self.cwds = []
        self.forbid_publish = False

    def run(self, argv, *, cwd: Path, env=None, timeout=600):
        self.calls.append(list(argv))
        self.cwds.append((list(argv), Path(cwd)))
        if argv[:3] == ["git", "rev-parse", "--verify"]:
            target = argv[3]
            if target.endswith("^{commit}"):
                commit = target[: -len("^{commit}")]
                if commit in self.missing_commits:
                    return self.done(argv, 1, "", "unknown commit")
                return self.done(argv, 0, commit + "\n")
            return self.done(argv, 1, "", "unknown object")
        if argv[:2] == ["git", "rev-parse"]:
            target = argv[2]
            if target == "HEAD":
                return self.done(argv, 0, self.head + "\n")
            if target == "HEAD^{tree}":
                return self.done(argv, 0, self.trees[self.head] + "\n")
            if target.endswith("^{commit}"):
                commit = target[: -len("^{commit}")]
                if commit in self.missing_commits:
                    return self.done(argv, 1, "", "unknown commit")
                return self.done(argv, 0, commit + "\n")
            if target.endswith("^{tree}"):
                commit = target[: -len("^{tree}")]
                if commit in self.missing_commits or commit not in self.trees:
                    return self.done(argv, 1, "", "unknown commit")
                return self.done(argv, 0, self.trees[commit] + "\n")
        if argv[:3] == ["git", "status", "--porcelain"]:
            return self.done(argv, 0, self.status)
        if argv[:3] == ["git", "merge-base", "--is-ancestor"]:
            base, target = argv[3], argv[4]
            return self.done(argv, 0 if base in self.ancestors.get(target, set()) else 1)
        if argv[:2] == ["git", "diff"]:
            base, target = argv[3], argv[4]
            return self.done(argv, 0, self.diffs.get((base, target), ""))
        if argv[:2] == ["cargo", "package"]:
            crate = argv[argv.index("-p") + 1]
            listing = self.dirty_listings.get(crate, self.listings.get(crate))
            if listing is None:
                return self.done(argv, 1, "", "no fake listing")
            return self.done(argv, 0, "\n".join(listing) + "\n")
        if argv[:2] == ["cargo", "publish"]:
            crate = argv[argv.index("-p") + 1]
            if self.forbid_publish:
                raise AssertionError(f"dry-run attempted upload: {argv}")
            action = self.publish_script.get(crate, "success")
            if callable(action):
                result = action(crate, argv)
            else:
                result = action.pop(0) if isinstance(action, list) else action
            if callable(result):
                result = result(crate, argv)
            if result == "success":
                if self.registry is not None:
                    package = self.registry.package(crate)
                    self.registry.publish(
                        crate, package["archive_sha256"], visible_after=0
                    )
                return self.done(argv, 0, "published")
            if isinstance(result, dict):
                if result.get("publish_visible"):
                    package = self.registry.package(crate)
                    self.registry.publish(
                        crate,
                        package["archive_sha256"],
                        visible_after=result.get("visible_after", 0),
                    )
                return self.done(
                    argv,
                    result.get("exit", 1),
                    result.get("stdout", ""),
                    result.get("stderr", "upload failed"),
                )
            return self.done(argv, 1, "", "upload failed")
        raise AssertionError(f"unexpected command: {argv}")

    @staticmethod
    def done(argv, code, stdout="", stderr=""):
        return subprocess.CompletedProcess(argv, code, stdout, stderr)


class FakeGitHub:
    def __init__(self):
        self.pull = {
            "merged": True,
            "state": "closed",
            "merge_commit_sha": HEAD,
            "head": {"sha": PR_HEAD},
            "user": {"login": "candidate-author"},
            "base": {
                "ref": "main",
                "repo": {"full_name": "EffortlessMetrics/unsafe-review"},
            },
        }
        self.reviews = [
            {
                "id": 101,
                "state": "APPROVED",
                "user": {"login": REVIEWER, "type": "User"},
                "commit_id": PR_HEAD,
            }
        ]
        self.checks = {
            PR_HEAD: [
                {
                    "id": 201,
                    "name": REQUIRED_CHECK,
                    "head_sha": PR_HEAD,
                    "status": "completed",
                    "conclusion": "success",
                }
            ],
            HEAD: [
                {
                    "id": 202,
                    "name": REQUIRED_CHECK,
                    "head_sha": HEAD,
                    "status": "completed",
                    "conclusion": "success",
                }
            ],
        }

    def get_json(self, path: str):
        if path.startswith("/pulls/") and "/reviews" not in path:
            return copy.deepcopy(self.pull)
        if "/reviews" in path:
            return copy.deepcopy(self.reviews)
        if "/check-runs" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            return {"check_runs": copy.deepcopy(self.checks.get(sha, []))}
        raise AssertionError(f"unexpected GitHub path {path}")


class FakeRegistry:
    def __init__(self, packages, initial=None, visible_after=None):
        self.packages = {package["name"]: package for package in packages}
        self.entries_map = copy.deepcopy(initial or {})
        self.visible_after = visible_after or {}
        self.polls_remaining = {}

    def package(self, crate):
        return self.packages[crate]

    def publish(self, crate, checksum, *, visible_after=0):
        self.entries_map.setdefault(crate, {})[VERSION] = {
            "vers": VERSION,
            "cksum": checksum,
            "yanked": False,
        }
        self.polls_remaining[crate] = max(
            visible_after, self.visible_after.get(crate, 0)
        )

    def entries(self, crate):
        remaining = self.polls_remaining.get(crate, 0)
        if remaining > 0:
            self.polls_remaining[crate] = remaining - 1
            return {}
        return self.entries_map.get(crate, {})


def make_fixture(root: Path):
    (root / "crates" / "unsafe-review-core" / "src").mkdir(parents=True)
    (root / "crates" / "unsafe-review-cli" / "src").mkdir(parents=True)
    (root / "crates" / "unsafe-review" / "src").mkdir(parents=True)
    manifests = {
        "unsafe-review-core": f'[package]\nname = "unsafe-review-core"\nversion = "{VERSION}"\n',
        "unsafe-review-cli": (
            f'[package]\nname = "unsafe-review-cli"\nversion = "{VERSION}"\n\n'
            f'[dependencies]\nunsafe-review-core = {{ path = "../unsafe-review-core", version = "{VERSION}" }}\n'
        ),
        "unsafe-review": (
            f'[package]\nname = "unsafe-review"\nversion = "{VERSION}"\n\n'
            f'[dependencies]\nunsafe-review-cli = {{ path = "../unsafe-review-cli", version = "{VERSION}" }}\n'
            f'unsafe-review-core = {{ path = "../unsafe-review-core", version = "{VERSION}" }}\n'
        ),
    }
    listings = {}
    packages = []
    for crate in MODULE.PACKAGES:
        crate_dir = root / "crates" / crate
        (crate_dir / "Cargo.toml").write_text(manifests[crate], encoding="utf-8")
        (crate_dir / "README.md").write_text(f"# {crate}\n", encoding="utf-8")
        (crate_dir / "LICENSE-MIT").write_text("MIT\n", encoding="utf-8")
        (crate_dir / "src" / "lib.rs").write_text("pub fn x() {}\n", encoding="utf-8")
        names = sorted(
            [
                ".cargo_vcs_info.json",
                "Cargo.toml",
                "Cargo.toml.orig",
                "Cargo.lock",
                "README.md",
                "LICENSE-MIT",
                "src/lib.rs",
            ]
        )
        listings[crate] = names
        dependencies = {
            "unsafe-review-cli": {"unsafe-review-core": VERSION},
            "unsafe-review": {
                "unsafe-review-core": VERSION,
                "unsafe-review-cli": VERSION,
            },
        }.get(crate, {})
        packages.append(
            {
                "name": crate,
                "version": VERSION,
                "archive_sha256": sha256(f"{crate}-archive".encode()),
                "file_count": len(names),
                "list_sha256": MODULE.canonical_names_sha256(names),
                "content_sha256": sha256(f"{crate}-content".encode()),
                "repo_content_sha256": MODULE.repo_content_sha256(
                    root, crate, names, error_type=MODULE.PreflightError
                ),
                "normalized_manifest_sha256": sha256(f"{crate}-normalized".encode()),
                "dependencies": dependencies,
            }
        )
    lock_text = "version = 3\n\n"
    for crate in MODULE.PACKAGES:
        lock_text += (
            f'[[package]]\nname = "{crate}"\nversion = "{VERSION}"\n\n'
        )
    (root / "Cargo.lock").write_text(lock_text, encoding="utf-8")
    manifest = {
        "schema": MODULE.MANIFEST_SCHEMA,
        "version": VERSION,
        "qualified_package_source_sha": QUALIFIED,
        "qualified_package_source_tree": QUALIFIED_TREE,
        "lockfile_sha256": sha256((root / "Cargo.lock").read_bytes()),
        "toolchain": "rustc 1.98.1 (fixture)",
        "package_input_paths": list(MODULE.PACKAGE_INPUT_PATHS),
        "packages": packages,
        "package_proof_sha256": sha256(b"package-proof"),
        "pull_request": 586,
        "independent_reviewer": REVIEWER,
        "required_check": REQUIRED_CHECK,
    }
    manifest_path = root / "candidate-manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest, manifest_path, listings


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.manifest, self.manifest_path, self.listings = make_fixture(self.root)
        self.manifest_sha = sha256(self.manifest_path.read_bytes())
        self.runner = FakeRunner(self.root)
        self.runner.listings = self.listings
        self.runner.ancestors[HEAD] = {HEAD, QUALIFIED, PR_HEAD}
        self.github = FakeGitHub()
        self.qualified_checkout = self.root / "qualified-package-source"
        self.qualified_checkout.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def fake_archive_verifier(self, *, repo, qualified_source, manifest, version, runner):
        return {
            "result": "reproduced_matching_manifest",
            "qualified_package_source_sha": qualified_source,
            "qualified_package_source_tree": manifest["qualified_package_source_tree"],
            "qualified_package_checkout": str(self.qualified_checkout),
            "temporary_git_worktree": None,
            "work_dir": None,
            "toolchain": {
                "rustc": manifest["toolchain"],
                "cargo": "cargo 1.98.1 (fixture)",
            },
            "archives": {
                package["name"]: {
                    "archive_sha256": package["archive_sha256"],
                    "file_count": package["file_count"],
                    "matches_manifest": True,
                }
                for package in manifest["packages"]
            },
        }

    def context(self, mutate_manifest=None, mutate_runner=None, archive_verifier=None):
        if mutate_manifest is not None:
            manifest = copy.deepcopy(self.manifest)
            mutate_manifest(manifest)
            self.manifest_path.write_text(
                json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
            )
            self.manifest_sha = sha256(self.manifest_path.read_bytes())
        if mutate_runner is not None:
            mutate_runner(self.runner)
        return MODULE.preflight(
            repo=self.root,
            expected_sha=HEAD,
            manifest_path=self.manifest_path,
            manifest_sha256=self.manifest_sha,
            version=VERSION,
            repository="EffortlessMetrics/unsafe-review",
            runner=self.runner,
            github=self.github,
            archive_verifier=archive_verifier or self.fake_archive_verifier,
        )

    def registry(self, initial=None, **kwargs):
        return FakeRegistry(self.manifest["packages"], initial=initial, **kwargs)


class PreflightControls(BaseCase):
    def test_exact_candidate_preflight_passes(self):
        context = self.context()
        self.assertEqual(context["identities"]["publish_source_sha"], HEAD)
        self.assertEqual(context["evidence"]["review_state"], "APPROVED")
        self.assertEqual(context["evidence"]["review_id"], 101)

    def test_wrong_source_sha_refuses_before_upload(self):
        with self.assertRaises(MODULE.PreflightError):
            MODULE.preflight(
                repo=self.root,
                expected_sha="1" * 40,
                manifest_path=self.manifest_path,
                manifest_sha256=self.manifest_sha,
                version=VERSION,
                repository="EffortlessMetrics/unsafe-review",
                runner=self.runner,
                github=self.github,
            )
        self.assertFalse(any(argv[:2] == ["cargo", "publish"] for argv in self.runner.calls))

    def test_wrong_manifest_digest_refuses(self):
        with self.assertRaises(MODULE.PreflightError):
            MODULE.preflight(
                repo=self.root,
                expected_sha=HEAD,
                manifest_path=self.manifest_path,
                manifest_sha256="0" * 64,
                version=VERSION,
                repository="EffortlessMetrics/unsafe-review",
                runner=self.runner,
                github=self.github,
            )

    def test_malformed_manifest_refuses_before_upload(self):
        self.manifest_path.write_text("{not json", encoding="utf-8")
        self.manifest_sha = sha256(self.manifest_path.read_bytes())
        with self.assertRaises(MODULE.PreflightError):
            self.context()
        self.assertFalse(any(argv[:2] == ["cargo", "publish"] for argv in self.runner.calls))

    def test_package_input_drift_after_qualification_refuses(self):
        def mutate(runner):
            runner.diffs[(QUALIFIED, HEAD)] = "crates/unsafe-review-core/src/lib.rs\n"

        with self.assertRaises(MODULE.PreflightError) as caught:
            self.context(mutate_runner=mutate)
        self.assertIn("package inputs changed", str(caught.exception))

    def test_wrong_lockfile_refuses(self):
        (self.root / "Cargo.lock").write_text("version = 3\n", encoding="utf-8")

        def mutate(manifest):
            manifest["lockfile_sha256"] = "0" * 64

        with self.assertRaises(MODULE.PreflightError):
            self.context(mutate_manifest=mutate)

    def test_wrong_versions_and_dependency_pins_refuse(self):
        def bad_version(manifest):
            manifest["packages"][1]["version"] = "0.5.0"

        with self.assertRaises(MODULE.PreflightError):
            self.context(mutate_manifest=bad_version)

        cli_manifest = self.root / "crates" / "unsafe-review-cli" / "Cargo.toml"
        original = cli_manifest.read_text(encoding="utf-8")
        cli_manifest.write_text(
            original.replace(VERSION, "0.5.0", 1), encoding="utf-8"
        )
        try:
            with self.assertRaises(MODULE.PreflightError):
                self.context()
        finally:
            cli_manifest.write_text(original, encoding="utf-8")

    def test_unpinned_intra_workspace_dependency_refuses(self):
        cli_manifest = self.root / "crates" / "unsafe-review-cli" / "Cargo.toml"
        original = cli_manifest.read_text(encoding="utf-8")
        cli_manifest.write_text(
            original.replace(
                'unsafe-review-core = { path = "../unsafe-review-core", version = "0.6.0" }',
                'unsafe-review-core = { path = "../unsafe-review-core", version = "*" }',
            ),
            encoding="utf-8",
        )
        try:
            with self.assertRaises(MODULE.PreflightError) as caught:
                self.context()
            self.assertIn("unsafe-review-core", str(caught.exception))
        finally:
            cli_manifest.write_text(original, encoding="utf-8")

    def test_wrong_package_list_or_content_refuses(self):
        def mutate_listing(runner):
            runner.dirty_listings["unsafe-review-cli"] = (
                self.listings["unsafe-review-cli"][:-1] + ["src/extra.rs"]
            )

        with self.assertRaises(MODULE.PreflightError) as caught:
            self.context(mutate_runner=mutate_listing)
        self.assertIn("file list", str(caught.exception))

        def mutate_content(manifest):
            manifest["packages"][0]["repo_content_sha256"] = "0" * 64

        with self.assertRaises(MODULE.PreflightError) as caught:
            self.context(mutate_manifest=mutate_content)
        self.assertIn("source content", str(caught.exception))

    def test_missing_or_stale_independent_review_refuses(self):
        for reviews in (
            [],
            [
                {
                    "id": 1,
                    "state": "APPROVED",
                    "user": {"login": REVIEWER},
                    "commit_id": "9" * 40,
                }
            ],
            [
                {
                    "id": 2,
                    "state": "COMMENTED",
                    "user": {"login": REVIEWER},
                    "commit_id": PR_HEAD,
                }
            ],
            [
                {
                    "id": 3,
                    "state": "APPROVED",
                    "user": {"login": "candidate-author"},
                    "commit_id": PR_HEAD,
                }
            ],
        ):
            with self.subTest(reviews=reviews):
                self.github.reviews = reviews
                with self.assertRaises(MODULE.PreflightError):
                    self.context()

    def test_same_account_independent_review_manifest_refuses(self):
        def mutate(manifest):
            manifest["independent_reviewer"] = "candidate-author"

        self.github.reviews = [
            {
                "id": 31,
                "state": "APPROVED",
                "user": {"login": "candidate-author", "type": "User"},
                "commit_id": PR_HEAD,
            }
        ]
        with self.assertRaises(MODULE.PreflightError) as caught:
            self.context(mutate_manifest=mutate)
        self.assertIn("different from PR author", str(caught.exception))
        self.assertFalse(
            any(argv[:2] == ["cargo", "publish"] for argv in self.runner.calls)
        )

    def test_archive_identity_mismatch_refuses_before_upload(self):
        def mismatched_verifier(**kwargs):
            result = self.fake_archive_verifier(**kwargs)
            result["archives"]["unsafe-review-core"]["archive_sha256"] = "0" * 64
            return result

        with self.assertRaises(MODULE.PreflightError) as caught:
            self.context(archive_verifier=mismatched_verifier)
        self.assertIn("does not match approved manifest", str(caught.exception))
        self.assertFalse(
            any(argv[:2] == ["cargo", "publish"] for argv in self.runner.calls)
        )

        def failing_verifier(**kwargs):
            raise MODULE.PreflightError(
                "qualified package source reproduced archive mismatch; refusing before upload"
            )

        with self.assertRaises(MODULE.PreflightError):
            self.context(archive_verifier=failing_verifier)
        self.assertFalse(
            any(argv[:2] == ["cargo", "publish"] for argv in self.runner.calls)
        )

    def test_failed_required_check_refuses(self):
        self.github.checks[HEAD][0]["conclusion"] = "failure"
        with self.assertRaises(MODULE.PreflightError) as caught:
            self.context()
        self.assertIn("required check", str(caught.exception))

    def test_required_check_on_wrong_sha_refuses(self):
        self.github.checks[HEAD][0]["head_sha"] = PR_HEAD
        with self.assertRaises(MODULE.PreflightError):
            self.context()

    def test_unmerged_pr_refuses(self):
        self.github.pull["merged"] = False
        self.github.pull["state"] = "open"
        with self.assertRaises(MODULE.PreflightError):
            self.context()


class PublishControls(BaseCase):
    def setUp(self):
        super().setUp()
        self.packages = self.manifest["packages"]

    def test_no_components_published_publishes_core_cli_facade_in_order(self):
        registry = self.registry()
        self.runner.registry = registry
        context = self.context()
        result = MODULE.execute_publish(
            context,
            registry=registry,
            dry_run=False,
            runner=self.runner,
            env={"CARGO_REGISTRY_TOKEN": "fixture-token"},
            sleeper=lambda _: None,
            visibility_attempts=2,
            visibility_delay=0,
            repo=self.root,
        )
        self.assertTrue(result["complete_publication"])
        uploads = [
            argv[argv.index("-p") + 1]
            for argv in self.runner.calls
            if argv[:2] == ["cargo", "publish"]
        ]
        self.assertEqual(uploads, list(MODULE.PACKAGES))
        self.assertTrue(
            all(
                component["state"] == "published_matching_candidate"
                for component in result["components"]
            )
        )
        publish_cwds = [
            cwd
            for argv, cwd in self.runner.cwds
            if argv[:2] == ["cargo", "publish"]
        ]
        self.assertEqual(len(publish_cwds), 3)
        self.assertTrue(all(cwd == self.qualified_checkout for cwd in publish_cwds))

    def test_core_only_partial_skips_core_and_publishes_cli_facade(self):
        core = self.packages[0]
        registry = self.registry(
            initial={
                "unsafe-review-core": {
                    VERSION: {
                        "vers": VERSION,
                        "cksum": core["archive_sha256"],
                        "yanked": False,
                    }
                }
            }
        )
        self.runner.registry = registry
        context = self.context()
        result = MODULE.execute_publish(
            context,
            registry=registry,
            dry_run=False,
            runner=self.runner,
            env={"CARGO_REGISTRY_TOKEN": "fixture-token"},
            sleeper=lambda _: None,
            visibility_attempts=2,
            visibility_delay=0,
            repo=self.root,
        )
        uploads = [
            argv[argv.index("-p") + 1]
            for argv in self.runner.calls
            if argv[:2] == ["cargo", "publish"]
        ]
        self.assertEqual(uploads, ["unsafe-review-cli", "unsafe-review"])
        self.assertTrue(result["complete_publication"])

    def test_core_and_cli_partial_publishes_only_facade(self):
        registry = self.registry(
            initial={
                "unsafe-review-core": {
                    VERSION: {
                        "vers": VERSION,
                        "cksum": self.packages[0]["archive_sha256"],
                        "yanked": False,
                    }
                },
                "unsafe-review-cli": {
                    VERSION: {
                        "vers": VERSION,
                        "cksum": self.packages[1]["archive_sha256"],
                        "yanked": False,
                    }
                },
            }
        )
        self.runner.registry = registry
        context = self.context()
        MODULE.execute_publish(
            context,
            registry=registry,
            dry_run=False,
            runner=self.runner,
            env={"CARGO_REGISTRY_TOKEN": "fixture-token"},
            sleeper=lambda _: None,
            visibility_attempts=2,
            visibility_delay=0,
            repo=self.root,
        )
        uploads = [
            argv[argv.index("-p") + 1]
            for argv in self.runner.calls
            if argv[:2] == ["cargo", "publish"]
        ]
        self.assertEqual(uploads, ["unsafe-review"])

    def test_all_three_matching_makes_no_upload(self):
        registry = self.registry(
            initial={
                package["name"]: {
                    VERSION: {
                        "vers": VERSION,
                        "cksum": package["archive_sha256"],
                        "yanked": False,
                    }
                }
                for package in self.packages
            }
        )
        context = self.context()
        result = MODULE.execute_publish(
            context,
            registry=registry,
            dry_run=False,
            runner=self.runner,
            env={},
            sleeper=lambda _: None,
            visibility_attempts=2,
            visibility_delay=0,
            repo=self.root,
        )
        self.assertTrue(result["complete_publication"])
        self.assertFalse(any(argv[:2] == ["cargo", "publish"] for argv in self.runner.calls))

    def test_existing_conflicting_checksum_stops_before_upload(self):
        registry = self.registry(
            initial={
                "unsafe-review-core": {
                    VERSION: {
                        "vers": VERSION,
                        "cksum": "0" * 64,
                        "yanked": False,
                    }
                }
            }
        )
        context = self.context()
        with self.assertRaises(MODULE.PublishError) as caught:
            MODULE.execute_publish(
                context,
                registry=registry,
                dry_run=False,
                runner=self.runner,
                env={"CARGO_REGISTRY_TOKEN": "fixture-token"},
                sleeper=lambda _: None,
                visibility_attempts=2,
                visibility_delay=0,
                repo=self.root,
            )
        self.assertEqual(caught.exception.classification, "conflicting_or_unverifiable")
        self.assertFalse(any(argv[:2] == ["cargo", "publish"] for argv in self.runner.calls))

    def test_registry_unavailable_is_unverifiable_not_not_published(self):
        class BrokenRegistry:
            def entries(self, crate):
                raise MODULE.RegistryUnavailable("index unavailable")

        context = self.context()
        with self.assertRaises(MODULE.PublishError) as caught:
            MODULE.execute_publish(
                context,
                registry=BrokenRegistry(),
                dry_run=False,
                runner=self.runner,
                env={"CARGO_REGISTRY_TOKEN": "fixture-token"},
                sleeper=lambda _: None,
                repo=self.root,
            )
        self.assertEqual(caught.exception.classification, "conflicting_or_unverifiable")

    def test_missing_credential_fails_before_upload(self):
        registry = self.registry()
        context = self.context()
        with self.assertRaises(MODULE.PublishError) as caught:
            MODULE.execute_publish(
                context,
                registry=registry,
                dry_run=False,
                runner=self.runner,
                env={},
                sleeper=lambda _: None,
                repo=self.root,
            )
        self.assertEqual(caught.exception.classification, "missing_credential")
        self.assertFalse(any(argv[:2] == ["cargo", "publish"] for argv in self.runner.calls))

    def test_visibility_polling_is_bounded_and_does_not_upload_dependent(self):
        registry = self.registry(visible_after={"unsafe-review-core": 5})
        self.runner.registry = registry
        context = self.context()
        sleeps = []
        with self.assertRaises(MODULE.PublishError) as caught:
            MODULE.execute_publish(
                context,
                registry=registry,
                dry_run=False,
                runner=self.runner,
                env={"CARGO_REGISTRY_TOKEN": "fixture-token"},
                sleeper=sleeps.append,
                visibility_attempts=3,
                visibility_delay=7,
                repo=self.root,
            )
        self.assertEqual(
            caught.exception.classification, "publication_pending_visibility"
        )
        uploads = [
            argv[argv.index("-p") + 1]
            for argv in self.runner.calls
            if argv[:2] == ["cargo", "publish"]
        ]
        self.assertEqual(uploads, ["unsafe-review-core"])
        self.assertEqual(sleeps, [7, 7])

    def test_dependency_visibility_error_waits_then_retries_bounded(self):
        registry = self.registry()
        self.runner.registry = registry

        def first_visibility_error(crate, argv):
            return {
                "exit": 1,
                "stderr": "failed to select a version for the requirement `unsafe-review-core = \"^0.6.0\"`",
                "publish_visible": False,
            }

        def second_success(crate, argv):
            return "success"

        self.runner.publish_script = {
            "unsafe-review-cli": [first_visibility_error, second_success]
        }
        context = self.context()
        result = MODULE.execute_publish(
            context,
            registry=registry,
            dry_run=False,
            runner=self.runner,
            env={"CARGO_REGISTRY_TOKEN": "fixture-token"},
            sleeper=lambda _: None,
            visibility_attempts=2,
            visibility_delay=0,
            repo=self.root,
        )
        self.assertTrue(result["complete_publication"])
        cli_calls = [
            argv
            for argv in self.runner.calls
            if argv[:3] == ["cargo", "publish", "-p"] and argv[3] == "unsafe-review-cli"
        ]
        self.assertEqual(len(cli_calls), 2)

    def test_non_visibility_upload_failure_is_not_retried(self):
        registry = self.registry()
        self.runner.registry = registry
        self.runner.publish_script = {
            "unsafe-review-core": {
                "exit": 1,
                "stderr": "error: 401 Unauthorized; token rejected",
            }
        }
        context = self.context()
        with self.assertRaises(MODULE.PublishError) as caught:
            MODULE.execute_publish(
                context,
                registry=registry,
                dry_run=False,
                runner=self.runner,
                env={"CARGO_REGISTRY_TOKEN": "fixture-token"},
                sleeper=lambda _: None,
                visibility_attempts=2,
                visibility_delay=0,
                repo=self.root,
            )
        self.assertEqual(caught.exception.classification, "authorization")
        uploads = [
            argv
            for argv in self.runner.calls
            if argv[:3] == ["cargo", "publish", "-p"]
        ]
        self.assertEqual(len(uploads), 1)
        self.assertFalse(
            any(argv[3] == "unsafe-review-cli" for argv in uploads)
        )

    def test_ambiguous_upload_response_checks_registry_before_retry(self):
        registry = self.registry()
        self.runner.registry = registry
        self.runner.publish_script = {
            "unsafe-review-core": {
                "exit": 1,
                "stderr": "connection reset while uploading",
                "publish_visible": True,
                "visible_after": 1,
            }
        }
        context = self.context()
        result = MODULE.execute_publish(
            context,
            registry=registry,
            dry_run=False,
            runner=self.runner,
            env={"CARGO_REGISTRY_TOKEN": "fixture-token"},
            sleeper=lambda _: None,
            visibility_attempts=3,
            visibility_delay=0,
            repo=self.root,
        )
        self.assertTrue(result["complete_publication"])
        core_uploads = [
            argv
            for argv in self.runner.calls
            if argv[:3] == ["cargo", "publish", "-p"] and argv[3] == "unsafe-review-core"
        ]
        self.assertEqual(len(core_uploads), 1)

    def test_lost_upload_response_with_no_remote_component_fails_not_retries(self):
        registry = self.registry()
        self.runner.registry = registry
        self.runner.publish_script = {
            "unsafe-review-core": {
                "exit": 1,
                "stderr": "connection reset while uploading",
                "publish_visible": False,
            }
        }
        context = self.context()
        with self.assertRaises(MODULE.PublishError):
            MODULE.execute_publish(
                context,
                registry=registry,
                dry_run=False,
                runner=self.runner,
                env={"CARGO_REGISTRY_TOKEN": "fixture-token"},
                sleeper=lambda _: None,
                visibility_attempts=2,
                visibility_delay=0,
                repo=self.root,
            )
        core_uploads = [
            argv
            for argv in self.runner.calls
            if argv[:3] == ["cargo", "publish", "-p"] and argv[3] == "unsafe-review-core"
        ]
        self.assertEqual(len(core_uploads), 1)

    def test_dry_run_never_calls_upload(self):
        registry = self.registry()
        self.runner.forbid_publish = True
        context = self.context()
        result = MODULE.execute_publish(
            context,
            registry=registry,
            dry_run=True,
            runner=self.runner,
            env={},
            sleeper=lambda _: None,
            repo=self.root,
        )
        self.assertFalse(result["complete_publication"])
        self.assertEqual(result["result"], "dry_run_preflight_ok")
        self.assertTrue(all(component["state"] == "not_published" for component in result["components"]))
        self.assertFalse(any(argv[:2] == ["cargo", "publish"] for argv in self.runner.calls))
        summary = MODULE.render_summary(context, result, dry_run=True)
        self.assertIn("no upload was performed", summary)
        self.assertIn("reproduced all three approved", summary)
        self.assertIn("not an installation or consumer proof", summary)
        self.assertNotIn("crates-publish completed", summary)

    def test_only_all_three_matching_produces_complete_publication_receipt(self):
        registry = self.registry(visible_after={"unsafe-review": 5})
        self.runner.registry = registry
        context = self.context()
        with self.assertRaises(MODULE.PublishError):
            MODULE.execute_publish(
                context,
                registry=registry,
                dry_run=False,
                runner=self.runner,
                env={"CARGO_REGISTRY_TOKEN": "fixture-token"},
                sleeper=lambda _: None,
                visibility_attempts=2,
                visibility_delay=0,
                repo=self.root,
            )
        # The helper never returns a result object on a partial/failed train;
        # main() writes a receipt only after a complete result.
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("if args.receipt_out:", source)
        self.assertLess(
            source.index("result = execute_publish("),
            source.index("receipt = build_receipt("),
        )


class OfflineCargoRunner(MODULE.CommandRunner):
    """Real command runner with Cargo network disabled for the fixture test."""

    def run(self, argv, *, cwd: Path, env=None, timeout=600):
        effective = dict(env or {})
        effective["CARGO_NET_OFFLINE"] = "true"
        effective["CARGO_INCREMENTAL"] = "0"
        return super().run(argv, cwd=cwd, env=effective, timeout=timeout)


@unittest.skipUnless(
    shutil.which("git") and shutil.which("cargo") and shutil.which("rustc"),
    "requires real git, cargo, and rustc",
)
class RealPackagingControls(unittest.TestCase):
    """Real Cargo packaging across two commits with identical package inputs."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.runner = OfflineCargoRunner()
        self.worktrees = []

    def tearDown(self):
        for path in self.worktrees:
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(path)],
                cwd=self.repo,
                capture_output=True,
                text=True,
            )
        self.temp.cleanup()

    def run_ok(self, argv, cwd=None, env=None):
        effective = os.environ.copy()
        if env:
            effective.update(env)
        result = subprocess.run(
            argv,
            cwd=cwd or self.repo,
            env=effective,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"command failed: {argv}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        return result.stdout.strip()

    def commit_fixture(self):
        workspace = (
            "[workspace]\n"
            'resolver = "2"\n'
            'members = ["crates/unsafe-review-core", "crates/unsafe-review-cli", "crates/unsafe-review"]\n'
        )
        manifests = {
            "unsafe-review-core": (
                '[package]\nname = "unsafe-review-core"\nversion = "0.6.0"\n'
                'edition = "2021"\nlicense = "MIT"\ndescription = "fixture core"\n'
            ),
            "unsafe-review-cli": (
                '[package]\nname = "unsafe-review-cli"\nversion = "0.6.0"\n'
                'edition = "2021"\nlicense = "MIT"\ndescription = "fixture cli"\n\n'
                "[dependencies]\n"
                'unsafe-review-core = { path = "../unsafe-review-core", version = "0.6.0" }\n'
            ),
            "unsafe-review": (
                '[package]\nname = "unsafe-review"\nversion = "0.6.0"\n'
                'edition = "2021"\nlicense = "MIT"\ndescription = "fixture facade"\n\n'
                "[dependencies]\n"
                'unsafe-review-core = { path = "../unsafe-review-core", version = "0.6.0" }\n'
                'unsafe-review-cli = { path = "../unsafe-review-cli", version = "0.6.0" }\n'
            ),
        }
        sources = {
            "unsafe-review-core": 'pub fn core_id() -> &\'static str { "core" }\n',
            "unsafe-review-cli": (
                "pub fn cli_id() -> &'static str { unsafe_review_core::core_id() }\n"
            ),
            "unsafe-review": (
                "pub fn facade_id() -> &'static str { unsafe_review_cli::cli_id() }\n"
            ),
        }
        (self.repo / "Cargo.toml").write_text(workspace, encoding="utf-8")
        for crate in MODULE.PACKAGES:
            crate_dir = self.repo / "crates" / crate
            (crate_dir / "src").mkdir(parents=True)
            (crate_dir / "Cargo.toml").write_text(
                manifests[crate], encoding="utf-8"
            )
            (crate_dir / "src" / "lib.rs").write_text(
                sources[crate], encoding="utf-8"
            )
            (crate_dir / "README.md").write_text(f"# {crate}\n", encoding="utf-8")
            (crate_dir / "LICENSE-MIT").write_text("MIT\n", encoding="utf-8")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "note.txt").write_text("first\n", encoding="utf-8")
        self.run_ok(
            ["cargo", "generate-lockfile", "--offline"], env={"CARGO_NET_OFFLINE": "true"}
        )
        self.run_ok(["git", "init", "-q"])
        self.run_ok(["git", "config", "user.email", "fixture@example.invalid"])
        self.run_ok(["git", "config", "user.name", "Fixture"])
        self.run_ok(["git", "add", "-A"])
        self.run_ok(["git", "commit", "-q", "-m", "qualified package inputs"])
        qualified = self.run_ok(["git", "rev-parse", "HEAD"])
        (self.repo / "docs" / "note.txt").write_text("second\n", encoding="utf-8")
        self.run_ok(["git", "add", "docs/note.txt"])
        self.run_ok(["git", "commit", "-q", "-m", "docs-only commit"])
        published = self.run_ok(["git", "rev-parse", "HEAD"])
        return qualified, published

    def toolchain(self):
        rustc = self.run_ok(["rustc", "--version"])
        cargo = self.run_ok(["cargo", "--version"])
        return rustc, cargo

    def manifest_for(self, observed, qualified, tree, lockfile_sha, rustc_version):
        dependencies = {
            "unsafe-review-core": {},
            "unsafe-review-cli": {"unsafe-review-core": VERSION},
            "unsafe-review": {
                "unsafe-review-cli": VERSION,
                "unsafe-review-core": VERSION,
            },
        }
        return {
            "schema": MODULE.MANIFEST_SCHEMA,
            "version": VERSION,
            "qualified_package_source_sha": qualified,
            "qualified_package_source_tree": tree,
            "lockfile_sha256": lockfile_sha,
            "toolchain": rustc_version,
            "package_input_paths": list(MODULE.PACKAGE_INPUT_PATHS),
            "packages": [
                {
                    "name": crate,
                    "version": VERSION,
                    "archive_sha256": observed[crate]["archive_sha256"],
                    "file_count": observed[crate]["file_count"],
                    "list_sha256": observed[crate]["list_sha256"],
                    "content_sha256": observed[crate]["content_sha256"],
                    "repo_content_sha256": "0" * 64,
                    "normalized_manifest_sha256": observed[crate][
                        "normalized_manifest_sha256"
                    ],
                    "dependencies": dependencies[crate],
                }
                for crate in MODULE.PACKAGES
            ],
            "package_proof_sha256": "0" * 64,
            "pull_request": 586,
            "independent_reviewer": REVIEWER,
            "required_check": REQUIRED_CHECK,
        }

    def test_real_cargo_archives_differ_across_identical_input_commits_and_reproduce_from_qualified(self):
        qualified, published = self.commit_fixture()
        self.assertNotEqual(qualified, published)
        package_diff = self.run_ok(
            [
                "git",
                "diff",
                "--name-only",
                qualified,
                published,
                "--",
                *MODULE.PACKAGE_INPUT_PATHS,
            ]
        )
        self.assertEqual(package_diff, "")
        qualified_tree = self.run_ok(["git", "rev-parse", f"{qualified}^{{tree}}"])
        published_tree = self.run_ok(["git", "rev-parse", f"{published}^{{tree}}"])
        self.assertNotEqual(qualified_tree, published_tree)

        qualified_checkout = self.root / "qualified-checkout"
        self.worktrees.append(qualified_checkout)
        self.run_ok(
            ["git", "worktree", "add", "--detach", str(qualified_checkout), qualified]
        )
        rustc_version, _ = self.toolchain()
        observed_qualified = MODULE.inspect_package_archives(
            qualified_checkout,
            version=VERSION,
            expected_commit=qualified,
            runner=self.runner,
            work_dir=self.root / "inspect-qualified",
        )
        observed_published = MODULE.inspect_package_archives(
            self.repo,
            version=VERSION,
            expected_commit=published,
            runner=self.runner,
            work_dir=self.root / "inspect-published",
        )
        for crate in MODULE.PACKAGES:
            self.assertEqual(
                observed_qualified[crate]["cargo_vcs_info"]["git"]["sha1"],
                qualified,
            )
            self.assertEqual(
                observed_published[crate]["cargo_vcs_info"]["git"]["sha1"],
                published,
            )
            self.assertNotEqual(
                observed_qualified[crate]["archive_sha256"],
                observed_published[crate]["archive_sha256"],
                f"{crate} archive must differ when .cargo_vcs_info commit differs",
            )

        lockfile_sha = MODULE.sha256_file(qualified_checkout / "Cargo.lock")
        manifest = self.manifest_for(
            observed_qualified, qualified, qualified_tree, lockfile_sha, rustc_version
        )
        reproduction = None
        try:
            reproduction = MODULE.reproduce_qualified_archives(
                repo=self.repo,
                qualified_source=qualified,
                manifest=manifest,
                version=VERSION,
                runner=self.runner,
            )
            for crate in MODULE.PACKAGES:
                self.assertEqual(
                    reproduction["archives"][crate]["archive_sha256"],
                    observed_qualified[crate]["archive_sha256"],
                )
                self.assertTrue(
                    reproduction["archives"][crate]["matches_manifest"]
                )
        finally:
            MODULE.cleanup_archive_reproduction(reproduction, self.repo, self.runner)

        # Simulate the old defect: package from the publish commit while still
        # expecting the approved archive identities from the qualified commit.
        buggy_manifest = copy.deepcopy(manifest)
        buggy_manifest["qualified_package_source_sha"] = published
        buggy_manifest["qualified_package_source_tree"] = published_tree
        with self.assertRaises(MODULE.PreflightError) as caught:
            MODULE.reproduce_qualified_archives(
                repo=self.repo,
                qualified_source=published,
                manifest=buggy_manifest,
                version=VERSION,
                runner=self.runner,
            )
        self.assertIn("does not match approved manifest", str(caught.exception))


class WorkflowContract(unittest.TestCase):
    def test_workflow_calls_single_helper_with_pinned_subject_and_concurrency(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn(".github/scripts/crates_publish.py", text)
        self.assertIn("expected_source_sha", text)
        self.assertIn("manifest_sha256", text)
        self.assertIn("ref: ${{ inputs.expected_source_sha }}", text)
        self.assertIn("group: crates-publish", text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("GITHUB_SHA", text)
        self.assertNotIn("--no-verify", text)
        self.assertIn("--dry-run", text)
        self.assertIn("--publish", text)
        self.assertNotIn("cargo publish -p", text)
        self.assertLess(text.index("expected_source_sha"), text.index("actions/checkout@v7"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
