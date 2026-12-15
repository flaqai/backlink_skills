"""Serialize changes to a batch record and save them before leaving the lock."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile

from audit_submission_record import parse_record


@contextmanager
def record_lock(path: Path):
    path = path.resolve()
    with path.with_name(f".{path.name}.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield path


def find_site(path: Path, queue_id: str):
    text = path.read_text(encoding="utf-8")
    _, sites = parse_record(text)
    matches = [site for site in sites if site["fields"].get("Queue ID") == queue_id]
    if len(matches) != 1:
        raise ValueError("队列编号必须对应唯一站点")
    return text, matches[0]


def save_site(path: Path, text: str, site: dict, changes: dict[str, str | None],
              log: str = "") -> None:
    """Replace fields owned by this operation. Caller holds record_lock."""
    body = site["body"]
    split = re.search(r"(?m)^(?:### |<!--)", body)
    top, tail = (body[:split.start()], body[split.start():]) if split else (body, "")
    for key, value in changes.items():
        if value is not None and ("\n" in value or "\r" in value):
            raise ValueError("站点记录字段须为单行")
        pattern = re.compile(rf"(?m)^- {re.escape(key)}:[^\n]*(?:\n|$)")
        old = list(pattern.finditer(top))
        if len(old) > 1:
            raise ValueError(f"站点字段重复：{key}")
        if old:
            top = pattern.sub(lambda _: f"- {key}: {value}\n" if value is not None else "", top)
        elif value is not None:
            top = top.rstrip() + f"\n- {key}: {value}\n"
    if log:
        heading = re.search(r"(?m)^### Attempt log[ \t]*$", tail)
        if heading:
            tail = tail[:heading.end()] + f"\n\n- {log}" + tail[heading.end():]
        else:
            tail = f"### Attempt log\n\n- {log}\n\n" + tail
    new_body = top.rstrip() + "\n\n" + tail
    replace_text(path, text[:site["body_start"]] + new_body + text[site["body_end"]:])


def replace_text(path: Path, text: str) -> None:
    """Write on the same filesystem, preserve mode, then atomically replace."""
    mode = stat.S_IMODE(path.stat().st_mode)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), mode)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
