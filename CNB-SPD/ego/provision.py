"""Explicit, device-local Ego provisioning. Never starts a submission run."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from authorization import is_simulation
from instance import EgoUnavailable, local_dir, prepare_device, settings
from runtime import HERE, read_json, write_json

ENTRY = HERE / "instance.sh"
SCOUT_NAME = "SPD-Ego-Scout"
SCOUT_KEY = "@scout"


def all_profiles(config):
    profiles = dict(config["ego"])
    if config.get("scout_binding"):
        profiles[SCOUT_KEY] = config["scout_binding"]
    return profiles


def _check_scout(row, brands):
    if not row:
        return
    pid = row.get("profile_id")
    if (not isinstance(pid, str) or not pid.strip() or pid.strip().lower() == "default"
            or row.get("profile_name") != SCOUT_NAME
            or any(v.get("profile_id") == pid for v in brands.values())):
        raise EgoUnavailable("Scout 档案未确认或与品牌冲突，不使用默认档案或品牌档案")


def _reserved(brands):
    if any(v["profile_name"].strip().casefold() == SCOUT_NAME.casefold() for v in brands.values()):
        raise EgoUnavailable("Scout 专用名称不能绑定给品牌")



def fingerprint(target):
    stat = target.data.stat()
    identity = [target.server, str(target.data), stat.st_dev, stat.st_ino]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _registry(target):
    path = local_dir() / "bindings.json"
    key = fingerprint(target)
    state = read_json(path) if path.exists() else {"device": key, "brands": {}}
    if state.get("device") != key:
        raise EgoUnavailable("当前实例或原档案目录已变更，不套用旧绑定")
    return state


def _brands(config):
    rows = config.get("cnb", {}).get("brands", {})
    enabled = {name: row for name, row in rows.items() if row.get("enabled", True)}
    if not enabled or len({n.lower() for n in enabled}) != len(enabled):
        raise EgoUnavailable("请填写互不重复的品牌代号")
    result = {}
    for name, row in enabled.items():
        public = row.get("public", {})
        home = urlsplit(public.get("home_url", ""))
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name)
                or not public.get("display_name", "").strip() or home.scheme != "https"
                or not home.hostname or home.username is not None or home.password is not None):
            raise EgoUnavailable("请核对品牌代号、展示名称和 HTTPS 主页")
        result[name] = home.hostname.removeprefix("www.")
    if len(set(result.values())) != len(result):
        raise EgoUnavailable("品牌官网重复，请核对品牌代号")
    return result


def _binding(row):
    return {k:row[k] for k in ("profile_id", "profile_name")}


def _match_saved(brand, host, given, saved):
    if any(b != brand and b.casefold() == brand.casefold() for b in saved):
        raise EgoUnavailable("品牌代号与已有绑定大小写冲突")
    row = saved.get(brand)
    if any(b != brand and r["host"] == host for b, r in saved.items()):
        raise EgoUnavailable("同一官网已登记其他品牌代号，请核对原绑定")
    if row and row["host"] != host:
        raise EgoUnavailable("品牌官网与本机登记冲突")
    if row and given and (given["profile_name"] != row["profile_name"]
                          or (row["profile_id"] and given["profile_id"] != row["profile_id"])):
        raise EgoUnavailable("品牌官网或档案与本机登记冲突")
    if given and any(b != brand and r["profile_id"] == given["profile_id"] for b,r in saved.items()):
        raise EgoUnavailable("指定的档案已由另一个品牌使用")
    if row and not row["profile_id"] and not given:
        raise EgoUnavailable("上次建档结果未确认，请核对后显式填写档案编号和名称，不按同名接管")
    return row


def resolve_config(config):
    """Fill local ids only from a completed mapping. Do not write to the input file."""
    if "scout_binding" in config or type(config.get("scout_browser", True)) is not bool:
        raise EgoUnavailable("scout_browser 只能为布尔值，档案由本机登记")
    if is_simulation(config):
        return config
    _reserved(config.get("ego", {}))
    if not (local_dir() / "bindings.json").is_file():
        return config
    state = _registry(settings())
    mapping = dict(config.get("ego", {}))
    for name, host in _brands(config).items():
        row = _match_saved(name, host, mapping.get(name), state["brands"])
        if row:
            if not row.get("space_id"):
                raise EgoUnavailable("本机初始化尚未完成，请重跑 setup-ego")
            mapping[name] = _binding(row)
    scout = state.get("scout")
    if scout and (scout.get("profile_id") or config.get("scout_browser", True)):
        _check_scout(scout, {**state["brands"], **mapping})
        if config.get("sources") and config.get("scout_browser", True):
            config = {**config, "scout_binding": _binding(scout)}
    return {**config, "ego":mapping, "ego_device":state["device"]}


def check_device(config):
    if not config.get("ego_device"):
        if config.get("scout_binding"):
            raise EgoUnavailable("缺少 Scout 实例绑定")
        return
    if (config.get("ego_cli") or os.environ.get("CNB_EGO_CLI")) and Path(
            config.get("ego_cli") or os.environ["CNB_EGO_CLI"]).resolve() != ENTRY.resolve():
        raise EgoUnavailable("本机登记的档案只使用内置命名实例入口")
    if config["ego_device"] != fingerprint(settings()):
        raise EgoUnavailable("本次任务绑定的 Ego 实例已变化")
    if config.get("scout_binding"):
        state = _registry(settings())
        _check_scout(config["scout_binding"], {**state["brands"], **config["ego"]})
        if state.get("scout") != config["scout_binding"]:
            raise EgoUnavailable("Scout 档案绑定已变化")


def _call(target, op, **args):
    if target != settings() or not target.running():
        raise EgoUnavailable("专用实例已切换或关闭，已停止该操作")
    module = "scout-read.mjs" if op == "scout_read" else "provision.mjs"
    script = "const q=" + json.dumps({"op":op, **args}) + ";\n" + (HERE/module).read_text()
    try:
        ret = subprocess.run([str(ENTRY)], input=script, text=True, capture_output=True, timeout=20)
        if "complete the onboarding process" in ret.stdout + ret.stderr:
            raise EgoUnavailable("专用实例已就绪，请在 Ego 窗口完成首次设置后重跑 setup-ego")
        output = [line[9:] for line in ret.stdout.splitlines() if line.startswith("CNB_BIND=")]
        if ret.returncode or len(output) != 1:
            raise ValueError
        reply = json.loads(output[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        raise EgoUnavailable("Ego 未确认本次操作。保留原登记，不重复创建") from None
    if reply.get("error"):
        raise EgoUnavailable("档案或空间核对失败，不接管、不重建")
    return reply


def _prepare(brands, given, *, with_scout=False):
    target, action = prepare_device(allow_new=not given)
    state = _registry(target)
    snapshot = _call(target, "list")
    inventory = snapshot["profiles"]
    spaces = snapshot["spaces"]
    if (not inventory or any(not p["id"] or not isinstance(p["name"], str) for p in inventory)
            or len({p["id"] for p in inventory}) != len(inventory)):
        raise EgoUnavailable("档案清单为空或编号异常，不创建档案")
    saved = state["brands"]
    path = local_dir() / "bindings.json"
    plan = {}
    # Resolve every brand and every conflict before the first browser mutation.
    for name, host in brands.items():
        explicit = given.get(name)
        existing = _match_saved(name, host, explicit, saved)
        binding = explicit or existing
        label = binding["profile_name"] if binding else "SPD-Ego-" + name
        matches = [p for p in inventory if p["name"].strip().casefold() == label.casefold()]
        pid = binding["profile_id"] if binding else None
        space = "CNB Gmail — " + name
        found = [s for s in spaces if s["name"].strip().casefold() == space.casefold()]
        if binding:
            if (len(matches) != 1 or matches[0]["name"] != label or pid == "Default"
                    or not pid or matches[0]["id"] != pid):
                raise EgoUnavailable("已登记的档案缺失、重复或不匹配，请核对原实例")
            pid = matches[0]["id"]
        elif matches or any(_named_for(p["name"], name) for p in inventory):
            raise EgoUnavailable("已有同名档案但未绑定，请核对后显式填写原编号和名称")
        if found and (len(found) != 1 or not pid or found[0]["name"] != space
                      or found[0]["profileId"] != pid or found[0]["profileName"] != label):
            raise EgoUnavailable("同名 Space 与品牌档案冲突")
        plan[name] = {"host":host, "profile_id":pid, "profile_name":label, "space":space}
    _reserved(plan)
    scout = state.get("scout")
    _check_scout(scout, {**saved, **plan})
    if with_scout:
        matches = [p for p in inventory if p["name"].strip().casefold() == SCOUT_NAME.casefold()]
        if scout:
            if len(matches) != 1 or matches[0]["id"] != scout["profile_id"] or matches[0]["name"] != SCOUT_NAME:
                raise EgoUnavailable("Scout 档案已变更，未重建")
        elif matches or not snapshot.get("canCreate"):
            raise EgoUnavailable("已有未登记的 Scout 同名档案或实例不支持建档，未接管")
    ids = [p["profile_id"] for p in plan.values() if p["profile_id"]]
    if len(set(ids)) != len(ids):
        raise EgoUnavailable("品牌不得共用档案")
    labels = [p["profile_name"].casefold() for p in plan.values()]
    if len(set(labels)) != len(labels):
        raise EgoUnavailable("品牌档案名称冲突")
    if len(ids) != len(plan) and not snapshot.get("canCreate"):
        raise EgoUnavailable("当前 Ego 未提供建档功能，请核对版本或显式绑定已有档案")
    result = {}
    known = {p["id"] for p in inventory} | {r["profile_id"] for r in saved.values()}
    for name, row in plan.items():
        created = not row["profile_id"]
        if created:
            saved[name] = dict(row)
            write_json(path, state)
            pid = _call(target, "create", name=row["profile_name"])["id"]
            if not isinstance(pid, str) or not pid.strip() or pid == "Default" or pid in known:
                raise EgoUnavailable("新建档案编号异常，未绑定")
            known.add(pid)
            row["profile_id"] = pid
        if not saved.get(name, {}).get("profile_id"):
            saved[name] = dict(row)
            write_json(path, state)
        space = _call(target, "space", name=row["space"], **_binding(row))
        row["space_id"] = space["id"]
        if saved.get(name) != row:
            saved[name] = row
            write_json(path, state)
        result[name] = {"profile":"created" if created else "reused", "space":space["action"],
                        "profile_id":row["profile_id"], "space_id":row["space_id"]}
    if with_scout and not scout:
        state["scout"] = {"profile_name": SCOUT_NAME, "profile_id": None}
        write_json(path, state)
        pid = _call(target, "create", name=SCOUT_NAME)["id"]
        row = {"profile_name":SCOUT_NAME, "profile_id":pid}
        _check_scout(row, saved)
        if pid in known:
            raise EgoUnavailable("Scout 必须使用独立新档案")
        state["scout"] = row
        write_json(path, state)
    return {"ok":True, "instance":action, "brands":result, "submission_started":False,
            "scout": ("reused" if scout else "created") if with_scout else "not_requested"}


def _named_for(label, brand):
    return bool(re.search(r"(?<![a-z0-9])" + re.escape(brand) + r"(?![a-z0-9])",
                          label, flags=re.I | re.ASCII))


def provision(config, *, with_scout=False):
    if config.get("simulation") is not False:
        raise EgoUnavailable("setup-ego 仅用于明确设置 simulation=false 的本机配置")
    if Path(config.get("ego_cli") or os.environ.get("CNB_EGO_CLI") or ENTRY).resolve() != ENTRY.resolve():
        raise EgoUnavailable("初始化只允许内置命名实例入口")
    brands = _brands(config)
    given = config.get("ego", {})
    if not isinstance(given, dict) or not set(given) <= set(brands):
        raise EgoUnavailable("请核对品牌与已有档案映射")
    for name, b in given.items():
        if (not isinstance(b,dict) or not all(isinstance(b.get(k),str) and b[k].strip()
                for k in ("profile_name", "profile_id")) or b["profile_id"] == "Default"
                or not _named_for(b["profile_name"], name)):
            raise EgoUnavailable("请核对原档案编号及含品牌代号的准确名称")
    root = local_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # The same Mac user can point multiple workspaces at the same instance.
    locks = Path.home() / ".local/share/CNB-Ego"
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(locks / "provision.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise EgoUnavailable("另一会话正在准备档案，未重复创建") from None
        return _prepare(brands, given, with_scout=with_scout)
