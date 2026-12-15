#!/usr/bin/env python3
"""Fail-closed preflight and resumable publisher for the source crates.

This is the single implementation used by `.github/workflows/crates-publish.yml`.
It refuses a candidate unless the exact expected source commit, approved package
qualification manifest digest, crate versions, intra-workspace dependency
versions, lockfile, package file inventories/source digests, live merged PR,
independent non-author APPROVED review on the reviewed commit, and required
check on the exact source commit all agree. Before any upload it also
materializes the exact qualified package source commit in a task-owned Git
worktree, reproduces the three `.crate` archives with Cargo, and verifies their
SHA-256 identities equal the approved manifest. Publication uploads from that
qualified package source, binds authorization to the accepted publish source
commit, and is component-state aware; it resumes only when existing registry
content matches the approved archive checksums.

It never uses `--no-verify`, never retries an upload blindly for every failure,
and never treats package listing as an installation proof. No witness, source
edit, or posting action is involved.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


PACKAGES = ("unsafe-review-core", "unsafe-review-cli", "unsafe-review")
PACKAGE_INPUT_PATHS = (
    "Cargo.toml",
    "Cargo.lock",
    "crates/unsafe-review-core",
    "crates/unsafe-review-cli",
    "crates/unsafe-review",
)
MANIFEST_SCHEMA = "unsafe-review/crates-publish-candidate/v1"
SYNTHETIC_ARCHIVE_FILES = frozenset(
    (".cargo_vcs_info.json", "Cargo.toml", "Cargo.lock")
)
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z0-9.-]+)?$")
USER_AGENT = "unsafe-review-crates-publish-preflight/1"


class PreflightError(RuntimeError):
    """The candidate is not admitted for publication; nothing was uploaded."""


class PublishError(RuntimeError):
    """A component publish or registry-state step failed closed."""

    def __init__(self, message: str, *, classification: str = "failed", states=None):
        super().__init__(message)
        self.classification = classification
        self.states = states or {}


class RegistryUnavailable(RuntimeError):
    """Registry state could not be determined; existing content is unverifiable."""


class GitHubUnavailable(RuntimeError):
    """Required evidence could not be read with the available authority."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def canonical_names_sha256(names: list[str]) -> str:
    return sha256_bytes(("\n".join(sorted(names)) + "\n").encode("utf-8"))


def repo_content_sha256(
    repo: Path, crate: str, listed_names: list[str], *, error_type
) -> str:
    lines = []
    for name in sorted(listed_names):
        if name in SYNTHETIC_ARCHIVE_FILES:
            continue
        if name == "Cargo.toml.orig":
            source_path = repo / "crates" / crate / "Cargo.toml"
        else:
            source_path = repo / "crates" / crate / name
        if not source_path.is_file():
            raise error_type(
                f"package file list for {crate} includes {name}, which is missing "
                "from the candidate checkout"
            )
        lines.append(f"{name}\0{sha256_file(source_path)}\n")
    return sha256_bytes("".join(lines).encode("utf-8"))


class CommandRunner:
    def run(
        self,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        timeout: int = 600,
    ) -> subprocess.CompletedProcess[str]:
        effective = os.environ.copy()
        if env:
            effective.update(env)
        return subprocess.run(
            argv,
            cwd=cwd,
            env=effective,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=timeout,
        )


def run_checked(
    runner, argv: list[str], *, cwd: Path, env=None, error_type=PreflightError
) -> subprocess.CompletedProcess[str]:
    try:
        result = runner.run(argv, cwd=cwd, env=env)
    except OSError as error:
        raise error_type(f"could not execute {' '.join(argv)}: {error}") from error
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[-800:]
        raise error_type(f"command failed ({result.returncode}): {' '.join(argv)}: {detail}")
    return result


