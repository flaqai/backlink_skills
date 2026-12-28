"""Offline deterministic Harness Gate (`spd harness`): fail-closed Frozen Core, AST reachability, token budgets, golden replay, metrics, and tickets."""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from .browser import resolve_control_selector
from .config import SecretRedactor, load_env
from .export import _summarize
from .extensions import load_extensions
from .ledger import Ledger, now_iso
from .paths import SPD_ROOT, ensure_local_dirs, resolve_inside, to_rel_posix, validate_safe_id
from .receipt import evaluate_receipt
from .recon import evaluate_screen, inspect_html

FROZEN_CORE_PREFIXES: tuple[str, ...] = (
    "index.py",
    "__main__.py",
    "modules/",
    "native/",
    "AGENTS.md",
    "tests/fixtures/html/manifest.json",
)
PROTECTED_REPO_PREFIXES: tuple[str, ...] = (".agents/skills/spd-skill/",)
ALLOWED_ROOT_PY: frozenset[str] = frozenset({"index.py", "__main__.py"})
AGENTS_MD_MAX_CHARS = 900
SKILL_MD_MAX_CHARS = 1400
REF_MD_MAX_CHARS = 900
COMBINED_DOC_MAX_CHARS = 3000
MAX_MODULE_LINES_WARN = 1000
GOLDEN_MIN_CASES = 6
GOLDEN_MAX_TOTAL_MS = 500.0

_EMAIL_SCAN_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
_EXAMPLE_EMAIL_DOMAINS = frozenset({"example.com", "example.org", "example.net"})
_ABS_HOME_RE = re.compile(r"(?:/Users/[A-Za-z0-9_.-]+|/home/[A-Za-z0-9_.-]+|[A-Za-z]:\\Users\\)")
_DIRTY_NOTE_RE = re.compile(r"(?:目录用|仅供参考|填写说明|待补充|备注[:：])")


def _find_repo_root(base: Path) -> Path | None:
    cur = base.resolve()
    for parent in (cur, *cur.parents):
        if (parent / ".git").exists():
            return parent
    return None


