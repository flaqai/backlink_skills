"""Device provisioning uses only synthetic brands and an isolated local registry."""
import fcntl
from pathlib import Path

import pytest

import instance
import provision
from instance import EgoUnavailable, Instance, local_dir, prepare_device
from provision import check_device, resolve_config


def config(*brands):
    return {"simulation": False, "cnb": {"brands": {
        name: {"public": {"display_name": name, "home_url": f"https://{name}.test/"}}
        for name in brands}}}


@pytest.fixture
def device(tmp_path, monkeypatch):
    for key in (*instance.KEYS, "CNB_EGO_INSTANCE_FILE", "CNB_EGO_CLI"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CNB_EGO_HOME", str(tmp_path / "instance"))
    root = local_dir()
    root.mkdir()
    monkeypatch.setattr(instance, "find_app", lambda: tmp_path / "demo.app")

    def ensure(self, *, initialize):
        path = self.data / "Local State"
        if initialize:
            assert not path.exists()
            path.write_text("{}")
            return "started"
        assert path.is_file()
        return "reused"

    browser = {"profiles": [{"id": "Default", "name": "User"}], "spaces": [], "canCreate": True}

    def call(target, op, **kw):
        if op == "list":
            return browser
        if op == "create":
            pid = f'Profile {len(browser["profiles"])}'
            browser["profiles"].append({"name": kw["name"], "id": pid})
            return {"id": pid}
        assert op == "space"
        for row in browser["spaces"]:
            if row["name"] == kw["name"]:
                return {"action": "reused", "id": row["id"]}
        sid = len(browser["spaces"]) + 1
        browser["spaces"].append(dict(name=kw["name"], id=sid, profileId=kw["profile_id"],
                                      profileName=kw["profile_name"]))
        return {"id": sid, "action": "created"}

    monkeypatch.setattr(Instance, "ensure", ensure)
    monkeypatch.setattr(provision, "_call", call)
    return browser


def test_setup_and_restore_space_only(device):
    cfg = config("Alpha", "Beta")
    result = provision.provision(cfg)
    assert result["instance"] == "started" and not result["submission_started"]
    env = local_dir() / "instance.env"
    path = local_dir() / "bindings.json"
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in (env, path))
    stamp = (path.stat().st_ino, env.read_bytes())
    assert all(b["profile"] == b["space"] == "reused"
               for b in provision.provision(cfg)["brands"].values())
    assert (path.stat().st_ino, env.read_bytes()) == stamp
    device["spaces"].pop()
    assert provision.provision(cfg)["brands"]["Beta"]["space"] == "created"
    assert len(device["profiles"]) == 3
    resolved = resolve_config(cfg)
    assert "ego" not in cfg and resolved["ego"]["Beta"]["profile_id"] == "Profile 2"
    check_device(resolved)
    data = instance.settings().data
    data.rename(data.with_name("old"))
    data.mkdir()
    with pytest.raises(EgoUnavailable, match="变"):
        check_device(resolved)
    with pytest.raises(EgoUnavailable, match="变"):
        resolve_config(cfg)


@pytest.mark.parametrize("orphan", ["browser-data", "bindings.json"])
def test_no_mint_on_partial_loss(device, orphan):
    (local_dir() / orphan).touch()
    with pytest.raises(EgoUnavailable, match="恢复"):
        prepare_device()
    assert not (local_dir() / "instance.env").exists()


def test_conflict_before_any_mutation_and_explicit_binding(device):
    cfg = config("Alpha", "Beta")
    device["profiles"].append({"name": "SPD-Ego-Beta", "id": "Profile 7"})
    with pytest.raises(EgoUnavailable, match="同名"):
        provision.provision(cfg)
    assert len(device["profiles"]) == 2 and not device["spaces"]
    cfg["ego"] = {"Beta": {"profile_id":"Profile 7", "profile_name":"SPD-Ego-Beta"}}
    assert provision.provision(cfg)["brands"]["Beta"]["profile"] == "reused"
    for bad in ("Default", "Profile 2"):
        cfg["ego"]["Beta"]["profile_id"] = bad
        with pytest.raises(EgoUnavailable):
            provision.provision(cfg)
    assert len(device["profiles"]) == 3


