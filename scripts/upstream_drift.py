#!/usr/bin/env python3
"""List what changed upstream since the toolkit last checked its text against each source.

Usage:
  python3 scripts/upstream_drift.py                  # every upstream in toolkit/upstreams.json
  python3 scripts/upstream_drift.py gstack superpowers
  python3 scripts/upstream_drift.py --json
  python3 scripts/upstream_drift.py --externals --since 2026-11-01   # what update.sh would install

For each credited path (taken from skill and rule `sources:`), it asks GitHub (`gh api`, which must
be authenticated) whether the path still exists and which commits touched it after the reviewed
commit's date. A removed path means a credit now points at nothing: re-read and retag it. A
changed path means the port may be stale: re-read the diff, update the skill, then set
reviewed_sha / reviewed_on in toolkit/upstreams.json. Nothing here edits the repo.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "toolkit" / "upstreams.json"
UPSTREAM_RE = re.compile(r"upstream/(\{[^}]+\}|[A-Za-z0-9._-]+)")
VERSION_PREFIX_RE = re.compile(r"^\s+v\d[\w.–—-]*(?=\s|$)")
PATH_STOP_RE = re.compile(r"\s*(?:\(|—|--|\[|upstream/)")
MULTI_PATH_SPLIT_RE = re.compile(r"(?:\s*,\s*(?![^{]*\})|\s+and\s+)")

sys.path.insert(0, str(ROOT / "scripts"))
import check  # noqa: E402


def expand_braces(text: str) -> list[str]:
    """Expand one level of {a,b} groups (repeatedly): x/{a,b}.md -> [x/a.md, x/b.md]."""
    m = re.search(r"\{([^{}]*)\}", text)
    if not m:
        return [text]
    out = []
    for part in m.group(1).split(","):
        out += expand_braces(text[: m.start()] + part.strip() + text[m.end():])
    return out


def glob_root(path: str) -> str:
    """The directory before the first wildcard segment: a/b/*/c.md -> a/b (GitHub has no globs)."""
    if "*" not in path:
        return path
    parts = path.split("/")
    i = next(i for i, part in enumerate(parts) if "*" in part)
    return "/".join(parts[:i])


def credited_paths(sources: list[str]) -> dict[str, set[str]]:
    """upstream name -> repo-relative paths credited in these source strings ("" = whole repo)."""
    out: dict[str, set[str]] = {}
    for src in sources:
        text = check.split_coverage(src)[0]
        text = re.sub(r"\{[^}]*\}", lambda m: re.sub(r",\s+", ",", m.group(0)), text)  # "{a, b}" -> "{a,b}"
        for m in UPSTREAM_RE.finditer(text):
            names = expand_braces(m.group(1))
            tail = text[m.end() :]
            stop = PATH_STOP_RE.search(tail)
            head = tail[: stop.start()] if stop else tail
            raw_tokens: list[str] = []
            if head.startswith("/"):
                raw_tokens = [t.strip() for t in MULTI_PATH_SPLIT_RE.split(head[1:]) if t.strip()]
            else:
                vm = VERSION_PREFIX_RE.match(head)
                after_ver = head[vm.end() :].strip() if vm else ""
                if after_ver:
                    raw_tokens = [t.strip() for t in MULTI_PATH_SPLIT_RE.split(after_ver) if t.strip()]
            paths: list[str] = []
            for tok in raw_tokens:
                tok = tok.lstrip("/").rstrip(".,;")
                if not tok:
                    continue
                for expanded in expand_braces(tok):
                    paths.append(glob_root(expanded.rstrip(".,;")))
            if not paths:
                paths = [""]
            for n in names:
                out.setdefault(n, set()).update(paths)
    return out


def all_sources() -> list[str]:
    errors: list[str] = []
    srcs: list[str] = []
    for smd in sorted((ROOT / "toolkit").glob("*/skills/*/SKILL.md")):
        fm = check.parse_skill_frontmatter(smd, errors)
        srcs += [str(s) for s in fm.get("sources", []) or []]
    for items in check.parse_rule_sources(ROOT / "toolkit" / "rules" / "sources.yaml", errors).values():
        srcs += items
    return srcs


def github_http_api(args: list[str]) -> tuple[int, str]:
    """Public GitHub REST API fallback via urllib.request (uses GITHUB_TOKEN / GH_TOKEN if set)."""
    endpoint = next((a for a in args if not a.startswith("-")), "")
    if not endpoint:
        return 1, "missing endpoint"
    url = f"https://api.github.com/{endpoint.lstrip('/')}"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "ai-toolkit-upstream-drift",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(url, headers=headers)
    try:
        with urlopen(req, timeout=15) as resp:  # noqa: S310
            return 0, resp.read().decode("utf-8", errors="replace")
    except HTTPError as e:
        body = e.read().decode("utf-8", errors="replace") if e.fp else str(e)
        return 1, f"HTTP {e.code}: {body[:120]}"
    except (URLError, OSError, TimeoutError) as e:
        return 1, str(e)[:120]


def gh(args: list[str]) -> tuple[int, str]:
    if shutil.which("gh"):
        p = subprocess.run(["gh", "api", *args], capture_output=True, text=True)
        if p.returncode == 0:
            return 0, p.stdout
        err = p.stderr or ""
        if re.search(r"HTTP 404|\b404\b|Not Found", err, re.I):
            return p.returncode, err
    return github_http_api(args)


def _format_commit(c: dict) -> dict:
    return {
        "sha": c["sha"][:10],
        "date": c["commit"]["committer"]["date"][:10],
        "subject": c["commit"]["message"].splitlines()[0][:90],
    }


def drift(name: str, entry: dict, paths: set[str], api=gh) -> dict:
    repo = entry.get("repo")
    if not repo:
        return {"upstream": name, "status": "unlocatable", "note": entry.get("note", "")}
    since = entry.get("reviewed_on")
    base = entry.get("reviewed_sha")
    report = {"upstream": name, "repo": repo, "reviewed_on": since, "paths": []}
    compare = None
    if base:
        # exact: everything after the reviewed commit, not after the review date
        code, body = api([f"repos/{repo}/compare/{base}...HEAD"])
        if code == 0:
            compare = json.loads(body or "{}")
        else:
            report["error"] = body.strip()[:120]
    since_date = (
        (compare or {}).get("base_commit", {}).get("commit", {}).get("committer", {}).get("date")
        or (f"{since}T00:00:00Z" if since else "")
    )
    for path in sorted(paths):
        row: dict = {"path": path or "(whole repo)"}
        if path:
            code, body = api([f"repos/{repo}/contents/{path}", "--silent"])
            if code == 0:
                row["exists"] = True
            elif re.search(r"HTTP 404|\b404\b|Not Found", body or "", re.I):
                row["exists"] = False
            else:
                row["exists"] = None
                row["error"] = (body or "contents check failed").strip()[:120]
        truncated = compare is not None and len(compare.get("files", [])) >= 300
        if base:
            if compare is None:
                row["error"] = report.get("error", "compare failed")
            else:
                touched = truncated or any(
                    not path or f["filename"] == path or f["filename"].startswith(path.rstrip("/") + "/")
                    for f in compare.get("files", [])
                )
                if not touched:
                    row["commits"] = []
                elif path:
                    # Query path-scoped commits so unrelated repo commits are never misattributed to this path.
                    q = f"repos/{repo}/commits?per_page=10"
                    if since_date:
                        q += f"&since={since_date}"
                    q += f"&path={path}"
                    code, body = api([q])
                    if code != 0:
                        row["error"] = body.strip()[:120]
                    else:
                        row["commits"] = [
                            _format_commit(c)
                            for c in json.loads(body or "[]")
                            if c.get("sha") != base
                        ]
                        if not row["commits"] and not truncated:
                            # Merged PR branch commits can carry author/committer dates older than `since_date`.
                            compare_commits = compare.get("commits", [])
                            if compare_commits:
                                row["commits"] = [_format_commit(compare_commits[-1])]
                else:
                    row["commits"] = [_format_commit(c) for c in compare.get("commits", [])][-10:]
        else:
            q = f"repos/{repo}/commits?per_page=10" + (f"&path={path}" if path else "")
            code, body = api([q])
            if code != 0:
                row["error"] = body.strip()[:120]
            else:
                row["commits"] = [_format_commit(c) for c in json.loads(body or "[]")]
        report["paths"].append(row)
    retired = entry.get("retired_paths", {})
    for r in report["paths"]:
        if r.get("exists") is False:
            reason = retired.get(r["path"])
            if reason is None:
                reason = next(
                    (val for rp, val in retired.items() if r["path"].startswith(rp.rstrip("/") + "/")),
                    None,
                )
            if reason is not None:
                r["exists"], r["retired"] = None, reason
    removed = [r["path"] for r in report["paths"] if r.get("exists") is False]
    changed = [r["path"] for r in report["paths"] if r.get("commits")]
    errored = [r["path"] for r in report["paths"] if r.get("error")]
    report["status"] = ("removed paths" if removed else "error" if errored else "changed" if changed else
                        "unreviewed baseline" if not base else "unchanged")
    return report


def _external_watches(path: Path) -> dict[str, list[str]]:
    watches: dict[str, list[str]] = {}
    cur_name: str | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("- name:"):
            cur_name = check.strip_inline_comment(line.split(":", 1)[1])
        elif cur_name and line.startswith("  watch:"):
            val = check.strip_inline_comment(line.split(":", 1)[1])
            watches[cur_name] = [p.strip() for p in val.split(",") if p.strip()]
    return watches


def external_changes(since: str, api=gh, include_optional: bool = False) -> list[dict]:
    """For each external: latest release and commits since `since` (filtered by watch: when set)."""
    errors: list[str] = []
    ext_path = ROOT / "toolkit" / "external.yaml"
    watches = _external_watches(ext_path)
    targets = []
    for e in check.parse_external_yaml(ext_path, errors):
        if not include_optional and str(e.get("optional", "")).lower() == "true":
            continue
        m = re.search(r"github\.com/([^/\s]+/[^/\s]+?)(?:\.git)?/?$", e.get("repo", ""))
        if m:
            targets.append((e, m.group(1), watches.get(e["name"], [])))

    def _check_one(item: tuple[dict, str, list[str]]) -> dict:
        e, repo, watch_paths = item
        row: dict = {"name": e["name"], "repo": repo}
        code, body = api([f"repos/{repo}/releases/latest"])
        if code == 0:
            rel = json.loads(body or "{}")
            row["release"] = {
                "tag": rel.get("tag_name"),
                "date": (rel.get("published_at") or "")[:10],
                "notes": (rel.get("body") or "").strip().splitlines()[:3],
            }
        commits: list[dict] = []
        seen_keys: set[tuple[str, str]] = set()
        paths_to_query = watch_paths or [""]
        for wp in paths_to_query:
            q = f"repos/{repo}/commits?per_page=10&since={since}T00:00:00Z" + (f"&path={wp}" if wp else "")
            code, body = api([q])
            if code != 0:
                row["error"] = body.strip()[:120]
            else:
                for c in json.loads(body or "[]"):
                    entry_c = {
                        "date": c["commit"]["committer"]["date"][:10],
                        "subject": c["commit"]["message"].splitlines()[0][:90],
                    }
                    k = (c.get("sha", ""), entry_c["subject"])
                    if k not in seen_keys:
                        seen_keys.add(k)
                        commits.append(entry_c)
        row["commits"] = commits
        return row

    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        return list(ex.map(_check_one, targets))


def main(argv: list[str] | None = None, api=gh) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("names", nargs="*")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--externals", action="store_true", help="report installed externals instead of credits")
    ap.add_argument("--include-optional", action="store_true", help="include optional: true entries with --externals")
    ap.add_argument("--since", default="", help="YYYY-MM-DD for --externals (default: 30 days ago)")
    a = ap.parse_args(argv)
    if a.externals:
        from datetime import date, timedelta
        since = a.since or (date.today() - timedelta(days=30)).isoformat()
        rows = external_changes(since, api, include_optional=a.include_optional)
        if a.json:
            print(json.dumps(rows, indent=2))
        for r in rows if not a.json else []:
            rel = r.get("release") or {}
            head = f"{rel.get('tag')} ({rel.get('date')})" if rel else "no release"
            err = f"  ERROR {r['error']}" if r.get("error") else ""
            print(f"{r['name']:28} {r['repo']}  latest {head}  {len(r['commits'])} commit(s) since {since}{err}")
            for line in rel.get("notes", []) if rel.get("date", "") >= since else []:
                print(f"    | {line[:110]}")
            for c in r["commits"][:3]:
                print(f"    {c['date']} {c['subject']}")
        return 1 if any(r.get("error") for r in rows) else 0
    lock = json.loads(LOCK.read_text(encoding="utf-8"))["upstreams"]
    credited = credited_paths(all_sources())
    names = a.names or sorted(credited)
    unknown = [n for n in names if n not in lock]
    if unknown:
        print(f"error: not in toolkit/upstreams.json: {', '.join(unknown)}", file=sys.stderr)
        return 2
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        reports = list(ex.map(lambda n: drift(n, lock[n], credited.get(n, {""}), api), names))
    if a.json:
        print(json.dumps(reports, indent=2))
    else:
        for r in reports:
            print(f"{r['status']:20} {r['upstream']}  ({r.get('repo')}, reviewed {r.get('reviewed_on')})")
            for p in r.get("paths", []):
                if p.get("exists") is False:
                    print(f"    REMOVED  {p['path']}")
                if p.get("retired"):
                    print(f"    retired (acknowledged) {p['path']}: {p['retired']}")
                for c in p.get("commits", [])[:5]:
                    print(f"    {c['date']} {c['sha']} {p['path']}: {c['subject']}")
                if p.get("error"):
                    print(f"    error {p['path']}: {p['error']}")
    return 1 if any(r["status"] in ("removed paths", "error") for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
