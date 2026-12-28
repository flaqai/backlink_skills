"""Verification/Skydive capability preflight, authorization helpers, and stage metrics (no schema changes)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

METRIC_KEYS: tuple[str, ...] = (
    "av_detected", "av_calls", "av_interaction_attempts", "av_interactions", "av_passed",
    "av_dispatch_seconds", "av_seconds",
    "skydive_dispatches", "skydive_passes", "skydive_dispatch_seconds", "skydive_seconds",
)
_INT_KEYS: frozenset[str] = frozenset({
    "av_detected", "av_calls", "av_interaction_attempts", "av_interactions", "av_passed",
    "skydive_dispatches", "skydive_passes",
})


def _num(value: Any) -> float:
    try:
        return max(0.0, float(value or 0))
    except (TypeError, ValueError):
        return 0.0


def verification_metrics_patch(job: dict[str, Any], **deltas: Any) -> dict[str, Any]:
    """Return absolute metric fields after adding deltas to the job's current detail counters."""
    detail = job.get("detail") or {}
    out: dict[str, Any] = {}
    for key, value in deltas.items():
        if key not in METRIC_KEYS or not value:
            continue
        cur = _num(detail.get(key))
        if key in _INT_KEYS:
            out[key] = int(cur) + int(value)
        else:
            out[key] = round(cur + float(value), 2)
    return out


def encountered_patch(job: dict[str, Any]) -> dict[str, Any]:
    """Count AV detection once per job when a visible verification gate is encountered."""
    detail = job.get("detail") or {}
    if detail.get("verification_encountered"):
        return {}
    return {**verification_metrics_patch(job, av_detected=1), "verification_encountered": True}


