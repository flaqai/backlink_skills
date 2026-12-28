"""Tests for HTML screening, dual-stack SSRF guard, CSV import, and 100-site async probe speed."""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import httpx
import pytest

SPD_DIR = Path(__file__).resolve().parents[1]
if str(SPD_DIR) not in sys.path:
    sys.path.insert(0, str(SPD_DIR))

from modules.ledger import Ledger
from modules.recon import (
    assert_public_host,
    clean_url,
    evaluate_screen,
    import_csv_candidates,
    inspect_html,
    probe_many,
)

FREE_HTML = """
<html><body><main>
  <h1>Submit your AI tool for free</h1>
  <p>Free basic tool listing submission. Backlink is optional and not required.</p>
  <form action="/api/submit" method="post">
    <label for="n">Tool Name</label><input id="n" name="tool_name" required>
    <label for="u">Website URL</label><input id="u" name="website" required>
    <button type="submit">Submit Tool</button>
  </form>
</main></body></html>
"""

PAID_HTML = """
<html><body><main>
  <p>Only paid listings are accepted. Payment is required to submit.</p>
  <form action="/checkout" method="post">
    <input name="tool_name" placeholder="Tool Name">
    <input name="website" placeholder="Website URL">
    <button type="submit">Continue to payment</button>
  </form>
</main></body></html>
"""

BACKLINK_HTML = """
<html><body><main>
  <p>You must add a backlink to our site before submitting.</p>
  <form action="/submit" method="post">
    <input name="tool_name" placeholder="Product name">
    <input name="website" placeholder="Website URL">
    <button type="submit">Submit</button>
  </form>
</main></body></html>
"""

PLACEHOLDER_HTML = """
<html><body><main>
  <p>Free tool listing</p>
  <form action="/your-form-id" method="post">
    <input name="tool_name" placeholder="Product name">
    <input name="website" placeholder="Website URL">
    <button type="submit">Submit</button>
  </form>
</main></body></html>
"""


def test_screening_decisions() -> None:
    assert evaluate_screen(inspect_html(FREE_HTML, "https://a.example/submit"))[0] == "candidate"
    assert evaluate_screen(inspect_html(PAID_HTML, "https://b.example/submit"))[0] == "exclude"
    assert evaluate_screen(inspect_html(BACKLINK_HTML, "https://c.example/submit"))[0] == "exclude"
    assert evaluate_screen(inspect_html(PLACEHOLDER_HTML, "https://d.example/submit"))[0] == "exclude"


def test_clean_url_preserves_legit_params_and_strips_tracking() -> None:
    cleaned = clean_url("https://dir.example.com/submit?lang_code=en&utm_source=x&token=secret123&gclid=99")
    assert cleaned == "https://dir.example.com/submit?lang_code=en"


def test_ssrf_blocks_ipv4_and_ipv6_loopback() -> None:
    with pytest.raises(ValueError, match="SSRF"):
        assert_public_host("127.0.0.1", 80)
    with pytest.raises(ValueError, match="SSRF"):
        assert_public_host("::1", 80)


def test_100_sites_async_probe_under_2_seconds() -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, text=FREE_HTML)

    transport = httpx.MockTransport(_handler)
    targets = [(f"dir{i}.example.org", f"https://dir{i}.example.org/submit") for i in range(100)]
    t0 = time.monotonic()
    results = asyncio.run(probe_many(targets, concurrency=32, transport=transport, ssrf_check=False))
    elapsed = time.monotonic() - t0
    assert len(results) == 100
    assert all(r["decision"] == "candidate" for r in results)
    assert elapsed < 2.0, f"Expected <2s for 100 async probes, got {elapsed:.2f}s"


def test_csv_import_relative_only(tmp_path: Path) -> None:
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    csv_file = tmp_path / "data" / "custom.csv"
    csv_file.parent.mkdir(parents=True, exist_ok=True)
    csv_file.write_text("domain,url\nfreeai.example.org,https://freeai.example.org/submit\n", encoding="utf-8")
    res = import_csv_candidates(ledger, "data/custom.csv", base=tmp_path)
    assert res["imported"] == 1
    with pytest.raises(ValueError, match="Absolute"):
        import_csv_candidates(ledger, str(csv_file), base=tmp_path)
