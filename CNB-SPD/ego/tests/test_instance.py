"""Offline lifecycle tests. A named instance is never a request to start a job."""
import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import driver
import ego
import instance
from instance import EgoUnavailable, Instance, settings
from runtime import Run, Stopped
from test_workflow import live_config
from workflow import Campaign


@pytest.fixture
def browser(tmp_path, monkeypatch):
    for key in (*instance.KEYS, "CNB_EGO_INSTANCE_FILE", "CNB_EGO_CLI", "CNB_EGO_HOME"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    folder = tmp_path / ".local/share/CNB-Ego"
    folder.mkdir(parents=True)
    (folder / "instance.env").write_text(
        'export CNB_EGO_APP="$HOME/ego lite.app"\n'
        'export CNB_EGO_DATA="${HOME}/browser data"\n'
        'export CNB_EGO_SERVER="test-only"\n')
    b = settings()
    assert b.data == tmp_path.resolve() / "browser data"
    b.data.mkdir()
    (b.data / "Local State").write_text("{}")
    for path in (b.cli, b.app / "Contents/MacOS/ego lite"):
        path.parent.mkdir(parents=True)
        path.touch(mode=0o700)
    monkeypatch.setattr(Instance, "launch", lambda self: pytest.fail("unexpected start"))
    monkeypatch.setattr(driver, "DEFAULT_EGO", ego.HERE / "instance.sh")
    return b


def test_guarded_config_never_sources_shell(browser, tmp_path, monkeypatch):
    file = tmp_path / "instance.env"
    monkeypatch.setenv("CNB_EGO_INSTANCE_FILE", str(file))
    file.write_text('export CNB_EGO_APP="$(touch sentinel)"\n')
    with pytest.raises(EgoUnavailable):
        settings()
    monkeypatch.delenv("CNB_EGO_INSTANCE_FILE")
    monkeypatch.setenv("CNB_EGO_SERVER", "incomplete")
    with pytest.raises(EgoUnavailable, match="CNB_EGO_APP"):
        settings()


def test_exact_process_match_and_conflict(browser, monkeypatch):
    app = str(browser.app / "Contents/MacOS/ego lite")
    base = f"  11 {app} --startup-ego-browser-service\n"
    args = f"  12 {app} --user-data-dir={browser.data} --ego-server-name={browser.server}"
    listing = base + args + " --no-first-run"
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: listing)
    assert browser.running() == 12
    listing = base
    assert browser.running() is None
    for listing in (args+"2", args.replace("browser data","browser other"),
                    args.replace("ego lite.app", "old.app"), args+"\n"+args):
        with pytest.raises(EgoUnavailable, match="冲突"):
            browser.ensure()


def test_concurrent_claims_and_reopen_after_close(browser, monkeypatch):
    calls = []
    process = []
    def launch(self):
        calls.append(self.server)
        time.sleep(.04)
        process.append(123)
    monkeypatch.setattr(Instance, "launch", launch)
    monkeypatch.setattr(Instance, "running", lambda self: bool(process))
    with ThreadPoolExecutor(max_workers=5) as pool:
        replies = list(pool.map(lambda _: browser.ensure(), range(5)))
    assert sorted(replies) == ["reused"]*4 + ["started"]
    assert len(calls) == 1
    process.clear()
    assert browser.ensure() == "started"
    assert len(calls) == 2


def test_missing_data_and_delayed_launch(browser, monkeypatch):
    monkeypatch.setattr(Instance, "running", lambda self: None)
    with pytest.raises(EgoUnavailable, match="数据目录"):
        Instance(browser.app, browser.data / "missing", browser.server).ensure()
    calls = []
    monkeypatch.setattr(Instance, "launch", lambda self: calls.append(1))
    with pytest.raises(EgoUnavailable, match="未等到"):
        browser.ensure(timeout=.05)
    with pytest.raises(EgoUnavailable, match="上一条"):
        browser.ensure()
    assert len(calls) == 1


