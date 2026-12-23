"""Orca 远程命令的 P0 信封校验。

本模块不访问浏览器。它在一号机派发和二号机接收两端检查命令是否携带
P0 身份字段。业务动作的最终授权仍由 p0_kernel 和 p0_gate 负责。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Mapping


class RemoteCommandDenied(ValueError):
    pass


SIDE_EFFECT_OPS = {
    "send", "submit_form", "register_account", "request_login_link",
    "send_email", "publish_post", "publish_article", "like", "comment",
}
REQUIRED_P0 = ("task_id", "command_id", "action_id", "lease_epoch", "idempotency_key")


def mode(value: str | None = None) -> str:
    if value is None:
        if os.environ.get("P0_ENFORCE") == "1":
            value = "enforce"
        elif os.environ.get("P0_SHADOW") == "1":
            value = "shadow"
        else:
            value = os.environ.get("SPD_P0_MODE", "off")
    value = str(value).lower()
    if value not in {"off", "shadow", "enforce"}:
        raise ValueError("P0 远程模式必须是 off、shadow 或 enforce")
    return value


def validate_remote_operation(operation: Mapping[str, Any], *, mode_value: str | None = None,
                              journal: str | Path | None = None) -> dict[str, Any]:
    op = str(operation.get("op", ""))
    current = mode(mode_value)
    result = {"allowed": True, "mode": current, "op": op, "checked_at": time.time()}
    if current == "off":
        return result
    if current == "shadow":
        result["shadow"] = True
        result["missing"] = [k for k in REQUIRED_P0 if not operation.get(k) and not (operation.get("p0") or {}).get(k)]
        if journal:
            path = Path(journal)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"event_type": "remote_command_observed", **dict(operation), **result}, ensure_ascii=False, sort_keys=True) + "\n")
        return result
    if op in SIDE_EFFECT_OPS:
        p0 = dict(operation.get("p0") or {})
        missing = [key for key in REQUIRED_P0 if not operation.get(key) and not p0.get(key)]
        if missing:
            raise RemoteCommandDenied("remote_p0_fields_missing:" + ",".join(missing))
        result["p0"] = {key: operation.get(key) or p0.get(key) for key in REQUIRED_P0}
    return result
