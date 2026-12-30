"""Connect CNB's existing Playwright session to an individually owned Ego space."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from instance import EgoUnavailable, settings
from runtime import HERE, read_json, write_json

DEFAULT_EGO = Path(os.environ.get("CNB_EGO_CLI", HERE / "instance.sh")).expanduser()
LOCAL_DEPS = Path.home() / ".local/share/cnb-ego/deps"


def verify_profiles(bindings, *, ego_cli=DEFAULT_EGO, ensure=False, run=None, report=None):
    if run:
        run.active()
    if Path(ego_cli).resolve() == (HERE / "instance.sh").resolve():
        instance = settings()
        if ensure:
            action = instance.ensure(run)
        elif instance.running():
            action = "connected"
        else:
            raise EgoUnavailable("指定的 Ego 实例未运行，可用 preflight --ensure-ego 恢复")
        if report is not None:
            report.update(action=action, server=instance.server)
    elif report is not None:
        report.update(action="custom_cli")
    if run:
        run.active()
    prefix = "CNB_EGO_PROFILES="
    script = 'console.log("CNB_EGO_PROFILES="+JSON.stringify((await profiles()).map(({id,name})=>[id,name])));'
    try:
        result = subprocess.run([str(ego_cli)], input=script, text=True, capture_output=True, timeout=12)
    except subprocess.TimeoutExpired:
        raise EgoUnavailable("Ego 实例读取超时") from None
    except (OSError, UnicodeError):
        raise EgoUnavailable("Ego 入口无法运行，请检查安装和执行权限") from None
    lines = [line[len(prefix):] for line in result.stdout.splitlines() if line.startswith(prefix)]
    if not lines and "complete the onboarding process" in result.stdout:
        raise EgoUnavailable("Ego 已启动，但该数据目录尚未完成首次设置，未启动投递")
    if result.returncode or len(lines) != 1:
        raise EgoUnavailable("未取得 Ego 档案清单，请检查程序及已运行的命名实例")
    try:
        rows = json.loads(lines[0])
        if not isinstance(rows, list) or not all(
            isinstance(row, list) and len(row) == 2 and all(isinstance(v, str) for v in row) for row in rows
        ):
            raise ValueError
        inventory = dict(rows)
        if len(inventory) != len(rows):
            raise ValueError
    except ValueError:
        raise EgoUnavailable("Ego 档案清单格式异常或编号重复") from None
    labels = [name.strip().casefold() for name in inventory.values()]
    return {brand: (binding["profile_id"] != "Default"
                    and inventory.get(binding["profile_id"]) == binding["profile_name"]
                    and labels.count(binding["profile_name"].strip().casefold()) == 1)
            for brand, binding in bindings.items()}


def _load_websockets():
    # Prefer the installed dependency, with the already validated local one as fallback.
    try:
        from websockets.sync.server import serve
    except ImportError:
        sys.path.append(os.environ.get("CNB_EGO_WEBSOCKETS_PATH", str(LOCAL_DEPS)))
        from websockets.sync.server import serve
    return serve


def _config(run, brand, binding):
    identity = hashlib.sha256(str(run.path).encode()).hexdigest()[:10]
    return {
        "name": f"CNB-Ego-{identity}-{brand}",
        "profile": binding["profile_id"],
        "profileName": binding["profile_name"],
        "stop": str(run.stop_file),
        "origins": str(run.local / f"origins-{brand}.json"),
    }


def _source(config):
    return "const config = " + json.dumps(config) + ";\n" + (HERE / "ego-relay.mjs").read_text()


@contextlib.contextmanager
def connect_ego(run, brand, binding, *, ego_cli=DEFAULT_EGO, preview_url=None):
    from playwright.sync_api import sync_playwright

    run.active()
    config = _config(run, brand, binding)
    if preview_url:
        config["preview"] = preview_url
    if not Path(config["origins"]).exists():
        write_json(Path(config["origins"]), [])
    serve = _load_websockets()
    ready = threading.Event()
    peers = {}
    scope = {}
    key = secrets.token_urlsafe(24)

    def forward(connection):
        request = connection.request
        side = {f"/ego-{key}": "ego", f"/pw-{key}": "pw"}.get(request.path)
        if not side or side in peers or request.headers.get("origin") not in (None, "null"):
            return
        peers[side] = connection
        try:
            for message in connection:
                if run.stop_file.exists():
                    break
                if side == "ego" and not ready.is_set():
                    reply = json.loads(message)
                    if reply.get("ready") and reply.get("profileId") == config["profile"] and reply.get("name") == config["name"]:
                        scope.update(reply)
                        ready.set()
                    continue
                other = peers.get("pw" if side == "ego" else "ego")
                if other:
                    other.send(message)
        finally:
            other = peers.get("pw" if side == "ego" else "ego")
            if other:
                other.close()

    with serve(forward, "127.0.0.1", 0, max_size=32 * 1024 * 1024) as server, tempfile.TemporaryFile() as errors:
        port = server.socket.getsockname()[1]
        config["relay"] = f"ws://127.0.0.1:{port}/ego-{key}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        run.active()
        marker = run.local / f"space-{brand}.json"
        if not marker.exists():
            write_json(marker, {"pending": True})
        script = subprocess.Popen(
            [str(ego_cli)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=errors, text=True,
        )
        try:
            script.stdin.write(_source(config))
            script.stdin.close()
            deadline = time.monotonic() + 12
            while not ready.wait(0.05):
                run.active()
                if script.poll() is not None or time.monotonic() >= deadline:
                    errors.seek(0)
                    stderr = errors.read().decode(errors="replace")
                    known = next((m for m in ("brand profile mismatch", "brand, space, or ownership mismatch",
                                              "run space already exists", "user owns", "new blank page required")
                                  if m in stderr), "Ego did not confirm the task space")
                    raise RuntimeError(known)
            run.active()
            write_json(run.local / f"space-{brand}.json", scope)
            with sync_playwright() as playwright:
                browser = playwright.chromium.connect_over_cdp(
                    f"ws://127.0.0.1:{port}/pw-{key}", timeout=12000, no_defaults=True,
                )
                if len(browser.contexts) != 1 or len(browser.contexts[0].pages) != 1:
                    raise RuntimeError("Ego task space must start with exactly one managed page")
                yield browser.contexts[0], scope
        finally:
            for connection in list(peers.values()):
                with contextlib.suppress(Exception):
                    connection.close()
            server.shutdown()
            if script.poll() is None:
                script.terminate()
                try:
                    script.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    script.kill()
                    script.wait()


def release_ego(run, brand, binding, *, ego_cli=DEFAULT_EGO, preserve=False):
    # Used on successful fixture teardown, or when the caller explicitly releases this run's tabs.
    if not (run.local / f"space-{brand}.json").is_file():
        return
    scope = read_json(run.local / f"space-{brand}.json")
    conf = _config(run, brand, binding)
    if (not scope.get("spaceId") or scope.get("name") != conf["name"]
            or scope.get("profileId") != binding["profile_id"]):
        raise RuntimeError("refusing to release a different profile")
    conf["cleanup"] = True
    conf["preserve"] = preserve
    conf["spaceId"] = scope["spaceId"]
    result = subprocess.run([str(ego_cli)], input=_source(conf), capture_output=True, text=True, timeout=20)
    if result.returncode or "CNB_SPACE_RELEASED" not in result.stdout.splitlines():
        raise RuntimeError("Ego did not confirm cleanup of the owned task space")
