"""DSH 启动版本清单。

由入口进程自动调用，不依赖模型记忆或页面操作：记录批次号、工作流目录、运行文件、
SPD 技能文件和验证工具能力。只写元数据，不保存凭据、表单值、页面正文或令牌。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TRACKED = ("session_cli.py", "worker.py", "receipts.py")
SKILL_FILES = {
    "spd_skill": ROOT / "skill/spd-idp/SKILL.md",
    "agent_verify_guide": ROOT / "skill/spd-idp/references/agent-verify.md",
    "visual_tool_guide": ROOT / "skill/spd-idp/references/computer-use-bitbrowser.md",
}


def _skydive_cli() -> str:
    configured = os.environ.get("SPD_SKYDIVE_CLI", "").strip()
    if configured:
        return configured
    hint = ROOT / "skill/spd-idp/.skydive-cli-path"
    if hint.is_file():
        value = hint.read_text(encoding="utf-8").strip()
        if value:
            return value
    return shutil.which("skydive") or next((str(x) for x in [Path.home()/".local/bin/skydive", Path.home()/".local/share/spd/skydive"] if os.access(x,os.X_OK)), "")


def _codex_cli() -> str:
    configured = os.environ.get("SPD_CODEX_CLI", "").strip()
    if configured:
        return configured
    found = shutil.which("codex")
    if found:
        return found
    candidates = (
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/"
        "CodexCLI.app/Contents/MacOS/codex",
    )
    return next((x for x in candidates if Path(x).is_file()), "")


def _capabilities() -> dict:
    skills = {}
    for name, path in SKILL_FILES.items():
        skills[name] = {
            "path": str(path),
            "available": path.is_file(),
            "sha256": sha256_file(path) if path.is_file() else "",
        }
    codex = _codex_cli()
    av_skill = Path.home() / ".codex/plugins/cache/agent-verify/agent-verify"
    av_paths = list(av_skill.glob("*/skills/solve-verification-challenge/SKILL.md")) if av_skill.is_dir() else []
    av_guide = max(av_paths, key=lambda p: p.stat().st_mtime_ns) if av_paths else None
    av_available = bool(codex and av_guide)
    skydive = _skydive_cli()
    sky = {"available": bool(skydive), "path": skydive, "status": "unavailable"}
    if skydive:
        try:
            result = subprocess.run([skydive, "status"], capture_output=True, text=True,
                                    timeout=4, check=False)
            payload = json.loads(result.stdout or "{}")
            sky["status"] = {
                "state": payload.get("state"),
                "screen_access": payload.get("screen_access"),
                "composer": payload.get("composer"),
                "error": payload.get("error"),
            }
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            sky["status"] = {"error": type(exc).__name__}
    dsh_link = Path.home() / ".dsh/skills/spd-idp"
    spd_root = ROOT / "skill/spd-idp"
    return {
        "skills": skills,
        "dsh_injection": {
            "path": str(dsh_link),
            "available": dsh_link.is_symlink() and dsh_link.resolve() == spd_root.resolve(),
            "target": str(dsh_link.resolve()) if dsh_link.is_symlink() else "",
        },
        "agent_verify": {
            "available": av_available,
            "codex_cli": codex,
            "plugin_skill": str(av_guide) if av_guide else "",
            "plugin_sha256": sha256_file(av_guide) if av_guide else "",
        },
        "skydive": sky,
        "computer_use": {"status": os.environ.get("SPD_CUA_AVAILABLE", "unknown")},
    }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _data_root() -> Path:
    return Path(os.environ.get("SPD_RUN_DATA", str(ROOT / "data")))


def record_start(batch_id: str, entrypoint: str) -> dict:
    """在 DSH/工作流进程启动时追加一条不可变启动证据，并更新最新快照。"""
    batch = str(batch_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", batch):
        raise ValueError("启动清单需要有效批次号")
    hashes = {}
    for name in TRACKED:
        path = ROOT / name
        if not path.is_file():
            raise FileNotFoundError(f"启动清单缺少运行文件：{name}")
        hashes[name] = sha256_file(path)
    record = {
        "schema": "dsh-runtime-start/v2",
        "recorded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "batch_id": batch,
        "workflow_dir": str(ROOT),
        "entrypoint": entrypoint,
        "pid": os.getpid(),
        "parent_pid": os.getppid(),
        "sha256": hashes,
        "capabilities": _capabilities(),
    }
    folder = _data_root() / batch / "runtime"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    history = folder / "dsh-starts.jsonl"
    with history.open("a", encoding="utf-8") as out:
        out.write(line)
        out.flush()
        try:
            os.fsync(out.fileno())
        except OSError:
            pass
    try:
        history.chmod(0o600)
    except OSError:
        pass
    latest = folder / "dsh-start.json"
    temp = folder / f".dsh-start.{os.getpid()}.{time.time_ns()}.tmp"
    temp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        temp.chmod(0o600)
    except OSError:
        pass
    temp.replace(latest)
    return record
