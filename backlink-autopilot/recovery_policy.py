"""执行器恢复判定的最小规则。

它只判断是否可以重启会话，不决定页面动作和提交路径。
"""
from __future__ import annotations


def decide(*, error_kind: str, side_effect_possible: bool, checkpoint_exists: bool,
           cdp_available: bool = True, candidate_exhausted: bool = False) -> str:
    """返回 restart_same_brand、reconcile、wait_device 或 no_restart。"""
    if candidate_exhausted:
        return "no_restart"
    if side_effect_possible:
        return "reconcile"
    if not cdp_available:
        return "wait_device"
    if error_kind in {"504", "origin_gateway_timeout", "provider_timeout", "executor_error", "internal_error"}:
        return "restart_same_brand" if checkpoint_exists else "no_restart"
    if error_kind in {"browser_disconnected", "executor_unresponsive"}:
        return "wait_device" if not cdp_available else ("restart_same_brand" if checkpoint_exists else "no_restart")
    return "no_restart"


__all__ = ["decide"]
