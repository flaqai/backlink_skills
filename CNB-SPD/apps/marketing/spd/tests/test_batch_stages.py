"""Two-pass workflow stage model: ordinary (no verification) -> verification -> wrapup."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SPD_DIR = Path(__file__).resolve().parents[1]
if str(SPD_DIR) not in sys.path:
    sys.path.insert(0, str(SPD_DIR))

from modules.browser import BrandBrowserSession, VISIBLE_CAPTCHA_JS
from modules.closing import run_desktop_closing
from modules.config import EnvConfig
from modules.ledger import ExecutionNotAuthorizedError, Ledger, batch_stage
from modules.orchestrator import advance_batch, create_batch_with_jobs


def _env() -> EnvConfig:
    data = json.loads((SPD_DIR / "env.example.json").read_text(encoding="utf-8"))
    data["global"]["tools"]["orca_bin"] = "/usr/bin/true"
    data["brands"]["ExampleBrand"]["public"]["home_url"] = "https://example.com/"
    data["brands"]["ExampleBrand"]["policies"]["verification_ui"] = True
    return EnvConfig.model_validate(data)


def _deferred_batch(tmp_path: Path, *, batch_id: str = "B-STAGE", target: int = 1):
    env = _env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    res = create_batch_with_jobs(
        ledger, env, batch_id=batch_id, brands=["ExampleBrand"], target=target,
        verification_mode="deferred_av_then_skydive", verification_ui_frozen=True, authorized=True,
    )
    return env, ledger, res


def test_deferred_batch_starts_ordinary_and_blocks_av_and_desktop(tmp_path: Path) -> None:
    env, ledger, res = _deferred_batch(tmp_path)
    assert res["assigned_jobs"] == 1
    batch = ledger.get_batch("B-STAGE")
    assert batch["verification_mode"] == "deferred_av_then_skydive"
    assert batch_stage(batch, ledger.list_jobs("B-STAGE")) == "ordinary"
    job = ledger.list_jobs("B-STAGE")[0]
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-STAGE", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = job
    sess.page = SimpleNamespace(url="https://dir.example.org/submit")
    with pytest.raises(ExecutionNotAuthorizedError, match="stage=ordinary"):
        sess.av_start(job["id"])
    with pytest.raises(ExecutionNotAuthorizedError, match="verification stage"):
        run_desktop_closing(
            ledger, env, "B-STAGE", job["id"],
            page=SimpleNamespace(url="https://dir.example.org/submit"), expected_identity={},
            window_pid=1, window_bounds={}, tool="skydive", prompt="x",
            tool_runner=lambda _p, _t: {}, window_runner=lambda _a: "ok", base=tmp_path,
        )


def test_advance_ordinary_to_verification_to_wrapup_idempotently(tmp_path: Path) -> None:
    env, ledger, res = _deferred_batch(tmp_path)
    job = ledger.list_jobs("B-STAGE")[0]
    # Ordinary stage with queued work stays waiting; repeat is idempotent.
    first = advance_batch(ledger, env, "B-STAGE", base=tmp_path)
    second = advance_batch(ledger, env, "B-STAGE", base=tmp_path)
    assert first["stage"] == "ordinary" and first["state"] == "waiting"
    assert second == first
    # Queue deferred site into verification queue; ordinary stage closes and advances to verification.
    ledger.transition_job(job["id"], actor="w1", new_status="verification")
    adv = advance_batch(ledger, env, "B-STAGE", base=tmp_path)
    assert adv["stage"] == "verification" and adv["state"] == "advanced" and adv["verification_queue"] == 1
    wait = advance_batch(ledger, env, "B-STAGE", base=tmp_path)
    assert wait["stage"] == "verification" and wait["state"] == "waiting"
    assert wait["next_action"] == "closing_next" and wait["next_job"]["job_id"] == job["id"]
    # Simulate one attempt that stayed gated: next advance terminalizes it as blocked and moves to wrapup.
    ledger.transition_job(job["id"], actor="w1", detail_patch={"closing_attempts": 1})
    wrap = advance_batch(ledger, env, "B-STAGE", base=tmp_path)
    assert wrap["stage"] == "wrapup" and wrap["blocked_unresolved"] == [job["id"]]
    updated = ledger.get_job(job["id"])
    assert updated["status"] == "blocked" and updated["detail"]["verification_unresolved"] is True
    # Wrapup requires checklist/audit readiness; with explicit exhaustion acknowledgement it reports ready_for_finish.
    ledger.acknowledge_batch_exhausted("B-STAGE", reason="verification unresolved; no more candidates")
    ready = advance_batch(ledger, env, "B-STAGE", base=tmp_path)
    assert ready["stage"] == "wrapup" and ready["ready_for_finish"] is True and ready["next_action"] == "batch_finish"


def test_ordinary_closes_directly_to_wrapup_when_no_verification_queue(tmp_path: Path) -> None:
    env, ledger, res = _deferred_batch(tmp_path)
    job = ledger.list_jobs("B-STAGE")[0]
    ledger.transition_job(job["id"], actor="w1", new_status="blocked")
    adv = advance_batch(ledger, env, "B-STAGE", base=tmp_path)
    assert adv["stage"] == "wrapup" and adv["state"] == "advanced"


def test_discovering_stage_replenishes_from_pool_then_advances(tmp_path: Path) -> None:
    env = _env()
    ledger = Ledger("data/local/spd.sqlite3", base=tmp_path)
    ledger.upsert_site("dir.example.org", entry_url="https://dir.example.org/submit", decision="candidate")
    ledger.create_batch("B-DISC", brands=["ExampleBrand"], target=1, verification_mode="deferred_av_then_skydive", verification_ui_frozen=True, authorized=True, config={"stage": "discovering", "target_mode": "per_brand"})
    adv = advance_batch(ledger, env, "B-DISC", base=tmp_path)
    assert adv["stage"] == "ordinary" and adv["state"] == "advanced"
    assert len(ledger.list_jobs("B-DISC")) == 1


def test_deferred_verification_stage_allows_av_and_clears_back_to_in_progress(tmp_path: Path) -> None:
    env, ledger, res = _deferred_batch(tmp_path)
    job = ledger.list_jobs("B-STAGE")[0]
    ledger.transition_job(job["id"], actor="w1", new_status="verification")
    ledger.set_batch_stage("B-STAGE", "verification", actor="test")
    sess = BrandBrowserSession(env=env, ledger=ledger, batch_id="B-STAGE", brand_name="ExampleBrand", owner="w1", base=tmp_path)
    sess.current_job = ledger.get_job(job["id"])

    class _CDP:
        def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
            if method == "Target.getTargetInfo":
                return {"targetInfo": {"targetId": "t-def"}}
            if method == "Browser.getWindowForTarget":
                return {"windowId": 9}
            if method == "Browser.getWindowBounds":
                return {"bounds": {"left": 0, "top": 0, "width": 1280, "height": 800}}
            return {}
        def detach(self) -> None:
            return None

    class _Page:
        url = "https://dir.example.org/submit"
        main_frame = object()
        captcha_visible = False
        def __init__(self) -> None:
            self.context = SimpleNamespace(
                new_cdp_session=lambda _p: _CDP(),
                browser=SimpleNamespace(new_browser_cdp_session=lambda: _CDP()),
            )
        def evaluate(self, script: str, *_a: Any) -> Any:
            if script == "performance.timeOrigin":
                return 42.0
            if "grecaptcha-badge" in script or script == VISIBLE_CAPTCHA_JS:
                return self.captcha_visible
            return []

    sess.page = _Page()
    started = sess.av_start(job["id"], note="verification stage allowed")
    assert started["state"] == "av_running"
    cleared = sess.av_result(job["id"], reason="check")
    assert cleared["state"] == "cleared" and cleared["can_submit"] is True
    updated = ledger.get_job(job["id"])
    assert updated["status"] == "in_progress"
    assert updated["detail"]["verification_cleared"] is True
    assert updated["detail"]["av_stage"] == "cleared"
    turn_count = updated["turn_count"]
    repeat = sess.av_result(job["id"], reason="check")
    assert repeat["cached"] is True and ledger.get_job(job["id"])["turn_count"] == turn_count
