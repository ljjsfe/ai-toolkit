#!/usr/bin/env bash
# Install the toolkit for Claude Code, Codex, and/or Antigravity (agy).
#
#   ./install.sh claude|codex|agy|both|all [--apply] [--replace-legacy] [--no-external] [--guard-mode warn|enforce]
#
# Targets: `both` means claude+codex (backwards-compatible); `all` means claude+codex+agy.
# Skills are stored once in ~/.agents/skills/ (read directly by Codex and used by the `skills`
# CLI); Claude Code gets symlinks in ~/.claude/skills/ and Antigravity gets symlinks in
# ~/.gemini/config/skills/ (including any external skills installed in ~/.agents/skills/). Rules
# and Stop hooks stay tool-specific.
# Without --apply nothing is written: the plan is printed (dry run).
# The externally maintained components in toolkit/external.yaml are installed too (skipping
# entries marked optional), scoped to the selected tool(s); they need network and npx, and
# impeccable registers a hook in ~/.claude/settings.json. --no-external skips them (offline or
# toolkit-only installs). --external is accepted for older scripts and changes nothing.
# --replace-legacy (Claude Code / Antigravity) moves previously installed skills and rules into
# ~/.toolkit-backup/<timestamp>/ before installing — except claude.ai-synced skills, names in
# KEEP below or in ~/.toolkit-keep (one per line), and anything external installers added.
# Agents are never moved; they are listed for you to decide. Skills and rules this toolkit
# installed in an earlier run but no longer ships are removed (tracked in a manifest).
# If a personal/ folder exists next to this script (private copies only; never exported),
# personal/skills/* install alongside the toolkit and personal/external.yaml adds externals.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
TARGET="${1:-}"
APPLY=0
REPLACE=0
EXTERNAL=1
GUARD_MODE="auto"
shift || true
while [ $# -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --replace-legacy) REPLACE=1 ;;
    --external) EXTERNAL=1 ;;
    --no-external) EXTERNAL=0 ;;
    --guard-mode=*) GUARD_MODE="${1#*=}" ;;
    --guard-mode)
      [ $# -ge 2 ] && [ -n "${2:-}" ] || { echo "missing value for --guard-mode (warn|enforce)" >&2; exit 2; }
      shift
      GUARD_MODE="$1"
      ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done
case "$GUARD_MODE" in
  auto|warn|enforce) ;;
  *) echo "invalid --guard-mode: $GUARD_MODE (expected warn or enforce)" >&2; exit 2 ;;
esac
case "$TARGET" in
  claude|codex|agy|both|all) ;;
  *) sed -n '2,14p' "$0"; exit 2 ;;
esac

exec python3 - "$ROOT" "$TARGET" "$APPLY" "$REPLACE" "$EXTERNAL" "$GUARD_MODE" <<'PY'
from __future__ import annotations
import hashlib, json, os, re, shlex, shutil, subprocess, sys, tempfile, time
from datetime import date, datetime, timezone
from pathlib import Path

root, target, apply, replace = Path(sys.argv[1]), sys.argv[2], sys.argv[3] == "1", sys.argv[4] == "1"
external = sys.argv[5] == "1"
guard_mode = sys.argv[6]
home = Path.home()
toolkit = root / "toolkit"
personal = root / "personal"
stamp = time.strftime("%Y%m%d-%H%M%S")
backup = home / ".toolkit-backup" / stamp
MARK_START, MARK_END = "<!-- toolkit:start -->", "<!-- toolkit:end -->"
VALID_TOOLS = {"claude", "codex", "agy"}
WANTED_BY_TARGET = {
    "claude": {"claude"},
    "codex": {"codex"},
    "agy": {"agy"},
    "both": {"claude", "codex"},
    "all": {"claude", "codex", "agy"},
}
wanted = WANTED_BY_TARGET[target]
KEEP = {"synced", "terminal-browser"}
BASE_EXTERNAL_PREFIXES = (
    "impeccable",
    "design-taste-frontend",
    "last30days",
    "agent-browser",
    "webapp-testing",
    "mcp-builder",
    "shadcn",
    "ai-sdk",
    "playwright-cli",
    "swiftui-pro",
    "expo-overview",
    "expo-dev-client",
    "eas-update",
    "expo-upgrade",
    "expo-router",
    "edge-to-edge",
    "jetpack-compose-performance",
    "android-intent-security",
    "android-permissions-security",
    "navigation-3",
    "agp-9-upgrade",
    "stripe-best-practices",
    "upgrade-stripe",
    "stripe-docs",
    "aws-skills",
    "google-cloud-skills",
    "gcloud",
    "cloud-run-basics",
    "cloud-logging-finops",
    "firebase-basics",
    "iam-helper-for-policy-management",
    "hashicorp-skills",
    "terraform-style-guide",
    "terraform-test",
    "refactor-module",
    "terraform-stacks",
    "terraform-search-import",
    "terraform-policy",
    "cloudflare-skills",
    "cloudflare",
    "workers-best-practices",
    "cloudflare-security-audit",
    "gemini-skills",
    "cinetic",
    "ffmpeg-skill",
    "trailofbits-security",
    "supply-chain-risk-auditor",
    "agentic-actions-auditor",
    "skillspector",
)
keep_file = home / ".toolkit-keep"
if keep_file.is_file():
    KEEP |= {l.strip() for l in keep_file.read_text(encoding="utf-8").splitlines() if l.strip()}
