"""Read brand cards and merge prior directories for a NEW run. No browser access."""
from __future__ import annotations

import csv
import re
import zipfile
from pathlib import Path
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from runtime import read_json
from modules.recon import root_domain

class PreparationError(ValueError):
    """Only safe field names, never card values or paths."""


def _lines(path):
    if path.suffix.lower() == ".md":
        return path.read_text(encoding="utf-8-sig").splitlines()
    if path.suffix.lower() != ".docx":
        raise PreparationError("启动卡仅支持 DOCX 或 Markdown")
    with zipfile.ZipFile(path) as archive:
        if archive.getinfo("word/document.xml").file_size > 8_000_000:
            raise PreparationError("启动卡正文过大")
        body = ET.fromstring(archive.read("word/document.xml")).find("{*}body")

    def paragraph(p):
        return "".join("\t" if e.tag.endswith("}tab") else e.text or ""
                       for e in p.iter() if e.tag.endswith(("}t", "}tab")))

    lines = []
    for block in body:
        if block.tag.endswith("}p"):
            lines.append(paragraph(block))
        elif block.tag.endswith("}tbl"):
            for row in block.findall("{*}tr"):
                cells = [" ".join(map(paragraph, c.iterfind(".//{*}p"))).strip()
                         for c in row.findall("{*}tc")]
                lines.extend("\t".join(cells[i:i+2]) for i in range(0, len(cells)-1, 2))
    return lines


def read_card(path):
    fields = {}
    for line in _lines(path):
        line = line.strip().removeprefix("- ")
        if line.startswith("|") and line.endswith("|"):
            line = line[1:-1].strip()
        pair = re.split(r"\s*(?:\t|\||：|:(?!//))\s*", line, maxsplit=1)
        if len(pair) != 2:
            continue
        key = pair[0].strip("* `")
        value = pair[1].strip()
        if path.suffix.lower() == ".md" and value.startswith("`") and value.endswith("`"):
            value = value[1:-1]
        if not value or value.startswith(("待补", "待核实", "未提供", "不详", "暂无", "未知")):
            continue
        link = re.fullmatch(r"\[[^\]]*\]\((https?://[^\s]+|mailto:[^\s]+)\)", value)
        if link:
            value = link[1].removeprefix("mailto:")
        if key not in MAIL and key not in PUBLIC and key not in FACTS and key not in {
                "官网首页","官网","登录方式","联系电话","隐私政策","服务条款","开发文档","定价",
                "X","Facebook","YouTube","LinkedIn","GitHub","产品子页","候选子页","首页定位",
                "子页功能","子页特点","候选子页用途","分类与标签","品牌标志","品牌素材","资料目录","产品页截图"
        } and not re.fullmatch(r"(?:密码选项|登录密码)\d+",key):
            continue
        if key in fields and fields[key] != value:
            raise PreparationError("启动卡同一字段存在冲突，请核对原卡")
        fields[key] = value
    return fields


def host(url):
    u = urlsplit(url)
    return (u.hostname or "").removeprefix("www.")


def page(url):
    return url.split("#")[0].rstrip("/")


def _set(row, key, value):
    if value and not row.get(key):
        row[key] = value


MAIL = {"登录身份":"login_email", "登录邮箱":"login_email", "必填商务邮箱":"business_email",
        "商务邮箱":"business_email", "公开联系邮箱":"public_contact_email", "一般联系邮箱":"general_contact_email",
        "飞书公共邮箱":"feishu_inbox_email", "飞书发件身份":"feishu_sender_email", "Gmail 发件身份":"gmail_sender_email"}
PUBLIC = {"联系人":"contact_name", "职务":"contact_role", "服务地区":"company_region",
          "公司主体":"company_name", "公司地址":"company_address", "注册地址":"company_address",
          "官网所列地址":"company_address"}
FACTS = {"团队人数":"team_size", "客户量":"customers", "技术栈":"tech_stack",
         "公司成立日":"founded", "产品上线日":"launched"}


