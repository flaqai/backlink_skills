#!/usr/bin/env python3
"""离线整理历史 Semrush 原始表。新批默认停用，原表只读，所有派生数据写入 data/sources*。
用法 python3 sources.py [--limit N]。默认输出全部排序候选。
"""
import argparse
import collections
import csv
import fcntl
import functools
import hashlib
import itertools
import json
import math
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import budget

BASE = Path(__file__).resolve().parent
DATA = budget.DATA
DESKTOP = Path.home() / "Desktop/外链扩量工作区-2026-09-23"
PSL = DATA / "sources_psl.dat"
if not PSL.is_file():
    PSL = BASE / "data/sources_psl.dat"
DB = DATA / "sources.sqlite3"
VERSION = 1


def guard():
    # 监测偶尔返回空值时短等重试。停止线和手动停止立即生效。
    for attempt in range(4):
        if any((p / n).exists() for p in (BASE, DATA) for n in ("STOP", "PAUSE")):
            raise SystemExit("发现停止或暂停标记，保留已完成的导入")
        msg = budget.halt()
        if not msg:
            return
        if "已到" in msg or "已停止" in msg or "已暂停" in msg:
            raise SystemExit(msg)
        if attempt < 3:
            time.sleep(3)
    raise SystemExit(msg)


def encoded_host(value):
    raw = str(value or "").strip().lower()
    if not raw or any(c.isspace() for c in raw):
        return ""
    try:
        host = urlsplit(raw if "://" in raw else "//" + raw).hostname or ""
        host = host.rstrip(".").encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError):
        return ""
    if len(host) > 253:
        return ""
    labels = host.split(".")
    if len(labels) < 2 or labels[-1].isdigit():
        return ""
    if any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", x) for x in labels):
        return ""
    return host


def load_psl():
    exact, wildcard, exception = set(), set(), set()
    if not PSL.is_file():
        raise RuntimeError("缺少 sources_psl.dat，无法可靠合并私有后缀")
    for raw in PSL.read_text(encoding="utf-8").splitlines():
        s = raw.strip()
        if not s or s.startswith("//"):
            continue
        if s.startswith("*."):
            target, s = wildcard, s[2:]
        elif s.startswith("!"):
            target, s = exception, s[1:]
        else:
            target = exact
        try:
            target.add(s.encode("idna").decode("ascii").lower())
        except UnicodeError:
            raise RuntimeError("公共后缀表含无法解析的规则")
    if "github.io" not in exact or "co.uk" not in exact:
        raise RuntimeError("公共后缀表缺少私有或多级后缀")
    return exact, wildcard, exception


EXACT, WILD, EXCEPT = load_psl()


@functools.lru_cache(maxsize=500000)
def root(value):
    host = encoded_host(value)
    if not host:
        return ""
    labels = host.split(".")
    n, suffix_len = len(labels), 1
    for i in range(n):
        suffix = ".".join(labels[i:])
        if suffix in EXCEPT:
            suffix_len = n - i - 1
            break
        if suffix in EXACT:
            suffix_len = max(suffix_len, n - i)
        if i > 0 and suffix in WILD:
            suffix_len = max(suffix_len, n - i + 1)
    return ".".join(labels[-suffix_len-1:]) if n > suffix_len else ""


def as_int(value):
    try:
        v = float(value)
        return int(v) if math.isfinite(v) else 0
    except (ValueError, TypeError, OverflowError):
        return 0


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
            if f.tell() % (8 * 1024 * 1024) == 0:
                guard()
    return h.hexdigest()


def source_files():
    base = DESKTOP / "01-源表材料"
    raw_dirs = sorted((base / "02-Semrush浏览器导出").glob("Semrush反向链接差异原始数据-*份"))
    if len(raw_dirs) != 1:
        raise RuntimeError("无法唯一定位 Semrush 原始 CSV 目录")
    raw = sorted(raw_dirs[0].glob("*.csv"))
    matrix = sorted((base / "01-Semrush反向链接矩阵").glob("*.csv"))
    if len(raw) < 66 or len(matrix) < 6:
        raise RuntimeError(f"原始文件不足，反向链接差异 {len(raw)} 份，矩阵 {len(matrix)} 份")
    return [(p.resolve(), "gap") for p in raw] + [(p.resolve(), "matrix") for p in matrix]