PERSONAL_NOTE = (
    "\n\n---\nBefore applying this skill, read `PERSONAL.md` in this folder: it holds "
    "this user's own parameters and preferences, which override the defaults above.\n"
)


def say(msg):
    print(("" if apply else "[dry-run] ") + msg)


def remove(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def real_nonexistent(path: Path) -> Path:
    """Resolve symlinks on existing ancestors even when the leaf path does not exist yet."""
    missing = []
    cur = path
    while not cur.exists() and cur != cur.parent:
        missing.append(cur.name)
        cur = cur.parent
    resolved = cur.resolve()
    for part in reversed(missing):
        resolved = resolved / part
    return resolved


def copytree(src, dst, *, backup_untracked=False, tracked_names=None, locked_names=None):
    say(f"copy {src.relative_to(root)} -> {dst}")
    if apply:
        if backup_untracked and (dst.exists() or dst.is_symlink()):
            is_tracked = tracked_names is not None and dst.name in tracked_names
            is_locked = locked_names is not None and dst.name in locked_names
            if is_locked or not is_tracked:
                move_to_backup(dst)
        remove(dst)
        shutil.copytree(
            src,
            dst,
            ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "test_*.py", "*.local.md"),
        )


def write(path, text):
    say(f"write {path}")
    if apply:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def backup_file(path):
    if not apply or not path.exists():
        return
    dest = backup / path.relative_to(home)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(path, dest)


def move_to_backup(path):
    if not path.exists() and not path.is_symlink():
        return
    dest = backup / path.relative_to(home)
    say(f"backup {path} -> {dest}")
    if apply:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(dest))


def strip_inline_comment(val: str) -> str:
    in_quote = None
    for i, ch in enumerate(val):
        if ch in ('"', "'"):
            in_quote = None if in_quote == ch else (ch if in_quote is None else in_quote)
        elif ch == "#" and in_quote is None and (i == 0 or val[i - 1].isspace()):
            return val[:i].strip()
    return val.strip()


def _strip_quotes(val: str) -> str:
    val = val.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
        return val[1:-1]
    return val


def external_entries():
    """Parse external.yaml files (a fixed subset of YAML, so no library is needed)."""
    entries, cur, in_install = [], None, False
    files = [toolkit / "external.yaml"] + (
        [personal / "external.yaml"] if (personal / "external.yaml").is_file() else []
    )
    lines = [l for f in files for l in f.read_text(encoding="utf-8").splitlines()]
    for line in lines:
        if line.startswith("- name:"):
            name = strip_inline_comment(line.split(":", 1)[1])
            cur = {
                "name": name,
                "install": [],
                "tools": [],
                "optional": False,
                "status": "",
                "trial_start": "",
                "trial_review_by": "",
                "expired_trial": False,
            }
            entries.append(cur)
            in_install = False
        elif cur is None or not line.strip() or line.lstrip().startswith("#"):
            continue
        elif in_install and re.match(r"^ {2,4}- ", line):
            cur["install"].append(re.sub(r"^ {2,4}- ", "", line).strip())
        elif line.startswith("  ") and not line.startswith("   "):
            in_install = False
            key, _, raw_val = line.strip().partition(":")
            val = strip_inline_comment(raw_val)
            if key == "install":
                in_install = True
            elif key == "tools":
                cur["tools"] = [t.strip() for t in val.split(",") if t.strip()]
                unknown = set(cur["tools"]) - VALID_TOOLS
                if unknown:
                    sys.exit(f"external.yaml: entry {cur['name']} has unknown tools: {sorted(unknown)}")
            elif key == "optional":
                cur["optional"] = val.lower() == "true"
            elif key in ("status", "trial_start", "trial_review_by"):
                cur[key] = _strip_quotes(val)
    today = date.today()
    for e in entries:
        if not e["install"] or not e["tools"]:
            sys.exit(f"external.yaml: entry {e['name']} needs tools: and an install: list")
        is_trial = e["status"].lower() == "trial" or bool(e["trial_review_by"])
        if is_trial:
            if not e["trial_review_by"]:
                e["expired_trial"] = True
            else:
                try:
                    review_dt = date.fromisoformat(e["trial_review_by"])
                    if today > review_dt:
                        e["expired_trial"] = True
                except ValueError:
                    e["expired_trial"] = True
    return entries


