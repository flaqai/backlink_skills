#!/usr/bin/env python3
"""新设备 SPD/DSH 只读预检和技能注入。

默认只读。传入 --ensure-dsh-link 时，只创建指向本机 SPD 源目录的符号链接，
不复制技能、不读取品牌凭据、不启动浏览器、不访问外站。
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.request import Request, urlopen
from typing import Any

ROOT = Path(__file__).resolve().parent
DEFAULT_SPD = ROOT / "skill/spd-idp"
DEFAULT_DSH = Path.home() / ".dsh/skills"
REQUIRED_SKILLS = (
    "SKILL.md",
    "references/agent-verify.md",
    "references/computer-use-bitbrowser.md",
)


def resolve_codex() -> str:
    value = os.environ.get("SPD_CODEX_CLI", "").strip()
    if value and Path(value).is_file():
        return value
    found = shutil.which("codex")
    if found:
        return found
    candidate = (
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/"
        "CodexCLI.app/Contents/MacOS/codex"
    )
    return candidate if Path(candidate).is_file() else ""


def resolve_skydive(spd_skill: Path) -> str:
    value = os.environ.get("SPD_SKYDIVE_CLI", "").strip()
    if value:
        return value
    hint = spd_skill / ".skydive-cli-path"
    if hint.is_file():
        value = hint.read_text(encoding="utf-8").strip()
        if value:
            return value
    return shutil.which("skydive") or next((str(x) for x in [Path.home()/".local/bin/skydive", Path.home()/".local/share/spd/skydive"] if os.access(x,os.X_OK)), "")


def check_playwright() -> dict[str, Any]:
    python = os.environ.get("SPD_PYTHON", "").strip() or sys.executable
    try:
        result = subprocess.run(
            [python, "-c", "import playwright; print(playwright.__file__)"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        return {
            "python": python,
            "available": result.returncode == 0,
            "module": result.stdout.strip() if result.returncode == 0 else "",
            "error": result.stderr.strip()[-300:] if result.returncode else "",
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"python": python, "available": False, "module": "", "error": type(exc).__name__}


def check_profiles() -> dict[str, Any]:
    path = ROOT / "data/profiles.json"
    if not path.is_file():
        return {"path": str(path), "available": False, "count": 0, "error": "missing"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        valid = isinstance(data, dict) and all(
            isinstance(v, dict) and isinstance(v.get("profile"), int) and isinstance(v.get("port"), int)
            for v in data.values()
        )
        return {"path": str(path), "available": valid, "count": len(data) if isinstance(data, dict) else 0,
                "error": "" if valid else "invalid format"}
    except (OSError, ValueError) as exc:
        return {"path": str(path), "available": False, "count": 0, "error": type(exc).__name__}


def refresh_profiles() -> dict[str, Any]:
    """从 BitBrowser 管理端读取真实端口并原子更新 profiles.json。

    只更新已有品牌档的端口，不创建档、不关闭浏览器、不操作页面。
    """
    path = ROOT / "data/profiles.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    request = lambda route, payload: json.loads(urlopen(
        Request("http://127.0.0.1:54345/browser/" + route,
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"}), timeout=8
    ).read())
    listing = request("list", {"page": 0, "pageSize": 100}).get("data", {}).get("list", [])
    ports = request("ports", {}).get("data", {})
    refreshed = {}
    for brand, config in data.items():
        seq = int(config.get("profile", 0))
        matches = [item for item in listing if int(item.get("seq") or 0) == seq]
        if len(matches) != 1:
            raise RuntimeError(f"无法唯一定位 {brand} 的 BitBrowser 档 {seq}")
        item = matches[0]
        port = int(ports.get(item.get("id")) or 0)
        if not port:
            raise RuntimeError(f"{brand} 的 BitBrowser 档没有真实端口")
        with urlopen(f"http://127.0.0.1:{port}/json/version", timeout=5) as response:
            version = json.loads(response.read())
        if not version.get("webSocketDebuggerUrl"):
            raise RuntimeError(f"{brand} 的真实端口没有有效 CDP")
        refreshed[brand] = {**config, "port": port}
    fd, tmp = tempfile.mkstemp(prefix="profiles.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(refreshed, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return {"path": str(path), "profiles": refreshed}


def check_skydive(cli: str) -> dict[str, Any]:
    result: dict[str, Any] = {"available": bool(cli), "path": cli, "status": "unavailable"}
    if not cli:
        return result
    try:
        proc = subprocess.run([cli, "status"], capture_output=True, text=True, timeout=5, check=False)
        payload = json.loads(proc.stdout or "{}")
        if proc.returncode or not isinstance(payload,dict) or payload.get("error"):raise ValueError("status")
        result["status"] = {
            "state": payload.get("state"),
            "screen_access": payload.get("screen_access"),
            "composer": payload.get("composer"),
            "error": payload.get("error"),
        }
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        result["status"] = {"error": type(exc).__name__}
    return result


def ensure_link(spd_skill: Path, dsh_root: Path) -> dict[str, Any]:
    if not spd_skill.is_dir():
        return {"ok": False, "path": str(dsh_root / "spd-idp"), "error": "SPD skill directory missing"}
    dsh_root.mkdir(parents=True, exist_ok=True)
    link = dsh_root / "spd-idp"
    if link.is_symlink():
        target = link.resolve()
        if target == spd_skill.resolve():
            return {"ok": True, "path": str(link), "target": str(target), "created": False}
        return {"ok": False, "path": str(link), "target": str(target), "error": "link points elsewhere"}
    if link.exists():
        return {"ok": False, "path": str(link), "error": "existing non-symlink directory"}
    link.symlink_to(spd_skill, target_is_directory=True)
    return {"ok": True, "path": str(link), "target": str(spd_skill.resolve()), "created": True}


def inspect(args: argparse.Namespace) -> dict[str, Any]:
    spd_skill = Path(args.spd_skill).expanduser().resolve()
    dsh_root = Path(args.dsh_root).expanduser().resolve()
    skills = {}
    for relative in REQUIRED_SKILLS:
        path = spd_skill / relative
        skills[relative] = {"path": str(path), "available": path.is_file()}
    link = dsh_root / "spd-idp"
    link_ok = link.is_symlink() and link.resolve() == spd_skill
    codex = resolve_codex()
    av_plugin = Path.home() / ".codex/plugins/cache/agent-verify/agent-verify"
    av_guides = list(av_plugin.glob("*/skills/solve-verification-challenge/SKILL.md")) if av_plugin.is_dir() else []
    result = {
        "schema": "spd-device-preflight/v1",
        "device": {"host": os.uname().nodename, "python": sys.executable},
        "spd_skill": {"path": str(spd_skill), "available": spd_skill.is_dir(), "files": skills},
        "dsh_injection": {"root": str(dsh_root), "link": str(link), "available": link_ok,
                          "target": str(link.resolve()) if link.is_symlink() else "", "created": False},
        "playwright": check_playwright(),
        "profiles": check_profiles(),
        "agent_verify": {"available": bool(codex and av_guides), "codex_cli": codex,
                         "plugin_skill": str(max(av_guides, key=lambda p: p.stat().st_mtime_ns)) if av_guides else ""},
        "skydive": check_skydive(resolve_skydive(spd_skill)),
    }
    if args.ensure_dsh_link:
        result["dsh_injection"] = ensure_link(spd_skill, dsh_root)
    required_ok = (
        result["spd_skill"]["available"]
        and all(item["available"] for item in skills.values())
        and result["dsh_injection"]["ok" if args.ensure_dsh_link else "available"]
        and result["playwright"]["available"]
        and result["profiles"]["available"]
    )
    result["ready_for_normal_tasks"] = bool(required_ok)
    result["verification_capabilities"] = {
        "agent_verify": result["agent_verify"]["available"],
        "skydive": result["skydive"]["available"]
        and isinstance(result["skydive"]["status"], dict)
        and result["skydive"]["status"].get("state") == "idle"
        and result["skydive"]["status"].get("screen_access") is True and result["skydive"]["status"].get("composer") is True,
    }
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--spd-skill", default=str(DEFAULT_SPD))
    parser.add_argument("--dsh-root", default=str(DEFAULT_DSH))
    parser.add_argument("--ensure-dsh-link", action="store_true")
    parser.add_argument("--refresh-profiles", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    refreshed = None
    if args.refresh_profiles:
        refreshed = refresh_profiles()
    result = inspect(args)
    if refreshed:
        result["profiles_refresh"] = refreshed
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ready_for_normal_tasks"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