def _extract_module_imports(py_file: Path, known_mods: set[str]) -> set[str]:
    """Extract imported internal `modules.<name>` names using AST (ignores comments/strings)."""
    found: set[str] = set()
    try:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    except SyntaxError:
        return found
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = (node.module or "").lstrip(".")
            if mod.startswith("modules."):
                target = mod.split(".", 1)[1].split(".", 1)[0]
                if target in known_mods:
                    found.add(target)
            elif mod in known_mods:
                found.add(mod)
            elif node.level >= 1 and not mod:
                for alias in node.names:
                    if alias.name in known_mods:
                        found.add(alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if len(parts) >= 2 and parts[0] == "modules" and parts[1] in known_mods:
                    found.add(parts[1])
                elif alias.name in known_mods:
                    found.add(alias.name)
    return found


def check_root_hygiene(base: Path = SPD_ROOT) -> dict[str, Any]:
    """Enforce root .py whitelist and AST import-graph reachability from index.py."""
    root_py = sorted(p.name for p in base.glob("*.py"))
    stray = [name for name in root_py if name not in ALLOWED_ROOT_PY]

    mod_dir = base / "modules"
    mod_files = {p.stem: p for p in mod_dir.glob("*.py") if p.name != "__init__.py"} if mod_dir.is_dir() else {}
    known = set(mod_files)
    reachable: set[str] = set()
    idx_file = base / "index.py"
    if idx_file.is_file():
        queue = list(_extract_module_imports(idx_file, known))
        while queue:
            cur = queue.pop()
            if cur in reachable:
                continue
            reachable.add(cur)
            if cur in mod_files:
                queue.extend(_extract_module_imports(mod_files[cur], known) - reachable)
    orphans = sorted(known - reachable)

    issues: list[str] = []
    if stray:
        issues.append(f"Stray top-level .py files forbidden (place business extensions under extensions/): {stray}")
    if orphans:
        issues.append(f"Unreachable orphan module(s) in modules/: {orphans}")
    return {"ok": not issues, "root_py": root_py, "stray_py": stray, "orphan_modules": orphans, "issues": issues}


def _dispatch_target_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and node.id in ("op", "action", "cmd", "subcmd"):
        return node.id
    if isinstance(node, ast.Attribute) and node.attr in ("op", "action", "cmd", "subcmd") and isinstance(node.value, ast.Name):
        return f"{node.value.id}.{node.attr}"
    return None


def _check_if_chain_duplicates(if_node: ast.If, rel_path: str, issues: list[str]) -> None:
    """Inspect one `if / elif` chain for duplicate literal comparisons on op/action/cmd/subcmd (including args.subcmd)."""
    seen: dict[tuple[str, str], int] = {}
    cur: ast.stmt | None = if_node
    while isinstance(cur, ast.If):
        test = cur.test
        target = _dispatch_target_name(test.left) if isinstance(test, ast.Compare) else None
        if (
            isinstance(test, ast.Compare)
            and target is not None
            and len(test.ops) == 1
            and isinstance(test.ops[0], ast.Eq)
            and len(test.comparators) == 1
            and isinstance(test.comparators[0], ast.Constant)
            and isinstance(test.comparators[0].value, str)
        ):
            key = (target, test.comparators[0].value)
            if key in seen:
                issues.append(f"{rel_path}:{cur.lineno} duplicate branch `{key[0]} == {key[1]!r}` (already at L{seen[key]})")
            else:
                seen[key] = cur.lineno
        if len(cur.orelse) == 1 and isinstance(cur.orelse[0], ast.If):
            cur = cur.orelse[0]
        else:
            break


def _find_duplicate_dispatch_branches(tree: ast.AST, rel_path: str) -> list[str]:
    """Recursively inspect every `if/elif` chain and consecutive sibling `if op/args.subcmd == ...` blocks."""
    issues: list[str] = []
    elif_nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
            elif_nodes.add(id(node.orelse[0]))
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and id(node) not in elif_nodes:
            _check_if_chain_duplicates(node, rel_path, issues)
        body = getattr(node, "body", None)
        if isinstance(body, list):
            seen_ret: dict[tuple[str, str], int] = {}
            for stmt in body:
                target = _dispatch_target_name(stmt.test.left) if (isinstance(stmt, ast.If) and isinstance(stmt.test, ast.Compare)) else None
                if (
                    isinstance(stmt, ast.If)
                    and not stmt.orelse
                    and any(isinstance(s, ast.Return) for s in stmt.body)
                    and target is not None
                    and len(stmt.test.ops) == 1
                    and isinstance(stmt.test.ops[0], ast.Eq)
                    and len(stmt.test.comparators) == 1
                    and isinstance(stmt.test.comparators[0], ast.Constant)
                    and isinstance(stmt.test.comparators[0].value, str)
                ):
                    key = (target, stmt.test.comparators[0].value)
                    if key in seen_ret:
                        issues.append(f"{rel_path}:{stmt.lineno} duplicate return-dispatch `{key[0]} == {key[1]!r}` (already at L{seen_ret[key]})")
                    else:
                        seen_ret[key] = stmt.lineno
    return issues


def _has_symlink_component(path: Path, root: Path) -> bool:
    """Return True if path or any intermediate parent below root is a symlink (checked before resolve/read)."""
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        return True
    cur = root
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def check_ast_hygiene(base: Path = SPD_ROOT) -> dict[str, Any]:
    """AST checks on modules/ & extensions/: duplicate branches, forbidden extension imports, and declarative validity."""
    issues: list[str] = []
    warnings: list[str] = []
    checked = 0
    base_root = base.resolve()
    forbidden_ext_imports = {"sqlite3", "subprocess", "httpx", "urllib", "socket"}
    for folder in ("modules", "extensions"):
        d = base_root / folder
        if d.is_symlink():
            issues.append(f"Symlinked directory prohibited: {folder}/")
            continue
        if not d.is_dir():
            continue
        for py in sorted(d.rglob("*.py")):
            if "__pycache__" in py.parts:
                continue
            if _has_symlink_component(py, base_root):
                issues.append(f"Symlink prohibited inside {folder}/: {py.relative_to(base_root).as_posix()}")
                continue
            checked += 1
            rel = to_rel_posix(py, base=base_root)
            src = py.read_text(encoding="utf-8")
            lines = len(src.splitlines())
            if lines > MAX_MODULE_LINES_WARN:
                warnings.append(f"{rel} has {lines} lines (> {MAX_MODULE_LINES_WARN}).")
            try:
                tree = ast.parse(src, filename=rel)
            except SyntaxError as exc:
                issues.append(f"SyntaxError in {rel}: {exc}")
                continue
            issues.extend(_find_duplicate_dispatch_branches(tree, rel))
            if folder == "extensions":
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for a in node.names:
                            top = a.name.split(".", 1)[0]
                            if top in forbidden_ext_imports:
                                issues.append(f"{rel}:{node.lineno} extensions must not import {top} (use declarative JSON)")
                    if isinstance(node, ast.ImportFrom):
                        top = (node.module or "").split(".", 1)[0]
                        if top in forbidden_ext_imports:
                            issues.append(f"{rel}:{node.lineno} extensions must not import {top} (use declarative JSON)")
                        if any(a.name == "load_env" for a in node.names):
                            issues.append(f"{rel}:{node.lineno} extensions must not import load_env")
                if "env.json" in src or _ABS_HOME_RE.search(src):
                    issues.append(f"{rel} references env.json or hardcoded home path")

    reg = load_extensions(base, strict=False)
    for err in reg.errors:
        issues.append(f"extension validation error: {err}")
    return {"ok": not issues, "files_checked": checked, "extensions_loaded": len(reg.loaded_files), "issues": issues, "warnings": warnings}


def check_frozen_core_guard(
    base: Path = SPD_ROOT,
    *,
    operator_mode: bool = True,
    git_runner: Any = None,
) -> dict[str, Any]:
    """Fail-closed Frozen Core guard (default: operator_mode=True). Uses NUL-separated git status to catch renames & deletions."""
    if not operator_mode:
        return {"ok": True, "mode": "maintainer", "modified_core": [], "issues": []}
    repo_root = _find_repo_root(base)
    if repo_root is None:
        return {"ok": False, "mode": "operator", "modified_core": [], "issues": ["Cannot locate .git repository root; fail-closed in operator mode."]}
    try:
        rel_base = base.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return {"ok": False, "mode": "operator", "modified_core": [], "issues": ["SPD directory is outside git repository; fail-closed in operator mode."]}

    runner = git_runner or subprocess.run
    proc = runner(
        ["git", "-C", str(repo_root), "status", "--porcelain=v1", "-z", "--", rel_base, ".agents/skills/spd-skill"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        return {"ok": False, "mode": "operator", "modified_core": [], "issues": [f"git status failed (rc={proc.returncode}); fail-closed in operator mode."]}

    modified_core: list[str] = []
    prefix = rel_base.rstrip("/") + "/"
    tokens = proc.stdout.split("\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        code = entry[:2]
        paths = [entry[3:]]
        if ("R" in code or "C" in code) and i < len(tokens):
            paths.append(tokens[i])
            i += 1
        for p in paths:
            if any(p.startswith(rp) for rp in PROTECTED_REPO_PREFIXES):
                modified_core.append(p)
            elif p.startswith(prefix):
                inside = p[len(prefix):]
                if any(inside == fp or inside.startswith(fp) for fp in FROZEN_CORE_PREFIXES):
                    modified_core.append(inside)
    modified_core = sorted(set(modified_core))
    issues = (
        [
            f"Operator mode blocks edits to Frozen Core / Gateway ({', '.join(modified_core)}). "
            "Use extensions/ declarative files or run `spd harness ticket --kind core_request`."
        ]
        if modified_core
        else []
    )
    return {"ok": not issues, "mode": "operator", "modified_core": modified_core, "issues": issues}


def check_doc_cli_parity(base: Path = SPD_ROOT) -> dict[str, Any]:
    """Verify index.py COMMANDS match README.md and required spd-skill files & references exist."""
    issues: list[str] = []
    idx_path = base / "index.py"
    readme_path = base / "README.md"
    if not idx_path.is_file() or not readme_path.is_file():
        return {"ok": False, "issues": ["Missing index.py or README.md"]}
    code_cmds = set(re.findall(r'^\s+"([a-z0-9_-]+)":\s*CommandEntry\(', idx_path.read_text(encoding="utf-8"), re.M))
    doc_cmds = set(re.findall(r"^\|\s*`([a-z0-9_-]+)`\s*\|", readme_path.read_text(encoding="utf-8"), re.M))
    if code_cmds - doc_cmds:
        issues.append(f"CLI commands missing from README.md: {sorted(code_cmds - doc_cmds)}")
    if doc_cmds - code_cmds:
        issues.append(f"README.md lists unregistered CLI commands: {sorted(doc_cmds - code_cmds)}")

    repo_root = _find_repo_root(base)
    skill_refs_checked: list[str] = []
    if repo_root is not None and (repo_root / ".agents" / "skills").is_dir():
        skill_dir = repo_root / ".agents" / "skills" / "spd-skill"
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            issues.append("Missing required gateway skill: .agents/skills/spd-skill/SKILL.md")
        else:
            skill_text = skill_md.read_text(encoding="utf-8")
            refs = re.findall(r"\((references/[A-Za-z0-9_.-]+\.md)\)", skill_text)
            if not refs:
                issues.append("spd-skill/SKILL.md lists no on-demand references/*.md")
            for ref in refs:
                skill_refs_checked.append(ref)
                if not (skill_dir / ref).is_file():
                    issues.append(f"spd-skill/SKILL.md references missing file: {ref}")
    return {"ok": not issues, "code_commands": sorted(code_cmds), "doc_commands": sorted(doc_cmds), "skill_refs_checked": sorted(set(skill_refs_checked)), "issues": issues}


def check_token_budget(base: Path = SPD_ROOT) -> dict[str, Any]:
    """Require slim AGENTS.md and compact modular spd-skill docs (fail if missing)."""
    issues: list[str] = []
    metrics: dict[str, int] = {}
    agents_md = base / "AGENTS.md"
    if not agents_md.is_file():
        issues.append("Missing required gatekeeper: apps/marketing/spd/AGENTS.md")
    else:
        size = len(agents_md.read_text(encoding="utf-8"))
        metrics["spd_agents_md_chars"] = size
        if size > AGENTS_MD_MAX_CHARS:
            issues.append(f"AGENTS.md is {size} chars (> {AGENTS_MD_MAX_CHARS})")

    repo_root = _find_repo_root(base)
    if repo_root is not None and (repo_root / ".agents" / "skills").is_dir():
        skill_dir = repo_root / ".agents" / "skills" / "spd-skill"
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            issues.append("Missing required gateway skill: .agents/skills/spd-skill/SKILL.md")
        else:
            ssize = len(skill_md.read_text(encoding="utf-8"))
            metrics["spd_skill_md_chars"] = ssize
            if ssize > SKILL_MD_MAX_CHARS:
                issues.append(f"spd-skill/SKILL.md is {ssize} chars (> {SKILL_MD_MAX_CHARS})")
        refs_dir = skill_dir / "references"
        max_ref = 0
        if refs_dir.is_dir():
            for ref in sorted(refs_dir.glob("*.md")):
                rsize = len(ref.read_text(encoding="utf-8"))
                max_ref = max(max_ref, rsize)
                metrics[f"skill_ref_{ref.name}_chars"] = rsize
                if rsize > REF_MD_MAX_CHARS:
                    issues.append(f"spd-skill/references/{ref.name} is {rsize} chars (> {REF_MD_MAX_CHARS})")
        combined = metrics.get("spd_agents_md_chars", 0) + metrics.get("spd_skill_md_chars", 0) + max_ref
        metrics["combined_max_workflow_chars"] = combined
        if combined > COMBINED_DOC_MAX_CHARS:
            issues.append(f"Combined AGENTS + SKILL + largest reference is {combined} chars (> {COMBINED_DOC_MAX_CHARS})")
    return {"ok": not issues, "metrics": metrics, "issues": issues}


def check_security_and_dirty_data(base: Path = SPD_ROOT) -> dict[str, Any]:
    """Strictly offline security & dirty-data scan (NEVER reads env.json or local SQLite)."""
    issues: list[str] = []
    warnings: list[str] = []

    repo_root = _find_repo_root(base)
    if repo_root is not None:
        try:
            rel_base = base.resolve().relative_to(repo_root.resolve()).as_posix()
            for sensitive in (f"{rel_base}/env.json", f"{rel_base}/data/local/spd.sqlite3"):
                chk = subprocess.run(["git", "-C", str(repo_root), "check-ignore", "-q", sensitive], capture_output=True, timeout=5, check=False)
                if chk.returncode != 0:
                    issues.append(f"Git does NOT ignore sensitive local path: {sensitive}")
        except ValueError:
            pass
    else:
        gi = base / ".gitignore"
        gi_lines = {ln.strip() for ln in gi.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.strip().startswith("#")} if gi.is_file() else set()
        for rule in ("env.json", "data/local/"):
            if rule not in gi_lines:
                issues.append(f".gitignore missing active protection rule: {rule}")

    base_root = base.resolve()
    scan_entries: list[tuple[Path, Path]] = []
    for folder in ("brands", "references", "extensions", "tests/fixtures"):
        d = base_root / folder
        if _has_symlink_component(d, base_root):
            issues.append(f"Symlinked directory prohibited: {folder}/")
            continue
        if d.is_dir():
            for p in d.rglob("*"):
                if _has_symlink_component(p, base_root):
                    issues.append(f"Symlink prohibited inside scanned directory: {p.relative_to(base_root).as_posix()}")
                    continue
                if p.is_file() and p.suffix in (".md", ".py", ".json", ".html"):
                    scan_entries.append((p, base_root))
    for extra in (base_root / "README.md", base_root / "AGENTS.md", base_root / "env.example.json"):
        if extra.is_symlink():
            issues.append(f"Symlink prohibited: {extra.name}")
        elif extra.is_file():
            scan_entries.append((extra, base_root))
    if repo_root is not None:
        skill_root = repo_root.resolve() / ".agents" / "skills" / "spd-skill"
        if skill_root.is_symlink():
            issues.append("Symlinked gateway skill directory prohibited: .agents/skills/spd-skill")
        elif skill_root.is_dir():
            for p in skill_root.rglob("*"):
                if _has_symlink_component(p, skill_root):
                    issues.append(f"Symlink prohibited inside gateway skill: {p.relative_to(skill_root).as_posix()}")
                    continue
                if p.is_file() and p.suffix in (".md", ".py"):
                    scan_entries.append((p, repo_root.resolve()))

    for f, root_for_label in sorted(set(scan_entries), key=lambda x: str(x[0])):
        label = str(f.relative_to(repo_root.resolve())) if (repo_root and f.resolve().is_relative_to(repo_root.resolve())) else to_rel_posix(f, base=root_for_label)
        txt = f.read_text(encoding="utf-8", errors="ignore")
        if _ABS_HOME_RE.search(txt):
            issues.append(f"Tracked file contains hardcoded home path: {label}")
        for m in _EMAIL_SCAN_RE.finditer(txt):
            dom = m.group(1).lower()
            if dom not in _EXAMPLE_EMAIL_DOMAINS:
                issues.append(f"Tracked file contains non-example email domain (@{dom}): {label}")
                break
        if f.parent.name == "brands" and f.suffix == ".md":
            for ln in txt.splitlines():
                if any(k in ln for k in ("**公司主体**", "**产品标题**", "**英文短句**")) and _DIRTY_NOTE_RE.search(ln):
                    warnings.append(f"{label} contains internal Chinese note in public field line: {ln.strip()[:80]}")

    return {"ok": not issues, "issues": issues, "warnings": warnings}


def check_golden_replay(base: Path = SPD_ROOT) -> dict[str, Any]:
    """Run offline real-HTML golden fixtures (min 6 cases, safe relative paths, real 200-option check) + invariants."""
    base_root = base.resolve()
    raw_fixtures_dir = base_root / "tests" / "fixtures" / "html"
    if _has_symlink_component(raw_fixtures_dir, base_root):
        return {"ok": False, "cases": 0, "issues": ["Symlinked fixtures directory prohibited: tests/fixtures/html"]}
    fixtures_dir = raw_fixtures_dir.resolve()
    manifest_path = fixtures_dir / "manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        return {"ok": False, "cases": 0, "issues": ["Missing or symlinked tests/fixtures/html/manifest.json"]}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    issues: list[str] = []
    t0 = time.monotonic()
    cases = manifest.get("fixtures") or []
    if len(cases) < GOLDEN_MIN_CASES:
        issues.append(f"Golden manifest has only {len(cases)} fixtures (minimum required: {GOLDEN_MIN_CASES})")

    for case in cases:
        rel_name = str(case.get("file") or "").strip()
        if not rel_name or "/" in rel_name or "\\" in rel_name or rel_name.startswith("."):
            issues.append(f"Unsafe fixture filename in manifest: {rel_name!r}")
            continue
        html_file = fixtures_dir / rel_name
        if html_file.is_symlink() or not html_file.resolve().is_relative_to(fixtures_dir) or not html_file.is_file():
            issues.append(f"Missing or escaped fixture HTML: {rel_name}")
            continue
        raw = html_file.read_text(encoding="utf-8")
        min_opts = int(case.get("min_select_options") or 0)
        if min_opts > 0:
            actual_opts = len(re.findall(r"(?i)<option\b", raw))
            if actual_opts < min_opts:
                issues.append(f"Fixture {rel_name} has only {actual_opts} <option> tags (expected >= {min_opts})")
        screen = inspect_html(raw, case["url"])
        ev_res = evaluate_screen(screen, base=base)
        decision, reason = ev_res[0], ev_res[1]
        if decision != case["expected_decision"]:
            issues.append(f"Golden fixture {rel_name}: expected {case['expected_decision']!r}, got {decision!r} ({reason})")
        if case.get("expected_top_submit_link"):
            top = (screen.get("submit_links") or [""])[0]
            if top != case["expected_top_submit_link"]:
                issues.append(f"Golden fixture {rel_name}: expected top submit link {case['expected_top_submit_link']!r}, got {top!r}")
        size = len(json.dumps(screen, ensure_ascii=False).encode("utf-8"))
        max_b = int(case.get("max_screen_bytes", 8000))
        if size > max_b:
            issues.append(f"Golden fixture {rel_name} screen output {size}B exceeds budget {max_b}B")

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    if elapsed_ms > GOLDEN_MAX_TOTAL_MS:
        issues.append(f"Golden HTML replay took {elapsed_ms}ms (> {GOLDEN_MAX_TOTAL_MS}ms budget)")

    verdict = evaluate_receipt(
        [{"kind": "submitted", "text": "Your tool has not been submitted yet", "url": "https://d.org/submit"}],
        before_url="https://d.org/submit",
        matched_requests=1,
    )
    if verdict.matched or verdict.status != "outcome_unknown":
        issues.append("Negation receipt guard failed")

    preview_verdict = evaluate_receipt(
        [{"kind": "navigation", "text": "https://d.org/submit/review", "url": "https://d.org/submit/review"}],
        before_url="https://d.org/submit",
        matched_requests=1,
    )
    if preview_verdict.matched:
        issues.append("Preview URL /review falsely matched as submitted")

    if resolve_control_selector("@ref:7", snapshot_id="abc") != '[data-spd-ref="7"][data-spd-snap="abc"]':
        issues.append("resolve_control_selector snapshot contract broken")

    return {"ok": not issues, "cases": len(cases), "elapsed_ms": elapsed_ms, "issues": issues}


def run_harness_checks(
    *,
    base: Path = SPD_ROOT,
    operator_mode: bool = True,
    strict_warnings: bool = False,
) -> dict[str, Any]:
    """Execute all offline deterministic harness gates (default: operator_mode=True fail-closed)."""
    gates = {
        "root_hygiene": check_root_hygiene(base),
        "ast_hygiene": check_ast_hygiene(base),
        "frozen_core_guard": check_frozen_core_guard(base, operator_mode=operator_mode),
        "doc_cli_parity": check_doc_cli_parity(base),
        "token_budget": check_token_budget(base),
        "security_and_dirty_data": check_security_and_dirty_data(base),
        "golden_replay": check_golden_replay(base),
    }
    all_issues = [f"[{name}] {msg}" for name, res in gates.items() for msg in res.get("issues", [])]
    all_warnings = [f"[{name}] {msg}" for name, res in gates.items() for msg in res.get("warnings", [])]
    gates_ok = all(bool(res.get("ok")) for res in gates.values())
    ok = gates_ok and not all_issues and (not strict_warnings or not all_warnings)
    return {
        "ok": ok,
        "operator_mode": operator_mode,
        "gates": gates,
        "issue_count": len(all_issues),
        "warning_count": len(all_warnings),
        "issues": all_issues,
        "warnings": all_warnings,
    }


def compute_batch_metrics(ledger: Ledger, batch_id: str) -> dict[str, Any]:
    """Compute non-misleading executed-job efficiency metrics (shares _summarize logic with export.py)."""
    safe_bid = validate_safe_id(batch_id, label="batch_id")
    batch = ledger.get_batch(safe_bid)
    jobs = ledger.list_jobs(safe_bid)
    summary = _summarize(jobs)
    top_cost = [
        {"job_id": j["id"], "brand": j["brand"], "domain": j["domain"], "turns": int(j.get("turn_count") or 0), "status": j["status"]}
        for j in sorted(jobs, key=lambda x: int(x.get("turn_count") or 0), reverse=True)[:5]
    ]
    return {
        "batch_id": safe_bid,
        "phase": batch["phase"],
        **summary,
        "top_turn_consumers": top_cost,
        "note": "Turns count browser RPC calls, not LLM token spend.",
    }


def create_redacted_ticket(
    *,
    kind: str,
    summary: str,
    domain: str = "",
    batch_id: str = "",
    details: str = "",
    base: Path = SPD_ROOT,
) -> dict[str, Any]:
    """Save a strictly redacted ticket under data/local/tickets/ without echoing body back to chat."""
    redactor = SecretRedactor()
    dirs = ensure_local_dirs(base)
    tdir = dirs["local"] / "tickets"
    tdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    tid = f"TKT-{now_iso()[:10].replace('-', '')}-{uuid4().hex[:6]}"
    payload = {
        "ticket_id": tid,
        "created_at": now_iso(),
        "kind": kind,
        "domain": redactor.scrub(domain, max_len=120),
        "batch_id": redactor.scrub(batch_id, max_len=80),
        "summary": redactor.scrub(summary, max_len=300),
        "details": redactor.scrub(details, max_len=1500),
    }
    dest = tdir / f"{tid}.json"
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"ok": True, "ticket_id": tid, "relpath": to_rel_posix(dest, base=base)}


def run_harness(argv: Sequence[str], *, base: Path = SPD_ROOT) -> int:
    parser = argparse.ArgumentParser(prog="spd harness", description="Offline SPD Harness Gate, metrics, and redacted escalation tickets.")
    sub = parser.add_subparsers(dest="action", required=True)

    p_chk = sub.add_parser("check", help="Run all offline gates (defaults to operator_mode fail-closed; pass --maintainer for authorized Core edits).")
    p_chk.add_argument("--operator-mode", action="store_true", help="Enforce Frozen Core guard (default behavior).")
    p_chk.add_argument("--maintainer", action="store_true", help="Allow authorized Frozen Core edits (disables operator Frozen Core block).")
    p_chk.add_argument("--strict-warnings", action="store_true", help="Fail on warnings such as dirty public brand notes.")

    p_met = sub.add_parser("metrics", help="Show executed-job efficiency and turn-budget metrics for a batch.")
    p_met.add_argument("--batch", required=True)
    p_met.add_argument("--env", default=None)

    p_tkt = sub.add_parser("ticket", help="Create a redacted engineering ticket when a request exceeds Operator Zone capabilities.")
    p_tkt.add_argument("--kind", choices=("core_request", "site_bug", "screening_error", "receipt_error"), required=True)
    p_tkt.add_argument("--summary", required=True)
    p_tkt.add_argument("--domain", default="")
    p_tkt.add_argument("--batch", default="")
    p_tkt.add_argument("--details", default="")

    args = parser.parse_args(list(argv))
    if args.action == "check":
        op_mode = not bool(args.maintainer)
        report = run_harness_checks(base=base, operator_mode=op_mode, strict_warnings=args.strict_warnings)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 2
    if args.action == "metrics":
        try:
            env = load_env(args.env, base=base, strict_permissions=True)
            ledger = Ledger(env.global_.paths.db_file, base=base, readonly=True, redactor=SecretRedactor.from_env(env))
            res = compute_batch_metrics(ledger, args.batch)
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(json.dumps({"ok": True, **res}, ensure_ascii=False, indent=2))
        return 0
    res = create_redacted_ticket(
        kind=args.kind,
        summary=args.summary,
        domain=args.domain,
        batch_id=args.batch,
        details=args.details,
        base=base,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


__all__ = [
    "FROZEN_CORE_PREFIXES",
    "PROTECTED_REPO_PREFIXES",
    "check_ast_hygiene",
    "check_doc_cli_parity",
    "check_frozen_core_guard",
    "check_golden_replay",
    "check_root_hygiene",
    "check_security_and_dirty_data",
    "check_token_budget",
    "compute_batch_metrics",
    "create_redacted_ticket",
    "run_harness",
    "run_harness_checks",
]
