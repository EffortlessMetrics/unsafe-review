#!/usr/bin/env python3
"""Prove the candidate core/CLI/facade package set before publication.

This script builds the three `.crate` archives from the exact checked-out
candidate source, uses a task-owned directory source outside the checkout to
resolve the candidate packages in dependency order, compiles/tests the
extracted packaged sources, installs the extracted facade into a clean
space-containing prefix, and runs negative controls for a deliberately wrong
package version and a tampered package source.

The directory-source remapping is verification-only and lives entirely outside
the user checkout. The archived manifests contain normal crates.io dependency
requirements; no repository manifest or lockfile is edited. It never uploads
anything and makes no safety, UB-free, Miri-clean, site-execution, calibrated
accuracy, or publication-authorization claim.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path


PACKAGES = ("unsafe-review-core", "unsafe-review-cli", "unsafe-review")
PACKAGE_INPUT_PATHS = (
    "Cargo.toml",
    "Cargo.lock",
    "crates/unsafe-review-core",
    "crates/unsafe-review-cli",
    "crates/unsafe-review",
)
SYNTHETIC_ARCHIVE_FILES = frozenset(
    (".cargo_vcs_info.json", "Cargo.toml", "Cargo.lock")
)
LOG_LIMIT = 4096


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def canonical_names_sha256(names: list[str]) -> str:
    return sha256_bytes(("\n".join(sorted(names)) + "\n").encode("utf-8"))


def canonical_content_sha256(root: Path, names: list[str]) -> str:
    lines = []
    for name in sorted(names):
        path = root / name
        if path.is_file():
            lines.append(f"{name}\0{sha256_file(path)}\n")
    return sha256_bytes("".join(lines).encode("utf-8"))


def run(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    log_path: Path,
    timeout: int | None = None,
) -> subprocess.CompletedProcess[str]:
    effective_env = os.environ.copy()
    if env:
        effective_env.update(env)
    result = subprocess.run(
        argv,
        cwd=cwd,
        env=effective_env,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
    )
    bounded = []
    if result.stdout:
        bounded.append("=== stdout ===\n" + result.stdout[-LOG_LIMIT:])
    if result.stderr:
        bounded.append("=== stderr ===\n" + result.stderr[-LOG_LIMIT:])
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        f"$ {' '.join(argv)}\nexit={result.returncode}\n" + "\n".join(bounded),
        encoding="utf-8",
    )
    return result


def require_ok(
    result: subprocess.CompletedProcess[str], description: str, log_path: Path
) -> None:
    if result.returncode != 0:
        tail = (result.stderr or result.stdout or "")[-1200:]
        raise SystemExit(
            f"{description} failed (exit {result.returncode}); see {log_path}\n{tail}"
        )


def git(root: Path, *args: str, log_path: Path) -> str:
    result = run(["git", *args], cwd=root, log_path=log_path)
    require_ok(result, "git " + " ".join(args), log_path)
    return result.stdout.strip()


def extract_crate(archive: Path, destination: Path, expected_root: str) -> Path:
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar.getmembers():
            name = member.name
            if not name:
                continue
            parts = Path(name).parts
            if Path(name).is_absolute() or ".." in parts:
                raise SystemExit(f"unsafe archive member path in {archive}: {name}")
        tar.extractall(destination, filter="data")
    package_dir = destination / expected_root
    if not package_dir.is_dir():
        raise SystemExit(
            f"archive {archive} does not contain expected root {expected_root}"
        )
    return package_dir


def write_checksum_json(package_dir: Path, archive_sha256: str) -> None:
    files = {}
    for path in sorted(package_dir.rglob("*")):
        if path.is_file() and path.name != ".cargo-checksum.json":
            files[path.relative_to(package_dir).as_posix()] = sha256_file(path)
    (package_dir / ".cargo-checksum.json").write_text(
        json.dumps({"files": files, "package": archive_sha256}, separators=(",", ":")),
        encoding="utf-8",
    )


def write_source_replacement_config(path: Path, vendor_dir: Path) -> None:
    quoted = json.dumps(vendor_dir.resolve().as_posix())
    path.write_text(
        "[source.crates-io]\nreplace-with = \"vendored-sources\"\n\n"
        "[source.vendored-sources]\n"
        f"directory = {quoted}\n",
        encoding="utf-8",
    )


def dependency_tables(manifest: dict) -> list[dict]:
    tables = []
    deps = manifest.get("dependencies")
    if isinstance(deps, dict):
        tables.append(deps)
    targets = manifest.get("target")
    if isinstance(targets, dict):
        for target_value in targets.values():
            if isinstance(target_value, dict):
                target_deps = target_value.get("dependencies")
                if isinstance(target_deps, dict):
                    tables.append(target_deps)
    return tables


def validate_manifest_dependencies(
    crate: str,
    manifest: dict,
    expected_version: str,
    *,
    allow_workspace_paths: bool = False,
) -> dict[str, str]:
    found: dict[str, str] = {}
    for deps in dependency_tables(manifest):
        for name, value in deps.items():
            if (
                not allow_workspace_paths
                and isinstance(value, dict)
                and "path" in value
            ):
                raise SystemExit(
                    f"{crate} normalized manifest still has a path dependency for {name}"
                )
            if name in PACKAGES:
                version = value.get("version") if isinstance(value, dict) else value
                if not isinstance(version, str) or not version:
                    raise SystemExit(
                        f"{crate} normalized manifest lacks a version req for {name}"
                    )
                if not version.startswith(expected_version):
                    raise SystemExit(
                        f"{crate} depends on {name} {version}, expected {expected_version}"
                    )
                found[name] = version
    expected = {
        "unsafe-review-cli": {"unsafe-review-core"},
        "unsafe-review": {"unsafe-review-cli", "unsafe-review-core"},
    }.get(crate, set())
    if set(found) != expected:
        raise SystemExit(
            f"{crate} candidate dependency set is {sorted(found)}, expected {sorted(expected)}"
        )
    return {name: found[name] for name in sorted(found)}


def parse_archive_lock_entries(lock_text: str) -> dict[str, dict]:
    entries: dict[str, dict] = {}
    current: dict | None = None
    in_package = False
    for raw in lock_text.splitlines():
        line = raw.strip()
        if line == "[[package]]":
            in_package = True
            current = {}
            continue
        if line.startswith("[") and line != "[[package]]":
            in_package = False
            current = None
            continue
        if not in_package or current is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        if key == "name":
            current["name"] = value
            entries[value] = current
        else:
            current[key] = value
    return entries


def tree_content_sha256(root: Path) -> tuple[int, str]:
    lines = []
    count = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if ".git" in path.relative_to(root).parts:
            continue
        count += 1
        lines.append(f"{path.relative_to(root).as_posix()}\0{sha256_file(path)}\n")
    return count, sha256_bytes("".join(lines).encode("utf-8"))


def verify_package_contents(
    crate: str,
    version: str,
    package_dir: Path,
    repo_root: Path,
    head_sha: str,
    expected_archive_sha: str | None,
) -> dict:
    files = sorted(
        p.relative_to(package_dir).as_posix()
        for p in package_dir.rglob("*")
        if p.is_file()
    )
    repo_content_lines = []
    for name in files:
        if name == ".cargo-checksum.json":
            continue
        if name in SYNTHETIC_ARCHIVE_FILES:
            continue
        if name == "Cargo.toml.orig":
            source_path = repo_root / "crates" / crate / "Cargo.toml"
        else:
            source_path = repo_root / "crates" / crate / name
        if not source_path.is_file():
            raise SystemExit(
                f"packaged file {crate}/{name} does not exist in candidate source"
            )
        source_sha = sha256_file(source_path)
        if sha256_file(package_dir / name) != source_sha:
            raise SystemExit(
                f"packaged file {crate}/{name} differs from candidate source"
            )
        repo_content_lines.append(f"{name}\0{source_sha}\n")

    original_manifest = package_dir / "Cargo.toml.orig"
    source_manifest = repo_root / "crates" / crate / "Cargo.toml"
    if not original_manifest.is_file() or sha256_file(original_manifest) != sha256_file(
        source_manifest
    ):
        raise SystemExit(f"{crate} Cargo.toml.orig does not match candidate manifest")

    normalized_manifest_path = package_dir / "Cargo.toml"
    normalized = tomllib.loads(normalized_manifest_path.read_text(encoding="utf-8"))
    package_table = normalized.get("package", {})
    if package_table.get("name") != crate or package_table.get("version") != version:
        raise SystemExit(f"{crate} normalized manifest identity is wrong")
    dependency_versions = validate_manifest_dependencies(crate, normalized, version)

    vcs_info_path = package_dir / ".cargo_vcs_info.json"
    vcs_info = json.loads(vcs_info_path.read_text(encoding="utf-8"))
    git_info = vcs_info.get("git", {})
    if git_info.get("sha1") != head_sha or git_info.get("dirty", False) is not False:
        raise SystemExit(
            f"{crate} cargo_vcs_info does not bind clean commit {head_sha}: {vcs_info}"
        )

    lock_path = package_dir / "Cargo.lock"
    if not lock_path.is_file():
        raise SystemExit(f"{crate} package archive has no Cargo.lock")
    lock_entries = parse_archive_lock_entries(lock_path.read_text(encoding="utf-8"))
    for dependency in (
        ("unsafe-review-core",)
        if crate == "unsafe-review-cli"
        else ("unsafe-review-core", "unsafe-review-cli")
        if crate == "unsafe-review"
        else ()
    ):
        entry = lock_entries.get(dependency)
        if entry is None:
            raise SystemExit(f"{crate} archive lockfile lacks {dependency}")
        if entry.get("source") != "registry+https://github.com/rust-lang/crates.io-index":
            raise SystemExit(
                f"{crate} archive lockfile entry for {dependency} is not registry-backed"
            )

    authorization = {}
    for filename in ("README.md", "LICENSE-APACHE", "LICENSE-MIT"):
        authorization[filename] = (package_dir / filename).is_file()
    if not all(authorization.values()):
        raise SystemExit(f"{crate} package is missing required docs/license files: {authorization}")

    return {
        "name": crate,
        "version": version,
        "file_count": len(files),
        "list_sha256": canonical_names_sha256(files),
        "content_sha256": canonical_content_sha256(package_dir, files),
        "repo_content_sha256": sha256_bytes("".join(repo_content_lines).encode("utf-8")),
        "normalized_manifest_sha256": sha256_file(normalized_manifest_path),
        "archive_lock_sha256": sha256_file(lock_path),
        "dependencies": dependency_versions,
        "files_checked_against_source": len(
            [n for n in files if n not in SYNTHETIC_ARCHIVE_FILES and n != "Cargo.toml.orig"]
        ),
        "documentation_files": authorization,
        "cargo_vcs_info": vcs_info,
        "archive_sha256": expected_archive_sha,
    }


def hardlink_or_copy(src: str, dst: str) -> str:
    try:
        os.link(src, dst)
        return dst
    except OSError:
        return shutil.copy2(src, dst)


def clone_vendor(vendor_dir: Path, destination: Path) -> None:
    shutil.copytree(
        vendor_dir,
        destination,
        copy_function=hardlink_or_copy,
        dirs_exist_ok=False,
    )


def replace_file_outside_hardlinks(path: Path, content: bytes) -> None:
    # Unlink first so a hard-linked clone never mutates the primary vendor tree.
    path.unlink()
    path.write_bytes(content)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--manifest-out", type=Path)
    parser.add_argument("--install-prefix", type=Path)
    parser.add_argument("--expected-sha")
    parser.add_argument("--expected-version", default="0.6.0")
    parser.add_argument("--skip-lib-tests", action="store_true")
    parser.add_argument("--pull-request", type=int)
    parser.add_argument("--reviewer")
    parser.add_argument("--required-check")
    args = parser.parse_args()

    repo_root = Path.cwd().resolve()
    work = args.work_dir.resolve()
    if work.exists():
        parser.error(f"work dir must be previously absent: {work}")
    if not (repo_root / ".git").exists():
        parser.error("run from the candidate checkout root")
    expected_version = args.expected_version
    if not expected_version:
        parser.error("expected version is required")

    work.mkdir(parents=True)
    archives_dir = work / "archives"
    stage_dir = work / "stage"
    vendor_dir = work / "vendor"
    target_package = work / "target-package"
    target_check = work / "target-check"
    target_test = work / "target-test"
    target_install = work / "target-install"
    logs = work / "logs"
    for directory in (
        archives_dir,
        stage_dir,
        vendor_dir,
        target_package,
        target_check,
        target_test,
        target_install,
        logs,
    ):
        directory.mkdir(parents=True, exist_ok=True)
    config_path = work / "cargo-config.toml"

    head = git(repo_root, "rev-parse", "HEAD", log_path=logs / "git.log")
    tree = git(repo_root, "rev-parse", "HEAD^{tree}", log_path=logs / "git.log")
    if args.expected_sha and head.lower() != args.expected_sha.lower():
        raise SystemExit(f"checked-out HEAD {head} does not match {args.expected_sha}")
    status = git(repo_root, "status", "--porcelain", log_path=logs / "git.log")
    if status:
        raise SystemExit("candidate checkout is dirty; refusing to prove mixed input")
    tracked_lock = subprocess.run(
        ["git", "show", "HEAD:Cargo.lock"],
        cwd=repo_root,
        capture_output=True,
        check=True,
    ).stdout
    working_lock = (repo_root / "Cargo.lock").read_bytes()
    if working_lock.replace(b"\r\n", b"\n") != tracked_lock.replace(b"\r\n", b"\n"):
        raise SystemExit("working Cargo.lock differs from candidate source")

    versions = {}
    for crate in PACKAGES:
        manifest = tomllib.loads(
            (repo_root / "crates" / crate / "Cargo.toml").read_text(encoding="utf-8")
        )
        versions[crate] = manifest["package"]["version"]
        validate_manifest_dependencies(
            crate, manifest, expected_version, allow_workspace_paths=True
        )
    if len(set(versions.values())) != 1 or next(iter(versions.values())) != expected_version:
        raise SystemExit(f"candidate manifest versions disagree: {versions}")
    lockfile_sha256 = sha256_file(repo_root / "Cargo.lock")

    rustc = run(
        ["rustc", "--version"], cwd=repo_root, log_path=logs / "toolchain.log"
    )
    require_ok(rustc, "rustc --version", logs / "toolchain.log")
    cargo = run(["cargo", "--version"], cwd=repo_root, log_path=logs / "toolchain.log")
    require_ok(cargo, "cargo --version", logs / "toolchain.log")
    toolchain = {
        "rustc": rustc.stdout.strip(),
        "cargo": cargo.stdout.strip(),
    }
    if not toolchain["rustc"].startswith("rustc 1.98"):
        raise SystemExit(
            f"candidate proof requires the frozen Rust 1.98 toolchain; got {toolchain['rustc']}"
        )

    vendor = run(
        ["cargo", "vendor", "--locked", str(vendor_dir)],
        cwd=repo_root,
        env={"CARGO_TARGET_DIR": str(work / "target-vendor")},
        log_path=logs / "vendor.log",
    )
    require_ok(vendor, "cargo vendor", logs / "vendor.log")
    write_source_replacement_config(config_path, vendor_dir)

    package_results: list[dict] = []
    for crate in PACKAGES:
        package_target = target_package
        package_result = run(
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
            cwd=repo_root,
            env={"CARGO_TARGET_DIR": str(package_target)},
            log_path=logs / f"package-{crate}.log",
        )
        require_ok(package_result, f"cargo package {crate}", logs / f"package-{crate}.log")
        built_archive = package_target / "package" / f"{crate}-{expected_version}.crate"
        if not built_archive.is_file():
            raise SystemExit(f"cargo package did not produce {built_archive}")
        archive = archives_dir / built_archive.name
        shutil.copy2(built_archive, archive)
        archive_sha = sha256_file(archive)
        package_dir = extract_crate(
            archive, stage_dir, f"{crate}-{expected_version}"
        )
        vendor_package_dir = extract_crate(
            archive, vendor_dir, f"{crate}-{expected_version}"
        )
        write_checksum_json(vendor_package_dir, archive_sha)
        info = verify_package_contents(
            crate,
            expected_version,
            package_dir,
            repo_root,
            head,
            archive_sha,
        )
        package_results.append(info)

    by_name = {item["name"]: item for item in package_results}
    for crate in ("unsafe-review-cli", "unsafe-review"):
        lock_entries = parse_archive_lock_entries(
            (
                stage_dir
                / f"{crate}-{expected_version}"
                / "Cargo.lock"
            ).read_text(encoding="utf-8")
        )
        dependencies = (
            ("unsafe-review-core",)
            if crate == "unsafe-review-cli"
            else ("unsafe-review-core", "unsafe-review-cli")
        )
        for dependency in dependencies:
            expected_checksum = by_name[dependency]["archive_sha256"]
            actual_checksum = lock_entries[dependency].get("checksum")
            if actual_checksum != expected_checksum:
                raise SystemExit(
                    f"{crate} archive lockfile checksum for {dependency} is "
                    f"{actual_checksum}, expected {expected_checksum}"
                )

    staged_test_inputs = {}
    for directory_name in ("fixtures", "docs", "policy"):
        source = repo_root / directory_name
        if not source.is_dir():
            continue
        destination = work / directory_name
        shutil.copytree(source, destination)
        file_count, digest = tree_content_sha256(destination)
        staged_test_inputs[directory_name] = {
            "file_count": file_count,
            "sha256": digest,
            "purpose": "read-only copies outside checkout for packaged test-target fixture paths only; not package inputs or runtime dependencies",
        }

    package_checks = []
    for crate in PACKAGES:
        manifest_path = stage_dir / f"{crate}-{expected_version}" / "Cargo.toml"
        check_result = run(
            [
                "cargo",
                "check",
                "--manifest-path",
                str(manifest_path),
                "--locked",
                "--offline",
                "--config",
                str(config_path),
                "--target-dir",
                str(target_check),
                "--lib",
                "--bins",
            ],
            cwd=work,
            log_path=logs / f"check-{crate}.log",
        )
        require_ok(check_result, f"cargo check extracted {crate}", logs / f"check-{crate}.log")
        entry = {
            "crate": crate,
            "command": "cargo check --manifest-path <extracted>/Cargo.toml --locked --offline --lib --bins",
            "exit": check_result.returncode,
        }
        if not args.skip_lib_tests:
            test_result = run(
                [
                    "cargo",
                    "test",
                    "--manifest-path",
                    str(manifest_path),
                    "--locked",
                    "--offline",
                    "--config",
                    str(config_path),
                    "--target-dir",
                    str(target_test),
                    "--lib",
                ],
                cwd=work,
                log_path=logs / f"test-lib-{crate}.log",
            )
            require_ok(
                test_result,
                f"cargo test --lib extracted {crate}",
                logs / f"test-lib-{crate}.log",
            )
            summaries = [
                line.strip()
                for line in (test_result.stdout or "").splitlines()
                if line.strip().startswith("test result:")
            ]
            entry["lib_tests"] = {
                "exit": test_result.returncode,
                "summaries": summaries,
            }
        package_checks.append(entry)

    install_prefix = (
        args.install_prefix.resolve()
        if args.install_prefix
        else work / "install prefix with spaces"
    )
    if install_prefix.exists():
        raise SystemExit(f"install prefix must be initially absent: {install_prefix}")
    install_prefix.parent.mkdir(parents=True, exist_ok=True)
    install_result = run(
        [
            "cargo",
            "install",
            "--path",
            str(stage_dir / f"unsafe-review-{expected_version}"),
            "--root",
            str(install_prefix),
            "--locked",
            "--offline",
            "--config",
            str(config_path),
            "--jobs",
            "1",
            "--target-dir",
            str(target_install),
        ],
        cwd=work,
        log_path=logs / "install.log",
    )
    require_ok(install_result, "cargo install extracted facade", logs / "install.log")
    exe_name = "unsafe-review.exe" if os.name == "nt" else "unsafe-review"
    installed_exe = install_prefix / "bin" / exe_name
    if not installed_exe.is_file():
        raise SystemExit(f"installed facade executable is missing: {installed_exe}")
    version_result = run(
        [str(installed_exe), "--version"],
        cwd=work,
        log_path=logs / "installed-version.log",
    )
    require_ok(version_result, "installed --version", logs / "installed-version.log")
    observed_version = version_result.stdout.strip()
    if observed_version != f"unsafe-review {expected_version}":
        raise SystemExit(
            f"installed executable reports {observed_version!r}, expected "
            f"'unsafe-review {expected_version}'"
        )
    install = {
        "prefix_contains_space": " " in str(install_prefix),
        "executable_sha256": sha256_file(installed_exe),
        "observed_version": observed_version,
        "install_method": "cargo install --path <extracted-facade> --root <clean-prefix-with-space> --locked --offline --jobs 1",
        "exit": install_result.returncode,
    }

    negative_controls = []
    negative_vendor = work / "negative-vendor-version"
    clone_vendor(vendor_dir, negative_vendor)
    negative_core_manifest = (
        negative_vendor / f"unsafe-review-core-{expected_version}" / "Cargo.toml"
    )
    original_manifest_bytes = negative_core_manifest.read_bytes()
    mutated_manifest = original_manifest_bytes.replace(
        f'version = "{expected_version}"'.encode("utf-8"),
        b'version = "0.5.0"',
        1,
    )
    if mutated_manifest == original_manifest_bytes:
        raise SystemExit("negative control could not mutate the core version")
    replace_file_outside_hardlinks(negative_core_manifest, mutated_manifest)
    checksum_path = (
        negative_vendor / f"unsafe-review-core-{expected_version}" / ".cargo-checksum.json"
    )
    checksum_data = json.loads(checksum_path.read_text(encoding="utf-8"))
    checksum_data["files"]["Cargo.toml"] = sha256_file(negative_core_manifest)
    checksum_path.unlink()
    checksum_path.write_text(
        json.dumps(checksum_data, separators=(",", ":")), encoding="utf-8"
    )
    negative_config = work / "negative-version-config.toml"
    write_source_replacement_config(negative_config, negative_vendor)
    negative_version_result = run(
        [
            "cargo",
            "metadata",
            "--manifest-path",
            str(stage_dir / f"unsafe-review-{expected_version}" / "Cargo.toml"),
            "--locked",
            "--offline",
            "--config",
            str(negative_config),
            "--format-version",
            "1",
        ],
        cwd=work,
        log_path=logs / "negative-version.log",
    )
    if negative_version_result.returncode == 0:
        raise SystemExit("negative version-mismatch control unexpectedly succeeded")
    negative_controls.append(
        {
            "control": "deliberately mismatched core package version (0.5.0 vs 0.6.0)",
            "expected": "fail",
            "actual_exit": negative_version_result.returncode,
            "result": "pass",
            "error_class": "candidate package version no longer resolves",
        }
    )

    tampered_vendor = work / "negative-vendor-source"
    clone_vendor(vendor_dir, tampered_vendor)
    tampered_source = (
        tampered_vendor / f"unsafe-review-core-{expected_version}" / "src" / "lib.rs"
    )
    replace_file_outside_hardlinks(
        tampered_source,
        tampered_source.read_bytes() + b"\n// deliberate package-source tamper\n",
    )
    tampered_config = work / "negative-source-config.toml"
    write_source_replacement_config(tampered_config, tampered_vendor)
    negative_source_result = run(
        [
            "cargo",
            "check",
            "--manifest-path",
            str(stage_dir / f"unsafe-review-{expected_version}" / "Cargo.toml"),
            "--locked",
            "--offline",
            "--config",
            str(tampered_config),
            "--target-dir",
            str(work / "target-negative-source"),
        ],
        cwd=work,
        log_path=logs / "negative-source.log",
    )
    if negative_source_result.returncode == 0:
        raise SystemExit("negative source-tamper control unexpectedly succeeded")
    negative_controls.append(
        {
            "control": "deliberately tampered core package source without checksum update",
            "expected": "fail",
            "actual_exit": negative_source_result.returncode,
            "result": "pass",
            "error_class": "packaged source no longer matches approved checksum",
        }
    )

    proof = {
        "schema": "unsafe-review/candidate-package-proof/v1",
        "candidate_sha": head,
        "candidate_tree": tree,
        "version": expected_version,
        "package_versions": versions,
        "lockfile_sha256": lockfile_sha256,
        "toolchain": toolchain,
        "platform": {
            "sys_platform": sys.platform,
            "os_name": os.name,
            "machine": os.environ.get("PROCESSOR_ARCHITECTURE", ""),
        },
        "dependency_resolution": {
            "method": "cargo source replacement to a task-owned directory source outside the checkout",
            "verification_only_remapping": True,
            "repository_manifests_or_lockfile_modified": False,
            "candidate_package_checksums_bound_to_published_archives": True,
            "network_upload": False,
        },
        "packages": package_results,
        "test_only_fixture_staging": staged_test_inputs,
        "extracted_source_checks": package_checks,
        "install": install,
        "negative_controls": negative_controls,
        "limitations": [
            "No crates.io upload, tag, GitHub Release, or publication authorization was performed.",
            "Packaged integration-test targets were not run from the extracted archives; library/bin compilation and packaged library unit tests ran with test-only copies of fixtures/, docs/, and policy/ staged outside the checkout.",
            "Registry-resolution dry runs for CLI/facade necessarily wait for core/CLI visibility; local staged resolution is the pre-publication package build proof.",
        ],
        "claim_boundary": "Proves the staged candidate package archives build, install, and reject deliberately mismatched package inputs on the named platform. Does not prove memory safety, UB-free status, Miri-clean status, site execution, calibrated precision/recall, or installed consumer compatibility by itself.",
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")
    if args.manifest_out:
        manifest = {
            "schema": "unsafe-review/crates-publish-candidate/v1",
            "version": expected_version,
            "qualified_package_source_sha": head,
            "qualified_package_source_tree": tree,
            "lockfile_sha256": lockfile_sha256,
            "toolchain": toolchain["rustc"],
            "package_input_paths": list(PACKAGE_INPUT_PATHS),
            "packages": [
                {
                    "name": item["name"],
                    "version": item["version"],
                    "archive_sha256": item["archive_sha256"],
                    "file_count": item["file_count"],
                    "list_sha256": item["list_sha256"],
                    "content_sha256": item["content_sha256"],
                    "repo_content_sha256": item["repo_content_sha256"],
                    "normalized_manifest_sha256": item["normalized_manifest_sha256"],
                    "dependencies": item["dependencies"],
                }
                for item in package_results
            ],
            "package_proof_sha256": sha256_file(args.out),
            "claim_boundary": "Candidate package content and staged installation evidence only; not publication authorization or a safety/accuracy claim.",
        }
        if args.pull_request is not None:
            manifest["pull_request"] = args.pull_request
        if args.reviewer:
            manifest["independent_reviewer"] = args.reviewer
        if args.required_check:
            manifest["required_check"] = args.required_check
        args.manifest_out.parent.mkdir(parents=True, exist_ok=True)
        args.manifest_out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print(
        json.dumps(
            {
                "result": "pass",
                "candidate_sha": head,
                "candidate_tree": tree,
                "version": expected_version,
                "packages": {
                    item["name"]: {
                        "archive_sha256": item["archive_sha256"],
                        "file_count": item["file_count"],
                    }
                    for item in package_results
                },
                "install": install,
                "negative_controls": len(negative_controls),
                "proof": str(args.out),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