class GitHubClient:
    def __init__(self, repository: str):
        self.repository = repository

    def get_json(self, path: str):
        if not path.startswith("/repos/"):
            path = f"/repos/{self.repository}{path}"
        url = f"https://api.github.com{path}"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        token = os.environ.get("CRATES_PUBLISH_API_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError) as error:
            raise GitHubUnavailable(
                f"GitHub evidence request {path} failed with available read authority: {error}"
            ) from error


class RegistryClient:
    def __init__(self):
        self._cache: dict[str, dict[str, dict]] = {}

    @staticmethod
    def index_prefix(crate: str) -> str:
        lowered = crate.lower()
        if len(lowered) >= 4:
            return f"{lowered[:2]}/{lowered[2:4]}/{lowered}"
        if len(lowered) == 3:
            return f"3/{lowered[0]}/{lowered}"
        if len(lowered) == 2:
            return f"2/{lowered}"
        return f"1/{lowered}"

    def entries(self, crate: str) -> dict[str, dict]:
        if crate in self._cache:
            return self._cache[crate]
        url = f"https://index.crates.io/{self.index_prefix(crate)}"
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as error:
            if error.code == 404:
                self._cache[crate] = {}
                return self._cache[crate]
            raise RegistryUnavailable(
                f"crates.io index lookup for {crate} returned HTTP {error.code}"
            ) from error
        except (urllib.error.URLError, OSError, UnicodeError) as error:
            raise RegistryUnavailable(
                f"crates.io index lookup for {crate} failed: {error}"
            ) from error
        entries: dict[str, dict] = {}
        for line in body.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError as error:
                raise RegistryUnavailable(
                    f"crates.io index entry for {crate} is malformed: {error}"
                ) from error
            version = item.get("vers")
            if isinstance(version, str):
                entries[version] = item
        self._cache[crate] = entries
        return entries


def parse_cargo_manifest(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise PreflightError(f"cannot parse {path.name}: {error}") from error


def dependency_tables(manifest: dict) -> list[dict]:
    tables = []
    deps = manifest.get("dependencies")
    if isinstance(deps, dict):
        tables.append(deps)
    targets = manifest.get("target")
    if isinstance(targets, dict):
        for target in targets.values():
            if isinstance(target, dict) and isinstance(target.get("dependencies"), dict):
                tables.append(target["dependencies"])
    return tables


def dependency_requirement(manifest: dict, dependency: str) -> str | None:
    for table in dependency_tables(manifest):
        if dependency in table:
            value = table[dependency]
            if isinstance(value, dict):
                version = value.get("version")
                if isinstance(version, str):
                    return version
            elif isinstance(value, str):
                return value
            return None
    return None


def verify_repository_inputs(
    repo: Path, expected_sha: str, manifest: dict, version: str, runner
) -> dict:
    head = run_checked(
        runner, ["git", "rev-parse", "HEAD"], cwd=repo
    ).stdout.strip().lower()
    if not SHA1_RE.fullmatch(head) or head != expected_sha:
        raise PreflightError(
            f"checked-out HEAD {head or 'unknown'} does not match expected source {expected_sha}"
        )
    head_tree = run_checked(
        runner, ["git", "rev-parse", "HEAD^{tree}"], cwd=repo
    ).stdout.strip().lower()
    status = run_checked(
        runner, ["git", "status", "--porcelain"], cwd=repo
    ).stdout.strip()
    if status:
        raise PreflightError("candidate checkout is dirty; refusing mixed source bytes")

    qualified_source = manifest.get("qualified_package_source_sha")
    qualified_tree = manifest.get("qualified_package_source_tree")
    if not isinstance(qualified_source, str) or not SHA1_RE.fullmatch(
        qualified_source.lower()
    ):
        raise PreflightError("manifest qualified_package_source_sha is not a full commit SHA")
    qualified_source = qualified_source.lower()
    if not isinstance(qualified_tree, str) or not SHA1_RE.fullmatch(qualified_tree.lower()):
        raise PreflightError("manifest qualified_package_source_tree is not a full tree SHA")
    qualified_tree = qualified_tree.lower()
    run_checked(
        runner,
        ["git", "rev-parse", "--verify", f"{qualified_source}^{{commit}}"],
        cwd=repo,
    )
    actual_qualified_tree = run_checked(
        runner, ["git", "rev-parse", f"{qualified_source}^{{tree}}"], cwd=repo
    ).stdout.strip().lower()
    if actual_qualified_tree != qualified_tree:
        raise PreflightError(
            "manifest qualified package source tree does not match the recorded commit"
        )

    def require_package_input_equivalence(base: str, target: str, label: str) -> None:
        if base == target:
            return
        ancestry = runner.run(
            ["git", "merge-base", "--is-ancestor", base, target],
            cwd=repo,
        )
        if ancestry.returncode != 0:
            raise PreflightError(
                f"{label}: commit {base} is not an ancestor of {target}"
            )
        diff = run_checked(
            runner,
            ["git", "diff", "--name-only", base, target, "--", *PACKAGE_INPUT_PATHS],
            cwd=repo,
        ).stdout.strip()
        if diff:
            changed = ", ".join(diff.splitlines()[:8])
            raise PreflightError(
                f"{label}: package inputs changed between {base} and {target}: {changed}"
            )

    require_package_input_equivalence(
        qualified_source, head, "qualified package source to publish source"
    )
    for crate in PACKAGES:
        manifest_path = repo / "crates" / crate / "Cargo.toml"
        data = parse_cargo_manifest(manifest_path)
        actual_version = data.get("package", {}).get("version")
        if actual_version != version:
            raise PreflightError(
                f"{crate} manifest version is {actual_version!r}, expected {version!r}"
            )
    core_req = dependency_requirement(
        parse_cargo_manifest(repo / "crates" / "unsafe-review-cli" / "Cargo.toml"),
        "unsafe-review-core",
    )
    if core_req is None or version not in core_req:
        raise PreflightError(
            f"unsafe-review-cli does not require unsafe-review-core {version}"
        )
    facade_manifest = parse_cargo_manifest(
        repo / "crates" / "unsafe-review" / "Cargo.toml"
    )
    for dependency in ("unsafe-review-core", "unsafe-review-cli"):
        req = dependency_requirement(facade_manifest, dependency)
        if req is None or version not in req:
            raise PreflightError(
                f"unsafe-review does not require {dependency} {version}"
            )

    lockfile_sha = sha256_file(repo / "Cargo.lock")
    expected_lock = manifest.get("lockfile_sha256")
    if not isinstance(expected_lock, str) or not SHA256_RE.fullmatch(expected_lock.lower()):
        raise PreflightError("manifest lockfile_sha256 is not a SHA-256 digest")
    if lockfile_sha != expected_lock.lower():
        raise PreflightError(
            f"Cargo.lock digest {lockfile_sha} does not match manifest {expected_lock}"
        )
    try:
        lock = tomllib.loads((repo / "Cargo.lock").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise PreflightError(f"cannot parse Cargo.lock: {error}") from error
    locked_versions = {}
    for entry in lock.get("package", []):
        if isinstance(entry, dict) and entry.get("name") in PACKAGES:
            locked_versions[entry["name"]] = entry.get("version")
    if set(locked_versions) != set(PACKAGES) or any(
        value != version for value in locked_versions.values()
    ):
        raise PreflightError(
            f"Cargo.lock workspace package versions disagree: {locked_versions}"
        )
    return {
        "publish_source_sha": head,
        "publish_source_tree": head_tree,
        "qualified_package_source_sha": qualified_source,
        "qualified_package_source_tree": qualified_tree,
        "lockfile_sha256": lockfile_sha,
    }


def verify_manifest_and_package_inventory(
    repo: Path, manifest: dict, version: str, runner
) -> dict:
    manifest_packages = manifest.get("packages")
    if not isinstance(manifest_packages, list) or [
        item.get("name") if isinstance(item, dict) else None for item in manifest_packages
    ] != list(PACKAGES):
        raise PreflightError("manifest must record core, CLI, and facade in dependency order")
    verified = {}
    for item in manifest_packages:
        crate = item["name"]
        if item.get("version") != version:
            raise PreflightError(
                f"manifest package {crate} version is {item.get('version')!r}, expected {version!r}"
            )
        for field in (
            "archive_sha256",
            "list_sha256",
            "content_sha256",
            "repo_content_sha256",
            "normalized_manifest_sha256",
        ):
            value = item.get(field)
            if not isinstance(value, str) or not SHA256_RE.fullmatch(value.lower()):
                raise PreflightError(f"manifest {crate} {field} is not a SHA-256 digest")
        listing = run_checked(
            runner,
            ["cargo", "package", "-p", crate, "--locked", "--list"],
            cwd=repo,
        )
        names = sorted(
            line.strip() for line in listing.stdout.splitlines() if line.strip()
        )
        if len(names) != item.get("file_count"):
            raise PreflightError(
                f"{crate} package file count {len(names)} does not match manifest {item.get('file_count')}"
            )
        if canonical_names_sha256(names) != item["list_sha256"].lower():
            raise PreflightError(
                f"{crate} package file list differs from approved manifest"
            )
        for required in ("Cargo.toml", "Cargo.toml.orig", "Cargo.lock", "README.md"):
            if required not in names:
                raise PreflightError(f"{crate} package inventory does not include {required}")
        if not any(name in names for name in ("LICENSE", "LICENSE-MIT")):
            raise PreflightError(f"{crate} package inventory does not include a license file")
        if repo_content_sha256(
            repo, crate, names, error_type=PreflightError
        ) != item["repo_content_sha256"].lower():
            raise PreflightError(
                f"{crate} package source content differs from approved manifest"
            )
        expected_dependencies = {
            "unsafe-review-cli": {"unsafe-review-core": "0.6.0"},
            "unsafe-review": {
                "unsafe-review-core": "0.6.0",
                "unsafe-review-cli": "0.6.0",
            },
        }.get(crate, {})
        expected_dependencies = {
            name: version for name in expected_dependencies
        }
        actual_dependencies = item.get("dependencies")
        if actual_dependencies != expected_dependencies:
            raise PreflightError(
                f"{crate} manifest dependency metadata {actual_dependencies} does not match {expected_dependencies}"
            )
        verified[crate] = {
            "name": crate,
            "version": version,
            "archive_sha256": item["archive_sha256"].lower(),
            "file_count": item["file_count"],
            "list_sha256": item["list_sha256"].lower(),
            "content_sha256": item["content_sha256"].lower(),
            "repo_content_sha256": item["repo_content_sha256"].lower(),
        }
    return verified


def fetch_reviews(github, pr_number: int) -> list:
    reviews = []
    for page in range(1, 11):
        batch = github.get_json(
            f"/pulls/{pr_number}/reviews?per_page=100&page={page}"
        )
        if not isinstance(batch, list):
            raise PreflightError("GitHub PR reviews evidence is malformed")
        reviews.extend(batch)
        if len(batch) < 100:
            return reviews
    raise PreflightError("GitHub PR review pagination exceeds bound")


def verify_github_evidence(
    repo: Path,
    expected_sha: str,
    manifest: dict,
    github,
    runner,
    *,
    repository: str,
    version: str,
) -> dict:
    history = run_checked(
        runner, ["git", "rev-parse", "HEAD^{tree}"], cwd=repo
    ).stdout.strip().lower()
    pr_number = manifest.get("pull_request")
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        raise PreflightError("manifest pull_request must be a positive integer")
    reviewer = manifest.get("independent_reviewer")
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise PreflightError("manifest independent_reviewer is required")
    required_check = manifest.get("required_check")
    if not isinstance(required_check, str) or not required_check.strip():
        raise PreflightError("manifest required_check is required")

    try:
        pull = github.get_json(f"/pulls/{pr_number}")
        if not isinstance(pull, dict):
            raise PreflightError("GitHub PR evidence is malformed")
        if pull.get("merged") is not True or pull.get("state") != "closed":
            raise PreflightError(
                f"source PR #{pr_number} is not merged; publication requires accepted integration"
            )
        merge_commit = str(pull.get("merge_commit_sha") or "").lower()
        if not SHA1_RE.fullmatch(merge_commit):
            raise PreflightError("merged source PR has no full merge_commit_sha")
        pr_head = str(pull.get("head", {}).get("sha") or "").lower()
        if not SHA1_RE.fullmatch(pr_head):
            raise PreflightError("source PR has no full head SHA")
        author = str(pull.get("user", {}).get("login") or "")
        if not author:
            raise PreflightError("source PR author login is unavailable")
        if str(pull.get("base", {}).get("ref") or "") != "main":
            raise PreflightError("source PR base is not main")
        base_repo = str(pull.get("base", {}).get("repo", {}).get("full_name") or "")
        if base_repo and base_repo.lower() != repository.lower():
            raise PreflightError("source PR repository does not match publish repository")
        pr_tree = run_checked(
            runner, ["git", "rev-parse", f"{pr_head}^{{tree}}"], cwd=repo
        ).stdout.strip().lower()
        if not SHA1_RE.fullmatch(pr_tree):
            raise PreflightError("source PR head tree is unavailable")
        reviews = fetch_reviews(github, pr_number)
        if reviewer.lower() == author.lower():
            raise PreflightError(
                "independent review requires independent_reviewer different from PR author"
            )
        approved = []
        for entry in reviews:
            if not isinstance(entry, dict):
                continue
            login = str(entry.get("user", {}).get("login") or "")
            if (
                login.lower() == reviewer.lower()
                and login.lower() != author.lower()
                and entry.get("user", {}).get("type") == "User"
                and entry.get("state") == "APPROVED"
                and str(entry.get("commit_id") or "").lower() == pr_head
            ):
                approved.append(entry)
        if not approved:
            raise PreflightError(
                f"no accepted independent APPROVED review by {reviewer} on exact PR head {pr_head}; "
                "candidate-authored or stale review does not admit publication"
            )
        reviewed = max(
            approved,
            key=lambda entry: (
                str(entry.get("submitted_at") or ""),
                int(entry.get("id") or 0),
            ),
        )

        def check_success(sha: str) -> dict:
            query = urllib.parse.urlencode(
                {"check_name": required_check, "per_page": "100"}
            )
            payload = github.get_json(f"/commits/{sha}/check-runs?{query}")
            runs = payload.get("check_runs") if isinstance(payload, dict) else None
            if not isinstance(runs, list):
                raise PreflightError("GitHub check-run evidence is malformed")
            passing = [
                run
                for run in runs
                if isinstance(run, dict)
                and run.get("name") == required_check
                and str(run.get("head_sha") or "").lower() == sha
                and run.get("status") == "completed"
                and run.get("conclusion") == "success"
            ]
            if not passing:
                raise PreflightError(
                    f"required check {required_check!r} did not succeed on exact commit {sha}"
                )
            return passing[-1]
    except GitHubUnavailable as error:
        raise PreflightError(str(error)) from error

    def verify_commit_and_equivalence(ref: str, label: str) -> str:
        if not SHA1_RE.fullmatch(ref):
            raise PreflightError(f"{label} is not a full commit SHA")
        run_checked(
            runner, ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=repo
        )
        if ref != expected_sha:
            if runner.run(
                ["git", "merge-base", "--is-ancestor", ref, expected_sha], cwd=repo
            ).returncode != 0:
                raise PreflightError(f"{label} {ref} is not an ancestor of publish source")
            diff = run_checked(
                runner,
                ["git", "diff", "--name-only", ref, expected_sha, "--", *PACKAGE_INPUT_PATHS],
                cwd=repo,
            ).stdout.strip()
            if diff:
                changed = ", ".join(diff.splitlines()[:8])
                raise PreflightError(
                    f"{label} package inputs differ from publish source: {changed}"
                )
        return ref

    verify_commit_and_equivalence(pr_head, "reviewed PR head")
    verify_commit_and_equivalence(merge_commit, "merged PR commit")
    pr_head_check = check_success(pr_head)
    publish_check = check_success(expected_sha)
    return {
        "pull_request": pr_number,
        "pr_author": author,
        "pr_head_sha": pr_head,
        "pr_head_tree": pr_tree,
        "merge_commit_sha": merge_commit,
        "independent_reviewer": reviewer,
        "review_id": reviewed.get("id"),
        "review_state": reviewed.get("state"),
        "review_commit_id": str(reviewed.get("commit_id") or "").lower(),
        "required_check": required_check,
        "pr_head_check_run_id": pr_head_check.get("id"),
        "publish_check_run_id": publish_check.get("id"),
        "publish_source_tree": history,
    }


def canonical_content_sha256(root: Path, names: list[str]) -> str:
    lines = []
    for name in sorted(names):
        path = root / name
        if path.is_file():
            lines.append(f"{name}\0{sha256_file(path)}\n")
    return sha256_bytes("".join(lines).encode("utf-8"))


def extract_archive(archive: Path, destination: Path, expected_root: str) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar.getmembers():
                name = member.name
                if not name:
                    continue
                parts = Path(name).parts
                if Path(name).is_absolute() or ".." in parts:
                    raise PreflightError(
                        f"unsafe archive member path in {archive}: {name}"
                    )
            tar.extractall(destination, filter="data")
    except (OSError, tarfile.TarError) as error:
        raise PreflightError(f"cannot extract package archive {archive}: {error}") from error
    package_dir = destination / expected_root
    if not package_dir.is_dir():
        raise PreflightError(
            f"archive {archive} does not contain expected root {expected_root}"
        )
    return package_dir


def write_cargo_checksum(package_dir: Path, archive_sha256: str) -> None:
    files = {}
    for path in sorted(package_dir.rglob("*")):
        if path.is_file() and path.name != ".cargo-checksum.json":
            files[path.relative_to(package_dir).as_posix()] = sha256_file(path)
    (package_dir / ".cargo-checksum.json").write_text(
        json.dumps(
            {"files": files, "package": archive_sha256}, separators=(",", ":")
        ),
        encoding="utf-8",
    )


def write_vendor_config(path: Path, vendor_dir: Path) -> None:
    quoted = json.dumps(vendor_dir.resolve().as_posix())
    path.write_text(
        "[source.crates-io]\nreplace-with = \"vendored-sources\"\n\n"
        "[source.vendored-sources]\n"
        f"directory = {quoted}\n",
        encoding="utf-8",
    )


def inspect_package_archives(
    checkout: Path,
    *,
    version: str,
    expected_commit: str,
    runner,
    work_dir: Path,
) -> dict:
    archives_dir = work_dir / "archives"
    stage_dir = work_dir / "stage"
    vendor_dir = work_dir / "vendor"
    target_package = work_dir / "target-package"
    for directory in (archives_dir, stage_dir, vendor_dir, target_package):
        directory.mkdir(parents=True, exist_ok=True)
    config_path = work_dir / "cargo-config.toml"
    run_checked(
        runner,
        ["cargo", "vendor", "--locked", str(vendor_dir)],
        cwd=checkout,
        env={"CARGO_TARGET_DIR": str(work_dir / "target-vendor")},
    )
    write_vendor_config(config_path, vendor_dir)
    observed = {}
    for crate in PACKAGES:
        run_checked(
            runner,
            [
                "cargo",
                "package",
                "-p",
                crate,
                "--locked",
                "--offline",
                "--config",
                str(config_path),
            ],
            cwd=checkout,
            env={"CARGO_TARGET_DIR": str(target_package)},
        )
        built_archive = target_package / "package" / f"{crate}-{version}.crate"
        if not built_archive.is_file():
            raise PreflightError(
                f"qualified package source {expected_commit} did not produce {built_archive}"
            )
        archive = archives_dir / built_archive.name
        shutil.copy2(built_archive, archive)
        archive_sha = sha256_file(archive)
        package_dir = extract_archive(archive, stage_dir, f"{crate}-{version}")
        vendor_package_dir = extract_archive(
            archive, vendor_dir, f"{crate}-{version}"
        )
        write_cargo_checksum(vendor_package_dir, archive_sha)

        files = sorted(
            path.relative_to(package_dir).as_posix()
            for path in package_dir.rglob("*")
            if path.is_file()
        )
        vcs_info_path = package_dir / ".cargo_vcs_info.json"
        try:
            vcs_info = json.loads(vcs_info_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise PreflightError(
                f"{crate} archive has no valid .cargo_vcs_info.json: {error}"
            ) from error
        git_info = vcs_info.get("git", {}) if isinstance(vcs_info, dict) else {}
        if (
            git_info.get("sha1") != expected_commit
            or git_info.get("dirty", False) is not False
        ):
            raise PreflightError(
                f"{crate} archive cargo_vcs_info does not bind clean qualified "
                f"commit {expected_commit}: {vcs_info}"
            )
        observed[crate] = {
            "name": crate,
            "version": version,
            "archive_sha256": archive_sha,
            "file_count": len(files),
            "list_sha256": canonical_names_sha256(files),
            "content_sha256": canonical_content_sha256(package_dir, files),
            "normalized_manifest_sha256": sha256_file(package_dir / "Cargo.toml"),
            "cargo_vcs_info": vcs_info,
        }
    return observed


def build_package_archives(
    checkout: Path,
    *,
    version: str,
    expected_commit: str,
    manifest: dict,
    runner,
    work_dir: Path,
) -> dict:
    observed = inspect_package_archives(
        checkout,
        version=version,
        expected_commit=expected_commit,
        runner=runner,
        work_dir=work_dir,
    )
    manifest_packages = {
        item.get("name"): item
        for item in manifest.get("packages", [])
        if isinstance(item, dict)
    }
    verified = {}
    for crate in PACKAGES:
        item = manifest_packages.get(crate)
        if not isinstance(item, dict):
            raise PreflightError(f"manifest is missing package entry for {crate}")
        package = observed[crate]
        approved_archive = str(item.get("archive_sha256") or "").lower()
        if package["archive_sha256"] != approved_archive:
            raise PreflightError(
                f"qualified package source {expected_commit} reproduced {crate} "
                f"archive SHA-256 {package['archive_sha256']}, which does not match "
                f"approved manifest {approved_archive}; refusing before upload"
            )
        if (
            package["file_count"] != item.get("file_count")
            or package["list_sha256"]
            != str(item.get("list_sha256") or "").lower()
            or package["content_sha256"]
            != str(item.get("content_sha256") or "").lower()
            or package["normalized_manifest_sha256"]
            != str(item.get("normalized_manifest_sha256") or "").lower()
        ):
            raise PreflightError(
                f"{crate} reproduced archive metadata does not match approved manifest"
            )
        verified[crate] = {
            "archive_sha256": package["archive_sha256"],
            "file_count": package["file_count"],
            "matches_manifest": True,
        }
    return verified


def reproduce_qualified_archives(
    *,
    repo: Path,
    qualified_source: str,
    manifest: dict,
    version: str,
    runner,
) -> dict:
    qualified_source = qualified_source.lower()
    if not SHA1_RE.fullmatch(qualified_source):
        raise PreflightError("qualified package source is not a full commit SHA")
    expected_tree = str(manifest.get("qualified_package_source_tree") or "").lower()
    approved_toolchain = manifest.get("toolchain")
    if not isinstance(approved_toolchain, str) or not approved_toolchain.strip():
        raise PreflightError("manifest toolchain is required")
    work_root = Path(tempfile.mkdtemp(prefix="unsafe-review-qualified-package-"))
    checkout = work_root / "source"
    try:
        run_checked(
            runner,
            ["git", "worktree", "add", "--detach", str(checkout), qualified_source],
            cwd=repo,
        )
        head = run_checked(runner, ["git", "rev-parse", "HEAD"], cwd=checkout).stdout.strip().lower()
        if head != qualified_source:
            raise PreflightError(
                f"qualified package worktree HEAD {head} does not match {qualified_source}"
            )
        tree = run_checked(
            runner, ["git", "rev-parse", "HEAD^{tree}"], cwd=checkout
        ).stdout.strip().lower()
        if tree != expected_tree:
            raise PreflightError(
                f"qualified package source tree {tree} does not match manifest {expected_tree}"
            )
        status = run_checked(
            runner, ["git", "status", "--porcelain"], cwd=checkout
        ).stdout.strip()
        if status:
            raise PreflightError("qualified package worktree is dirty; refusing mixed archive input")
        expected_lock = str(manifest.get("lockfile_sha256") or "").lower()
        actual_lock = sha256_file(checkout / "Cargo.lock")
        if actual_lock != expected_lock:
            raise PreflightError(
                f"qualified package source Cargo.lock digest {actual_lock} does not match manifest {expected_lock}"
            )
        rustc_version = run_checked(
            runner, ["rustc", "--version"], cwd=checkout
        ).stdout.strip()
        if rustc_version != approved_toolchain:
            raise PreflightError(
                f"qualified package reproduction requires toolchain {approved_toolchain!r}; got {rustc_version!r}"
            )
        cargo_version = run_checked(
            runner, ["cargo", "--version"], cwd=checkout
        ).stdout.strip()
        rustc_version_part = approved_toolchain.split()[1] if len(approved_toolchain.split()) > 1 else ""
        cargo_version_part = cargo_version.split()[1] if len(cargo_version.split()) > 1 else ""
        if not rustc_version_part or cargo_version_part != rustc_version_part:
            raise PreflightError(
                f"cargo version {cargo_version!r} does not match approved toolchain {approved_toolchain!r}"
            )
        archives = build_package_archives(
            checkout,
            version=version,
            expected_commit=qualified_source,
            manifest=manifest,
            runner=runner,
            work_dir=work_root / "work",
        )
        return {
            "result": "reproduced_matching_manifest",
            "qualified_package_source_sha": qualified_source,
            "qualified_package_source_tree": tree,
            "qualified_package_checkout": str(checkout),
            "temporary_git_worktree": str(checkout),
            "work_dir": str(work_root),
            "toolchain": {"rustc": rustc_version, "cargo": cargo_version},
            "archives": archives,
        }
    except Exception:
        try:
            runner.run(
                ["git", "worktree", "remove", "--force", str(checkout)], cwd=repo
            )
        except Exception:
            pass
        shutil.rmtree(work_root, ignore_errors=True)
        raise


def cleanup_archive_reproduction(reproduction: dict | None, repo: Path, runner=None) -> None:
    if not isinstance(reproduction, dict):
        return
    worktree = reproduction.get("temporary_git_worktree")
    work_dir = reproduction.get("work_dir")
    if not worktree and not work_dir:
        return
    runner = runner or CommandRunner()
    if worktree:
        try:
            runner.run(
                ["git", "worktree", "remove", "--force", str(worktree)], cwd=repo
            )
        except Exception:
            pass
    if work_dir:
        shutil.rmtree(str(work_dir), ignore_errors=True)


def preflight(
    *,
    repo: Path,
    expected_sha: str,
    manifest_path: Path,
    manifest_sha256: str,
    version: str,
    repository: str,
    runner=None,
    github=None,
    archive_verifier=None,
) -> dict:
    runner = runner or CommandRunner()
    github = github or GitHubClient(repository)
    expected_sha = expected_sha.strip().lower()
    manifest_sha256 = manifest_sha256.strip().lower()
    if os.environ.get("GITHUB_REF") and os.environ["GITHUB_REF"] != "refs/heads/main":
        raise PreflightError(
            f"crates-publish must be dispatched from refs/heads/main; got {os.environ['GITHUB_REF']}"
        )
    if not SHA1_RE.fullmatch(expected_sha):
        raise PreflightError("expected source SHA must be an exact 40-hex commit")
    if not SHA256_RE.fullmatch(manifest_sha256):
        raise PreflightError("manifest digest must be an exact 64-hex SHA-256")
    if not VERSION_RE.fullmatch(version):
        raise PreflightError(f"version input {version!r} is not a version string")
    if not manifest_path.is_absolute():
        manifest_path = repo / manifest_path
    manifest_path = manifest_path.resolve()
    try:
        manifest_path.relative_to(repo.resolve())
    except ValueError as error:
        raise PreflightError("qualification manifest path escapes the candidate checkout") from error
    if not manifest_path.is_file():
        raise PreflightError(f"approved qualification manifest is missing: {manifest_path}")
    actual_manifest_sha = sha256_file(manifest_path)
    if actual_manifest_sha != manifest_sha256:
        raise PreflightError(
            f"qualification manifest digest {actual_manifest_sha} does not match approved {manifest_sha256}"
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise PreflightError(f"malformed qualification manifest: {error}") from error
    if not isinstance(manifest, dict) or manifest.get("schema") != MANIFEST_SCHEMA:
        raise PreflightError(f"qualification manifest schema must be {MANIFEST_SCHEMA}")
    if manifest.get("version") != version:
        raise PreflightError(
            f"manifest version {manifest.get('version')!r} does not match dispatch version {version!r}"
        )
    expected_inputs = manifest.get("package_input_paths")
    if set(expected_inputs or []) != set(PACKAGE_INPUT_PATHS):
        raise PreflightError(
            "manifest package_input_paths does not name the full approved package input set"
        )
    if not isinstance(manifest.get("toolchain"), str) or not manifest["toolchain"].strip():
        raise PreflightError("manifest toolchain is required")
    identities = verify_repository_inputs(repo, expected_sha, manifest, version, runner)
    packages = verify_manifest_and_package_inventory(repo, manifest, version, runner)
    evidence = verify_github_evidence(
        repo,
        expected_sha,
        manifest,
        github,
        runner,
        repository=repository,
        version=version,
    )
    reproduc = archive_verifier or reproduce_qualified_archives
    try:
        reproduction = reproduc(
            repo=repo,
            qualified_source=identities["qualified_package_source_sha"],
            manifest=manifest,
            version=version,
            runner=runner,
        )
        if (
            not isinstance(reproduction, dict)
            or reproduction.get("result") != "reproduced_matching_manifest"
            or not reproduction.get("qualified_package_checkout")
        ):
            raise PreflightError(
                "qualified package archive reproduction did not return a verified checkout"
            )
        reproduced_archives = reproduction.get("archives")
        if not isinstance(reproduced_archives, dict):
            raise PreflightError("qualified package archive reproduction metadata is missing")
        for crate in PACKAGES:
            entry = reproduced_archives.get(crate)
            if (
                not isinstance(entry, dict)
                or entry.get("matches_manifest") is not True
                or str(entry.get("archive_sha256") or "").lower()
                != packages[crate]["archive_sha256"]
            ):
                raise PreflightError(
                    f"qualified package archive reproduction for {crate} does not match approved manifest"
                )
    except Exception:
        cleanup_archive_reproduction(
            locals().get("reproduction"), repo, runner
        )
        raise
    return {
        "manifest": manifest,
        "manifest_path": str(manifest_path),
        "manifest_sha256": manifest_sha256,
        "version": version,
        "repository": repository,
        "identities": identities,
        "packages": packages,
        "evidence": evidence,
        "archive_reproduction": reproduction,
    }


def index_prefix(crate: str) -> str:
    return RegistryClient.index_prefix(crate)


def resolve_component_state(registry, package: dict) -> tuple[str, dict | None]:
    crate = package["name"]
    version = package["version"]
    expected_checksum = package["archive_sha256"]
    try:
        entries = registry.entries(crate)
    except (RegistryUnavailable, OSError) as error:
        return "published_conflicting_or_unverifiable", {
            "reason": str(error),
        }
    entry = entries.get(version)
    if entry is None:
        return "not_published", None
    checksum = entry.get("cksum")
    if not isinstance(checksum, str) or not SHA256_RE.fullmatch(checksum.lower()):
        return "published_conflicting_or_unverifiable", {
            "reason": "existing registry version has no verifiable checksum",
            "entry": entry,
        }
    if checksum.lower() != expected_checksum.lower():
        return "published_conflicting_or_unverifiable", {
            "reason": "existing registry checksum differs from approved candidate archive",
            "registry_checksum": checksum.lower(),
            "expected_checksum": expected_checksum.lower(),
        }
    if entry.get("yanked") is True:
        return "published_conflicting_or_unverifiable", {
            "reason": "existing matching version is yanked",
        }
    return "published_matching_candidate", {
        "checksum": checksum.lower(),
    }


def classify_cargo_failure(stderr: str) -> str:
    lowered = (stderr or "").lower()
    if any(
        token in lowered
        for token in (
            "401",
            "403",
            "unauthorized",
            "forbidden",
            "authentication",
            "authorization",
            "token",
            "token is not configured",
        )
    ):
        return "authorization"
    if "already uploaded" in lowered or "already exists" in lowered:
        return "already_exists"
    if any(
        token in lowered
        for token in (
            "failed to select a version",
            "no matching package named",
            "could not find `unsafe-review-",
        )
    ):
        return "dependency_visibility"
    if any(
        token in lowered
        for token in (
            "connection reset",
            "connection closed",
            "connection timed out",
            "timed out",
            "timeout",
            "unexpected eof",
            "broken pipe",
            "502",
            "503",
            "504",
            "temporarily unavailable",
        )
    ):
        return "ambiguous_transport"
    if any(
        token in lowered
        for token in (
            "failed to verify",
            "failed to prepare local package",
            "invalid",
            "manifest",
            "--locked",
            "--no-verify",
        )
    ):
        return "validation"
    return "upload_failed"


def wait_for_visible(
    registry,
    package: dict,
    *,
    attempts: int,
    delay: float,
    sleeper,
) -> tuple[str, dict | None]:
    state = "not_published"
    detail = None
    for attempt in range(1, attempts + 1):
        state, detail = resolve_component_state(registry, package)
        if state in ("published_matching_candidate", "published_conflicting_or_unverifiable"):
            return state, detail
        if attempt < attempts:
            sleeper(delay)
    return "publication_pending_visibility", {
        "attempts": attempts,
        "last_state": state,
        "last_detail": detail,
    }


def execute_publish(
    context: dict,
    *,
    registry,
    dry_run: bool,
    runner=None,
    env=None,
    sleeper=time.sleep,
    visibility_attempts: int = 20,
    visibility_delay: float = 15.0,
    publish_retries: int = 3,
    repo: Path | None = None,
) -> dict:
    runner = runner or CommandRunner()
    repo = repo or Path.cwd()
    reproduction = context.get("archive_reproduction") or {}
    qualified_checkout = reproduction.get("qualified_package_checkout")
    if not isinstance(qualified_checkout, str) or not qualified_checkout:
        raise PublishError(
            "preflight did not provide the verified qualified package source checkout",
            classification="missing_archive_reproduction",
        )
    publish_repo = Path(qualified_checkout)
    effective_env = dict(os.environ)
    if env:
        effective_env.update(env)
    if reproduction.get("work_dir"):
        effective_env["CARGO_TARGET_DIR"] = str(
            Path(reproduction["work_dir"]) / "target-publish"
        )
    packages = [context["packages"][name] for name in PACKAGES]
    states: dict[str, str] = {}
    details: dict[str, dict | None] = {}
    actions: list[dict] = []

    for package in packages:
        state, detail = resolve_component_state(registry, package)
        states[package["name"]] = state
        details[package["name"]] = detail

    if dry_run:
        for package in packages:
            if states[package["name"]] == "published_conflicting_or_unverifiable":
                raise PublishError(
                    f"{package['name']} state is {states[package['name']]}: "
                    f"{details[package['name']].get('reason')}",
                    classification="conflicting_or_unverifiable",
                    states=states,
                )
            actions.append(
                {
                    "crate": package["name"],
                    "action": "would_publish"
                    if states[package["name"]] == "not_published"
                    else "would_skip_matching",
                    "state": states[package["name"]],
                }
            )
        return {
            "complete_publication": False,
            "mode": "dry_run",
            "result": "dry_run_preflight_ok",
            "components": [
                {
                    "name": package["name"],
                    "version": package["version"],
                    "state": states[package["name"]],
                    "expected_archive_sha256": package["archive_sha256"],
                    "detail": details[package["name"]],
                }
                for package in packages
            ],
            "actions": actions,
        }

    missing = [name for name in PACKAGES if states[name] == "not_published"]
    if any(states[name] == "published_conflicting_or_unverifiable" for name in PACKAGES):
        conflicting = [name for name in PACKAGES if states[name] == "published_conflicting_or_unverifiable"]
        raise PublishError(
            f"existing registry content cannot be verified as matching for: {', '.join(conflicting)}",
            classification="conflicting_or_unverifiable",
            states=states,
        )
    if missing and not effective_env.get("CARGO_REGISTRY_TOKEN"):
        raise PublishError(
            "CARGO_REGISTRY_TOKEN secret is not configured; refusing before any upload",
            classification="missing_credential",
            states=states,
        )

    for index, package in enumerate(packages):
        name = package["name"]
        current_state, detail = resolve_component_state(registry, package)
        states[name] = current_state
        details[name] = detail
        if current_state == "published_matching_candidate":
            actions.append({"crate": name, "action": "skip_matching", "state": current_state})
            continue
        if current_state == "published_conflicting_or_unverifiable":
            raise PublishError(
                f"{name} existing version conflicts or is unverifiable: {detail.get('reason')}",
                classification="conflicting_or_unverifiable",
                states=states,
            )
        if current_state != "not_published":
            raise PublishError(
                f"{name} has unexpected registry state {current_state}",
                classification="registry_state_unverifiable",
                states=states,
            )

        attempts_left = max(1, publish_retries)
        while True:
            result = runner.run(
                ["cargo", "publish", "-p", name, "--locked"],
                cwd=publish_repo,
                env=effective_env,
            )
            if result.returncode == 0:
                actions.append({"crate": name, "action": "published", "exit": 0})
                break
            remote_state, remote_detail = resolve_component_state(registry, package)
            if remote_state == "published_matching_candidate":
                actions.append(
                    {
                        "crate": name,
                        "action": "upload_response_ambiguous_but_registry_matches",
                        "exit": result.returncode,
                    }
                )
                states[name] = remote_state
                details[name] = remote_detail
                break
            if remote_state == "published_conflicting_or_unverifiable":
                states[name] = remote_state
                details[name] = remote_detail
                raise PublishError(
                    f"{name} upload failed and existing registry content conflicts or is unverifiable: "
                    f"{remote_detail.get('reason')}",
                    classification="conflicting_or_unverifiable",
                    states=states,
                )
            classification = classify_cargo_failure(result.stderr or result.stdout)
            if classification == "ambiguous_transport":
                visibility_state, visibility_detail = wait_for_visible(
                    registry,
                    package,
                    attempts=min(visibility_attempts, 3),
                    delay=visibility_delay,
                    sleeper=sleeper,
                )
                if visibility_state == "published_matching_candidate":
                    states[name] = visibility_state
                    details[name] = visibility_detail
                    actions.append(
                        {
                            "crate": name,
                            "action": "ambiguous_upload_registry_matches",
                            "exit": result.returncode,
                        }
                    )
                    break
                if visibility_state == "published_conflicting_or_unverifiable":
                    states[name] = visibility_state
                    details[name] = visibility_detail
                    raise PublishError(
                        f"{name} upload response was ambiguous and registry content conflicts: "
                        f"{visibility_detail.get('reason')}",
                        classification="conflicting_or_unverifiable",
                        states=states,
                    )
                states[name] = "failed"
                details[name] = {
                    "classification": classification,
                    "bounded_error": (result.stderr or result.stdout or "")[-800:],
                }
                raise PublishError(
                    f"{name} upload response was ambiguous and no matching registry component appeared; "
                    "upload was not blindly retried",
                    classification=classification,
                    states=states,
                )
            if classification == "dependency_visibility" and index > 0 and attempts_left > 1:
                dependency = packages[index - 1]
                dependency_state, dependency_detail = wait_for_visible(
                    registry,
                    dependency,
                    attempts=visibility_attempts,
                    delay=visibility_delay,
                    sleeper=sleeper,
                )
                if dependency_state != "published_matching_candidate":
                    states[name] = "publication_pending_visibility"
                    details[name] = {
                        "dependency": dependency["name"],
                        "dependency_state": dependency_state,
                        "detail": dependency_detail,
                    }
                    raise PublishError(
                        f"{name} publish failed because {dependency['name']} is not visible: "
                        f"{dependency_state}",
                        classification="publication_pending_visibility",
                        states=states,
                    )
                attempts_left -= 1
                actions.append(
                    {
                        "crate": name,
                        "action": "dependency_visibility_retry",
                        "exit": result.returncode,
                        "dependency": dependency["name"],
                    }
                )
                sleeper(visibility_delay)
                continue
            if classification == "already_exists":
                visibility_state, visibility_detail = wait_for_visible(
                    registry,
                    package,
                    attempts=min(visibility_attempts, 3),
                    delay=visibility_delay,
                    sleeper=sleeper,
                )
                if visibility_state == "published_matching_candidate":
                    states[name] = visibility_state
                    details[name] = visibility_detail
                    actions.append(
                        {
                            "crate": name,
                            "action": "existing_version_verified_matching",
                            "exit": result.returncode,
                        }
                    )
                    break
                states[name] = (
                    visibility_state
                    if visibility_state == "published_conflicting_or_unverifiable"
                    else "failed"
                )
                raise PublishError(
                    f"{name} publish reported existing version but registry state is "
                    f"{visibility_state}",
                    classification=classification,
                    states=states,
                )
            states[name] = "failed"
            details[name] = {
                "classification": classification,
                "bounded_error": (result.stderr or result.stdout or "")[-800:],
            }
            raise PublishError(
                f"{name} publish failed [{classification}]; upload was not blindly retried",
                classification=classification,
                states=states,
            )

        final_state, final_detail = wait_for_visible(
            registry,
            package,
            attempts=visibility_attempts,
            delay=visibility_delay,
            sleeper=sleeper,
        )
        states[name] = final_state
        details[name] = final_detail
        if final_state == "published_conflicting_or_unverifiable":
            raise PublishError(
                f"{name} visible registry content conflicts with approved archive: "
                f"{final_detail.get('reason')}",
                classification="conflicting_or_unverifiable",
                states=states,
            )
        if final_state != "published_matching_candidate":
            raise PublishError(
                f"{name} did not become visible with matching checksum within "
                f"{visibility_attempts} attempts",
                classification="publication_pending_visibility",
                states=states,
            )
        actions.append(
            {"crate": name, "action": "verified_visible_matching", "state": final_state}
        )

    complete = all(states[name] == "published_matching_candidate" for name in PACKAGES)
    if not complete:
        raise PublishError(
            "publication did not complete all three matching components",
            classification="incomplete",
            states=states,
        )
    return {
        "complete_publication": True,
        "mode": "publish",
        "result": "complete",
        "components": [
            {
                "name": package["name"],
                "version": package["version"],
                "state": states[package["name"]],
                "expected_archive_sha256": package["archive_sha256"],
                "detail": details[package["name"]],
            }
            for package in packages
        ],
        "actions": actions,
    }


def public_archive_reproduction(context: dict) -> dict | None:
    reproduction = context.get("archive_reproduction")
    if not isinstance(reproduction, dict):
        return None
    return {
        key: value
        for key, value in reproduction.items()
        if key
        not in (
            "qualified_package_checkout",
            "temporary_git_worktree",
            "work_dir",
        )
    }


def build_receipt(context: dict, publish_result: dict) -> dict:
    record = {
        "schema": "unsafe-review/crates-publish-receipt/v1",
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repository": context["repository"],
        "version": context["version"],
        "manifest_path": context["manifest_path"],
        "manifest_sha256": context["manifest_sha256"],
        "identities": context["identities"],
        "evidence": context["evidence"],
        "archive_reproduction": public_archive_reproduction(context),
        "packages": context["packages"],
        "published": publish_result,
        "claim_boundary": "Receiver-side publication state for the exact approved package archives; not a safety, UB-free, Miri-clean, site-execution, calibrated-accuracy, or installed-compatibility proof.",
    }
    return record


def render_summary(context: dict, result: dict, *, dry_run: bool) -> str:
    lines = []
    if dry_run:
        lines += [
            "## crates-publish dry run",
            "",
            f"- version: `{context['version']}`",
            f"- publish source: `{context['identities']['publish_source_sha']}`",
            f"- qualified package source: `{context['identities']['qualified_package_source_sha']}`",
            f"- manifest SHA-256: `{context['manifest_sha256']}`",
            f"- independent APPROVED review: PR #{context['evidence']['pull_request']} by "
            f"`{context['evidence']['independent_reviewer']}` on "
            f"`{context['evidence']['pr_head_sha']}`",
            f"- required check: `{context['evidence']['required_check']}` passed on "
            f"`{context['identities']['publish_source_sha']}`",
            "- package file inventories and source content digests matched the approved manifest.",
            "- Cargo packaged the exact qualified package source worktree and reproduced all "
            "three approved `.crate` archive SHA-256 identities before any upload.",
            "- no upload was performed.",
            "",
            "> Staged archive identity reproduction is not an installation or consumer proof; "
            "the separate installed qualification receipt covers installed behavior.",
            "",
            "| Component | Registry state |",
            "| --- | --- |",
        ]
        for component in result["components"]:
            lines.append(f"| {component['name']} `{component['version']}` | {component['state']} |")
        return "\n".join(lines) + "\n"
    lines += [
        "## crates-publish completed",
        "",
        f"- version: `{context['version']}`",
        f"- publish source: `{context['identities']['publish_source_sha']}`",
        f"- manifest SHA-256: `{context['manifest_sha256']}`",
        "",
        "| Component | Version | Registry state | Archive SHA-256 |",
        "| --- | --- | --- | --- |",
    ]
    for component in result["components"]:
        lines.append(
            f"| {component['name']} | `{component['version']}` | {component['state']} | "
            f"`{component['expected_archive_sha256']}` |"
        )
    lines += [
        "",
        "> Trust boundary: static unsafe contract review only; not memory-safety proof, "
        "not UB-free status, not Miri-clean status, and not site-execution proof. "
        "Installed registry smoke remains a separate publication-phase check.",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--version", required=True)
    parser.add_argument("--expected-source-sha", required=True)
    parser.add_argument("--manifest-path", type=Path, required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", "EffortlessMetrics/unsafe-review"))
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--publish", action="store_true")
    parser.add_argument("--receipt-out", type=Path)
    parser.add_argument("--summary-file", type=Path)
    parser.add_argument("--visibility-attempts", type=int, default=20)
    parser.add_argument("--visibility-delay", type=float, default=15.0)
    args = parser.parse_args()
    dry_run = not args.publish
    reproduction = None

    try:
        context = preflight(
            repo=args.repo_root.resolve(),
            expected_sha=args.expected_source_sha,
            manifest_path=args.manifest_path,
            manifest_sha256=args.manifest_sha256,
            version=args.version,
            repository=args.repository,
        )
        reproduction = context.get("archive_reproduction")
        result = execute_publish(
            context,
            registry=RegistryClient(),
            dry_run=dry_run,
            repo=args.repo_root.resolve(),
            visibility_attempts=args.visibility_attempts,
            visibility_delay=args.visibility_delay,
        )
        receipt = build_receipt(context, result)
        summary = render_summary(context, result, dry_run=dry_run)
        if args.receipt_out:
            args.receipt_out.parent.mkdir(parents=True, exist_ok=True)
            args.receipt_out.write_text(
                json.dumps(receipt, indent=2) + "\n", encoding="utf-8"
            )
        if args.summary_file:
            with args.summary_file.open("a", encoding="utf-8") as handle:
                handle.write(summary)
        print(summary)
        return 0
    except PreflightError as error:
        print(f"::error::crates-publish preflight refused: {error}", file=sys.stderr)
        return 1
    except PublishError as error:
        print(
            f"::error::crates-publish failed [{error.classification}]: {error}",
            file=sys.stderr,
        )
        if error.states:
            print(
                json.dumps({"component_states": error.states}, sort_keys=True),
                file=sys.stderr,
            )
        return 1
    finally:
        cleanup_archive_reproduction(
            reproduction, args.repo_root.resolve(), CommandRunner()
        )


if __name__ == "__main__":
    sys.exit(main())
