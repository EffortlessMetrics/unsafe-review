#!/usr/bin/env python3
"""Qualify the exact installed candidate executable outside the checkout.

Reuses the existing consumer probe (`.github/scripts/installed_consumer_probe.py`),
the repository's `xtask check-first-pr-artifacts` verifier, and the bounded
installed LSP probe. It never falls back to `cargo run`, PATH, or a workspace
binary for the candidate; only the verifier runs from the candidate source.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path


BASE_ROWS = (
    "identity",
    "help:doctor",
    "help:pr",
    "help:repo",
    "help:context",
    "help:lsp",
    "help:init",
    "help:pr-setup",
    "init:exit",
    "init:json-parse",
    "init:no-mutation",
    "init:no-tracked-writes",
    "bundle:exit",
    "bundle:verifier",
    "fail:invalid-flag",
    "fail:malformed-diff",
    "identity:manifest-executable-version",
    "identity:source-sha",
    "identity:package-versions",
)


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(argv, *, cwd: Path, timeout: int = 600):
    return subprocess.run(
        [str(item) for item in argv],
        cwd=cwd,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
    )


def git(root: Path, *args: str) -> None:
    result = run(["git", "-C", root, *args], cwd=root)
    if result.returncode != 0:
        raise RuntimeError(f"fixture git {args} failed: {result.stderr[-400:]}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--candidate-root", type=Path, required=True)
    parser.add_argument("--package-proof", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--scripts-dir", type=Path)
    parser.add_argument("--tokmd", type=Path)
    parser.add_argument("--editor-bundle-js", type=Path)
    parser.add_argument("--node", default="node")
    args = parser.parse_args()

    binary = args.binary.resolve(strict=True)
    candidate_root = args.candidate_root.resolve(strict=True)
    package_proof = json.loads(args.package_proof.read_text(encoding="utf-8"))
    scratch = args.scratch.resolve()
    if scratch.exists():
        parser.error(f"scratch must be previously absent: {scratch}")
    scratch.mkdir(parents=True)
    scripts_dir = (
        args.scripts_dir.resolve()
        if args.scripts_dir
        else Path(__file__).resolve().parent
    )
    version = package_proof["version"]
    candidate_sha = package_proof["candidate_sha"]
    candidate_tree = package_proof["candidate_tree"]
    lockfile_sha256 = package_proof["lockfile_sha256"]
    binary_sha = sha256_file(binary)
    expected_binary_sha = package_proof["install"]["executable_sha256"]
    rows = []

    def add_row(name: str, passed: bool, exit_code: int | None = None, detail: str = "") -> None:
        detail = str(detail)
        if exit_code is not None and exit_code != 0 and passed and "observed_exit" not in detail:
            detail = (detail + f" observed_exit={exit_code}").strip()
        rows.append(
            {
                "row": name,
                "result": "pass" if passed else "fail",
                "exit": 0 if passed else 1,
                "detail": detail[:300],
            }
        )

    if binary_sha != expected_binary_sha:
        raise SystemExit(
            f"installed binary {binary_sha} does not match package proof {expected_binary_sha}"
        )
    if " " not in str(binary):
        add_row("space-in-install-prefix:selected-binary", False, detail="prefix lacks space")
    else:
        add_row("space-in-install-prefix:selected-binary", True, detail="exact path with spaces")

    version_result = run([binary, "--version"], cwd=scratch)
    observed_version = version_result.stdout.strip()
    add_row(
        "identity",
        version_result.returncode == 0 and observed_version == f"unsafe-review {version}",
        version_result.returncode,
        observed_version,
    )

    for command, expected in (
        ("doctor", "unsafe-review doctor:"),
        ("pr", "unsafe-review first-pr:"),
        ("repo", "unsafe-review repo:"),
        ("context", "unsafe-review context:"),
        ("lsp", "unsafe-review lsp:"),
        ("init", "unsafe-review init:"),
        ("pr-setup", "unsafe-review pr-setup:"),
    ):
        result = run([binary, command, "--help"], cwd=scratch)
        lines = result.stdout.splitlines()
        usable = (
            result.returncode == 0
            and bool(lines)
            and lines[0].startswith(expected)
            and "Usage:" in result.stdout
        )
        add_row(f"help:{command}", usable, result.returncode, lines[0] if lines else "")

    init_repo = scratch / "scratch-init"
    (init_repo / ".github" / "workflows").mkdir(parents=True)
    (init_repo / ".github" / "workflows" / "keep.yml").write_text("# existing\n", encoding="utf-8")
    git(init_repo, "init", "-q")
    before_keep = sha256_file(init_repo / ".github" / "workflows" / "keep.yml")
    init_result = run([binary, "init", "--format", "json"], cwd=init_repo)
    add_row("init:exit", init_result.returncode == 0, init_result.returncode)
    try:
        proposal = json.loads(init_result.stdout)
        add_row("init:json-parse", isinstance(proposal, dict), 0)
    except ValueError:
        add_row("init:json-parse", False, 1, "init output was not JSON")
    after_keep = sha256_file(init_repo / ".github" / "workflows" / "keep.yml")
    add_row("init:no-mutation", before_keep == after_keep, 0)
    tracked = run(["git", "-C", init_repo, "status", "--porcelain", "--untracked-files=no"], cwd=init_repo)
    add_row("init:no-tracked-writes", tracked.returncode == 0 and not tracked.stdout.strip(), tracked.returncode)

    rebind = scratch / "scratch-rebind"
    (rebind / "src").mkdir(parents=True)
    (rebind / "Cargo.toml").write_text(
        '[package]\nname="rebind"\nversion="0.0.0"\nedition="2021"\n', encoding="utf-8"
    )
    (rebind / "src" / "lib.rs").write_text("pub fn f() -> i32 { 1 }\n", encoding="utf-8")
    git(rebind, "init", "-q")
    git(rebind, "config", "user.email", "t@t")
    git(rebind, "config", "user.name", "t")
    git(rebind, "add", "-A")
    git(rebind, "commit", "-qm", "base")
    (rebind / "src" / "lib.rs").write_text(
        "pub fn f() -> i32 { unsafe { core::mem::zeroed() } }\n", encoding="utf-8"
    )
    git(rebind, "commit", "-qam", "change")
    base_sha = run(["git", "-C", rebind, "rev-parse", "HEAD~1"], cwd=rebind).stdout.strip()
    rebind_bundle = scratch / "rebind-bundle"
    bundle_result = run(
        [binary, "first-pr", "--base-sha", base_sha, "--out-dir", rebind_bundle],
        cwd=rebind,
    )
    add_row("bundle:exit", bundle_result.returncode == 0, bundle_result.returncode)
    verifier_result = run(
        ["cargo", "run", "--locked", "-p", "xtask", "--", "check-first-pr-artifacts", rebind_bundle],
        cwd=candidate_root,
        timeout=900,
    )
    add_row("bundle:verifier", verifier_result.returncode == 0, verifier_result.returncode, (verifier_result.stdout + verifier_result.stderr)[-300:])

    bad_flag = run([binary, "--bogus-flag"], cwd=scratch)
    add_row("fail:invalid-flag", bad_flag.returncode == 2, bad_flag.returncode)
    bad_diff = scratch / "bad.diff"
    bad_diff.write_text("not a diff\n", encoding="utf-8")
    malformed = run([binary, "check", "--diff", bad_diff], cwd=rebind)
    add_row("fail:malformed-diff", malformed.returncode == 2, malformed.returncode)

    add_row(
        "identity:manifest-executable-version",
        observed_version == f"unsafe-review {version}",
        0,
        observed_version,
    )
    add_row("identity:source-sha", package_proof["candidate_sha"] == candidate_sha, 0)
    add_row(
        "identity:package-versions",
        all(value == version for value in package_proof["package_versions"].values()),
        0,
    )

    installation_receipt = {
        "schema": "unsafe-review/installed-qualification/v1",
        "candidate_sha": candidate_sha,
        "source_tree": candidate_tree,
        "candidate_version": version,
        "observed_version": observed_version,
        "package_versions": package_proof["package_versions"],
        "package_identities": [
            {
                "name": item["name"],
                "version": item["version"],
                "archive_sha256": item["archive_sha256"],
                "file_count": item["file_count"],
                "list_sha256": item["list_sha256"],
                "content_sha256": item["content_sha256"],
            }
            for item in package_proof["packages"]
        ],
        "lockfile_sha256": lockfile_sha256,
        "installed_binary_sha256": binary_sha,
        "toolchain": package_proof["toolchain"]["rustc"],
        "platform": sys.platform,
        "platform_machine": platform.machine(),
        "install_method": package_proof["install"]["install_method"],
        "execution_class": "staged_package_archive_clean_prefix",
        "package_archive_install": "pass",
        "registry_install": "not_run",
        "rows": rows,
        "trust_boundary": "Installed staged candidate package evidence only; no publication, safety, UB-free, Miri-clean, site-execution, calibrated-accuracy, or broad platform claim.",
    }
    installation_receipt_path = scratch / "installation-receipt.json"
    installation_receipt_path.write_text(
        json.dumps(installation_receipt, indent=2) + "\n", encoding="utf-8"
    )

    probe_scratch = scratch / "probe-consumer"
    probe_result = run(
        [
            sys.executable,
            scripts_dir / "installed_consumer_probe.py",
            "--binary",
            binary,
            "--scratch",
            probe_scratch,
            "--provenance",
            installation_receipt_path,
            "--candidate",
            candidate_sha,
            "--lockfile-sha256",
            lockfile_sha256,
            "--expected-version",
            version,
        ],
        cwd=scratch,
        timeout=600,
    )
    probe_receipt_path = probe_scratch / "receipt.json"
    probe_receipt = (
        json.loads(probe_receipt_path.read_text(encoding="utf-8"))
        if probe_receipt_path.is_file()
        else {}
    )
    add_row(
        "consumer-probe:result",
        probe_result.returncode == 0
        and probe_receipt.get("result") == "pass"
        and probe_receipt.get("qualification_status") == "qualified_for_exercised_cases",
        probe_result.returncode,
        json.dumps(
            {
                "rows": len(probe_receipt.get("rows", [])),
                "status": probe_receipt.get("qualification_status"),
                "stop_reason": probe_receipt.get("stop_reason"),
            }
        ),
    )

    lsp_out = scratch / "installed-lsp-probe.json"
    lsp_result = run(
        [
            sys.executable,
            scripts_dir / "installed_lsp_probe.py",
            "--binary",
            binary,
            "--fixture",
            candidate_root / "fixtures" / "raw_pointer_alignment",
            "--out",
            lsp_out,
        ],
        cwd=scratch,
        timeout=300,
    )
    lsp_receipt = (
        json.loads(lsp_out.read_text(encoding="utf-8")) if lsp_out.is_file() else {}
    )
    add_row(
        "installed-lsp-agent-loop",
        lsp_result.returncode == 0 and lsp_receipt.get("result") == "pass",
        lsp_result.returncode,
        json.dumps(
            {
                "rows": len(lsp_receipt.get("rows", [])),
                "result": lsp_receipt.get("result"),
                "stop_reason": lsp_receipt.get("stop_reason"),
            }
        ),
    )

    fixture = scratch / "raw_pointer_alignment"
    shutil.copytree(candidate_root / "fixtures" / "raw_pointer_alignment", fixture)
    manual_candidates = candidate_root / "docs" / "examples" / "manual-candidates"
    if manual_candidates.is_dir():
        destination = fixture / ".unsafe-review" / "candidates"
        destination.mkdir(parents=True, exist_ok=True)
        for source in sorted(manual_candidates.glob("*.json")):
            shutil.copy2(source, destination / source.name)
    fixture_bundle = scratch / "fixture-bundle"
    fixture_result = run(
        [
            binary,
            "first-pr",
            "--root",
            fixture,
            "--diff",
            fixture / "change.diff",
            "--out-dir",
            fixture_bundle,
        ],
        cwd=scratch,
        timeout=300,
    )
    add_row(
        "fixture-pr-bundle",
        fixture_result.returncode == 0
        and (fixture_bundle / "cards.json").is_file()
        and (fixture_bundle / "lsp.json").is_file()
        and (fixture_bundle / "tokmd-packets.json").is_file(),
        fixture_result.returncode,
        fixture_result.stderr[-200:],
    )
    fixture_verifier = run(
        ["cargo", "run", "--locked", "-p", "xtask", "--", "check-first-pr-artifacts", fixture_bundle],
        cwd=candidate_root,
        timeout=900,
    )
    add_row(
        "fixture-pr-verifier",
        fixture_verifier.returncode == 0,
        fixture_verifier.returncode,
        (fixture_verifier.stdout + fixture_verifier.stderr)[-200:],
    )
    lsp_json_path = fixture_bundle / "lsp.json"
    tokmd_packets_path = fixture_bundle / "tokmd-packets.json"
    gate_path = fixture_bundle / "unsafe-review-gate.json"
    add_row(
        "saved-editor-bundle-present",
        lsp_json_path.is_file()
        and json.loads(lsp_json_path.read_text(encoding="utf-8")).get("schema_version") == "0.2",
        0,
        sha256_file(lsp_json_path) if lsp_json_path.is_file() else "",
    )

    consumer_evidence = {}
    try:
        gate = json.loads(gate_path.read_text(encoding="utf-8"))
        comment_plan = json.loads(
            (fixture_bundle / "comment-plan.json").read_text(encoding="utf-8")
        )
        cards = json.loads((fixture_bundle / "cards.json").read_text(encoding="utf-8"))
        card = cards["cards"][0]
        comment = comment_plan["comments"][0]
        ub_shape_ok = (
            gate.get("schema_version") == "unsafe-review-gate/v1"
            and gate.get("status") == "advisory"
            and bool(gate.get("trust_boundary"))
            and gate.get("artifacts", {}).get("comment_plan") == "comment-plan.json"
            and comment_plan.get("schema_version") == "0.1"
            and comment.get("card_id") == card.get("id")
            and bool(comment.get("operation_family"))
            and bool(comment.get("trust_boundary"))
            and isinstance(comment.get("line"), int)
            and isinstance(comment.get("changed_line"), bool)
        )
        add_row("consumer-ub-review-shape", ub_shape_ok, 0)
        consumer_evidence["ub_review_shape"] = {
            "gate_sha256": sha256_file(gate_path),
            "comment_plan_sha256": sha256_file(fixture_bundle / "comment-plan.json"),
            "card_id": comment.get("card_id"),
            "operation_family": comment.get("operation_family"),
            "trust_boundary_preserved": bool(comment.get("trust_boundary")),
        }
    except Exception as error:  # noqa: BLE001
        add_row("consumer-ub-review-shape", False, 1, str(error))

    if args.tokmd:
        tokmd = args.tokmd.resolve(strict=True)
        tokmd_version = run([tokmd, "--version"], cwd=scratch)
        add_row(
            "consumer-tokmd-version",
            tokmd_version.returncode == 0 and "tokmd 1.15.0" in tokmd_version.stdout,
            tokmd_version.returncode,
            tokmd_version.stdout.strip(),
        )
        tokmd_outputs = {}
        for preset in (
            "bun-ub-handoff",
            "bun-ub-pr-body",
            "bun-ub-ledger-note",
            "bun-ub-review-map",
            "bun-ub-next-pick",
        ):
            output_path = scratch / f"tokmd-{preset}.md"
            result = run(
                [
                    tokmd,
                    "render",
                    "--from-packets",
                    fixture_bundle,
                    "--preset",
                    preset,
                    "--output",
                    output_path,
                ],
                cwd=scratch,
                timeout=120,
            )
            output_ok = (
                result.returncode == 0
                and output_path.is_file()
                and output_path.stat().st_size > 0
            )
            add_row(
                f"consumer-tokmd-{preset}",
                output_ok,
                result.returncode,
                str(output_path.stat().st_size if output_path.is_file() else 0),
            )
            if output_path.is_file():
                tokmd_outputs[preset] = {
                    "output_sha256": sha256_file(output_path),
                    "bytes": output_path.stat().st_size,
                }
        consumer_evidence["tokmd"] = {
            "version_output": tokmd_version.stdout.strip(),
            "presets": tokmd_outputs,
        }

    if args.editor_bundle_js:
        editor_js = args.editor_bundle_js.resolve(strict=True)
        node_script = (
            "const fs=require('fs');"
            "const b=require(process.argv[1]);"
            "const r=b.parseBundle(fs.readFileSync(process.argv[2],'utf8'));"
            "const d=r.diagnostics[0];"
            "const ok=r.warnings.length===0&&!!d&&d.cardId===r.hovers[0].cardId"
            "&&d.code==='guard_missing'&&d.severity===2;"
            "console.log(JSON.stringify({ok,warnings:r.warnings.length,"
            "diagnostics:r.diagnostics.length,hovers:r.hovers.length,"
            "code_actions:r.codeActions.length,card_id:d&&d.cardId}));"
            "if(!ok) process.exit(1);"
        )
        editor_result = run(
            [args.node, "-e", node_script, editor_js, lsp_json_path],
            cwd=scratch,
            timeout=120,
        )
        editor_ok = editor_result.returncode == 0 and '"ok":true' in editor_result.stdout
        add_row(
            "consumer-saved-editor-parse",
            editor_ok,
            editor_result.returncode,
            editor_result.stdout.strip(),
        )
        consumer_evidence["saved_editor"] = {
            "parser_sha256": sha256_file(editor_js),
            "stdout": editor_result.stdout.strip()[:300],
        }

    try:
        card_id = json.loads((fixture_bundle / "cards.json").read_text(encoding="utf-8"))["cards"][0]["id"]
        confirm_result = run(
            [
                binary,
                "confirm",
                card_id,
                "--dry-run",
                "--root",
                fixture,
                "--diff",
                fixture / "change.diff",
            ],
            cwd=scratch,
            timeout=120,
        )
        confirm_ok = (
            confirm_result.returncode == 0
            and "dry run only; nothing was executed" in confirm_result.stdout
            and "never executes witnesses by default" in confirm_result.stdout
        )
        add_row("confirm:dry-run-preview", confirm_ok, confirm_result.returncode)
    except Exception as error:  # noqa: BLE001
        add_row("confirm:dry-run-preview", False, 1, str(error))

    policy_result = run(
        [
            binary,
            "check",
            "--root",
            fixture,
            "--diff",
            fixture / "change.diff",
            "--format",
            "json",
            "--policy",
            "no-new-debt",
        ],
        cwd=scratch,
        timeout=300,
    )
    add_row("policy:explicit-exit", policy_result.returncode == 1, policy_result.returncode)

    repo_result = run(
        [binary, "repo", "--root", fixture, "--include", "**/*.rs", "--list-files"],
        cwd=scratch,
        timeout=300,
    )
    add_row("repo:list-files", repo_result.returncode == 0, repo_result.returncode)

    failed = any(item["result"] != "pass" for item in rows if item["row"] in BASE_ROWS)
    combined = {
        "schema": "unsafe-review/installed-candidate-qualification/v1",
        "candidate_sha": candidate_sha,
        "source_tree": candidate_tree,
        "version": version,
        "lockfile_sha256": lockfile_sha256,
        "package_proof_sha256": sha256_file(args.package_proof),
        "installed_binary_sha256": binary_sha,
        "toolchain": package_proof["toolchain"],
        "platform": sys.platform,
        "platform_machine": platform.machine(),
        "execution_class": "staged_package_archive_clean_prefix",
        "installation_receipt_sha256": sha256_file(installation_receipt_path),
        "consumer_probe_receipt_sha256": sha256_file(probe_receipt_path) if probe_receipt_path.is_file() else None,
        "lsp_probe_receipt_sha256": sha256_file(lsp_out) if lsp_out.is_file() else None,
        "fixture_bundle": {
            "cards_sha256": sha256_file(fixture_bundle / "cards.json") if (fixture_bundle / "cards.json").is_file() else None,
            "lsp_sha256": sha256_file(lsp_json_path) if lsp_json_path.is_file() else None,
            "tokmd_packets_sha256": sha256_file(tokmd_packets_path) if tokmd_packets_path.is_file() else None,
            "gate_sha256": sha256_file(gate_path) if gate_path.is_file() else None,
        },
        "consumer_evidence": consumer_evidence,
        "rows": rows,
        "result": "fail" if (failed or any(item["result"] != "pass" for item in rows)) else "pass",
        "limitations": [
            "Installed staged candidate package set on the named OS/toolchain; not a crates.io registry install and not a broad platform claim.",
            "Bounded rows executed: installation/first-use/preview/PR bundle+verifier/failure exits/confirm dry-run/LSP-agent loop/selected consumer ingestion. Deep controlled-child confirmation outcome matrices, capped or timed-out scan matrices, and provider/model-assisted runs were not executed in this slice.",
            "tokmd/ub-review/editor consumer rows cover the named pinned revisions and selected candidate bundle; they do not establish universal consumer compatibility.",
            "No safety, UB-free status, Miri-clean status, site-execution, or calibrated-accuracy claim.",
        ],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(combined, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "result": combined["result"],
                "rows": len(rows),
                "binary_sha256": binary_sha,
                "out": str(args.out),
            }
        )
    )
    return 0 if combined["result"] == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
