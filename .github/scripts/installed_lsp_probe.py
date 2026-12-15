#!/usr/bin/env python3
"""Probe the exact installed `unsafe-review lsp` executable over stdio.

Reuses the bounded protocol assertions from xtask/src/lsp_smoke.rs: initialize
capabilities, published diagnostic identity, hover trust boundary, command-only
code actions, agent packet, witness route, witness command, then shutdown.
Never falls back to `cargo run`, PATH, or a workspace binary.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path


TIMEOUT_SECONDS = 120


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class LspConnection:
    def __init__(self, process: subprocess.Popen):
        self.process = process
        self.messages: queue.Queue = queue.Queue()
        self.reader = threading.Thread(target=self._read_loop, daemon=True)
        self.reader.start()

    def _read_loop(self) -> None:
        stream = self.process.stdout
        try:
            while True:
                length = None
                while True:
                    line = stream.readline()
                    if not line:
                        self.messages.put(("error", "live LSP server closed stdout before sending a message"))
                        return
                    if line in (b"\r\n", b"\n"):
                        break
                    text = line.decode("ascii", errors="replace").strip()
                    if text.lower().startswith("content-length:"):
                        length = int(text.split(":", 1)[1].strip())
                if length is None:
                    self.messages.put(("error", "LSP message has no Content-Length"))
                    return
                body = b""
                while len(body) < length:
                    chunk = stream.read(length - len(body))
                    if not chunk:
                        self.messages.put(("error", "live LSP server closed stdout while reading body"))
                        return
                    body += chunk
                self.messages.put(("message", json.loads(body.decode("utf-8"))))
        except Exception as error:  # noqa: BLE001 - bounded diagnostic
            self.messages.put(("error", f"LSP reader failed: {error}"))

    def send(self, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        self.process.stdin.write(header + body)
        self.process.stdin.flush()

    def receive_until(self, predicate, timeout: float = TIMEOUT_SECONDS) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("timed out waiting for live LSP message")
            try:
                kind, value = self.messages.get(timeout=remaining)
            except queue.Empty as error:
                raise RuntimeError("timed out waiting for live LSP message") from error
            if kind == "error":
                raise RuntimeError(value)
            if predicate(value):
                return value

    def wait_for_id(self, request_id: int) -> dict:
        return self.receive_until(lambda message: message.get("id") == request_id)

    def wait_for_method(self, method: str) -> dict:
        return self.receive_until(lambda message: message.get("method") == method)


def file_uri(path: Path) -> str:
    resolved = path.resolve()
    text = str(resolved).replace("\\", "/")
    if len(text) >= 2 and text[1] == ":":
        return "file:///" + text[0] + "%3A" + text[2:]
    return "file://" + text


def validate_initialize(response: dict) -> None:
    result = response.get("result") or {}
    capabilities = result.get("capabilities")
    if not isinstance(capabilities, dict):
        raise RuntimeError("initialize response has no capabilities")
    if capabilities.get("textDocumentSync") is None:
        raise RuntimeError("initialize response has no textDocumentSync")
    if capabilities.get("hoverProvider") is not True:
        raise RuntimeError("initialize response has no hoverProvider")
    provider = capabilities.get("codeActionProvider")
    if not isinstance(provider, dict) or not provider.get("codeActionKinds"):
        raise RuntimeError("initialize response has no codeActionProvider kinds")
    commands = (capabilities.get("executeCommandProvider") or {}).get("commands")
    if not isinstance(commands, list):
        raise RuntimeError("initialize response has no execute-command list")
    for required in (
        "unsafe-review.refresh",
        "unsafe-review.collectAgentPacket",
        "unsafe-review.explainWitnessRoute",
        "unsafe-review.collectWitnessCommand",
        "unsafe-review.openRelatedTest",
    ):
        if required not in commands:
            raise RuntimeError(f"initialize response is missing execute command {required}")


def validate_diagnostic(notification: dict) -> tuple[str, dict]:
    diagnostics = (notification.get("params") or {}).get("diagnostics")
    if not isinstance(diagnostics, list) or not diagnostics:
        raise RuntimeError("publishDiagnostics has no diagnostic from raw_pointer_alignment")
    diagnostic = diagnostics[0]
    data = diagnostic.get("data") or {}
    card_id = data.get("card_id")
    if not isinstance(card_id, str) or not card_id:
        raise RuntimeError("published diagnostic has no canonical card_id")
    if diagnostic.get("source") != "unsafe-review":
        raise RuntimeError("published diagnostic source is not unsafe-review")
    if not isinstance(data.get("operation_family"), str) or data.get("coverage") is None:
        raise RuntimeError("published diagnostic lacks canonical ReviewCard data")
    position = (diagnostic.get("range") or {}).get("start") or {}
    if not isinstance(position.get("line"), int) or not isinstance(position.get("character"), int):
        raise RuntimeError("published diagnostic lacks a valid range start")
    return card_id, position


def validate_hover(response: dict, card_id: str) -> None:
    result = response.get("result") or {}
    contents = (result.get("contents") or {}).get("value")
    if not isinstance(contents, str):
        raise RuntimeError("hover response has no markdown contents")
    if card_id not in contents or "not memory-safety proof" not in contents:
        raise RuntimeError("hover response lost canonical identity or trust boundary")


def validate_code_actions(response: dict, card_id: str) -> dict:
    actions = response.get("result")
    if not isinstance(actions, list) or not actions:
        raise RuntimeError("code-action response has no action array")
    if any(isinstance(action, dict) and "edit" in action for action in actions):
        raise RuntimeError("code-action response is not command-only")
    for action in actions:
        command = action.get("command")
        arguments = action.get("arguments") or []
        if (
            command == "unsafe-review.collectAgentPacket"
            and arguments
            and isinstance(arguments[0], dict)
            and arguments[0].get("card_id") == card_id
            and isinstance(arguments[0].get("analysis"), dict)
        ):
            return arguments[0]["analysis"]
    raise RuntimeError("code-action response lost packet/analysis identity")


def validate_packet(response: dict, card_id: str) -> None:
    text = response.get("result")
    if not isinstance(text, str):
        raise RuntimeError("agent-packet command returned no packet")
    packet = json.loads(text)
    if packet.get("card_id") != card_id:
        raise RuntimeError("agent packet card_id does not match diagnostic card_id")
    if packet.get("repair_scope") != "this card only":
        raise RuntimeError("agent packet is not bounded to this card")
    if not isinstance(packet.get("confirmation_cue"), dict):
        raise RuntimeError("agent packet has no confirmation cue")
    if not isinstance(packet.get("do_not_do"), list):
        raise RuntimeError("agent packet has no do_not_do list")
    boundary = packet.get("trust_boundary")
    if not isinstance(boundary, str) or "not UB-free status" not in boundary:
        raise RuntimeError("agent packet lost trust boundary")


def validate_witness_route(response: dict, card_id: str) -> None:
    result = response.get("result") or {}
    boundary = result.get("trust_boundary")
    if (
        result.get("kind") != "unsafe-review.witness_route"
        or result.get("card_id") != card_id
        or not isinstance(result.get("route"), str)
        or not isinstance(boundary, str)
        or "not a site-execution claim" not in boundary
    ):
        raise RuntimeError("witness-route response lost bounded receipt guidance")


def validate_witness_command(response: dict, card_id: str) -> None:
    result = response.get("result") or {}
    boundary = result.get("trust_boundary")
    if (
        result.get("kind") != "unsafe-review.witness_command"
        or result.get("card_id") != card_id
        or not isinstance(result.get("command"), str)
        or not isinstance(boundary, str)
        or "not a site-execution claim" not in boundary
    ):
        raise RuntimeError("witness-command response lost verification boundary")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, required=True)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    binary = args.binary.resolve(strict=True)
    fixture = args.fixture.resolve(strict=True)
    rows = []
    receipt = {
        "schema": "unsafe-review/installed-lsp-probe/v1",
        "binary": str(binary),
        "binary_sha256": sha256_file(binary),
        "fixture": str(fixture),
        "rows": rows,
        "limitations": [
            "No safety, UB-free status, Miri-clean status, site-execution, or calibrated-accuracy claim.",
            "Runs the installed executable selected by exact path; never falls back to cargo run or PATH.",
        ],
    }

    def row(name: str, passed: bool, detail: str = "") -> None:
        rows.append({"row": name, "result": "pass" if passed else "fail", "detail": detail[:300]})

    process = subprocess.Popen(
        [str(binary), "lsp"],
        cwd=fixture,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    connection = None
    try:
        connection = LspConnection(process)
        source_uri = file_uri(fixture / "src/lib.rs")
        fixture_uri = file_uri(fixture)
        connection.send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "processId": None,
                    "rootUri": fixture_uri,
                    "capabilities": {},
                    "workspaceFolders": [{"uri": fixture_uri, "name": "raw_pointer_alignment"}],
                },
            }
        )
        initialize = connection.wait_for_id(1)
        validate_initialize(initialize)
        row("lsp:initialize-capabilities", True)
        connection.send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        diagnostics = connection.wait_for_method("textDocument/publishDiagnostics")
        card_id, position = validate_diagnostic(diagnostics)
        row("lsp:diagnostic-canonical-card", True, card_id)
        connection.send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "textDocument/hover",
                "params": {
                    "textDocument": {"uri": source_uri},
                    "position": position,
                },
            }
        )
        hover = connection.wait_for_id(3)
        validate_hover(hover, card_id)
        row("lsp:hover-identity-boundary", True)
        connection.send(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "textDocument/codeAction",
                "params": {
                    "textDocument": {"uri": source_uri},
                    "range": {"start": position, "end": position},
                    "context": {"diagnostics": []},
                },
            }
        )
        code_actions = connection.wait_for_id(4)
        analysis = validate_code_actions(code_actions, card_id)
        row("lsp:code-actions-command-only", True)
        for request_id, command, validator, label in (
            (5, "unsafe-review.collectAgentPacket", validate_packet, "lsp:agent-packet-bounded"),
            (6, "unsafe-review.explainWitnessRoute", validate_witness_route, "lsp:witness-route-bounded"),
            (7, "unsafe-review.collectWitnessCommand", validate_witness_command, "lsp:witness-command-bounded"),
        ):
            connection.send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "workspace/executeCommand",
                    "params": {
                        "command": command,
                        "arguments": [{"card_id": card_id, "analysis": analysis}],
                    },
                }
            )
            response = connection.wait_for_id(request_id)
            validator(response, card_id)
            row(label, True)
        connection.send({"jsonrpc": "2.0", "id": 2, "method": "shutdown", "params": None})
        shutdown = connection.wait_for_id(2)
        if shutdown.get("error") is not None:
            raise RuntimeError("live LSP shutdown returned an error")
        row("lsp:shutdown", True)
        connection.send({"jsonrpc": "2.0", "method": "exit", "params": None})
        try:
            exit_code = process.wait(timeout=30)
            row("lsp:clean-exit", exit_code == 0, f"exit={exit_code}")
        except subprocess.TimeoutExpired:
            process.kill()
            row("lsp:clean-exit", False, "server did not exit after shutdown")
    except Exception as error:  # noqa: BLE001 - bounded diagnostic
        row("lsp:protocol-loop", False, str(error))
        receipt["stop_reason"] = str(error)[:400]
        try:
            process.kill()
        except OSError:
            pass
    finally:
        try:
            process.wait(timeout=10)
        except Exception:  # noqa: BLE001
            pass
    failed = any(item["result"] != "pass" for item in rows)
    receipt["result"] = "fail" if failed else "pass"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"result": receipt["result"], "rows": len(rows), "out": str(args.out)}))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
