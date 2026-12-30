"""CNB form and receipt path on a real Ego space and a loopback-only fixture."""

import os
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from brand import BrandGateway
from ego import connect_ego, release_ego
import modules.browser as cnb_browser
from runtime import Run, Stopped, write_json
from test_workflow import config
from workflow import Campaign

pytestmark = pytest.mark.skipif(os.getenv("CNB_EGO_INTEGRATION") != "1", reason="requires the local Ego app")

FORM = """<html><head><title>Local directory fixture</title></head>
<body><main><p>Free listing with editorial review.</p>
<form method="post" action="/submit-product">
  <label>Name <input id="tool" name="tool" required></label>
  <label>Website <input id="website" name="website" type="url" required></label>
  <button id="submit" type="submit">Submit for review</button>
</form></main></body></html>"""
RECEIPT = "<html><body><main><p>Submission received. Your submission is under review.</p></main></body></html>"


@pytest.mark.parametrize("scenario", ["receipt", "readback", "stop-before-submit", "review"])
def test_cnb_submit_and_readback_on_ego(tmp_path, monkeypatch, scenario):
    delayed = scenario == "readback"
    run = Run(tmp_path / "actual-ego")
    settings = config()
    if scenario == "review":
        settings["cnb"]["brands"]["ExampleA"]["policies"] = {"verification_ui": True}
    c = Campaign.initialize(run, settings)
    brand = "ExampleA"
    requests = []
    observations = []
    trace = tmp_path / "fixture-posts.jsonl"
    trace_lock = threading.Lock()

    class Fixture(BaseHTTPRequestHandler):
        def do_GET(self):
            self.reply(FORM)

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            with trace_lock:
                requests.append((self.path, body))
                with trace.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps({"received_ns": time.time_ns(), "path": self.path, "count": len(requests)}) + "\n")
            self.reply("<html><body><main>Processing</main></body></html>" if delayed else RECEIPT)

        def reply(self, html):
            data = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    free_evidence = {"url": origin + "/submit", "excerpt": "Free listing with editorial review."}
    c.add_candidates([{"entry_url": origin + "/submit", "eligible_brands": [brand, "ExampleB"],
                       "assigned_brand": brand, "free_evidence": free_evidence}], "fixture")
    assert c.tick()["state"] == "round1"
    first_batch = run.current()

    def test_host(host, _port):
        assert (host, _port) == ("127.0.0.1", server.server_port)

    monkeypatch.setattr(cnb_browser, "assert_public_host", test_host)
    real_destination = cnb_browser.validate_submit_destination

    def local_test_destination(dest_url, page_url, *, expected_domain=""):
        # This temporary test shim accepts only the exact loopback fixture. The
        # installed adapter keeps CNB's real HTTPS and destination checks intact.
        for u in (dest_url, page_url):
            assert (urlsplit(u).scheme, urlsplit(u).netloc) == ("http", urlsplit(origin).netloc)
        return real_destination("https:" + dest_url[5:], "https:" + page_url[5:], expected_domain=expected_domain)

    monkeypatch.setattr(cnb_browser, "validate_submit_destination", local_test_destination)

    def submit(gateway, name, round_no):
        opened = gateway.dispatch_rpc({"op": "site_open"})
        assert opened.get("domain") == "127.0.0.1", opened
        assert opened["free_evidence"] == free_evidence
        assert opened["free_evidence_requires_current_form_check"] is True
        job_id = opened["job_id"]
        job = c.ledger.get_job(job_id)
        assert job["round"] == round_no
        assert not gateway.dispatch_rpc({"op": "check_duplicates", "job_id": job_id})["duplicate_found"]
        assert gateway.dispatch_rpc({"op": "form_inspect", "job_id": job_id})["controls"]
        action = gateway.dispatch_rpc({
            "op": "form_submit", "job_id": job_id, "submit_selector": "#submit",
            "fields_map": {"#tool": name, "#website": job["target_url"]},
        })
        evidence = run.path / action["evidence_relpath"] if action.get("evidence_relpath") else None
        receipt = json.loads(evidence.read_text(encoding="utf-8")) if evidence and evidence.is_file() else {}
        observations.append({
            "job_id": job_id, "status": action.get("status"), "server_posts_at_return": len(requests),
            "matched_requests": action.get("matched_requests"), "total_mutating_requests": receipt.get("total_mutating_requests"),
            "signal_types": [signal.get("kind") for signal in receipt.get("signals", [])],
        })
        assert action["finished"]
        assert c.ledger.get_job(job_id)["submit_attempts"] == 1
        return job_id, action

    try:
        with connect_ego(run, brand, c.bindings[brand]) as (ctx, _):
            engine = BrandGateway(c, brand, ctx)
            if scenario == "review":
                jid = engine.dispatch_rpc({"op": "site_open"})["job_id"]
                page = engine._session(first_batch).page
                engine.dispatch_rpc({"op": "site_finish", "status": "verification", "job_id": jid})
                saved = c.ledger.get_job(jid)["handover"]
                assert not [k for k in ("target_id", "time_origin", "url_hash", "window_id") if not saved.get(k)]
                out = engine.dispatch_rpc({"op": "site_open"})
                assert out["state"] == "verification_cleared", out
                assert engine._session(first_batch).page is page
                assert engine.dispatch_rpc({"op": "form_inspect", "job_id": jid})["controls"]
                assert not requests
                return
            if scenario == "stop-before-submit":
                job_id = engine.dispatch_rpc({"op": "site_open"})["job_id"]
                engine.dispatch_rpc({"op": "check_duplicates", "job_id": job_id})
                engine.dispatch_rpc({"op": "form_inspect", "job_id": job_id})
                run.mark_stopped()
                with pytest.raises(Stopped):
                    engine.dispatch_rpc({
                        "op": "form_submit", "job_id": job_id, "submit_selector": "#submit",
                        "fields_map": {"#tool": "Fixture M", "#website": "https://brand-m.test/"},
                    })
                assert requests == []
                assert c.ledger.get_job(job_id)["submit_attempts"] == 0
                return
            job_id, action = submit(engine, "Fixture M", 1)
            if delayed:
                assert action["status"] == "outcome_unknown", action
                with pytest.raises(ValueError):
                    engine.dispatch_rpc({
                        "op": "form_submit", "job_id": job_id,
                        "submit_selector": "#submit", "fields_map": {"#website": "https://brand-m.test/"},
                    })
                page = next(p for p in ctx.pages if p.url.startswith(origin))
                page.evaluate("document.querySelector('main').innerText = 'Submission received. Your submission is under review.'")
                readback = engine.dispatch_rpc({"op": "poll_readbacks"})
                assert readback["readbacks"][0]["state"] == "resolved", readback
            else:
                assert action["status"] in {"submitted", "awaiting_approval"}, action
            assert c.ledger.get_job(job_id)["native_receipt"]
            assert len(requests) == 1
            assert requests[0][0] == "/submit-product"
            if delayed:
                run.mark_stopped()
                with pytest.raises(Stopped):
                    engine.dispatch_rpc({"op": "site_open"})
        if not delayed:
            assert c.tick()["reuse"] == 1
            with connect_ego(run, "ExampleB", c.bindings["ExampleB"]) as (ctx, _):
                engine = BrandGateway(c, "ExampleB", ctx)
                second, receipt = submit(engine, "Fixture O", 2)
                assert receipt["status"] in {"submitted", "awaiting_approval"}
                assert c.ledger.get_job(second)["detail"]["receipt_job"] == job_id
                assert c.tick()["state"] == "cycle_closed"
                assert c.add_candidates([{"entry_url": f"http://localhost:{server.server_port}/submit", "brands": ["ExampleB"]}], "fixture-next") == 1
                assert c.tick()["state"] == "round1"
                assert run.current() != first_batch
                run.mark_stopped()
                with pytest.raises(Stopped):
                    engine.dispatch_rpc({"op": "site_open"})
            assert len(requests) == 2
            assert b"brand-m.test" in requests[0][1] and b"brand-o.test" in requests[1][1]
    finally:
        server.shutdown()
        server.server_close()
        write_json(tmp_path / "submission-observation.json", {
            "scenario": scenario, "server_posts": len(requests), "cnb": observations,
        })
        for name, binding in c.bindings.items():
            release_ego(run, name, binding)
