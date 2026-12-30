"""One named Ego instance. Only explicit startup may launch it."""
from __future__ import annotations

import contextlib
import fcntl
import os
from pathlib import Path
import re
import pwd
import shlex
import secrets
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass

KEYS = ("CNB_EGO_APP", "CNB_EGO_DATA", "CNB_EGO_SERVER")


class EgoUnavailable(RuntimeError):
    """Only operator-safe messages, never command output."""


def settings():
    # Never source a shell file or accept an executable override from it.
    values = {k: os.environ[k] for k in KEYS if os.environ.get(k)}
    selected = os.environ.get("CNB_EGO_INSTANCE_FILE")
    file = Path(selected).expanduser() if selected else local_dir() / "instance.env"
    if selected or (not values and file.is_file()):
        try:
            rows = file.read_text(encoding="utf-8").splitlines()
            values = {}
            for row in rows:
                parts = shlex.split(row, comments=True)
                if not parts:
                    continue
                if parts[0] == "export":
                    parts = parts[1:]
                if len(parts) != 1:
                    raise ValueError
                key, _, value = parts[0].partition("=")
                if key == "CNB_EGO_CLI":
                    raise EgoUnavailable("请从 instance.env 移除 CNB_EGO_CLI。命名入口默认使用本项目 ego/instance.sh")
                if key not in KEYS or key in values or not value:
                    raise ValueError
                value = value.replace("${HOME}/", str(Path.home()) + "/").replace("$HOME/", str(Path.home()) + "/")
                if "$" in value or "`" in value:
                    raise ValueError
                values[key] = value
        except (OSError, ValueError):
            raise EgoUnavailable("实例配置不可读或格式有误，请检查 instance.env") from None
    missing = [k for k in KEYS if not values.get(k)]
    if missing:
        raise EgoUnavailable("未配置命名实例 " + ", ".join(missing))
    app, data, server = (values[k] for k in KEYS)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", server) or server.lower() == "default":
        raise EgoUnavailable("需要有效的 Ego 专用实例名")
    if not Path(app).is_absolute() or not Path(data).is_absolute():
        raise EgoUnavailable("应用和档案目录需要绝对路径")
    if Path(data).resolve() == (Path.home() / "Library/Application Support/Citro Labs/ego lite").resolve():
        raise EgoUnavailable("默认浏览器目录不能作为专用实例")
    return Instance(Path(app).resolve(), Path(data).resolve(), server)