def history():
    # 原始值和位置一起记录。已交付候选也作为去重范围，不推断已实际提交。
    from openpyxl import load_workbook
    base = DESKTOP / "01-源表材料"
    batch = DESKTOP / "02-扩量表交付物/02-扩量源清单/批量提交"
    work = [base / "05-历史去重/去重用外链表格.xlsx"]
    work.extend(sorted(p for p in batch.rglob("*.xlsx") if not p.name.startswith((".", "~"))))
    work.append(DESKTOP / "02-扩量表交付物/博客自主发文/免费长文发布平台-新增核验清单-2026-12-14.xlsx")
    pool = base / "03-批量线候选池/免费新增400条-2026-12-14"
    desktop=Path.home()/"Desktop"
    work.extend(p for p in (desktop/"去重用外链表格.xlsx",desktop/"12-14两站外链提交表格.xlsx",desktop/"免费外链提交-新增核验清单-2026-12-14.xlsx") if p.is_file())
    entries = collections.defaultdict(list)
    meta = []

    def add(value, path, sheet, row, kind):
        if not isinstance(value, str):
            return
        d = root(value)
        if d:
            entries[d].append({"path": str(path), "sheet": sheet, "row": row,
                               "kind": kind, "value": value})

    for p in work:
        guard()
        if not p.is_file():
            raise RuntimeError(f"历史工作簿不存在 {p}")
        wb = load_workbook(p, read_only=True, data_only=True)
        sheet_count = 0
        for ws in wb.worksheets:
            # 部分导出工作簿缺少 dimension，需重置后流式读。
            ws.reset_dimensions()
            simple = p.name=="12-14两站外链提交表格.xlsx" and ws.title=="Sheet1"
            header = 0 if simple else None
            cols = [0] if simple else []
            if simple:sheet_count += 1
            for i, row in enumerate(ws.values, 1):
                if i % 1000 == 0:
                    guard()
                if header is None:
                    cols = [j for j, v in enumerate(row)
                            if str(v or "").strip().lower() in
                            ("域名", "domain", "root_domain", "目标外链/外链网站", "url", "网址", "发布入口")]
                    if cols:
                        header = i
                        sheet_count += 1
                    continue
                for j in cols:
                    if j < len(row):
                        add(row[j], p, ws.title, i, "历史表或交付表")
            # 选项表等没有目标列的工作表可以忽略。
        wb.close()
        meta.append({"path": str(p), "sheets_with_domains": sheet_count})
    for name in ("history.json", "ready.json"):
        p = pool / name
        guard()
        data = json.loads(p.read_text(encoding="utf-8"))
        if name == "history.json":
            for key in ("roots", "urls"):
                for i, v in enumerate(data.get(key, []), 1):
                    add(v, p, key, i, "400项目历史基线")
        else:
            for i, item in enumerate(data, 1):
                for k in ("domain", "url"):
                    add(item.get(k), p, k, i, "400项目交付候选")
        meta.append({"path": str(p)})
    budget.atomic(DATA/"sources_history.json",{"urls":sorted({v["value"].strip() for vs in entries.values() for v in vs if v["value"].startswith(("https://","http://"))})})
    return entries, meta