def _brand(name, row, src, target, assets):
    path = Path(src["card"]).expanduser()
    if not path.is_file() or path.is_symlink():
        raise PreparationError("未找到指定的本机启动卡或文件为符号链接")
    f = read_card(path)
    public = row["public"]
    home = public["home_url"]
    if not host(home) or host(f.get("官网首页", f.get("官网", ""))) != host(home):
        raise PreparationError("启动卡与本批品牌官网不符")
    secrets = row.setdefault("secrets", {})
    for key, field in MAIL.items():
        addresses = re.findall(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[A-Za-z]{2,}", f.get(key, ""))
        if len({a.casefold() for a in addresses}) > 1:
            raise PreparationError("启动卡同一用途列出多个邮箱，请核对身份")
        if addresses:
            value = addresses[0]
            if secrets.get(field) and secrets[field].casefold() != value.casefold():
                raise PreparationError("登录或联系邮箱与启动卡冲突，请核对身份")
            _set(secrets, field, value)
    phone = f.get("联系电话", "")
    if re.fullmatch(r"[+()\d .-]{7,28}", phone):
        _set(secrets, "phone", phone)
    choices = [v for k,v in sorted(f.items()) if re.fullmatch(r"(?:密码选项|登录密码)\d+", k)
               and re.fullmatch(r"[!-~]{6,128}", v)]
    _set(secrets, "password_options", choices)
    if choices:
        _set(secrets, "register_password", choices[0])
    for key, field in PUBLIC.items():
        _set(public, field, f.get(key))
    for key, field in FACTS.items():
        _set(public.setdefault("company_facts", {}), field, f.get(key))
    for key, field in (("隐私政策","privacy_url"),("服务条款","terms_url"),("开发文档","docs_url"),("定价","pricing_url")):
        url = f.get(key, "")
        if re.fullmatch(r"https://[^\s]+",url) and host(url)==host(home):
            _set(public, field, url)
    for key in ("X","Facebook","YouTube","LinkedIn","GitHub"):
        url = f.get(key,"")
        if re.fullmatch(r"https://[^\s]+",url):
            _set(public.setdefault("social", {}), key.lower(), url)
    if "Google" in f.get("登录方式",""):
        _set(public, "login_methods", ["google"])
    card_target = f.get("产品子页") or f.get("候选子页") or home
    matched = page(target) == page(card_target)
    descriptions = src.get("descriptions", {})
    _set(public, "short_description", next((v for u,v in descriptions.items() if page(u)==page(target)),None))
    if page(target) == page(home):
        _set(public, "short_description", f.get("首页定位"))
    elif matched:
        _set(public, "short_description", f.get("子页功能") or f.get("子页特点") or f.get("候选子页用途"))
    if matched and f.get("分类与标签"):
        _set(public,"categories",re.split(r"[、,，]", f["分类与标签"].split("。")[0]))
    folder = Path(src.get("workspace", path.parent)).expanduser().resolve()
    if "workspace" in src and f.get("资料目录") and folder.name not in f["资料目录"]:
        raise PreparationError("品牌工作区与启动卡不符")
    def asset(key, file, *, from_card=False):
        if file and not assets.get(key):
            item = Path(file).expanduser()
            if from_card and item.is_absolute():
                return
            if not item.is_absolute():
                item = folder/item
                if not item.resolve().is_relative_to(folder):
                    raise PreparationError("素材路径超出品牌工作区")
            assets[key] = str(item)
    asset("logo", src.get("logo"))
    if "logo" not in assets and "workspace" in src:
        for raw in (f.get("品牌标志",""), f.get("品牌素材","")):
            match = re.search(r"(?:^|\s)([\w./-]+\.(?:png|webp|jpe?g))\b",raw,re.I)
            if match and re.search("logo|icon", match[1], re.I):
                asset("logo",match[1],from_card=True)
    shots = src.get("screenshots", {})
    asset("screenshot", next((v for u,v in shots.items() if page(u)==page(target)),None))
    if matched and "workspace" in src:
        hit = re.match(r"([\w./-]+\.(?:png|webp|jpe?g))\b",f.get("产品页截图",""),re.I)
        if hit:
            asset("screenshot",hit[1],from_card=True)
    return {"card_loaded": True, "card_target_matches":matched, "logo_mapped":bool(assets.get("logo")),
            "target_screenshot_mapped":bool(assets.get("screenshot"))}


def prepare(config):
    """Input is a fresh configuration dict, never a running job snapshot."""
    if type(config.get("capture_missing",False)) is not bool:
        raise PreparationError("capture_missing 应为布尔值")
    sources = config.pop("brand_sources", {})
    rows = config.get("cnb", {}).get("brands", {})
    if not isinstance(sources,dict) or not set(sources)<=set(rows):
        raise PreparationError("启动卡映射不属于本批品牌")
    report = {}
    for name, src in sources.items():
        if not rows[name].get("enabled", True):
            continue
        p = rows[name]["public"]
        target = config.get("target_urls",{}).get(name) or (p.get("target_pages") or [p["home_url"]])[0]
        try:
            report[name] = _brand(name,rows[name],src,target,config.setdefault("asset_files",{}).setdefault(name,{}))
        except PreparationError as exc:
            raise PreparationError(f"{name}：{exc}") from None
        except Exception:
            raise PreparationError(f"{name} 启动卡或素材映射无法解析") from None
    config["card_check"] = report
    return config


def merge_history(config, histories, excluded):
    """Only import brand + domain, never import a success or prior authorization."""
    extra = config.get("history_sources", [])
    keys = {k.casefold():k for k in histories}
    before = {k:len(v) for k,v in histories.items()}
    for source in extra:
        path = Path(source["file"]).expanduser()
        aliases = source.get("aliases", {})
        with path.open(encoding="utf-8-sig",newline="") as stream:
            rows = csv.DictReader(stream)
            cols = set(rows.fieldnames or [])
            domain_key = next((k for k in ("domain","域名","目录","站点","entry_url","url") if k in cols),None)
            brand_key = next((k for k in ("brand","品牌","执行组","组别","组合") if k in cols),None)
            if not domain_key or not (brand_key or source.get("brand")):
                raise PreparationError("历史补充表缺少域名或品牌列")
            for row in rows:
                raw = row.get(brand_key) if brand_key else source["brand"]
                name = keys.get(aliases.get(raw, raw or "").strip().casefold())
                if not name and (not raw or source.get("brand") or raw in aliases):
                    raise PreparationError("历史补充表未匹配到本批品牌，请核对品牌列和别名")
                value = (row.get(domain_key) or "").strip()
                domain = host(value if "://" in value else "https://"+value)
                if not domain or "." not in domain or any(c.isspace() for c in domain):
                    raise PreparationError("历史补充表域名无效")
                if config.get("new_only"):
                    excluded.add(root_domain(domain))
                if name:
                    histories[name].add(domain)
    for path in config.get("past_runs", []):
        local = Path(path).expanduser()/"data/local"
        if not (local/"current.json").is_file():
            raise PreparationError("指定的历史运行目录无效")
        for name in histories:
            src = local/f"origins-{name}.json"
            if src.is_file():
                domains = {host(u) for u in read_json(src)}
                if any(not d or "." not in d for d in domains):
                    raise PreparationError("旧批目录记录不完整")
                histories[name].update(domains)
    if config.get("history_dir"):
        folder = Path(config["history_dir"]).expanduser()
        if not folder.is_absolute() or folder.is_symlink() or (folder.exists() and not folder.is_dir()):
            raise PreparationError("历史目录需要可用的本机绝对路径")
        if config.get("new_only"):
            for path in folder.glob("discovered-*.json"):
                excluded.update(root_domain(d) for d in read_json(path))
        for path in folder.glob("seen-*.json"):
            index = read_json(path)
            for name in histories:
                key = host(config["cnb"]["brands"][name]["public"]["home_url"])
                histories[name].update(index.get(key, []))
            if config.get("new_only"):
                excluded.update(root_domain(d) for domains in index.values() for d in domains)
    config["history_added"] = {b:len(v)-before[b] for b,v in histories.items()}


def remember_history(config, run, sites):
    """Private per-run domain index. No URLs, account data, or status claims."""
    if not config.get("history_dir") or config.get("simulation"):
        return
    from hashlib import sha256
    from runtime import write_json
    folder = Path(config["history_dir"]).expanduser()
    folder.mkdir(parents=True, mode=0o700, exist_ok=True)
    name = sha256(str(run.path).encode()).hexdigest()[:24]
    write_json(folder/f"seen-{name}.json", {
        host(config["cnb"]["brands"][brand]["public"]["home_url"]): sorted({host(u) for u in urls})
        for brand, urls in sites.items()
    })