@pytest.mark.parametrize("conflict", ["domain", "duplicate", "wrong_space", "lost_profile", "alias"])
def test_existing_identity_drift(device, conflict):
    cfg = config("Alpha")
    provision.provision(cfg)
    if conflict == "domain":
        cfg["cnb"]["brands"]["Alpha"]["public"]["home_url"] = "https://wrong.test/"
    elif conflict == "duplicate":
        device["profiles"].append({"id":"Profile 8", "name":"spd-ego-alpha"})
    elif conflict == "wrong_space":
        device["spaces"][0]["profileId"] = "Default"
    elif conflict == "alias":
        rows = cfg["cnb"]["brands"]
        rows["Beta"] = rows.pop("Alpha")
    else:
        device["profiles"].pop()
    count = len(device["profiles"])
    with pytest.raises(EgoUnavailable):
        provision.provision(cfg)
    assert len(device["profiles"]) == count


@pytest.mark.parametrize("point", ["create", "space"])
def test_lost_ack(device, monkeypatch, point):
    cfg = config("Alpha")
    original = provision._call

    def interrupt(target, op, **kw):
        result = original(target, op, **kw)
        if op == point:
            raise EgoUnavailable("lost reply")
        return result

    monkeypatch.setattr(provision, "_call", interrupt)
    with pytest.raises(EgoUnavailable):
        provision.provision(cfg)
    with pytest.raises(EgoUnavailable):
        resolve_config(cfg)
    monkeypatch.setattr(provision, "_call", original)
    if point == "create":
        with pytest.raises(EgoUnavailable, match="未确认"):
            provision.provision(cfg)
        cfg["ego"] = {"Alpha":{"profile_id":"Profile 1", "profile_name":"SPD-Ego-Alpha"}}
    assert provision.provision(cfg)["brands"]["Alpha"]["profile"] == "reused"
    assert len(device["profiles"]) == 2 and len(device["spaces"]) == 1


def test_setup_lock_and_no_capability(device):
    cfg = config("Alpha")
    local = Path.home() / ".local/share/CNB-Ego"
    local.mkdir(parents=True)
    with (local / "provision.lock").open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        with pytest.raises(EgoUnavailable, match="另一会话"):
            provision.provision(cfg)
    with pytest.raises(EgoUnavailable, match="simulation"):
        provision.provision(dict(cfg, simulation=True))
    assert not (local_dir() / "instance.env").exists()
    device["canCreate"] = False
    with pytest.raises(EgoUnavailable, match="建档功能"):
        provision.provision(cfg)
    assert not (local_dir() / "bindings.json").exists()


def test_existing_binding_needs_original_instance(device):
    cfg = config("Alpha")
    cfg["ego"] = {"Alpha": {"profile_name": "SPD-Ego-Alpha", "profile_id": "Profile 1"}}
    with pytest.raises(EgoUnavailable, match="原实例"):
        provision.provision(cfg)
    assert not (local_dir() / "instance.env").exists()


def test_no_launch_with_redirected_macos_home(device, monkeypatch):
    monkeypatch.setattr(instance.sys, "platform", "darwin")
    monkeypatch.setattr(instance.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected launch"))
    with pytest.raises(EgoUnavailable, match="钥匙串"):
        Instance(local_dir(), local_dir(), "test").launch()


def test_scout_is_optional_private_and_reused(device):
    cfg = dict(config("Alpha","Beta"),sources=[{"brief":"public"}])
    provision.provision(cfg)
    assert "scout_binding" not in resolve_config(cfg)
    assert provision.provision(cfg,with_scout=True)["scout"]=="created"
    assert provision.provision(cfg,with_scout=True)["scout"]=="reused"
    assert len(device["profiles"])==4 and len(device["spaces"])==2
    resolved = resolve_config(cfg)
    assert resolved["scout_binding"]["profile_id"]=="Profile 3"
    check_device(resolved)
    assert "scout_binding" not in resolve_config(dict(cfg,scout_browser=False))
    resolved["scout_binding"]["profile_id"]="Profile 1"
    with pytest.raises(EgoUnavailable):
        check_device(resolved)
    with pytest.raises(EgoUnavailable):
        resolve_config(dict(cfg,scout_binding={"profile_id":"Default"}))
    device["profiles"].pop()
    with pytest.raises(EgoUnavailable):
        provision.provision(cfg,with_scout=True)


def test_do_not_adopt_unregistered_scout(device):
    device["profiles"].append({"name":"SPD-Ego-Scout","id":"Profile 8"})
    with pytest.raises(EgoUnavailable):
        provision.provision(config("Alpha"),with_scout=True)
    assert len(device["profiles"])==2 and not device["spaces"]