def open_db():
    conn = sqlite3.connect(str(DB))
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS files(
      id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
      kind TEXT NOT NULL, target TEXT NOT NULL, sha256 TEXT NOT NULL,
      raw_rows INTEGER NOT NULL DEFAULT 0, invalid INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS records(
      file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
      line INTEGER NOT NULL, root TEXT NOT NULL, raw TEXT NOT NULL,
      score INTEGER NOT NULL, competitors TEXT NOT NULL, matches INTEGER NOT NULL,
      PRIMARY KEY(file_id,line)
    ) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS records_root ON records(root);
    """)
    return conn


def import_file(conn, path, kind):
    guard()
    sha = digest(path)
    prior = conn.execute("SELECT id,sha256,raw_rows,invalid,target FROM files WHERE path=?", (str(path),)).fetchone()
    if prior and prior[1] == sha:
        return {"path": str(path), "name": path.name, "kind": kind, "sha256": sha,
                "raw_rows": prior[2], "invalid": prior[3], "target": prior[4], "cached": True}
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        header = next(reader, [])
        if len(header) < 4 or header[0].strip().lower() != "domain" or header[1].strip().lower() != "domain ascore":
            raise RuntimeError(f"CSV 表头不符合预期 {path}")
        target = header[2].strip().lower()
        competitors = [(i, h.strip().lower()) for i, h in enumerate(header[3:], 3)
                       if h.strip().lower() not in ("", "matches")]
        match_i = next((i for i, h in enumerate(header) if h.strip().lower() == "matches"), None)
        count = bad = 0
        pending = []
        with conn:
            if prior:
                conn.execute("DELETE FROM files WHERE id=?", (prior[0],))
            cur = conn.execute("INSERT INTO files(path,name,kind,target,sha256) VALUES(?,?,?,?,?)",
                               (str(path), path.name, kind, target, sha))
            file_id = cur.lastrowid
            for line, row in enumerate(reader, 2):
                count += 1
                raw = row[0] if row else ""
                d = root(raw)
                if not d:
                    bad += 1
                score = as_int(row[1]) if len(row) > 1 else 0
                comp = {name: as_int(row[i]) for i, name in competitors
                        if i < len(row) and as_int(row[i]) > 0}
                matches = as_int(row[match_i]) if match_i is not None and match_i < len(row) else len(comp)
                pending.append((file_id, line, d, raw, score,
                                json.dumps(comp, ensure_ascii=False, separators=(",", ":")), matches))
                if len(pending) >= 5000:
                    guard()
                    conn.executemany("INSERT INTO records VALUES(?,?,?,?,?,?,?)", pending)
                    pending.clear()
            if pending:
                guard()
                conn.executemany("INSERT INTO records VALUES(?,?,?,?,?,?,?)", pending)
            conn.execute("UPDATE files SET raw_rows=?,invalid=? WHERE id=?", (count, bad, file_id))
    return {"path": str(path), "name": path.name, "kind": kind, "target": target,
            "sha256": sha, "raw_rows": count, "invalid": bad, "cached": False}


STRONG = re.compile(r"director(?:y|ies)|catalog(?:ue)?|(?:tool|tools)(?:hub|hunt|list|find|house|zone|world|verse|market|review|guide|index|base|pedia|stack)|(?:find|top|best|free|all|my)ai?tools?|aitools?|(?:ai|tool|startup|product)(?:rank|launch|list|index)", re.I)
DIRECTORY = re.compile(r"director(?:y|ies)|catalog(?:ue)?|(?:tool|tools)(?:list|index|pedia)|(?:submit|listing)", re.I)
THEME = re.compile(r"(?:^|[.-])ai(?:[.-]|$)|ai(?:tool|director|catalog|launch|list|hub|index)|tool|startup|saas|software|product|developer|(?:^|[.-])dev(?:[.-]|$)|tech", re.I)
BROAD = re.compile(r"tool|startup|saas|software|product|launch|resource|catalog|listing|list|index|stack|hub|market|discover|review|platform|alternative|devtools|app", re.I)
SPAM = re.compile(r"casino|sportsbook|betting|porn|xxx|adultvideo|malware|phishing|paydayloan", re.I)
GENERIC = {"google.com", "youtube.com", "facebook.com", "instagram.com", "linkedin.com",
           "reddit.com", "github.com", "wikipedia.org", "x.com", "t.co", "bit.ly",
           "tinyurl.com", "medium.com", "amazon.com", "pinterest.com", "quora.com",
           "docs.google.com", "t.me", "goo.gl", "linktr.ee", "typeform.com"}


@functools.lru_cache(maxsize=50000)
def comp_names(s):
    return tuple(json.loads(s))


def classify(d, score, n_comp, n_targets, count, blocked):
    if d in blocked:
        return 0, "排除", blocked[d]
    if d in GENERIC:
        return 0, "排除", "通用平台或短链"
    if SPAM.search(d):
        return 0, "排除", "成人赌博或恶意域名线索"
    if STRONG.search(d):
        signal, base = "目录名称线索", 200
        if DIRECTORY.search(d) and THEME.search(d):
            base += 60
        elif DIRECTORY.search(d):
            base += 30
    elif BROAD.search(d):
        signal, base = "行业名称线索", 100
    else:
        signal, base = "无名称线索", 0
    rank = base + min(max(score, 0), 100) + 3 * min(n_comp, 12) + 2 * min(n_targets, 6) + min(count, 8)
    return rank, signal, ""


def build_profiles(conn, hist):
    files = {i: {"name": n, "target": t} for i, n, t in conn.execute("SELECT id,name,target FROM files")}
    blocked = {d: "历史表或交付表去重" for d in hist}
    for f in files.values():
        d = root(f["target"])
        if d:
            blocked.setdefault(d, "自有站或来源目标域")
    for (cs,) in conn.execute("SELECT DISTINCT competitors FROM records"):
        for name in comp_names(cs):
            d = root(name)
            if d:
                blocked.setdefault(d, "来源竞品域")
    conn.executescript("""
      DROP TABLE IF EXISTS profiles;
      CREATE TABLE profiles(
        root TEXT PRIMARY KEY, file_id INTEGER NOT NULL, line INTEGER NOT NULL,
        score INTEGER NOT NULL, competitors TEXT NOT NULL, targets TEXT NOT NULL,
        source_count INTEGER NOT NULL, rank_score INTEGER NOT NULL,
        signal TEXT NOT NULL, reason TEXT NOT NULL
      ) WITHOUT ROWID;
    """)
    query = """SELECT root,file_id,line,score,competitors,matches FROM records
               WHERE root<>'' ORDER BY root"""
    cursor = conn.execute(query)
    pending = []
    stats = collections.Counter()
    n = 0
    with conn:
        for d, group in itertools.groupby(cursor, key=lambda row: row[0]):
            comps, targets, source_ids = set(), set(), set()
            best = None
            count = 0
            for _, fid, line, score, raw_comp, matches in group:
                count += 1
                source_ids.add(fid)
                comps.update(comp_names(raw_comp))
                targets.add(files[fid]["target"])
                key = (score, matches, -fid, -line)
                if best is None or key > best[0]:
                    best = (key, fid, line, score)
            rank, signal, reason = classify(d, best[3], len(comps), len(targets), len(source_ids), blocked)
            stats["roots"] += 1
            if reason:
                stats["excluded"] += 1
                stats["exclude:" + reason] += 1
            else:
                stats["remaining"] += 1
                stats["signal:" + signal] += 1
            pending.append((d, best[1], best[2], best[3], json.dumps(sorted(comps), ensure_ascii=False),
                            json.dumps(sorted(targets), ensure_ascii=False), len(source_ids), rank, signal, reason))
            n += 1
            if len(pending) >= 5000:
                guard()
                conn.executemany("INSERT INTO profiles VALUES(?,?,?,?,?,?,?,?,?,?)", pending)
                pending.clear()
            if n % 50000 == 0:
                print(f"已归并 {n} 个根域", flush=True)
        if pending:
            guard()
            conn.executemany("INSERT INTO profiles VALUES(?,?,?,?,?,?,?,?,?,?)", pending)
    conn.execute("CREATE INDEX IF NOT EXISTS profiles_rank ON profiles(reason,rank_score DESC,root)")
    conn.commit()
    return files, stats


def write_outputs(conn, files, stats, file_info, hist, history_files, limit):
    guard()
    ranked = DATA / "sources_ranked.json"
    tmp = ranked.with_suffix(".json.tmp")
    count = 0
    query = """SELECT root,file_id,line,score,competitors,targets,source_count,rank_score,signal
               FROM profiles WHERE reason='' ORDER BY rank_score DESC,root"""
    if limit:
        query += f" LIMIT {int(limit)}"
    with tmp.open("w", encoding="utf-8") as out:
        out.write("[")
        for d, fid, line, score, comps, targets, n, rank, signal in conn.execute(query):
            if count and count % 5000 == 0:
                guard()
            obj = {"domain": d, "source": files[fid]["name"], "row": line, "score": score,
                   "competitors": json.loads(comps), "targets": json.loads(targets),
                   "source_count": n, "rank_score": rank, "signal": signal}
            out.write(("," if count else "") + json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
            count += 1
        out.write("]\n")
    guard()
    tmp.replace(ranked)
    ex_tmp = DATA / "sources_excluded.jsonl.tmp"
    with ex_tmp.open("w", encoding="utf-8") as out:
        for d, reason in conn.execute("SELECT root,reason FROM profiles WHERE reason<>'' ORDER BY root"):
            obj = {"domain": d, "reason": reason}
            if d in hist:
                obj["history"] = hist[d]
            out.write(json.dumps(obj, ensure_ascii=False) + "\n")
    ex_tmp.replace(DATA / "sources_excluded.jsonl")
    total_rows = sum(f["raw_rows"] for f in file_info)
    summary = {
        "version": VERSION, "raw_rows": total_rows, "roots": stats["roots"],
        "excluded": stats["excluded"], "remaining": stats["remaining"], "files": file_info,
        "statistics": {"files": len(file_info),
                       "gap_files": sum(f["kind"] == "gap" for f in file_info),
                       "matrix_files": sum(f["kind"] == "matrix" for f in file_info),
                       "invalid_rows": sum(f["invalid"] for f in file_info),
                       "history_roots": len(hist), "history_files": history_files,
                       "ranked": count, "counts": dict(stats),
                       "psl_sha256": digest(PSL),
                       "psl_source": "tldextract 本机快照，2025-04-07，含私有后缀"},
        "notes": ["roots 是有效域名按含私有后缀 PSL 合并后的唯一根域。",
                  "excluded 为历史、来源目标或竞品、通用站和明显噪声。历史交付不代表已提交。",
                  "排序仅代表名称和来源线索，未核验入口、免费档或公开发布。",
                  "sources.sqlite3 records 保存原始值、原文件编号、行号、分数和各竞品数值。"]
    }
    t = DATA / "sources.json.tmp"
    t.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    guard()
    t.replace(DATA / "sources.json")


def main():
    if os.environ.get("SPD_ENABLE_SEMRUSH") != "1":
        raise SystemExit("Semrush 来源已停用。新批请先用公开网络搜索生成候选，再进入筛选和投递流程。")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=0, help="限制输出候选数，0 表示全部")
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit 不能为负数")
    guard()
    DATA.mkdir(parents=True, exist_ok=True)
    with (DATA / "sources.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("另一个来源导入正在运行")
        paths = source_files()
        hist, history_files = history()
        conn = open_db()
        try:
            infos = []
            for i, (path, kind) in enumerate(paths, 1):
                infos.append(import_file(conn, path, kind))
                if i % 10 == 0 or i == len(paths):
                    print(f"已导入 {i}/{len(paths)} 份", flush=True)
            # 用户移除的原表也要移除旧记录，避免过期来源混入。
            keep = {str(p) for p, _ in paths}
            with conn:
                for (p,) in conn.execute("SELECT path FROM files").fetchall():
                    if p not in keep:
                        conn.execute("DELETE FROM files WHERE path=?", (p,))
            files, stats = build_profiles(conn, hist)
            write_outputs(conn, files, stats, infos, hist, history_files, args.limit)
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            print("完成", json.dumps(dict(stats), ensure_ascii=False), flush=True)
        finally:
            conn.close()


if __name__ == "__main__":
    main()
