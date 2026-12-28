"""Tests for receipt evaluation, multipart matcher, submit destination guard, UDS RPC, and Swift cache."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

SPD_DIR = Path(__file__).resolve().parents[1]
if str(SPD_DIR) not in sys.path:
    sys.path.insert(0, str(SPD_DIR))

from modules.browser import call_uds_rpc, serve_uds_rpc, validate_submit_destination
from modules.closing import ensure_native_binary
from modules.config import SecretRedactor
from modules.paths import session_socket_path
from modules.receipt import build_request_matcher, evaluate_receipt, inspect_json_outcome


def test_multipart_and_trailing_slash_request_matcher() -> None:
    matcher = build_request_matcher(
        "directory.example.org",
        target_url="https://example.com/",
        tool_name="ExampleBrand",
        submit_action_url="https://directory.example.org/api/submit",
    )
    # Trailing slash omitted in form body
    req_urlencoded = SimpleNamespace(
        method="POST",
        url="https://directory.example.org/api/submit",
        headers={"content-type": "application/x-www-form-urlencoded"},
        post_data="website=https%3A%2F%2Fexample.com&name=ExampleBrand",
    )
    assert matcher(req_urlencoded) is True

    # Multipart upload with binary body (post_data=None): ONLY matches validated submit_action_url!
    req_multipart_submit = SimpleNamespace(
        method="POST",
        url="https://directory.example.org/api/submit",
        headers={"content-type": "multipart/form-data; boundary=----abc"},
        post_data=None,
    )
    assert matcher(req_multipart_submit) is True

    req_multipart_upload_helper = SimpleNamespace(
        method="POST",
        url="https://directory.example.org/api/upload",
        headers={"content-type": "multipart/form-data; boundary=----abc"},
        post_data=None,
    )
    assert matcher(req_multipart_upload_helper) is False

    # Opaque multipart without action/endpoint context MUST be rejected (P0-R2-07)
    strict_matcher = build_request_matcher("directory.example.org", target_url="https://example.com/", tool_name="ExampleBrand")
    assert strict_matcher(req_multipart_submit) is False

    # Same-origin telemetry/analytics POST returning arbitrary JSON is rejected (P0-07)
    req_analytics = SimpleNamespace(
        method="POST",
        url="https://directory.example.org/analytics/collect",
        headers={"content-type": "application/json"},
        post_data='{"event":"click","name":"ExampleBrand","website":"https://example.com"}',
    )
    assert matcher(req_analytics) is False

    # Cross-origin unrelated POST rejected
    req_third_party = SimpleNamespace(
        method="POST",
        url="https://analytics.other.io/collect",
        headers={"content-type": "application/json"},
        post_data='{"event":"click"}',
    )
    assert matcher(req_third_party) is False


def test_receipt_verdict_and_negation_guard() -> None:
    ok = evaluate_receipt(
        [{"kind": "review", "text": "Your tool was successfully submitted for review", "url": "https://d.org/submit"}],
        before_url="https://d.org/submit",
        matched_requests=1,
    )
    assert ok.matched is True and ok.status == "awaiting_approval"

    negated = evaluate_receipt(
        [{"kind": "submitted", "text": "Your tool has not been submitted yet", "url": "https://d.org/submit"}],
        before_url="https://d.org/submit",
        matched_requests=1,
    )
    assert negated.matched is False and negated.status == "outcome_unknown"

    challenge = evaluate_receipt(
        [{"kind": "challenge", "text": "Please verify you are human", "url": "https://d.org/submit"}],
        before_url="https://d.org/submit",
        matched_requests=0,
    )
    assert challenge.matched is False and challenge.status == "challenge"

    assert inspect_json_outcome({"success": True}) == ("success", "success=true")
    assert inspect_json_outcome({"ok": False, "error": "bad"}) == ("failure", "explicit failure")


def test_submit_destination_guard() -> None:
    assert validate_submit_destination("https://dir.example.org/api/submit", "https://dir.example.org/submit") == "dir.example.org"
    with pytest.raises(ValueError):
        validate_submit_destination("https://dir.example.org/your-form-id", "https://dir.example.org/submit")
    with pytest.raises(ValueError):
        validate_submit_destination("https://evil.other.org/submit", "https://dir.example.org/submit")


def test_uds_json_rpc_roundtrip(tmp_path: Path) -> None:
    sock = session_socket_path("TestBrand", base=tmp_path)

    class _FakeSession:
        redactor = SecretRedactor()

        def dispatch_rpc(self, req: dict) -> dict:
            return {"echo": req.get("op"), "ok": True}

    t = threading.Thread(target=serve_uds_rpc, args=(_FakeSession(), sock), daemon=True)
    t.start()
    for _ in range(50):
        if sock.exists():
            break
        time.sleep(0.02)

    reply = call_uds_rpc(sock, {"op": "ping"})
    assert reply["ok"] is True
    assert reply["result"]["echo"] == "ping"
    quit_reply = call_uds_rpc(sock, {"op": "quit"})
    assert quit_reply["ok"] is True
    t.join(timeout=2.0)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Swift helper cache test")
def test_swift_binary_cached_under_20ms(tmp_path: Path) -> None:
    native_dir = tmp_path / "native"
    native_dir.mkdir()
    (native_dir / "closing_window.swift").write_text(
        (SPD_DIR / "native" / "closing_window.swift").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    exe1 = ensure_native_binary("closing_window.swift", base=tmp_path)
    assert exe1.is_file()
    t0 = time.monotonic()
    exe2 = ensure_native_binary("closing_window.swift", base=tmp_path)
    elapsed_ms = (time.monotonic() - t0) * 1000
    assert exe1 == exe2
    assert elapsed_ms < 20.0, f"Expected cached binary lookup <20ms, got {elapsed_ms:.2f}ms"
