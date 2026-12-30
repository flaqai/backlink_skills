"""Offline release checks, including shutdown races and idle scouts."""
import pytest

import driver
from runtime import Run, read_json, write_json
from test_workflow import candidate, config
from workflow import Campaign
from workers import Workers


def test_reinitializing_never_resets_a_live_or_stopped_run(tmp_path):
    run = Run(tmp_path / "one")
    c = Campaign.initialize(run, config())
    c.add_candidates([candidate("one")], "s")
    batch = c.tick()["batch"]
    for stopped in (False, True):
        if stopped:
            run.mark_stopped()
        with pytest.raises(FileExistsError):
            Campaign.initialize(run, {**config(), "sites_per_brand": 4})
        assert run.current() == batch and Campaign(run).width == 1


def test_full_reuse_does_not_scan_reserves(tmp_path, monkeypatch):
    c = Campaign.initialize(Run(tmp_path / "full"), config())
    c.add_candidates([candidate("a"), candidate("b")], "s")
    batch = c.tick()["batch"]
    for job in c.ledger.list_jobs(batch):
        c.ledger.transition_job(job["id"], actor="fixture", new_status="submitted",
                                native_receipt=True, trusted_evidence=True)
    monkeypatch.setattr(c, "_domains_used", lambda: pytest.fail("unnecessary full history scan"))
    assert c.tick()["reuse"] == 2


def test_stop_rechecks_late_workers(tmp_path, monkeypatch):
    c = Campaign.initialize(Run(tmp_path / "stop"), config())
    assert driver.stop(c)["stopped_confirmed"]
    monkeypatch.setattr(c.run, "stop_browsers", lambda: ["browser-checks"])
    late = driver.stop(c)
    assert late["browser_pending"] and not late["stopped_confirmed"]


def test_stop_flags_a_pre_upgrade_marker_without_launching_tools(tmp_path):
    c = Campaign.initialize(Run(tmp_path / "legacy"), config())
    write_json(c.run.local / "desktop-pending.json", {"job_id": "sim"})
    result = driver.stop(c)
    assert result["legacy_pending"] and not result["stopped_confirmed"]


def test_workers_do_not_loop_on_a_repeated_cursor(tmp_path):
    c = Campaign.initialize(Run(tmp_path / "cursor"), config())
    w = Workers(c)
    replies = iter([{"workers": [], "nextCursor": "a"}]*2)
    w.orca.call = lambda *args: next(replies)
    with pytest.raises(ValueError, match="分页"):
        list(w._list("sim"))


def test_empty_sources_get_a_later_demand_without_busy_loop(tmp_path, monkeypatch):
    c = Campaign.initialize(Run(tmp_path / "idle"), config())
    path = c.run.local / "scout-demand.json"
    monkeypatch.setattr(driver, "browser_process", lambda *args: None)
    times = iter([0, 1, 65, 66, 67])
    clock = [0]
    seen = []

    def sleep(_):
        seen.append(read_json(path)["generation"])
        clock[0] = next(times)
        if len(seen) == 5:
            c.run.mark_stopped()

    from types import SimpleNamespace
    monkeypatch.setattr(driver, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    assert driver.coordinate(c)["stopped_confirmed"]
    assert seen == [0, 0, 0, 1, 1]


def test_coordinator_lock_overrides_cached_stop(tmp_path):
    run = Run(tmp_path / "locking")
    run.initialize()
    write_json(run.local / "stop-result.json", {"stopped_confirmed": True})
    with run.lock("driver"):
        assert driver.stop_status(run) == {"stopped_confirmed": False, "coordinator_pending": True}
    assert driver.stop_status(run)["stopped_confirmed"]


def test_wrong_brand_rejected_before_browser_session(tmp_path):
    from brand import BrandGateway
    c = Campaign.initialize(Run(tmp_path / "brands"), config())
    c.add_candidates([candidate("a", ["ExampleA"])], "s")
    jid = c.ledger.list_jobs(c.tick()["batch"])[0]["id"]
    gateway = BrandGateway(c, "ExampleB", None)
    with pytest.raises(ValueError, match="批次或品牌"):
        gateway.dispatch_rpc({"op": "form_submit", "job_id": jid})
    assert not gateway.sessions and c.ledger.get_job(jid)["submit_attempts"] == 0


def test_stop_before_browser_start(tmp_path):
    from runtime import Stopped
    c = Campaign.initialize(Run(tmp_path / "stopped"), config())
    c.run.mark_stopped()
    with pytest.raises(Stopped):
        driver.browser_process(c, "ExampleA")
    assert not list(c.run.local.glob("browser-*.json"))
