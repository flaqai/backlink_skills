"""Append reusable public form observations to the local shared site notes."""

from datetime import date
from pathlib import Path
import re

from batch_record import record_lock, replace_text


KINDS = {"入口", "字段", "图片", "免费档", "核验入口"}
HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9-]+")
PRIVATE = re.compile(
    r"https?://|[@?=&\n\r|<>]|(?:\+?\d[\d ()-]{7,}\d)|"
    r"密码|口令|凭据|令牌|会话|账号|账户|邮箱地址|收件人|手机号|回执编号|投稿编号|实际目标|cookie|token|password|"
    r"\b[A-Za-z0-9_-]{32,}\b", re.I
)
HEADING = "## 后续实测记录"


def append_site_experience(path: Path, host: str, kind: str, note: str, *,
                           observed_on: date, verified_public: bool) -> bool:
    """Save only confirmed public UI behaviour. Return False for exact duplicates."""
    host = host.strip().lower().removeprefix("www.")
    note = note.strip()
    if not verified_public or kind not in KINDS or not HOST.fullmatch(host):
        raise ValueError("只保存已核实的公开站点操作经验")
    if not note or len(note) > 180 or PRIVATE.search(note):
        raise ValueError("经验仅保留简短公开步骤或规格")
    if not isinstance(observed_on, date):
        raise ValueError("经验须附观察日期")
    prefix = f"- {host} | {kind} | "
    content = f"{prefix}{note} | "
    with record_lock(Path(path)) as path:
        source = path.read_text(encoding="utf-8")
        if any(line.startswith(content) for line in source.splitlines()):
            return False
        if HEADING not in source.splitlines():
            source = source.rstrip() + f"\n\n{HEADING}\n"
        start = re.search(r"(?m)^## 后续实测记录$", source).end()
        boundary = re.search(r"(?m)^#{1,2} ", source[start:])
        end = start + boundary.start() if boundary else len(source)
        note_line = f"{content}{observed_on.isoformat()}"
        tail = source[end:]
        replace_text(path, source[:end].rstrip() + f"\n{note_line}\n" + ("\n" + tail if tail else ""))
    return True