def test_ordinary_probe_does_not_launch(browser, monkeypatch):
    monkeypatch.setattr(Instance, "running", lambda self: None)
    with pytest.raises(EgoUnavailable, match="未运行"):
        ego.verify_profiles({}, ego_cli=ego.HERE/"instance.sh")


@pytest.mark.parametrize("moment", ["before", "lock", "after"])
def test_stop_prevents_work_even_during_recovery(browser, tmp_path, monkeypatch, moment):
    config = dict(live_config(tmp_path), sources=[{"brief":"test"}])
    c = Campaign.initialize(Run(tmp_path/"job"), config, confirm_start=True)
    monkeypatch.setattr(driver,"browser_process",lambda *a: pytest.fail("worker launched"))
    calls = []
    if moment == "before":
        assert driver.stop(c)["stopped_confirmed"]
    def running(self):
        if moment == "lock":
            c.run.mark_stopped()
        return None
    def launch(self):
        calls.append(1)
        c.run.mark_stopped()
    monkeypatch.setattr(Instance, "running", running)
    monkeypatch.setattr(Instance, "launch", launch)
    with pytest.raises(Stopped):
        driver.coordinate(c, use_orca=True)
    with pytest.raises(Stopped):
        driver.coordinate(Campaign(c.run), use_orca=True)
    assert len(calls) == int(moment == "after")
    assert c.status()["stopped"] and not c.status()["batches"]


def test_preflight_and_driver_same_instance_no_real_worker(browser, tmp_path, monkeypatch):
    c = Campaign.initialize(Run(tmp_path/"job"),dict(live_config(tmp_path),sources=[{"brief":"test"}]),
                            confirm_start=True)
    launches = []
    monkeypatch.setattr(Instance,"running",lambda self: bool(launches))
    monkeypatch.setattr(Instance,"launch",lambda self: launches.append(self.server))
    inventory = [[v["profile_id"],v["profile_name"]] for v in c.bindings.values()]
    original = subprocess.run
    def probe(command, **kw):
        if command != [str(ego.HERE / "instance.sh")]:
            return original(command, **kw)
        return subprocess.CompletedProcess([],0,"CNB_EGO_PROFILES="+json.dumps(inventory))
    monkeypatch.setattr(subprocess,"run",probe)
    report = {}
    assert all(ego.verify_profiles(c.bindings, ensure=True, ego_cli=ego.HERE/"instance.sh", report=report).values())
    assert report["action"] == "started"
    inventory[0][1] = "wrong"
    with pytest.raises(ValueError, match="不符"):
        driver.coordinate(c,use_orca=True)
    inventory[0][1] = next(iter(c.bindings.values()))["profile_name"]
    def stop_at_worker(*args):
        assert c.status()["startup_instance"]["action"] == "reused"
        c.run.mark_stopped()
        raise Stopped()
    monkeypatch.setattr(driver, "browser_process", stop_at_worker)
    assert driver.coordinate(c,use_orca=True)["stopped_confirmed"]
    assert launches == [browser.server]


def test_unconfirmed_legacy_run_does_not_contact_browser(browser, tmp_path, monkeypatch):
    c = Campaign.initialize(Run(tmp_path/"legacy"), dict(live_config(tmp_path), sources=[{"brief":"test"}]),
                            confirm_start=True)
    c.authorization = {"state":"legacy"}
    monkeypatch.setattr(driver, "verify_profiles", lambda *a, **kw: pytest.fail("unexpected probe"))
    with pytest.raises(ValueError, match="未确认"):
        driver.coordinate(c, use_orca=True)


def test_onboarding_cannot_be_mistaken_for_ready(monkeypatch):
    reply = subprocess.CompletedProcess([], 0, "Please complete the onboarding process first.")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: reply)
    with pytest.raises(EgoUnavailable, match="首次设置"):
        ego.verify_profiles({"fixture":{}}, ego_cli="fixture-probe")
