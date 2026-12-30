"""Local run ownership and a stop flag shared by the coordinator and browser."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
# The repository and the standalone checkout use the same engine.
_default = HERE.parent / "apps" / "marketing" / "spd"
CNB = Path(os.environ.get("CNB_EGO_SPD_ROOT", _default)).expanduser().resolve()
if not (CNB / "modules" / "ledger.py").is_file():
    raise RuntimeError("未找到 CNB 依赖，请将 CNB_EGO_SPD_ROOT 指向 apps/marketing/spd")
if str(CNB) not in sys.path:
    sys.path.insert(0, str(CNB))


def write_json(path, value):
    path = Path(path)
    with open(path.with_name(f".{path.name}.{os.getpid()}"), "w", encoding="utf-8") as stream:
        os.chmod(stream.name, 0o600)
        json.dump(value, stream, ensure_ascii=False)
    os.replace(stream.name, path)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


class Stopped(RuntimeError):
    pass


class Run:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.local = self.path / "data" / "local"
        self.stop_file = self.local / "STOP"

    def initialize(self):
        self.local.mkdir(parents=True, mode=0o700)
        write_json(self.local / "current.json", {"batch": None})
        write_json(self.local / "scout-demand.json", {"generation": 0, "batch": None})

    def active(self):
        if self.stop_file.exists():
            raise Stopped("本次运行已停止")

    def mark_stopped(self):
        if not (self.local / "current.json").is_file():
            raise ValueError("未找到本次运行")
        with self.stop_file.open("a", encoding="utf-8") as stream:
            os.chmod(stream.name, 0o600)
            if stream.tell() == 0:
                stream.write(f"{time.time()}\n")

    @contextlib.contextmanager
    def lock(self, name, *, blocking=True):
        with (self.local / f"{name}.lock").open("a") as stream:
            mode = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(stream, mode)
            yield

    def current(self):
        return read_json(self.local / "current.json").get("batch")

    def select_batch(self, batch):
        self.active()
        write_json(self.local / "current.json", {"batch": batch})

    def register_process(self, brand, pid):
        write_json(self.local / f"browser-{brand}.json", {"pid": pid, "identity": process_identity(pid)})

    def stop_browsers(self):
        records = sorted(self.local.glob("browser-*.json"))
        groups = {}
        for path in records:
            item = read_json(path)
            if owned_running(item, self.path):
                groups[path.stem] = item["pid"]
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(item["pid"], signal.SIGTERM)
        until = time.monotonic() + 3
        while set(groups.values()) & live_groups() and time.monotonic() < until:
            time.sleep(0.05)
        for group in set(groups.values()) & live_groups():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(group, signal.SIGKILL)
        until = time.monotonic() + 2
        while set(groups.values()) & live_groups() and time.monotonic() < until:
            time.sleep(0.05)
        alive = live_groups()
        return [name for name, group in groups.items() if group in alive]


def process_identity(pid):
    result = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "stat=", "-o", "lstart=", "-o", "command="],
        capture_output=True, text=True, check=False,
    )
    line = result.stdout.strip()
    if not line or line.split(maxsplit=1)[0].startswith("Z"):
        return ""
    return line.split(maxsplit=1)[1]


def owned_running(item, run_path):
    pid = item["pid"]
    identity = item.get("identity") or ""
    if not identity or str(run_path) not in identity or not (" serve " in identity or identity.endswith(" serve-checks")):
        return False
    return process_identity(pid) == identity


def live_groups():
    result = subprocess.run(["/bin/ps", "-ax", "-o", "pgid=", "-o", "stat="], capture_output=True, text=True, check=True)
    return {int(pgid) for pgid, status in (line.split() for line in result.stdout.splitlines() if line.strip()) if not status.startswith("Z")}
