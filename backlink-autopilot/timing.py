"""任务分段计时。历史事件仅用于估算，不把记录跨度算作实际工作时间。"""
import sqlite3
from math import isfinite
from collections import defaultdict
from datetime import datetime, timezone


def _number(value, *, integer=False):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    if not isfinite(number) or number < 0 or (integer and not number.is_integer()):
        return None
    return int(number) if integer else number


def _timestamp(raw):
    if not isinstance(raw, str) or not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        # 无时区的旧记录按运行机器的当地时间解释。
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _now():
    return datetime.now(timezone.utc)


# 这些状态表示一次处理已有明确结论。进行中和重复的进度记录不结束首次处理。
CONCLUSIONS = {
    "submitted", "awaiting approval", "published", "submitted — user reported",
    "submission outcome unknown", "email send outcome unknown",
    "email sent — awaiting reply", "duplicate — no action", "ineligible",
    "unavailable", "paid-only", "terminated by user", "draft saved",
}


def _conclusion(status):
    return status in CONCLUSIONS or status.startswith(("blocked —", "blocked -"))


def _read(c, sql, args):
    try:
        return list(c.execute(sql, args))
    except sqlite3.OperationalError as ex:
        if "no such table" not in str(ex).lower():
            raise
        return []


def _seconds(start, end):
    return round((end - start).total_seconds(), 3)


def enrich(c, t, jobs):
    """原地更新并返回 jobs。时间单位为秒，未知为 None。

    spans 为实测分段，未结束段计至当前时间，timing_running 为真。
    events_first_conclusion / events_next_start 为历史估算，补查及等待未知。
    elapsed_seconds 是首尾跨度，不等于各段时长之和。minutes 保留为首次处理分钟。
    """
    batch = t["id"]
    spans = defaultdict(list)
    for job, kind, started, ended in _read(
        c, "SELECT job,kind,started,ended FROM job_spans WHERE batch=? ORDER BY rowid", (batch,)
    ):
        spans[str(job)].append((kind, started, ended))

    starts = defaultdict(list)
    actions = defaultdict(list)
    for at, msg in _read(c, "SELECT at,message FROM events WHERE batch=? ORDER BY rowid", (batch,)):
        stamp = _timestamp(at)
        if not stamp or not isinstance(msg, str):
            continue
        if " 接办 " in msg:
            _, tail = msg.split(" 接办 ", 1)
            parts = tail.split(" · ", 1)
            if len(parts) == 2:
                starts[parts[0]].append((stamp, parts[1]))
        else:
            parts = msg.split(" · ", 3)
            if len(parts) >= 3:
                actions[(parts[0], parts[1])].append((stamp, parts[2]))
    for seq in starts.values():
        seq.sort(key=lambda x: x[0])
    for seq in actions.values():
        seq.sort(key=lambda x: x[0])

    now = _now()
    for j in jobs:
        j.update(initial_seconds=None, recheck_seconds=None, wait_seconds=None,
                 elapsed_seconds=None, timing_source="unavailable", timing_running=False,
                 timing_note="", minutes=None)
        first = None
        records = spans.get(str(j.get("id")), [])
        if records:
            intervals = []
            invalid = set()
            for kind, raw_start, raw_end in records:
                if kind not in ("initial", "recheck", "wait"):
                    invalid.add("unknown")
                    continue
                start = _timestamp(raw_start)
                end = _timestamp(raw_end) if raw_end is not None else now
                if not start or not end or end < start:
                    invalid.add(kind)
                    continue
                intervals.append((kind, start, end, raw_end is None))
            j["timing_source"] = "spans_partial" if invalid else "spans"
            j["timing_running"] = any(x[3] for x in intervals)
            if intervals:
                for kind in ("initial", "recheck", "wait"):
                    if kind not in invalid and (kind != "initial" or any(k == kind for k, *_ in intervals)):
                        j[kind + "_seconds"] = round(sum(_seconds(a, b) for k, a, b, _ in intervals if k == kind), 3)
                first = min(x[1] for x in intervals)
                j["elapsed_seconds"] = _seconds(first, max(x[2] for x in intervals))
            if invalid:
                j["timing_note"] = "部分计时记录无效，时长可能不完整"
            elif j["timing_running"]:
                j["timing_note"] = "未结束的分段计至当前时间"
            elif j["initial_seconds"] is None:
                j["timing_note"] = "缺少首次处理分段"
        else:
            brand, domain = j.get("brand"), j.get("domain")
            seq = starts.get(brand, [])
            start = next((at for at, d in seq if d == domain), None)
            if start is not None:
                first = start
                same = [(at, state) for at, state in actions.get((brand, domain), []) if at >= start]
                conclusion = next((at for at, state in same if _conclusion(state)), None)
                next_start = next((at for at, d in seq if at > start and d != domain), None)
                if conclusion is not None and (next_start is None or conclusion <= next_start):
                    j["initial_seconds"] = _seconds(start, conclusion)
                    j["timing_source"] = "events_first_conclusion"
                    j["timing_note"] = "根据接办至首个明确结论估算，补查和等待时长未知"
                elif next_start is not None:
                    j["initial_seconds"] = _seconds(start, next_start)
                    j["timing_source"] = "events_next_start"
                    j["timing_note"] = "根据同品牌接办下一站估算，补查和等待时长未知"
                else:
                    j["timing_note"] = "缺少结束记录，无法估算首次处理时长"
                endpoints = ([same[-1][0]] if same else []) + ([next_start] if next_start is not None else [])
                # 下一站作为估计终点时，跨度至少覆盖这段估计时间。
                if same:
                    j["elapsed_seconds"] = _seconds(start, max(same[-1][0], next_start or start)
                                                    if j["timing_source"] == "events_next_start" else same[-1][0])
                elif endpoints and j["timing_source"] == "events_next_start":
                    j["elapsed_seconds"] = _seconds(start, next_start)
        stage_times(j, first)
        if j["initial_seconds"] is not None:
            j["minutes"] = round(j["initial_seconds"] / 60, 1)
    return jobs


def stage_times(j, first=None):
    """将常规执行、补查等待、桌面收尾与首尾跨度分开。"""
    e = j.get('stage_evidence') or {}
    visual = j.get('visual') or {}
    j.update(ordinary_work_seconds=None, closing_work_seconds=None, closing_span_seconds=None,
             closing_partial_seconds=None)
    if j.get('timing_source') == 'spans' and j.get('initial_seconds') is not None:
        j['ordinary_work_seconds'] = round(j['initial_seconds'] + (j.get('recheck_seconds') or 0), 3)
    start, end = _timestamp(e.get('closing_start')), _timestamp(e.get('closing_end'))
    if start and end and end >= start:
        j['closing_span_seconds'] = _seconds(start, end)
    raw = _number(e.get('closing_seconds', visual.get('closing_seconds')))
    if e.get('partial_timing'):
        j['closing_partial_seconds'] = raw
    else:
        j['closing_work_seconds'] = raw
    # dispatch 结束第一阶段时已经关掉常规分段。不能把其结束时间当作整个任务结束。
    if start or raw is not None or j.get('closing_state')=='running':
        if j.get('closing_state')=='running' and not end:
            end = _now()
            j['timing_running'] = True
        j['elapsed_seconds'] = _seconds(first, end) if first and end and first <= end and (not start or first<=start<=end) else None
