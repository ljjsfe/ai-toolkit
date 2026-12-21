"""Shared helpers for external hidden graders (never inside eval workspaces)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

EVAL_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = EVAL_ROOT.parent.parent
SPEC_CHECK = REPO_ROOT / "toolkit" / "engineering" / "skills" / "spec" / "scripts" / "spec_check.py"
CHECK_INDEXES = REPO_ROOT / "toolkit" / "engineering" / "skills" / "spec" / "scripts" / "check_indexes.py"
DEAL_CALC = REPO_ROOT / "toolkit" / "career" / "skills" / "negotiation" / "scripts" / "deal_calc.py"
LAUNCH_AUDIT = REPO_ROOT / "toolkit" / "product" / "skills" / "gtm-launch" / "scripts" / "launch_audit.py"


def run_tool(argv: list[str], cwd: Path, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False)


def git_base_ref(ws: Path) -> str | None:
    for ref in ("eval-seed-base", "HEAD"):
        r = run_tool(["git", "rev-parse", "--verify", "--quiet", ref], ws)
        if r.returncode == 0:
            return ref
    return None


def git_changed_files(ws: Path) -> set[str]:
    """Return paths modified, added, or untracked relative to the seed base commit."""
    changed: set[str] = set()
    base = git_base_ref(ws)
    if base:
        r_diff = run_tool(["git", "diff", "--name-only", base], ws)
        if r_diff.returncode == 0:
            changed.update(ln.strip() for ln in r_diff.stdout.splitlines() if ln.strip())
    r_untracked = run_tool(["git", "ls-files", "--others", "--exclude-standard"], ws)
    if r_untracked.returncode == 0:
        changed.update(ln.strip() for ln in r_untracked.stdout.splitlines() if ln.strip())
    return {
        p for p in changed
        if "__pycache__/" not in p and not p.endswith((".pyc", ".pyo"))
    }


def read_agent_response() -> str:
    """Read the arm's saved response text (sibling of EVAL_TRACE_FILE) when present."""
    trace = os.environ.get("EVAL_TRACE_FILE")
    if trace:
        resp = Path(trace).with_name("response.txt")
        if resp.is_file():
            return resp.read_text(encoding="utf-8", errors="replace")
    return ""


def finish(task: str, failures: list[str], details: dict | None = None) -> int:
    payload = {
        "task": task,
        "passed": not failures,
        "failures": failures,
        "details": details or {},
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    trace = os.environ.get("EVAL_TRACE_FILE")
    if trace:
        try:
            Path(trace).with_name("grader_result.json").write_text(text + "\n", encoding="utf-8")
        except OSError:
            pass
    print(text)
    if failures:
        for f in failures:
            print(f"FAIL [{task}]: {f}", file=sys.stderr)
        return 1
    return 0