def verification_summary(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {k: (0 if k in _INT_KEYS else 0.0) for k in METRIC_KEYS}
    for job in jobs:
        detail = job.get("detail") or {}
        for key in METRIC_KEYS:
            val = _num(detail.get(key))
            if key in _INT_KEYS:
                out[key] += int(val)
            else:
                out[key] = round(out[key] + val, 2)
    return out


def resolve_skydive_bin(env: Any = None) -> str:
    if env is not None:
        configured = getattr(env.global_.tools, "skydive_bin", None)
        if configured:
            return str(configured)
    found = shutil.which("skydive")
    if found:
        return found
    candidates: list[str] = []
    hint = Path.home() / ".codex/skills/spd-idp/.skydive-cli-path"
    try:
        if hint.is_file():
            line = hint.read_text(encoding="utf-8").strip()
            if line:
                candidates.append(line)
    except OSError:
        pass
    candidates.extend([str(Path.home() / ".local/bin/skydive"), str(Path.home() / ".local/share/spd/skydive")])
    for candidate in candidates:
        path = Path(candidate).expanduser()
        try:
            if path.exists() and (path.stat().st_mode & 0o111):
                return str(path)
        except OSError:
            continue
    return ""


def resolve_codex_cli(env: Any = None) -> str:
    if env is not None:
        configured = getattr(env.global_.tools, "codex_bin", None)
        if configured and Path(configured).is_file():
            return str(configured)
    override = os.environ.get("SPD_CODEX_CLI", "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("codex")
    if found:
        return found
    app_cli = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
    return str(app_cli) if app_cli.is_file() else ""


def agent_verify_status(env: Any = None) -> dict[str, Any]:
    codex = resolve_codex_cli(env)
    plugin_dir = Path.home() / ".codex/plugins/cache/agent-verify/agent-verify"
    skills = list(plugin_dir.glob("*/skills/solve-verification-challenge/SKILL.md")) if plugin_dir.is_dir() else []
    skill = max(skills, key=lambda p: p.stat().st_mtime_ns) if skills else None
    return {"available": bool(codex and skill), "codex_cli": codex, "plugin_skill": str(skill) if skill else ""}


def resolve_dsh_cli(env: Any = None) -> str:
    """Locate the DSH CLI (configured tools.dsh_bin, SPD_DSH_CLI, PATH, or app bundle)."""
    if env is not None:
        configured = getattr(getattr(getattr(env, "global_", None), "tools", None), "dsh_bin", None)
        if configured and Path(configured).is_file():
            return str(configured)
    override = os.environ.get("SPD_DSH_CLI", "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("dsh")
    if found:
        return found
    app_cli = Path("/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh")
    return str(app_cli) if app_cli.is_file() else ""


def parse_dsh_vision_config(config_text: str) -> dict[str, Any]:
    """Parse `dsh --dump-config` (or cordis.patch.yml) for the active model's image input declaration."""
    text = str(config_text or "")
    out: dict[str, Any] = {"model": "", "image_input": False, "declared_inputs": []}
    match = re.search(r"(?m)^\s*model:\s*([A-Za-z0-9._:-]+)\s*$", text)
    if not match:
        return out
    model = match.group(1)
    out["model"] = model
    block_match = re.search(
        rf"(?ms)^\s*-\s+id:\s*{re.escape(model)}\s*$(.*?)(?=^\s*-\s+id:|\Z)",
        text,
    )
    if not block_match:
        return out
    block = block_match.group(1)
    input_match = re.search(r"(?ms)^\s*input:\s*(.*?)(?=^\s*[A-Za-z_][A-Za-z0-9_]*:|\Z)", block)
    if not input_match:
        return out
    raw_input = input_match.group(1)
    declared = [x.strip() for x in re.findall(r"(?m)^\s*-\s*([A-Za-z0-9_+-]+)\s*$", raw_input)]
    if not declared:
        inline = raw_input.strip().strip("[]")
        declared = [x.strip().strip("'\"") for x in inline.split(",") if x.strip()]
    out["declared_inputs"] = declared
    out["image_input"] = "image" in {d.lower() for d in declared}
    return out


def dsh_vision_status(env: Any = None) -> dict[str, Any]:
    """Detect whether the DSH host model declares native image input (required for native Agent Verify)."""
    dsh_cli = resolve_dsh_cli(env)
    result: dict[str, Any] = {"available": False, "dsh_cli": dsh_cli, "model": "", "image_input": False, "declared_inputs": [], "source": "", "error": ""}
    if not dsh_cli:
        result["error"] = "dsh_cli_not_found"
        return result
    try:
        proc = subprocess.run([dsh_cli, "--profile", "acp", "--dump-config"], capture_output=True, text=True, timeout=12, check=False)
        if proc.returncode == 0 and proc.stdout.strip():
            parsed = parse_dsh_vision_config(proc.stdout)
            result.update(parsed)
            result["source"] = "dsh_dump_config"
            result["available"] = bool(parsed.get("image_input"))
            return result
        result["error"] = f"dump_config_rc_{proc.returncode}"
    except Exception as exc:
        result["error"] = type(exc).__name__
    patch = Path.home() / ".dsh/cordis.patch.yml"
    try:
        if patch.is_file():
            parsed = parse_dsh_vision_config(patch.read_text(encoding="utf-8"))
            result.update(parsed)
            result["source"] = "cordis_patch"
            result["available"] = bool(parsed.get("image_input"))
    except Exception as exc:
        result["error"] = type(exc).__name__
    return result


def skydive_status(bin_path: str) -> dict[str, Any]:
    result: dict[str, Any] = {"available": bool(bin_path), "path": bin_path, "state": "", "screen_access": False, "composer": False, "error": ""}
    if not bin_path:
        return result
    try:
        proc = subprocess.run([bin_path, "status"], capture_output=True, text=True, timeout=5, check=False)
        payload = json.loads(proc.stdout or "{}")
        if proc.returncode or not isinstance(payload, dict) or payload.get("error"):
            result["error"] = "status_failed"
            return result
        result["state"] = str(payload.get("state") or "")
        result["screen_access"] = bool(payload.get("screen_access"))
        result["composer"] = bool(payload.get("composer"))
    except Exception as exc:
        result["error"] = type(exc).__name__
    return result


def verification_capabilities(env: Any = None) -> dict[str, Any]:
    av = agent_verify_status(env)
    dsh = dsh_vision_status(env)
    sky = skydive_status(resolve_skydive_bin(env))
    swift = bool(shutil.which("swiftc"))
    dsh_link = Path.home() / ".dsh/skills/spd-idp"
    compat_available = bool(av["available"] or dsh["available"])
    return {
        "agent_verify": av,
        "dsh_vision": dsh,
        "agent_verify_compat": {
            "available": compat_available,
            "native_vision_host": bool(dsh["available"]),
            "native_codex_plugin": bool(av["available"]),
            "backend": "dsh_native_vision" if dsh["available"] else ("codex_native" if av["available"] else ""),
            "host_model": dsh.get("model", ""),
            "rpc_primitives": ["av_start", "av_observe", "av_screenshot", "av_click", "av_drag", "av_type", "av_key", "av_wait", "av_scroll", "av_result"],
            "workflow": "verification queue -> av_start -> av_observe/av_screenshot + native read_image -> av_click/av_drag/av_type/av_key/av_wait -> av_result",
        },
        "skydive": sky,
        "swiftc": swift,
        "dsh_spd_idp": {"available": dsh_link.exists(), "path": str(dsh_link) if dsh_link.exists() else ""},
        "ready_for_av": compat_available,
        "ready_for_av_compat": compat_available,
        "ready_for_av_codex": bool(av["available"]),
        "ready_for_av_dsh_vision": bool(dsh["available"]),
        # The Skydive CLI opens its composer automatically on `send`; a hidden composer is not a blocker.
        "ready_for_skydive": bool(sky["available"] and sky["state"] == "idle" and sky["screen_access"]),
    }


def ensure_skydive_ready(env: Any = None) -> str:
    bin_path = resolve_skydive_bin(env)
    if not bin_path:
        raise RuntimeError("skydive binary not found (env tools.skydive_bin, PATH, ~/.local/bin, ~/.local/share/spd, .skydive-cli-path)")
    status = skydive_status(bin_path)
    if status["state"] != "idle" or not status["screen_access"]:
        raise RuntimeError(f"Skydive not ready: state={status['state']} screen_access={status['screen_access']} composer={status['composer']} error={status['error']}")
    return bin_path


def brand_verification_authorized(batch: dict[str, Any], brand_cfg: Any) -> bool:
    """Deferred two-pass batches additionally require the brand-level verification_ui policy; legacy modes keep prior behavior."""
    if str(batch.get("verification_mode") or "") == "deferred_av_then_skydive":
        return bool(getattr(getattr(brand_cfg, "policies", None), "verification_ui", False))
    return True


__all__ = [
    "METRIC_KEYS", "agent_verify_status", "brand_verification_authorized", "dsh_vision_status", "encountered_patch",
    "ensure_skydive_ready", "parse_dsh_vision_config", "resolve_codex_cli", "resolve_dsh_cli", "resolve_skydive_bin", "skydive_status",
    "verification_capabilities", "verification_metrics_patch", "verification_summary",
]
