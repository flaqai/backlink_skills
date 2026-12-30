"""Optional integration tests against the two existing Ego profiles, using only localhost."""

import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from ego import connect_ego, release_ego
from runtime import Run, write_json

BRANDS = {
    "ExampleA": {"profile_id": "Test Profile A", "profile_name": "SPD-Ego-ExampleA"},
    "ExampleB": {"profile_id": "Test Profile B", "profile_name": "SPD-Ego-ExampleB"},
}

pytestmark = pytest.mark.skipif(os.getenv("CNB_EGO_INTEGRATION") != "1", reason="requires the local Ego app")


def test_profile_binding_isolation_and_stop():
    hits = []

    class Page(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<title>CNB Ego local fixture</title><button>Local only</button>")

        def log_message(self, *_):
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server, TemporaryDirectory(prefix="cnb-ego-bind-") as temp:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        origin = f"http://127.0.0.1:{server.server_port}"
        run = Run(Path(temp))
        run.initialize()
        ids = []
        try:
            with pytest.raises(RuntimeError, match="brand profile mismatch"):
                with connect_ego(run, "ExampleA", dict(BRANDS["ExampleB"], profile_id="Test Profile A")):
                    pytest.fail("wrong brand opened")
            for name, binding in BRANDS.items():
                write_json(run.local / f"origins-{name}.json", [origin])
                with connect_ego(run, name, binding) as (context, scope):
                    assert scope["profileId"] == binding["profile_id"]
                    ids.append(scope["spaceId"])
                    page = context.new_page()
                    page.goto(f"{origin}/{name}", timeout=6000)
                    assert page.title() == "CNB Ego local fixture"
                    if name == "ExampleA":
                        page.evaluate("""() => {
                            window.inputLog = [];
                            for (const kind of ["mousedown", "mouseup", "click"])
                                document.addEventListener(kind, () => window.inputLog.push(kind));
                        }""")
                        button = page.locator("button")
                        for _ in range(12):
                            button.click(timeout=3000)
                        assert page.evaluate("window.inputLog") == ["mousedown", "mouseup", "click"] * 12
                    page.close()
                    if name == "ExampleB":
                        run.mark_stopped()
                        with pytest.raises(Exception):
                            context.pages[0].goto(f"{origin}/after-stop", timeout=2000)
            assert len(set(ids)) == 2
            assert all(f"/{name}" in hits for name in BRANDS)
            assert "/after-stop" not in hits
        finally:
            server.shutdown()
            for name, binding in BRANDS.items():
                release_ego(run, name, binding)