externals = external_entries()
dynamic_skill_flags = {
    m
    for e in externals
    for cmd in e["install"]
    for m in re.findall(r"(?:^|\s)(?:-s|--skill)\s+([A-Za-z0-9_.-]+)", cmd)
}
EXTERNAL_PREFIXES = tuple(sorted(set(BASE_EXTERNAL_PREFIXES) | dynamic_skill_flags | {e["name"] for e in externals}))


def is_external_name(name: str) -> bool:
    low = name.lower()
    return any(low == p.lower() or low.startswith(p.lower()) for p in EXTERNAL_PREFIXES)


# ---- collect ---------------------------------------------------------------------------
def frontmatter(path):
    lines = path.read_text(encoding="utf-8").split("\n")
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        sys.exit(f"{path}: frontmatter must open and close with a line containing only ---")
    return "\n".join(lines[1 : lines[1:].index("---") + 1])


skills = {}
# toolkit/<category>/vendor/<name>: upstream skills copied unchanged (toolkit/vendored.json)
for skill_md in (
    sorted(toolkit.glob("*/skills/*/SKILL.md"))
    + sorted(toolkit.glob("*/vendor/*/SKILL.md"))
    + sorted(personal.glob("skills/*/SKILL.md"))
):
    frontmatter(skill_md)
    d = skill_md.parent
    if d.name in skills:
        sys.exit(f"duplicate skill name {d.name}: {skills[d.name]} and {d}")
    skills[d.name] = d

rules = sorted(r for r in (toolkit / "rules").glob("*.md") if not r.name.endswith(".local.md"))
path_rules = [r for r in rules if r.read_text(encoding="utf-8").startswith("---")]
core_rules = [r for r in rules if r not in path_rules]


def personal_for(skill_dir):
    """Personal preferences for a category: personal/<category>.md (private, portable) or
    toolkit/<category>/personal.local.md (machine-local)."""
    category = skill_dir.parent.parent
    if category == personal:
        return None
    found = [p for p in (personal / f"{category.name}.md", category / "personal.local.md") if p.is_file()]
    if len(found) > 1:
        print(f"warning: both {found[0]} and {found[1]} exist; using the first")
    return found[0] if found else None


def install_skill(name, src, dest_root, *, tracked_names=None, locked_names=None):
    dst = dest_root / name
    copytree(src, dst, backup_untracked=True, tracked_names=tracked_names, locked_names=locked_names)
    p = personal_for(src)
    if p:
        say(f"merge personal preferences {p.relative_to(root)} -> {dst / 'PERSONAL.md'}")
        if apply:
            shutil.copy(p, dst / "PERSONAL.md")
            with (dst / "SKILL.md").open("a", encoding="utf-8") as f:
                f.write(PERSONAL_NOTE)


def link(path, target_path):
    """Point path at target_path (relative symlink, safe when parent dirs are symlinks)."""
    rel = Path(os.path.relpath(real_nonexistent(target_path), real_nonexistent(path.parent)))
    if path.is_symlink() and Path(os.readlink(path)) == rel:
        return
    say(f"link {path} -> {rel}")
    if apply:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and not path.is_symlink():
            move_to_backup(path)
        else:
            remove(path)
        path.symlink_to(rel)


def parse_path_rule(rule):
    text = rule.read_text(encoding="utf-8")
    m = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    if not m:
        sys.exit(f"{rule}: malformed frontmatter")
    globs = re.findall(r'-\s*"([^"]+)"', m.group(1))
    body = m.group(2).strip()
    title = body.splitlines()[0].lstrip("# ").strip()
    return globs, title, body


def rule_to_skill(rule):
    globs, title, body = parse_path_rule(rule)
    desc = f"{title}. Use when reading or editing files matching: {', '.join(globs)}."
    return f"---\nname: {rule.stem}-traps\ndescription: {json.dumps(desc)}\n---\n\n{body}\n"


def rule_to_agy(rule):
    if rule not in path_rules:
        body = rule.read_text(encoding="utf-8").strip()
        return f"---\ntrigger: always_on\n---\n\n{body}\n"
    globs, title, body = parse_path_rule(rule)
    return (
        f"---\ntrigger: glob\nglobs: {json.dumps(', '.join(globs))}\n"
        f"description: {json.dumps(title)}\n---\n\n{body}\n"
    )


def upsert_block(path, block):
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    new_block = f"{MARK_START}\n{block.strip()}\n{MARK_END}"
    if MARK_START in old:
        new = re.sub(re.escape(MARK_START) + r".*?" + re.escape(MARK_END), lambda _: new_block, old, flags=re.S)
    else:
        new = (old.rstrip() + "\n\n" if old.strip() else "") + new_block + "\n"
    write(path, new)