@dataclass(frozen=True)
class Instance:
    app: Path
    data: Path
    server: str

    @property
    def cli(self):
        return self.app / "Contents/Frameworks/ego Framework.framework/Versions/Current/Helpers/ego-browser"

    def running(self):
        try:
            lines = subprocess.check_output(
                ["/bin/ps", "-axww", "-o", "pid=,command="], text=True, errors="replace", timeout=3
            ).splitlines()
        except (OSError, subprocess.SubprocessError):
            raise EgoUnavailable("无法核对 Ego 进程，未启动") from None
        matches = []
        for line in lines:
            if ".app/Contents/MacOS/ego lite " not in line:
                continue
            m = re.match(r"^\s*(\d+) (/.+?\.app)/Contents/MacOS/ego lite (.*)$", line)
            if not m or " --" in m[2] or " -c " in m[2]:
                continue
            args = m[3].strip().removeprefix("--").split(" --")
            flags = dict(a.split("=", 1) for a in args if "=" in a)
            same_name = flags.get("ego-server-name") == self.server
            same_dir = bool(flags.get("user-data-dir")) and Path(flags["user-data-dir"]).resolve() == self.data
            if not (same_name or same_dir):
                continue
            if not (same_name and same_dir and Path(m[2]).resolve() == self.app) or matches:
                raise EgoUnavailable("Ego 实例名、数据目录或应用冲突，不启动第二个实例")
            matches.append(int(m[1]))
        return matches[0] if matches else None

    def launch(self):
        if sys.platform == "darwin" and Path.home().resolve() != Path(pwd.getpwuid(os.getuid()).pw_dir).resolve():
            raise EgoUnavailable("请使用本机登录用户的 HOME，测试隔离请用 CNB_EGO_HOME，以免影响钥匙串")
        try:
            subprocess.run(["/usr/bin/open", "-g", "-n", str(self.app), "--args",
                            f"--user-data-dir={self.data}", f"--ego-server-name={self.server}",
                            "--no-default-browser-check", "--no-first-run"],
                           timeout=6, check=True, capture_output=True)
        except (OSError, subprocess.SubprocessError):
            raise EgoUnavailable("Ego 启动未确认，未重复启动") from None

    def ensure(self, run=None, timeout=18, *, initialize=False):
        if run:
            run.active()
        if not os.access(self.cli, os.X_OK) or not os.access(self.app / "Contents/MacOS/ego lite", os.X_OK):
            raise EgoUnavailable("指定的 Ego 应用或命令行程序不可用")
        if not (self.data / "Local State").is_file() and not initialize:
            raise EgoUnavailable("未找到已有 Ego 数据目录，不创建空档案")
        deadline = time.monotonic() + timeout
        # Serialize starts across all runs of this user, even with conflicting settings.
        folder = Path.home() / ".local/share/CNB-Ego"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(folder / "launch.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "r+") as lock:
            while time.monotonic() < deadline:
                if run:
                    run.active()
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(0.1)
            else:
                raise EgoUnavailable("等待其他启动请求超时")
            if self.running():
                return "reused"
            if initialize and not (self.data / "Local State").is_file():
                if not self.data.is_dir() or any(self.data.iterdir()):
                    raise EgoUnavailable("目录已有未知数据，不初始化")
            # A previous owner may have exited after open(1) accepted the request.
            # Do not submit another launch while the first one could still arrive.
            marker = folder / ("pending-" + self.server)
            if marker.exists() and time.time() - marker.stat().st_mtime < 30:
                raise EgoUnavailable("上一条启动请求尚未确认，暂不重复启动")
            with run.lock("stop") if run else contextlib.nullcontext():
                if run:
                    run.active()
                if self.running():
                    return "reused"
                if run:
                    run.active()
                marker.touch(mode=0o600)
                self.launch()
            while time.monotonic() < deadline:
                if run:
                    run.active()
                if self.running():
                    marker.unlink(missing_ok=True)
                    return "started"
                time.sleep(0.2)
        raise EgoUnavailable("未等到指定的 Ego 实例，不重复启动")



def local_dir():
    # Isolate test installations without changing macOS HOME or the login keychain.
    folder = Path(os.environ.get("CNB_EGO_HOME") or Path.home() / ".local/share/CNB-Ego")
    if not folder.is_absolute():
        raise EgoUnavailable("CNB_EGO_HOME 必须是绝对路径")
    return folder.resolve()


def find_app():
    choices = [Path.home() / "Applications/ego lite.app", Path("/Applications/ego lite.app")]
    cli = shutil.which("ego-browser")
    if cli:
        choices.extend(p for p in Path(cli).resolve().parents if p.name.endswith(".app"))
    found = {p.resolve() for p in choices if os.access(p / "Contents/MacOS/ego lite", os.X_OK)
             and os.access(Instance(p, p, "").cli, os.X_OK)}
    if len(found) != 1:
        raise EgoUnavailable("未找到唯一的 Ego Lite 安装，请安装后重试或配置专用实例")
    return found.pop()


def prepare_device(*, allow_new=True):
    """Under the provisioning lock, only a fresh installation can mint a directory."""
    folder = local_dir()
    env = folder / "instance.env"
    data = folder / "browser-data"
    pending = folder / "initializing"
    explicit = any(os.environ.get(key) for key in (*KEYS, "CNB_EGO_INSTANCE_FILE"))
    if not explicit and not env.exists():
        if env.is_symlink() or data.exists() or data.is_symlink() or (folder / "bindings.json").exists():
            raise EgoUnavailable("已有浏览器目录但缺少实例配置，请恢复原 instance.env")
        if not allow_new:
            raise EgoUnavailable("已有档案编号，请先配置对应的原实例，不在新目录寻找旧档案")
        app = find_app()
        server = "cnb-spd-" + secrets.token_hex(6)
        pending.write_text(server)
        pending.chmod(0o600)
        with env.open("x", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o600)
            for key, value in zip(KEYS, (app, data, server)):
                print(f"export {key}={shlex.quote(str(value))}", file=f)
    target = settings()
    fresh = (not explicit and pending.is_file() and pending.read_text() == target.server
             and target.data == data.resolve() and not data.is_symlink()
             and not (folder / "bindings.json").exists())
    if fresh:
        data.mkdir(mode=0o700, exist_ok=True)
    action = target.ensure(initialize=fresh)
    if fresh and (data / "Local State").is_file():
        pending.unlink(missing_ok=True)
    return target, action

if __name__ == "__main__":
    try:
        instance = settings()
        if not instance.running():
            raise EgoUnavailable("指定的 Ego 实例未运行")
        os.execv(instance.cli, [str(instance.cli), f"--ego-server-name={instance.server}", "nodejs", *sys.argv[1:]])
    except (EgoUnavailable, OSError) as exc:
        sys.exit(str(exc) if isinstance(exc, EgoUnavailable) else "Ego 入口不可用")