def sync_manifest(base, skill_names, rule_rel_paths=None):
    """Remove skills and rules this toolkit installed before but no longer ships; record the new set."""
    manifest = base / ".toolkit-manifest.json"
    old_skills, old_rules = set(), set()
    if manifest.exists():
        raw = json.loads(manifest.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            old_skills = set(raw)
        elif isinstance(raw, dict):
            old_skills = set(raw.get("skills", []))
            old_rules = set(raw.get("rules", []))
    locked = locked_skills()
    for stale in sorted(old_skills - set(skill_names)):
        p = base / "skills" / stale
        if p.exists() or p.is_symlink():
            if stale in locked or (p.is_dir() and not p.is_symlink()):
                move_to_backup(p)
            else:
                say(f"remove stale toolkit skill {p}")
                if apply:
                    remove(p)
    new_rules = set(rule_rel_paths or [])
    for stale_rel in sorted(old_rules - new_rules):
        p = base / stale_rel
        if p.exists() or p.is_symlink():
            say(f"remove stale toolkit rule {p}")
            if apply:
                remove(p)
    if apply:
        base.mkdir(parents=True, exist_ok=True)
        payload = (
            {"skills": sorted(skill_names), "rules": sorted(new_rules)}
            if rule_rel_paths is not None
            else sorted(skill_names)
        )
        manifest.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


# ---- shared skill store ----------------------------------------------------------------
store = home / ".agents" / "skills"
trap_names = [f"{r.stem}-traps" for r in path_rules]
trap_set = set(trap_names)


def locked_skills() -> set[str]:
    """Skills tracked in ~/.agents/.skill-lock.json (read dynamically so post-install updates show)."""
    lock_file = home / ".agents" / ".skill-lock.json"
    if not lock_file.is_file():
        return set()
    try:
        data = json.loads(lock_file.read_text(encoding="utf-8"))
        return set(data.get("skills", {})) if isinstance(data, dict) else set()
    except (json.JSONDecodeError, AttributeError):
        return set()


def adopted_external_skill_names() -> set[str]:
    names: set[str] = set()
    for e in externals:
        if e["optional"]:
            continue
        names.add(e["name"].lower())
        for cmd in e["install"]:
            for m in re.findall(r"(?:^|\s)(?:-s|--skill)\s+([A-Za-z0-9_.-]+)", cmd):
                names.add(m.lower())
    return names


def is_protected_legacy(name: str, ours: set[str], extra_keep: set[str] | None = None) -> bool:
    if name.startswith(".") or name.endswith(".local.md"):
        return True
    if name in KEEP or name in ours or name in locked_skills() or is_external_name(name):
        return True
    return bool(extra_keep and name in extra_keep)


def shared_external_skills() -> list[str]:
    """External skills in ~/.agents/skills explicitly registered via adopted external.yaml or .skill-lock.json."""
    if not store.is_dir():
        return []
    ours = set(skills)
    adopted = adopted_external_skill_names()
    locked = {n.lower() for n in locked_skills()}
    allowed = adopted | locked
    return sorted(
        d.name
        for d in store.iterdir()
        if d.is_dir()
        and not d.name.startswith(".")
        and d.name not in ours
        and d.name not in trap_set
        and not d.name.endswith("-traps")
        and d.name.lower() in allowed
        and (d / "SKILL.md").is_file()
    )


def sync_shared_external_links(skills_dir: Path) -> None:
    """Prune any broken symlinks and link registered shared external skills."""
    if skills_dir.is_dir():
        for p in sorted(skills_dir.iterdir()):
            if p.is_symlink() and not p.exists():
                say(f"remove broken skill link {p}")
                if apply:
                    remove(p)
    for ext_name in shared_external_skills():
        dst = skills_dir / ext_name
        if dst.exists() and not dst.is_symlink():
            continue
        link(dst, store / ext_name)


def install_store():
    ours = set(skills)
    manifest_file = store.parent / ".toolkit-manifest.json"
    prev_tracked: set[str] = set()
    if manifest_file.is_file():
        try:
            raw = json.loads(manifest_file.read_text(encoding="utf-8"))
            prev_tracked = set(raw.get("skills", []) if isinstance(raw, dict) else raw)
        except (OSError, json.JSONDecodeError):
            prev_tracked = set()
    locked_set = locked_skills()
    if replace and store.exists():
        for p in sorted(store.iterdir()):
            if is_protected_legacy(p.name, ours, trap_set):
                continue
            move_to_backup(p)
    for name, src in skills.items():
        install_skill(name, src, store, tracked_names=prev_tracked, locked_names=locked_set)
    # Remove any legacy *-traps left in ~/.agents/skills (Codex now owns them in ~/.codex/skills).
    if store.is_dir():
        for t in trap_names:
            legacy_trap = store / t
            if legacy_trap.exists() or legacy_trap.is_symlink():
                say(f"remove legacy shared trap skill {legacy_trap} (moved to ~/.codex/skills)")
                if apply:
                    remove(legacy_trap)
    sync_manifest(store.parent, list(skills))


# ---- Claude Code -----------------------------------------------------------------------
def _effective_guard_mode(existing_cmds: list[str]) -> str:
    if guard_mode in ("warn", "enforce"):
        return guard_mode
    if any("TOOLKIT_GUARD_MODE=warn" in c for c in existing_cmds):
        return "warn"
    return "enforce"


def _guard_cmd(dst: Path, mode: str) -> str:
    base = f"python3 {shlex.quote(str(dst))}"
    return f"TOOLKIT_GUARD_MODE=warn {base}" if mode == "warn" else base


def _upsert_guard_entry(entries: list, guard_dst: Path, gcmd: str, matcher: str) -> bool:
    dst_str = str(guard_dst)
    for entry in entries:
        for h in entry.get("hooks", []):
            if dst_str in str(h.get("command", "")):
                if h.get("command") != gcmd:
                    h["command"] = gcmd
                    return True
                return False
    entries.append({"matcher": matcher, "hooks": [{"type": "command", "command": gcmd, "timeout": 10}]})
    return True


def _repo_head_sha() -> str:
    git_entry = root / ".git"
    if git_entry.is_file():
        txt = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
        if txt.startswith("gitdir:"):
            gd = Path(txt.split(":", 1)[1].strip())
            git_entry = gd if gd.is_absolute() else (root / gd)
    if not git_entry.is_dir():
        return ""
    try:
        head = (git_entry / "HEAD").read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""
    if not head.startswith("ref:"):
        return head
    ref_name = head.split(":", 1)[1].strip()
    ref_file = git_entry / ref_name
    if ref_file.is_file():
        return ref_file.read_text(encoding="utf-8", errors="ignore").strip()
    packed = git_entry / "packed-refs"
    if packed.is_file():
        for ln in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ln and not ln.startswith(("#", "^")):
                parts = ln.split()
                if len(parts) >= 2 and parts[1] == ref_name:
                    return parts[0]
    return ""


def _core_digest() -> str:
    rel_files = (
        "install.sh",
        "toolkit/rules/core.md",
        "toolkit/engineering/skills/spec/scripts/spec_check.py",
        "toolkit/hooks/_harness_common.py",
        "toolkit/hooks/guard-check/guard_check.py",
        "toolkit/hooks/claim-check/claim_check.py",
    )
    h = hashlib.sha256()
    for rel in rel_files:
        p = root / rel
        if p.is_file():
            h.update(rel.encode("utf-8"))
            h.update(b"\x00")
            h.update(p.read_bytes())
    return h.hexdigest()[:16]


def _write_version_manifest(target_name: str, hook_dir: Path, guard_mode_val: str = "enforce") -> None:
    if not apply:
        return
    payload = {
        "source_repo": str(root.resolve()),
        "head_sha": _repo_head_sha(),
        "core_digest": _core_digest(),
        "target": target_name,
        "guard_mode": guard_mode_val,
        "installed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    raw = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    hook_dir.mkdir(parents=True, exist_ok=True)
    (hook_dir / "version.json").write_text(raw, encoding="utf-8")
    agents_dir = home / ".agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / ".toolkit-version.json").write_text(raw, encoding="utf-8")


def install_claude():
    base = home / ".claude"
    settings = base / "settings.json"
    try:
        data = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
    except json.JSONDecodeError as e:
        sys.exit(f"{settings} is not valid JSON ({e}); fix it before installing")
    ours = set(skills)
    if replace:
        for sub in ("skills", "rules"):
            for p in sorted((base / sub).iterdir()) if (base / sub).exists() else []:
                if is_protected_legacy(p.name, ours, {"toolkit"}):
                    continue
                move_to_backup(p)
        agents = sorted(p.name for p in (base / "agents").glob("*")) if (base / "agents").exists() else []
        if agents:
            print(f"note: {len(agents)} agents in {base / 'agents'} were left in place; move them yourself if unwanted")
    for name in skills:
        link(base / "skills" / name, store / name)
    sync_shared_external_links(base / "skills")
    claude_rule_rels = [f"rules/toolkit/{r.name}" for r in rules]
    sync_manifest(base, skills, claude_rule_rels)
    for r in rules:
        dst = base / "rules" / "toolkit" / r.name
        say(f"copy {r.relative_to(root)} -> {dst}")
        if apply:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(r, dst)
    hook = toolkit / "hooks" / "claim-check" / "claim_check.py"
    hook_dst = base / "hooks" / "toolkit" / "claim_check.py"
    say(f"copy {hook.relative_to(root)} -> {hook_dst}")
    cmd = f"python3 {shlex.quote(str(hook_dst))}"
    stop = data.setdefault("hooks", {}).setdefault("Stop", [])
    changed = not any(h.get("command") == cmd for e in stop for h in e.get("hooks", []))
    if changed:
        stop.append({"hooks": [{"type": "command", "command": cmd, "timeout": 10}]})
        say(f"register Stop hook in {settings} (previous file backed up)")
    guard = toolkit / "hooks" / "guard-check" / "guard_check.py"
    guard_dst = base / "hooks" / "toolkit" / "guard_check.py"
    guard_changed = False
    if guard.is_file():
        say(f"copy {guard.relative_to(root)} -> {guard_dst}")
        pre = data.setdefault("hooks", {}).setdefault("PreToolUse", [])
        existing_gcmds = [str(h.get("command", "")) for e in pre for h in e.get("hooks", []) if str(guard_dst) in str(h.get("command", ""))]
        eff_mode = _effective_guard_mode(existing_gcmds)
        gcmd = _guard_cmd(guard_dst, eff_mode)
        guard_changed = _upsert_guard_entry(pre, guard_dst, gcmd, "*")
        ss = data.setdefault("hooks", {}).setdefault("SessionStart", [])
        ss_cmd = f"python3 {shlex.quote(str(guard_dst))}"
        if not any(str(guard_dst) in str(h.get("command", "")) for e in ss for h in e.get("hooks", [])):
            ss.append({"hooks": [{"type": "command", "command": ss_cmd, "timeout": 5}]})
            guard_changed = True
        if guard_changed:
            say(f"register PreToolUse + SessionStart hook ({eff_mode} mode for Tier 0/1; Rule 1 enforced) in {settings} (previous file backed up)")
    if apply:
        hook_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(hook, hook_dst)
        common_mod = toolkit / "hooks" / "_harness_common.py"
        if common_mod.is_file():
            shutil.copy(common_mod, hook_dst.parent / "_harness_common.py")
        if guard.is_file():
            shutil.copy(guard, guard_dst)
            _write_version_manifest("claude", guard_dst.parent, guard_mode_val=eff_mode)
        if changed or guard_changed:
            backup_file(settings)
            settings.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ---- Codex -----------------------------------------------------------------------------
def install_codex():
    base = home / ".codex"
    hooks_json = base / "hooks.json"
    try:
        hdata = json.loads(hooks_json.read_text(encoding="utf-8")) if hooks_json.exists() else {}
    except json.JSONDecodeError as e:
        sys.exit(f"{hooks_json} is not valid JSON ({e}); fix it before installing")
    # Codex reads normal skills from ~/.agents/skills; path-rule *-traps live exclusively in ~/.codex/skills.
    for r in path_rules:
        write(base / "skills" / f"{r.stem}-traps" / "SKILL.md", rule_to_skill(r))
    sync_manifest(base, trap_names)
    core = "\n\n".join(r.read_text(encoding="utf-8").strip() for r in core_rules)
    agents_md = base / "AGENTS.md"
    old = agents_md.read_text(encoding="utf-8") if agents_md.exists() else ""
    if f"{MARK_START}\n{core.strip()}\n{MARK_END}" in old:
        say(f"{agents_md} already current")
    else:
        backup_file(agents_md)
        upsert_block(agents_md, core)
    hook = toolkit / "hooks" / "claim-check" / "claim_check.py"
    hook_dst = base / "hooks" / "toolkit" / "claim_check.py"
    say(f"copy {hook.relative_to(root)} -> {hook_dst}")
    cmd = f"python3 {shlex.quote(str(hook_dst))}"
    stop = hdata.setdefault("hooks", {}).setdefault("Stop", [])
    changed = not any(h.get("command") == cmd for e in stop for h in e.get("hooks", []))
    if changed:
        stop.append({"hooks": [{"type": "command", "command": cmd, "timeout": 10}]})
        say(f"register Stop hook in {hooks_json} (previous file backed up; approve the Codex hook trust prompt on next interactive launch)")
    guard = toolkit / "hooks" / "guard-check" / "guard_check.py"
    guard_dst = base / "hooks" / "toolkit" / "guard_check.py"
    guard_changed = False
    if guard.is_file():
        say(f"copy {guard.relative_to(root)} -> {guard_dst}")
        pre = hdata.setdefault("hooks", {}).setdefault("PreToolUse", [])
        existing_gcmds = [str(h.get("command", "")) for e in pre for h in e.get("hooks", []) if str(guard_dst) in str(h.get("command", ""))]
        eff_mode = _effective_guard_mode(existing_gcmds)
        gcmd = _guard_cmd(guard_dst, eff_mode)
        guard_changed = _upsert_guard_entry(pre, guard_dst, gcmd, ".*")
        if guard_changed:
            say(f"register PreToolUse hook ({eff_mode} mode for Tier 0/1; Rule 1 enforced) in {hooks_json} (previous file backed up; approve the Codex hook trust prompt on next interactive launch)")
    cfg_toml = base / "config.toml"
    cfg_text = cfg_toml.read_text(encoding="utf-8", errors="replace") if cfg_toml.is_file() else ""
    if changed or guard_changed or ("pre_tool_use" not in cfg_text and "guard_check.py" not in cfg_text):
        print(
            "note: Codex hooks require one-time trust approval (and re-approval after command changes)"
            " — open Codex interactively and choose Review hooks -> Trust."
        )
    if apply:
        hook_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(hook, hook_dst)
        common_mod = toolkit / "hooks" / "_harness_common.py"
        if common_mod.is_file():
            shutil.copy(common_mod, hook_dst.parent / "_harness_common.py")
        if guard.is_file():
            shutil.copy(guard, guard_dst)
            _write_version_manifest("codex", guard_dst.parent, guard_mode_val=eff_mode)
        if changed or guard_changed:
            backup_file(hooks_json)
            hooks_json.parent.mkdir(parents=True, exist_ok=True)
            hooks_json.write_text(json.dumps(hdata, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ---- Antigravity (agy) -----------------------------------------------------------------
def install_agy():
    base = home / ".gemini" / "config"
    hooks_json = base / "hooks.json"
    skills_json = base / "skills.json"
    if hooks_json.exists():
        try:
            json.loads(hooks_json.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            sys.exit(f"{hooks_json} is not valid JSON ({e}); fix it before installing")
    if skills_json.exists():
        try:
            sdata = json.loads(skills_json.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            sdata = None
        if sdata == {"entries": [{"path": "~/.agents/skills", "exclude": [".*-traps"]}]}:
            say(f"remove obsolete {skills_json} (external skills are symlinked in {base / 'skills'})")
            if apply:
                remove(skills_json)

    ours = set(skills)
    agy_rule_names = {f"toolkit-{r.stem}.md" for r in rules}
    if replace:
        for p in sorted((base / "skills").iterdir()) if (base / "skills").exists() else []:
            if is_protected_legacy(p.name, ours):
                continue
            move_to_backup(p)
        for p in sorted((base / "rules").iterdir()) if (base / "rules").exists() else []:
            if is_protected_legacy(p.name, agy_rule_names) or p.name.startswith("toolkit-"):
                continue
            move_to_backup(p)

    for name in skills:
        link(base / "skills" / name, store / name)
    sync_shared_external_links(base / "skills")

    agy_rule_rels = [f"rules/toolkit-{r.stem}.md" for r in rules]
    sync_manifest(base, skills, agy_rule_rels)
    for r in rules:
        write(base / "rules" / f"toolkit-{r.stem}.md", rule_to_agy(r))

    hook = toolkit / "hooks" / "claim-check" / "claim_check.py"
    hook_dst = base / "hooks" / "toolkit" / "claim_check.py"
    say(f"copy {hook.relative_to(root)} -> {hook_dst}")
    cmd = f"python3 {shlex.quote(str(hook_dst))}"
    hdata = json.loads(hooks_json.read_text(encoding="utf-8")) if hooks_json.exists() else {}
    desired = {"Stop": [{"type": "command", "command": cmd, "timeout": 10}]}
    changed = hdata.get("toolkit-claim-check") != desired
    if changed:
        hdata["toolkit-claim-check"] = desired
        say(f"register Stop hook in {hooks_json} (previous file backed up)")
    guard = toolkit / "hooks" / "guard-check" / "guard_check.py"
    guard_dst = base / "hooks" / "toolkit" / "guard_check.py"
    guard_changed = False
    if guard.is_file():
        say(f"copy {guard.relative_to(root)} -> {guard_dst}")
        existing_agy = hdata.get("toolkit-guard-check", {}).get("PreToolUse", [])
        existing_gcmds = [str(h.get("command", "")) for e in existing_agy for h in (e.get("hooks", []) if isinstance(e, dict) else [])]
        eff_mode = _effective_guard_mode(existing_gcmds)
        gcmd = _guard_cmd(guard_dst, eff_mode)
        ss_cmd = f"python3 {shlex.quote(str(guard_dst))}"
        desired_guard = {
            "PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": gcmd, "timeout": 10}]}],
            "SessionStart": [{"type": "command", "command": ss_cmd, "timeout": 5}],
        }
        guard_changed = hdata.get("toolkit-guard-check") != desired_guard
        if guard_changed:
            hdata["toolkit-guard-check"] = desired_guard
            say(f"register PreToolUse + SessionStart hook ({eff_mode} mode for Tier 0/1; Rule 1 enforced) in {hooks_json} (previous file backed up)")
    if apply:
        hook_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(hook, hook_dst)
        common_mod = toolkit / "hooks" / "_harness_common.py"
        if common_mod.is_file():
            shutil.copy(common_mod, hook_dst.parent / "_harness_common.py")
        if guard.is_file():
            shutil.copy(guard, guard_dst)
            _write_version_manifest("agy", guard_dst.parent, guard_mode_val=eff_mode)
        if changed or guard_changed:
            backup_file(hooks_json)
            hooks_json.parent.mkdir(parents=True, exist_ok=True)
            hooks_json.write_text(json.dumps(hdata, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


PROVIDER_FOR_TOOL = {"claude": "claude", "codex": "codex", "agy": "antigravity"}
SKILLS_AGENT_FOR_TOOL = {"claude": "claude-code", "codex": "codex", "agy": "antigravity"}
KNOWN_SKILL_AGENTS = set(SKILLS_AGENT_FOR_TOOL.values())


def adapt_external_cmd(cmd: str, active_tools: set[str]) -> str:
    """Scope multi-provider external install commands to only the target tool(s) requested."""
    wanted_providers = {PROVIDER_FOR_TOOL[t] for t in active_tools}
    m = re.search(r"--providers=([A-Za-z0-9_,-]+)", cmd)
    if m:
        listed = [p for p in m.group(1).split(",") if p]
        scoped = [p for p in listed if p in wanted_providers or p not in PROVIDER_FOR_TOOL.values()]
        if scoped:
            cmd = cmd[: m.start()] + f"--providers={','.join(scoped)}" + cmd[m.end() :]

    wanted_agents = {SKILLS_AGENT_FOR_TOOL[t] for t in active_tools}

    def _keep_agent(match):
        agent = match.group(1)
        if agent in KNOWN_SKILL_AGENTS and agent not in wanted_agents:
            return ""
        return match.group(0)

    cmd = re.sub(r"\s+(?:-a|--agent)\s+([A-Za-z0-9_-]+)", _keep_agent, cmd)
    return cmd


install_store()

# Vendored skills used to be externals installed by the `skills` CLI. If its lock still tracks
# one, `npx skills update` would overwrite the pinned copy with upstream HEAD; say so once.
vendored_path = toolkit / "vendored.json"
vendored_names = (
    {n for src in json.loads(vendored_path.read_text(encoding="utf-8"))["sources"].values() for n in src["skills"]}
    if vendored_path.is_file() else set()
)
locked = locked_skills()
if vendored_names & locked:
    names = " ".join(sorted(vendored_names & locked))
    print(
        f"\nnote: the skills CLI still tracks {names}, which now ship vendored with the toolkit."
        f"\n      Remove its record so `npx skills update` cannot replace the pinned copy:"
        f"\n      npx -y skills@latest remove -g {names} -y && ./install.sh {target} --apply"
        + ("" if external else " --no-external")
    )

print("\nExternal components (external.yaml):")
failed = []
for e in externals:
    active_tools = wanted & set(e["tools"])
    if not active_tools:
        continue
    if e.get("expired_trial"):
        due = e.get("trial_review_by") or "unspecified date"
        print(
            f"  {e['name']} (BLOCKED — trial expired on {due}; adopt, absorb, or remove before auto-installing)",
            file=sys.stderr,
        )
        continue
    run = external and not e["optional"]
    label = (
        "optional — install yourself when decided"
        if e["optional"]
        else ("installing" if run and apply else "would install" if run else "skipped by --no-external")
    )
    print(f"  {e['name']} ({label}):")
    for raw_cmd in e["install"]:
        cmd = adapt_external_cmd(raw_cmd, active_tools)
        print(f"      {cmd}")
        if run and apply and e["name"] not in failed:
            # Run outside any project: some installers also write per-project hooks into the cwd.
            with tempfile.TemporaryDirectory() as tmp:
                if subprocess.run(cmd, shell=True, cwd=tmp).returncode != 0:
                    failed.append(e["name"])

print("")
if "claude" in wanted:
    install_claude()
if "codex" in wanted:
    install_codex()
if "agy" in wanted:
    install_agy()

if failed:
    print(
        f"\nExternal installs that failed: {', '.join(failed)}. The toolkit and vendored skills are"
        " installed; rerun those commands by hand, or use --no-external when offline.",
        file=sys.stderr,
    )
print(f"\n{len(skills)} skills, {len(rules)} rule files." + ("" if apply else "  Re-run with --apply to write."))
if apply and backup.exists():
    print(f"Backups in {backup}")
if failed and external and apply:
    sys.exit(1)
PY
