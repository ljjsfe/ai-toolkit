#!/usr/bin/env python3
"""Zero-dependency eval runner for agent-evals. It runs commands you supply; it never calls a
model itself.

Usage (all output is JSON):
  eval_run.py validate TASK.json
  eval_run.py run TASK.json --out DIR [--runs N] [--k K] [--seed S] [--keep]
  eval_run.py iterate TASK.json --arm NAME --out DIR [--max-iter N] [--patience P] [--keep]
  eval_run.py report DIR/results.json [--k K]
  eval_run.py compare DIR/results.json [--baseline ARM] [--candidate ARM] [--k K]

TASK.json (see references/eval-task-format.md for every field):
  {"name": "add-retry", "runs": 3, "timeout_s": 900,
   "workspace": {"repo": "/abs/repo", "commit": "abc1234"}  |  {"fixture": "/abs/dir"}  |  {},
   "arms": [{"name": "baseline", "command": ["claude", "-p", "..."]}, ...],
   "checks": [{"type": "command", "command": ["pytest", "-q"], "expect_exit": 0},
              {"type": "file_exists", "path": "src/x.py"},
              {"type": "file_contains", "path": "src/x.py", "pattern": "backoff"},
              {"type": "file_absent", "path": "NOTES.md"},
              {"type": "stdout_contains", "pattern": "DONE"}],
   "judge": {"command": ["python3", "/abs/hidden/judge.py"], "threshold": 7.0,
             "rubric": [{"name": "correctness", "weight": 0.6}, {"name": "clarity", "weight": 0.4}]}}

Commands are argv lists, run without a shell, with the run's workspace as cwd. Each command gets
EVAL_WORKDIR, EVAL_ARM, EVAL_RUN_ID, EVAL_USAGE_FILE and (iterate only) EVAL_FEEDBACK_FILE in its
environment. An arm that writes {"input_tokens", "output_tokens", "cost_usd"} JSON to
EVAL_USAGE_FILE gets those recorded; nothing is estimated.

The judge command prints JSON {"criteria": {"<name>": {"justification": "...", "score": N}}} and
exits 0 within timeout_s; a non-zero exit or a timeout fails the judge whatever it printed.
A criterion without a non-empty justification, or with a score outside the rubric scale, fails
the judge. The weighted score is sum(weight*score)/sum(weight).

A run passes only when every deterministic check passes and, if a judge is set, the weighted
score reaches the threshold. Exit code: 0 ok, 1 task error or refused, 2 usage error.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import math
import os
import random
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

CHECK_TYPES = {"command", "file_exists", "file_contains", "file_absent", "stdout_contains"}
PROBE_TYPES = {"sequence", "absent", "count"}
PROBE_SOURCES = {"trace_or_stdout", "trace", "stdout", "stderr", "file"}
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
OUTPUT_CAP = 200_000  # bytes of stdout/stderr kept per command


class TaskError(ValueError):
    pass


# ---------------------------------------------------------------- task file

def _argv(value: object, where: str) -> list[str]:
    if not isinstance(value, list) or not value or not all(isinstance(a, str) and a for a in value):
        raise TaskError(f"{where}: command must be a non-empty list of strings (argv, no shell)")
    return list(value)


def _rel_path(value: object, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise TaskError(f"{where}: path must be a non-empty string")
    p = Path(value)
    if p.is_absolute() or ".." in p.parts:
        raise TaskError(f"{where}: path must be relative to the workspace and contain no '..'")
    return value


def _expand_task_dir(obj: object, task_dir: str) -> object:
    if isinstance(obj, str):
        return obj.replace("${TASK_DIR}", task_dir)
    if isinstance(obj, list):
        return [_expand_task_dir(item, task_dir) for item in obj]
    if isinstance(obj, dict):
        return {k: _expand_task_dir(v, task_dir) for k, v in obj.items()}
    return obj


def load_task(path: str | Path) -> dict:
    p = Path(path).resolve()
    raw = p.read_bytes()
    try:
        task = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TaskError(f"task file is not valid JSON: {exc}") from None
    if not isinstance(task, dict):
        raise TaskError("task file must be a JSON object")
    task = _expand_task_dir(task, str(p.parent))
    validate(task)
    task = dict(task)
    task["_sha256"] = hashlib.sha256(raw).hexdigest()
    return task


def validate(task: dict) -> None:
    if not isinstance(task.get("name"), str) or not NAME_RE.match(task["name"]):
        raise TaskError("name: required, letters/digits/._- only, at most 64 chars")
    runs = task.get("runs", 3)
    if not isinstance(runs, int) or not 1 <= runs <= 100:
        raise TaskError("runs: integer 1..100")
    timeout = task.get("timeout_s", 900)
    if not isinstance(timeout, (int, float)) or timeout <= 0:
        raise TaskError("timeout_s: positive number")
    ws = task.get("workspace", {})
    if not isinstance(ws, dict) or ("repo" in ws and "fixture" in ws):
        raise TaskError("workspace: an object with either repo (+ optional commit) or fixture, not both")
    for key in ("repo", "fixture"):
        if key in ws and not (isinstance(ws[key], str) and Path(ws[key]).is_dir()):
            raise TaskError(f"workspace.{key}: must be an existing directory")
    arms = task.get("arms")
    if not isinstance(arms, list) or not arms:
        raise TaskError("arms: a non-empty list")
    names = set()
    for i, arm in enumerate(arms):
        if not isinstance(arm, dict) or not isinstance(arm.get("name"), str) or not NAME_RE.match(arm["name"]):
            raise TaskError(f"arms[{i}].name: required, letters/digits/._- only")
        if arm["name"] in names:
            raise TaskError(f"arms[{i}].name: duplicate {arm['name']!r}")
        names.add(arm["name"])
        _argv(arm.get("command"), f"arms[{i}]")
    checks = task.get("checks")
    if not isinstance(checks, list) or not checks:
        raise TaskError("checks: at least one deterministic check is required")
    for i, chk in enumerate(checks):
        where = f"checks[{i}]"
        if not isinstance(chk, dict) or chk.get("type") not in CHECK_TYPES:
            raise TaskError(f"{where}.type: one of {sorted(CHECK_TYPES)}")
        if chk["type"] == "command":
            _argv(chk.get("command"), where)
            if "expect_exit" in chk:
                ex = chk["expect_exit"]
                if isinstance(ex, bool) or not isinstance(ex, int):
                    raise TaskError(f"{where}.expect_exit: integer required")
        if chk["type"] in {"file_exists", "file_contains", "file_absent"}:
            _rel_path(chk.get("path"), where)
        if chk["type"] in {"file_contains", "stdout_contains"}:
            try:
                re.compile(chk.get("pattern", ""))
            except (re.error, TypeError):
                raise TaskError(f"{where}.pattern: a valid regular expression") from None
            if not chk.get("pattern"):
                raise TaskError(f"{where}.pattern: required")
    judge = task.get("judge")
    if judge is not None:
        if not isinstance(judge, dict):
            raise TaskError("judge: an object")
        _argv(judge.get("command"), "judge")
        rubric = judge.get("rubric")
        if not isinstance(rubric, list) or not rubric:
            raise TaskError("judge.rubric: a non-empty list of {name, weight}")
        for j, crit in enumerate(rubric):
            if not isinstance(crit, dict) or not isinstance(crit.get("name"), str) or not crit["name"]:
                raise TaskError(f"judge.rubric[{j}].name: required")
            w = crit.get("weight")
            if isinstance(w, bool) or not isinstance(w, (int, float)) or w <= 0:
                raise TaskError(f"judge.rubric[{j}].weight: positive number")
        raw_scale = judge.get("scale", [1, 5])
        if (
            not isinstance(raw_scale, (list, tuple))
            or len(raw_scale) != 2
            or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in raw_scale)
            or raw_scale[0] >= raw_scale[1]
        ):
            raise TaskError("judge.scale: a 2-number [lo, hi] pair with lo < hi")
        lo, hi = raw_scale
        thr = judge.get("threshold")
        if isinstance(thr, bool) or not isinstance(thr, (int, float)) or not lo <= thr <= hi:
            raise TaskError(f"judge.threshold: a number on the scale {lo}..{hi}")
    probes = task.get("probes")
    if probes is not None:
        if not isinstance(probes, list):
            raise TaskError("probes: must be a list of probe objects")
        pnames: set[str] = set()
        for i, pr in enumerate(probes):
            where = f"probes[{i}]"
            if not isinstance(pr, dict) or not isinstance(pr.get("name"), str) or not NAME_RE.match(pr["name"]):
                raise TaskError(f"{where}.name: required, letters/digits/._- only")
            if pr["name"] in pnames:
                raise TaskError(f"{where}.name: duplicate {pr['name']!r}")
            pnames.add(pr["name"])
            ptype = pr.get("type")
            if ptype not in PROBE_TYPES:
                raise TaskError(f"{where}.type: one of {sorted(PROBE_TYPES)}")
            src = pr.get("source", "trace_or_stdout")
            if src not in PROBE_SOURCES:
                raise TaskError(f"{where}.source: one of {sorted(PROBE_SOURCES)}")
            if src == "file":
                _rel_path(pr.get("path"), where)
            if ptype == "sequence":
                ev = pr.get("events")
                if not isinstance(ev, list) or not ev or not all(isinstance(x, str) and x for x in ev):
                    raise TaskError(f"{where}.events: non-empty list of regex strings")
                for pat in ev:
                    try:
                        re.compile(pat)
                    except re.error:
                        raise TaskError(f"{where}.events: invalid regex {pat!r}") from None
            else:
                pat = pr.get("pattern")
                if not isinstance(pat, str) or not pat:
                    raise TaskError(f"{where}.pattern: required regex string")
                try:
                    re.compile(pat)
                except re.error:
                    raise TaskError(f"{where}.pattern: invalid regex {pat!r}") from None
                if ptype == "count":
                    pmin = pr.get("min", 0)
                    pmax = pr.get("max")
                    if isinstance(pmin, bool) or not isinstance(pmin, int) or pmin < 0:
                        raise TaskError(f"{where}.min: non-negative integer")
                    if pmax is not None and (isinstance(pmax, bool) or not isinstance(pmax, int) or pmax < pmin):
                        raise TaskError(f"{where}.max: integer >= min")


# ---------------------------------------------------------------- workspaces

def make_workspace(task: dict, run_id: str) -> tuple[Path, callable]:
    ws = task.get("workspace", {})
    base = Path(tempfile.mkdtemp(prefix=f"eval-{task['name']}-{run_id}-"))
    if "repo" in ws:
        target = base / "wt"
        commit = ws.get("commit", "HEAD")
        made = subprocess.run(["git", "-C", ws["repo"], "worktree", "add", "--detach", str(target), commit],
                              capture_output=True, text=True)
        if made.returncode != 0:
            shutil.rmtree(base, ignore_errors=True)
            raise TaskError(f"git worktree add failed for commit {commit!r}: {made.stderr.strip()[:200]}")

        def cleanup() -> None:
            subprocess.run(["git", "-C", ws["repo"], "worktree", "remove", "--force", str(target)],
                           capture_output=True, text=True)
            shutil.rmtree(base, ignore_errors=True)
        return target, cleanup
    target = base / "ws"
    if "fixture" in ws:
        shutil.copytree(ws["fixture"], target, symlinks=True)
    else:
        target.mkdir()
    return target, lambda: shutil.rmtree(base, ignore_errors=True)


def prepare_arm_command(argv: list[str], isolate_home: bool) -> list[str]:
    """Adjust arm argv for isolated headless runs (e.g. Codex hook trust bypass)."""
    cmd = list(argv)
    if (
        isolate_home
        and cmd
        and Path(cmd[0]).name == "codex"
        and "--dangerously-bypass-hook-trust" not in cmd
    ):
        insert_at = 2 if len(cmd) >= 2 and cmd[1] == "exec" else 1
        cmd.insert(insert_at, "--dangerously-bypass-hook-trust")
    return cmd


def make_isolated_home(arm: dict, run_id: str) -> tuple[Path, callable]:
    """Create a clean (or arm-templated) temporary HOME directory for one run."""
    base = Path(tempfile.mkdtemp(prefix=f"eval-home-{arm['name']}-{run_id}-"))
    tpl = arm.get("home_template")
    if isinstance(tpl, str) and Path(tpl).is_dir():
        shutil.copytree(tpl, base, dirs_exist_ok=True, symlinks=True)
    return base, lambda: shutil.rmtree(base, ignore_errors=True)


def run_cmd(argv: list[str], cwd: Path, env: dict, timeout: float) -> dict:
    """Run argv (never through a shell) in its own process group; a timeout kills the whole group."""
    start = time.monotonic()
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True)
    except OSError as exc:
        out, err, code, timed_out = b"", f"could not start: {exc.strerror}".encode(), None, False
    else:
        try:
            out, err = proc.communicate(timeout=timeout)
            code, timed_out = proc.returncode, False
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, AttributeError):
                proc.kill()
            out, err = proc.communicate()
            code, timed_out = None, True
    return {
        "exit": code,
        "timed_out": timed_out,
        "seconds": round(time.monotonic() - start, 3),
        "stdout": out[:OUTPUT_CAP].decode("utf-8", "replace"),
        "stderr": err[:OUTPUT_CAP].decode("utf-8", "replace"),
    }


# ---------------------------------------------------------------- grading

def apply_checks(checks: list[dict], ws: Path, arm_stdout: str, env: dict, timeout: float) -> list[dict]:
    results = []
    for chk in checks:
        kind = chk["type"]
        res = {"type": kind}
        if kind == "command":
            r = run_cmd(chk["command"], ws, env, timeout)
            res.update(command=chk["command"], exit=r["exit"], passed=r["exit"] == chk.get("expect_exit", 0))
        elif kind == "stdout_contains":
            res.update(pattern=chk["pattern"], passed=re.search(chk["pattern"], arm_stdout) is not None)
        else:
            target = ws / chk["path"]
            res["path"] = chk["path"]
            if kind == "file_exists":
                res["passed"] = target.is_file()
            elif kind == "file_absent":
                res["passed"] = not target.exists()
            else:
                text = target.read_text("utf-8", "replace") if target.is_file() else ""
                res.update(pattern=chk["pattern"], passed=re.search(chk["pattern"], text) is not None)
        results.append(res)
    return results


def score_judge(judge: dict, raw_stdout: str) -> dict:
    """Parse the judge's JSON and compute the weighted score. Rejects skipped stubs and missing justifications."""
    lo, hi = judge.get("scale", [1, 5])
    try:
        data = json.loads(raw_stdout)
        if not isinstance(data, dict):
            raise TypeError
    except (json.JSONDecodeError, TypeError):
        return {"ok": False, "passed": False, "error": "judge output is not {\"criteria\": {...}} JSON"}
    status = str(data.get("status") or "").strip().lower()
    if data.get("skipped") is True or status in ("skipped", "offline", "unavailable"):
        return {"ok": False, "skipped": True, "passed": False, "error": f"judge reported {status or 'skipped'}"}
    crits = data.get("criteria")
    if not isinstance(crits, dict):
        return {"ok": False, "passed": False, "error": "judge output is not {\"criteria\": {...}} JSON"}
    total = weight_sum = 0.0
    per = {}
    for crit in judge["rubric"]:
        entry = crits.get(crit["name"])
        if not isinstance(entry, dict):
            return {"ok": False, "error": f"criterion {crit['name']!r} missing"}
        just, score = entry.get("justification"), entry.get("score")
        if not isinstance(just, str) or not just.strip():
            return {"ok": False, "error": f"criterion {crit['name']!r} has no justification"}
        if isinstance(score, bool) or not isinstance(score, (int, float)) or not lo <= score <= hi:
            return {"ok": False, "error": f"criterion {crit['name']!r} score outside {lo}..{hi}"}
        per[crit["name"]] = {"score": score, "weight": crit["weight"], "justification": just}
        total += crit["weight"] * score
        weight_sum += crit["weight"]
    weighted = round(total / weight_sum, 4)
    return {"ok": True, "weighted": weighted, "passed": weighted >= judge["threshold"], "criteria": per}


def grader_files(task: dict) -> list[Path]:
    """Absolute paths of existing files named in check and judge commands (the scripts that grade)."""
    argvs = [c["command"] for c in task["checks"] if c["type"] == "command"]
    if task.get("judge"):
        argvs.append(task["judge"]["command"])
    return sorted({Path(a) for argv in argvs for a in argv if os.path.isabs(a) and os.path.isfile(a)})


def fingerprint(paths: list[Path]) -> dict[str, str]:
    out = {}
    for p in paths:
        try:
            out[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            out[str(p)] = "unreadable"
    return out


def apply_probes(probes: list[dict], ws: Path, arm_result: dict, trace_file: Path | None) -> list[dict]:
    """Evaluate behavioral trajectory probes (sequence, absent, count) over trace/stdout/file."""
    results: list[dict] = []
    trace_text = trace_file.read_text("utf-8", "replace") if (trace_file and trace_file.is_file()) else None
    for pr in probes:
        src = pr.get("source", "trace_or_stdout")
        if src == "trace":
            haystack = trace_text or ""
        elif src == "trace_or_stdout":
            haystack = trace_text if trace_text is not None else arm_result.get("stdout", "")
        elif src == "stdout":
            haystack = arm_result.get("stdout", "")
        elif src == "stderr":
            haystack = arm_result.get("stderr", "")
        else:
            p = ws / pr["path"]
            haystack = p.read_text("utf-8", "replace") if p.is_file() else ""

        ptype = pr["type"]
        res: dict = {"name": pr["name"], "type": ptype, "source": src}
        if ptype == "sequence":
            pos = 0
            matched_positions: list[int] = []
            ok = True
            for pat in pr["events"]:
                m = re.search(pat, haystack[pos:])
                if m is None:
                    ok = False
                    break
                matched_positions.append(pos + m.start())
                pos += m.end()
            res.update(passed=ok, matched_offsets=matched_positions)
        elif ptype == "absent":
            m = re.search(pr["pattern"], haystack)
            res.update(passed=m is None)
        else:
            cnt = len(re.findall(pr["pattern"], haystack))
            pmin = pr.get("min", 0)
            pmax = pr.get("max")
            ok = cnt >= pmin and (pmax is None or cnt <= pmax)
            res.update(passed=ok, count=cnt)
        results.append(res)
    return results


def grade(
    task: dict,
    ws: Path,
    arm_result: dict,
    env: dict,
    before: dict[str, str] | None = None,
    trace_file: Path | None = None,
) -> dict:
    """Grade a finished arm. If a grader file differs from the baseline `before`, the run is void.

    `before` is one fingerprint taken before the whole batch (or iterate loop), never re-taken per run,
    so a grader corrupted in an earlier run cannot become the next run's baseline."""
    if before is not None:
        changed = [p for p, h in fingerprint([Path(x) for x in before]).items() if h != before[p]]
        if changed:
            return {"checks": [], "deterministic_pass": False, "passed": False,
                    "void": "grader files changed during the arm's run: " + ", ".join(changed)}
    if arm_result.get("timed_out"):
        out: dict = {"checks": [], "deterministic_pass": False, "failure_class": "timeout", "passed": False}
        if task.get("judge"):
            out["judge"] = {"ok": False, "skipped": True, "error": "skipped judge because arm timed out"}
        return out
    timeout = task.get("timeout_s", 900)
    checks = apply_checks(task["checks"], ws, arm_result["stdout"], env, timeout)
    det_pass = all(c["passed"] for c in checks) and arm_result["exit"] == 0
    out = {"checks": checks, "deterministic_pass": det_pass}
    probes_cfg = task.get("probes") or []
    probes_pass = True
    if probes_cfg:
        probe_results = apply_probes(probes_cfg, ws, arm_result, trace_file)
        probes_pass = all(p["passed"] for p in probe_results)
        out["probes"] = probe_results
        out["probes_pass"] = probes_pass
    if task.get("judge"):
        j = run_cmd(task["judge"]["command"], ws, env, timeout)
        if j["timed_out"]:
            out["judge"] = {"ok": False, "error": f"judge timed out after {timeout}s"}
        elif j["exit"] != 0:
            out["judge"] = {"ok": False, "error": f"judge exited {j['exit']}, not 0"}
        else:
            out["judge"] = score_judge(task["judge"], j["stdout"])
        out["judge"]["stderr_tail"] = j["stderr"][-2000:]
    out["passed"] = det_pass and probes_pass and (not task.get("judge") or out["judge"].get("passed", False))
    return out


def read_usage(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    keep = {k: data[k] for k in ("input_tokens", "output_tokens", "cost_usd")
            if isinstance(data.get(k), (int, float)) and not isinstance(data.get(k), bool)}
    return keep or None


# ---------------------------------------------------------------- metrics

def pass_at_k(n: int, c: int, k: int) -> float | None:
    """Unbiased estimate of P(at least one of k tries passes) from c passes in n runs."""
    if k > n:
        return None
    if n - c < k:
        return 1.0
    return 1.0 - math.comb(n - c, k) / math.comb(n, k)


def pass_hat_k(n: int, c: int, k: int) -> float | None:
    """Estimate of P(all k tries pass) from c passes in n runs."""
    if k > n:
        return None
    return math.comb(c, k) / math.comb(n, k)


def spread(values: list[float]) -> dict | None:
    if not values:
        return None
    return {"min": min(values), "median": statistics.median(values), "max": max(values), "n": len(values)}


def summarise(runs: list[dict], k: int) -> dict:
    arms: dict[str, list[dict]] = {}
    for r in runs:
        arms.setdefault(r["arm"], []).append(r)
    summary = {}
    for arm, rs in sorted(arms.items()):
        n, c = len(rs), sum(1 for r in rs if r["passed"])
        tokens = [u["input_tokens"] + u["output_tokens"] for r in rs
                  if (u := r.get("usage")) and "input_tokens" in u and "output_tokens" in u]
        costs = [r["usage"]["cost_usd"] for r in rs if r.get("usage") and "cost_usd" in r["usage"]]
        scores = [r["grade"]["judge"]["weighted"] for r in rs
                  if r["grade"].get("judge", {}).get("ok")]
        summary[arm] = {
            "n": n, "passes": c, "pass_rate": round(c / n, 4), "k": k,
            "pass_at_k": pass_at_k(n, c, k), "pass_hat_k": pass_hat_k(n, c, k),
            "seconds": spread([r["arm_result"]["seconds"] for r in rs]),
            "tokens": spread(tokens), "cost_usd": spread(costs), "judge_weighted": spread(scores),
            "timeouts": sum(1 for r in rs if r["arm_result"]["timed_out"]),
        }
        probe_stats: dict[str, list[bool]] = {}
        for r in rs:
            for pr in r.get("grade", {}).get("probes", []) or []:
                probe_stats.setdefault(pr["name"], []).append(bool(pr.get("passed")))
        if probe_stats:
            summary[arm]["probes"] = {
                pname: {"n": len(vals), "passes": sum(vals), "pass_rate": round(sum(vals) / len(vals), 4)}
                for pname, vals in sorted(probe_stats.items())
            }
    return summary


def compare_results(doc: dict, baseline: str | None, candidate: str | None, k: int) -> dict:
    """Paired contrastive trajectory and metric diff between baseline and candidate arms."""
    if doc.get("mode") != "run":
        raise TaskError("compare reads results.json from a run, not an iterate")
    summary = summarise(doc["runs"], k)
    arms = sorted(summary)
    if len(arms) < 2:
        raise TaskError("compare requires at least 2 arms in results.json")
    base = baseline or arms[0]
    cand = candidate or next((a for a in arms if a != base), None)
    if base not in summary:
        raise TaskError(f"baseline arm {base!r} not found (available: {arms})")
    if cand not in summary or cand == base:
        raise TaskError(f"candidate arm {cand!r} invalid (available: {arms})")
    sb, sc = summary[base], summary[cand]

    def _med(s: dict, key: str) -> float | None:
        v = s.get(key)
        return float(v["median"]) if isinstance(v, dict) and v.get("median") is not None else None

    b_tok, c_tok = _med(sb, "tokens"), _med(sc, "tokens")
    b_sec, c_sec = _med(sb, "seconds"), _med(sc, "seconds")
    b_cost, c_cost = _med(sb, "cost_usd"), _med(sc, "cost_usd")
    b_j, c_j = _med(sb, "judge_weighted"), _med(sc, "judge_weighted")

    # Per-probe pass-rate divergence
    bp = sb.get("probes") or {}
    cp = sc.get("probes") or {}
    probe_diffs: dict[str, dict] = {}
    gained_probes: list[str] = []
    regressed_probes: list[str] = []
    for pname in sorted(set(bp) | set(cp)):
        br = bp.get(pname, {}).get("pass_rate", 0.0)
        cr = cp.get(pname, {}).get("pass_rate", 0.0)
        delta = round(cr - br, 4)
        probe_diffs[pname] = {"baseline": br, "candidate": cr, "delta": delta}
        if delta > 0:
            gained_probes.append(pname)
        elif delta < 0:
            regressed_probes.append(pname)

    # Per-check pass-rate divergence (indexed by check position/type)
    def _check_rates(arm_name: str) -> dict[str, float]:
        rs = [r for r in doc["runs"] if r["arm"] == arm_name]
        buckets: dict[str, list[bool]] = {}
        for r in rs:
            for idx, chk in enumerate(r.get("grade", {}).get("checks", []) or []):
                lbl = f"{idx}:{chk.get('type')}:{chk.get('path') or chk.get('pattern') or 'cmd'}"
                buckets.setdefault(lbl, []).append(bool(chk.get("passed")))
        return {lbl: round(sum(v) / len(v), 4) for lbl, v in buckets.items()}

    bc, cc = _check_rates(base), _check_rates(cand)
    check_diffs = {
        lbl: {"baseline": bc.get(lbl, 0.0), "candidate": cc.get(lbl, 0.0),
              "delta": round(cc.get(lbl, 0.0) - bc.get(lbl, 0.0), 4)}
        for lbl in sorted(set(bc) | set(cc))
    }

    return {
        "task": doc.get("task"),
        "baseline": base,
        "candidate": cand,
        "k": k,
        "pass_rate_delta": round(sc["pass_rate"] - sb["pass_rate"], 4),
        "pass_hat_k_delta": (
            round(sc["pass_hat_k"] - sb["pass_hat_k"], 4)
            if (sc["pass_hat_k"] is not None and sb["pass_hat_k"] is not None)
            else None
        ),
        "judge_weighted_delta": round(c_j - b_j, 4) if (b_j is not None and c_j is not None) else None,
        "tokens_delta": round(c_tok - b_tok, 2) if (b_tok is not None and c_tok is not None) else None,
        "tokens_ratio": round(c_tok / b_tok, 4) if (b_tok and c_tok is not None) else None,
        "cost_usd_delta": round(c_cost - b_cost, 6) if (b_cost is not None and c_cost is not None) else None,
        "seconds_delta": round(c_sec - b_sec, 3) if (b_sec is not None and c_sec is not None) else None,
        "probe_diffs": probe_diffs,
        "gained_probes": gained_probes,
        "regressed_probes": regressed_probes,
        "check_diffs": check_diffs,
    }


# ---------------------------------------------------------------- commands

def _prepare_out(out: Path, task: dict, overwrite: bool = False) -> Path:
    """Results are never replaced silently: an existing results.json needs --overwrite (same task only)."""
    results = out / "results.json"
    if results.exists() or (out / "runs").exists():
        prev = json.loads(results.read_text("utf-8")) if results.exists() else {}
        if prev and prev.get("task_sha256") != task["_sha256"]:
            raise TaskError("refused: the task file changed since results in this directory were "
                            "recorded; a changed eval is a new eval, use a new --out directory")
        if not overwrite:
            raise TaskError(f"refused: {out} already holds results; use a new --out, or --overwrite "
                            "to discard them")
        for sub in ("runs", "feedback"):
            shutil.rmtree(out / sub, ignore_errors=True)
        results.unlink(missing_ok=True)
    (out / "runs").mkdir(parents=True, exist_ok=True)
    return results


def _env(
    ws: Path,
    arm: str,
    run_id: str,
    usage: Path,
    feedback: Path | None = None,
    isolated_home: Path | None = None,
    trace_file: Path | None = None,
) -> dict:
    env = dict(os.environ, EVAL_WORKDIR=str(ws), EVAL_ARM=arm, EVAL_RUN_ID=run_id, EVAL_USAGE_FILE=str(usage))
    if feedback is not None:
        env["EVAL_FEEDBACK_FILE"] = str(feedback)
    if isolated_home is not None:
        env["HOME"] = str(isolated_home)
    if trace_file is not None:
        env["EVAL_TRACE_FILE"] = str(trace_file)
    return env


def _usage_delta(usage: dict | None) -> tuple[float, int]:
    if not usage:
        return 0.0, 0
    cost = float(usage.get("cost_usd", 0.0) or 0.0)
    tokens = int((usage.get("input_tokens", 0) or 0) + (usage.get("output_tokens", 0) or 0))
    return cost, tokens


def _budget_exceeded(
    total_cost: float, total_tokens: int, max_cost_usd: float | None, max_tokens: int | None
) -> str | None:
    if max_cost_usd is not None and total_cost > max_cost_usd:
        return f"budget exceeded: cost_usd {total_cost:.4f} > cap {max_cost_usd:.4f}"
    if max_tokens is not None and total_tokens > max_tokens:
        return f"budget exceeded: tokens {total_tokens} > cap {max_tokens}"
    return None


def cmd_run(
    task: dict,
    out: Path,
    runs: int,
    k: int,
    seed: int | None,
    keep: bool,
    overwrite: bool = False,
    isolate_home: bool = False,
    jobs: int = 1,
    max_cost_usd: float | None = None,
    max_tokens: int | None = None,
) -> dict:
    out = out.resolve()  # the arm runs with the workspace as cwd; env paths must not be relative
    results_path = _prepare_out(out, task, overwrite)
    schedule = [arm for arm in task["arms"] for _ in range(runs)]
    random.Random(seed).shuffle(schedule)  # interleave arms in one batch
    records, mapping = [], {}
    doc = {"task": task["name"], "task_sha256": task["_sha256"], "mode": "run",
           "runs_per_arm": runs, "seed": seed, "complete": False}
    try:
        aborted = _run_schedule(
            task, out, schedule, keep, records, mapping,
            isolate_home=isolate_home, jobs=jobs, max_cost_usd=max_cost_usd, max_tokens=max_tokens,
        )
        if aborted:
            doc["aborted"] = aborted
        else:
            doc["complete"] = True
    finally:
        # a failure mid-batch still leaves every finished run on record, marked incomplete
        (out / "mapping.json").write_text(json.dumps(mapping, indent=2), encoding="utf-8")
        doc.update(runs=records, summary=summarise(records, k))
        results_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return doc


def _execute_one_run(
    task: dict, out: Path, idx: int, arm: dict, keep: bool, baseline: dict[str, str], isolate_home: bool
) -> tuple[str, dict, dict]:
    run_id = f"run-{idx:03d}"
    run_dir = out / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    usage_file = run_dir / "usage.json"
    trace_file = run_dir / "trace.log"
    ws, cleanup = make_workspace(task, run_id)
    iso_home: Path | None = None
    cleanup_home = lambda: None
    if isolate_home:
        iso_home, cleanup_home = make_isolated_home(arm, run_id)
    try:
        env = _env(ws, arm["name"], run_id, usage_file, isolated_home=iso_home, trace_file=trace_file)
        cmd = prepare_arm_command(arm["command"], isolate_home)
        arm_result = run_cmd(cmd, ws, env, task.get("timeout_s", 900))
        graded = grade(task, ws, arm_result, env, baseline, trace_file=trace_file)
    finally:
        if keep:
            (run_dir / "workspace.txt").write_text(str(ws) + "\n", encoding="utf-8")
            if iso_home is not None:
                (run_dir / "home.txt").write_text(str(iso_home) + "\n", encoding="utf-8")
        else:
            cleanup()
            cleanup_home()
    (run_dir / "stdout.txt").write_text(arm_result["stdout"], encoding="utf-8")
    (run_dir / "stderr.txt").write_text(arm_result["stderr"], encoding="utf-8")
    (run_dir / "grade.json").write_text(json.dumps(graded, indent=2), encoding="utf-8")
    rec = {
        "run_id": run_id, "arm": arm["name"], "passed": graded["passed"], "grade": graded,
        "usage": read_usage(usage_file),
        "arm_result": {k2: arm_result[k2] for k2 in ("exit", "timed_out", "seconds")},
    }
    return run_id, rec, graded


def _missing_usage_breach(
    usage: dict | None, max_cost_usd: float | None, max_tokens: int | None
) -> str | None:
    if max_cost_usd is not None and (not usage or usage.get("cost_usd") is None):
        return "budget enforcement halt: --max-cost-usd is set but arm did not report cost_usd in usage"
    if max_tokens is not None and (
        not usage or (usage.get("input_tokens") is None and usage.get("output_tokens") is None)
    ):
        return "budget enforcement halt: --max-tokens is set but arm did not report token counts in usage"
    return None


def _run_schedule(
    task: dict,
    out: Path,
    schedule: list[dict],
    keep: bool,
    records: list[dict],
    mapping: dict,
    isolate_home: bool = False,
    jobs: int = 1,
    max_cost_usd: float | None = None,
    max_tokens: int | None = None,
) -> str | None:
    """Run the schedule. Returns None when every run finished, or why the batch was aborted."""
    baseline = fingerprint(grader_files(task))  # one immutable baseline for the whole batch
    total_cost = 0.0
    total_tokens = 0
    has_cap = max_cost_usd is not None or max_tokens is not None
    if jobs <= 1:
        for i, arm in enumerate(schedule, 1):
            run_id, rec, graded = _execute_one_run(task, out, i, arm, keep, baseline, isolate_home)
            mapping[run_id] = arm["name"]
            records.append(rec)
            if graded.get("void"):
                return f"{run_id}: {graded['void']}; remaining {len(schedule) - i} run(s) not executed"
            missing = _missing_usage_breach(rec.get("usage"), max_cost_usd, max_tokens)
            if missing and i < len(schedule):
                return f"{missing}; remaining {len(schedule) - i} run(s) not executed"
            c_delta, t_delta = _usage_delta(rec.get("usage"))
            total_cost += c_delta
            total_tokens += t_delta
            breach = _budget_exceeded(total_cost, total_tokens, max_cost_usd, max_tokens)
            if breach and i < len(schedule):
                return f"{breach}; remaining {len(schedule) - i} run(s) not executed"
        return None

    lock = threading.Lock()
    results_by_idx: dict[int, tuple[str, str, dict, dict]] = {}
    aborted_reason: str | None = None
    next_idx = 0
    max_obs_cost = 0.0
    max_obs_tokens = 0
    completed_count = 0

    def _allowed_inflight() -> int:
        if not has_cap:
            return jobs
        if completed_count == 0:
            return 1  # probe 1 run first to calibrate per-run spend before fanning out
        limit = jobs
        if max_cost_usd is not None and max_obs_cost > 0:
            rem_cost = max(0.0, max_cost_usd - total_cost)
            limit = min(limit, max(0, int(rem_cost // max_obs_cost)))
        if max_tokens is not None and max_obs_tokens > 0:
            rem_tok = max(0, max_tokens - total_tokens)
            limit = min(limit, max(0, rem_tok // max_obs_tokens))
        return limit

    try:
        with cf.ThreadPoolExecutor(max_workers=jobs) as ex:
            inflight: dict[cf.Future, int] = {}
            while next_idx < len(schedule) or inflight:
                while aborted_reason is None and next_idx < len(schedule):
                    cap_now = _allowed_inflight()
                    if cap_now == 0 and not inflight:
                        aborted_reason = (
                            f"budget guard: projected next run would exceed cap "
                            f"(spent cost={total_cost:.4f}, tokens={total_tokens}); "
                            f"remaining {len(schedule) - next_idx} run(s) not executed"
                        )
                        break
                    if len(inflight) >= cap_now:
                        break
                    idx = next_idx + 1
                    arm = schedule[next_idx]
                    next_idx += 1
                    fut = ex.submit(_execute_one_run, task, out, idx, arm, keep, baseline, isolate_home)
                    inflight[fut] = idx
                if not inflight:
                    break
                done, _ = cf.wait(inflight, return_when=cf.FIRST_COMPLETED)
                for fut in done:
                    idx = inflight.pop(fut)
                    try:
                        run_id, rec, graded = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        with lock:
                            if aborted_reason is None:
                                aborted_reason = f"run-{idx:03d}: worker exception ({exc}); remaining run(s) not executed"
                        continue
                    with lock:
                        results_by_idx[idx] = (run_id, rec["arm"], rec, graded)
                        completed_count += 1
                        c_delta, t_delta = _usage_delta(rec.get("usage"))
                        total_cost += c_delta
                        total_tokens += t_delta
                        max_obs_cost = max(max_obs_cost, c_delta)
                        max_obs_tokens = max(max_obs_tokens, t_delta)
                        if aborted_reason is None:
                            if graded.get("void"):
                                aborted_reason = f"{run_id}: {graded['void']}; remaining run(s) not executed"
                            else:
                                missing = _missing_usage_breach(rec.get("usage"), max_cost_usd, max_tokens)
                                breach = missing or _budget_exceeded(total_cost, total_tokens, max_cost_usd, max_tokens)
                                if breach and next_idx < len(schedule):
                                    aborted_reason = f"{breach}; remaining {len(schedule) - next_idx} run(s) not executed"
    finally:
        for idx in sorted(results_by_idx):
            run_id, arm_name, rec, _ = results_by_idx[idx]
            mapping[run_id] = arm_name
            records.append(rec)
    return aborted_reason


def cmd_iterate(
    task: dict,
    arm_name: str,
    out: Path,
    max_iter: int,
    patience: int,
    keep: bool,
    overwrite: bool = False,
    isolate_home: bool = False,
    max_cost_usd: float | None = None,
    max_tokens: int | None = None,
) -> dict:
    """Generator → judge → feedback loop in one workspace, until the threshold or a plateau."""
    if not task.get("judge"):
        raise TaskError("iterate needs a judge with a threshold")
    arm = next((a for a in task["arms"] if a["name"] == arm_name), None)
    if arm is None:
        raise TaskError(f"no arm named {arm_name!r}")
    out = out.resolve()  # the arm runs with the workspace as cwd; env paths must not be relative
    results_path = _prepare_out(out, task, overwrite)
    (out / "feedback").mkdir(exist_ok=True)
    baseline = fingerprint(grader_files(task))  # one baseline for the whole loop, never re-taken
    ws, cleanup = make_workspace(task, "iter")
    iso_home: Path | None = None
    cleanup_home = lambda: None
    if isolate_home:
        iso_home, cleanup_home = make_isolated_home(arm, "iter")
    iterations, best, since_best, stop = [], None, 0, "max_iter"
    total_cost, total_tokens = 0.0, 0
    try:
        for i in range(1, max_iter + 1):
            run_dir = out / "runs" / f"iter-{i:03d}"
            run_dir.mkdir(parents=True, exist_ok=True)
            # feedback lives apart from grade.json (which holds the rubric weights); keeping the generator
            # from reading the out directory at all needs a sandbox or a separate user
            feedback = out / "feedback" / f"iter-{i - 1:03d}.json"
            trace_file = run_dir / "trace.log"
            env = _env(
                ws, arm_name, f"iter-{i:03d}", run_dir / "usage.json",
                feedback if i > 1 else None, isolated_home=iso_home, trace_file=trace_file,
            )
            cmd = prepare_arm_command(arm["command"], isolate_home)
            arm_result = run_cmd(cmd, ws, env, task.get("timeout_s", 900))
            (run_dir / "stdout.txt").write_text(arm_result["stdout"], encoding="utf-8")
            (run_dir / "stderr.txt").write_text(arm_result["stderr"], encoding="utf-8")
            graded = grade(task, ws, arm_result, env, baseline, trace_file=trace_file)
            if graded.get("void"):
                (run_dir / "grade.json").write_text(json.dumps(graded, indent=2), encoding="utf-8")
                stop = "void"
                iterations.append({"iteration": i, "passed": False, "weighted": None, "void": graded["void"]})
                break
            # feedback for the next round: failed checks and the judge's justifications, never the rubric weights
            fb = {"failed_checks": [c for c in graded["checks"] if not c["passed"]],
                  "judge": {n: {"score": v["score"], "justification": v["justification"]}
                            for n, v in graded.get("judge", {}).get("criteria", {}).items()}}
            (out / "feedback" / f"iter-{i:03d}.json").write_text(json.dumps(fb, indent=2), encoding="utf-8")
            (run_dir / "grade.json").write_text(json.dumps(graded, indent=2), encoding="utf-8")
            usage = read_usage(run_dir / "usage.json")
            score = graded["judge"].get("weighted") if graded["judge"].get("ok") else None
            iterations.append({"iteration": i, "passed": graded["passed"], "weighted": score,
                               "usage": usage,
                               "seconds": arm_result["seconds"]})
            if graded["passed"]:
                stop = "threshold"
                break
            c_delta, t_delta = _usage_delta(usage)
            total_cost += c_delta
            total_tokens += t_delta
            if _budget_exceeded(total_cost, total_tokens, max_cost_usd, max_tokens):
                stop = "budget"
                break
            if score is not None and (best is None or score > best):
                best, since_best = score, 0
            else:
                since_best += 1
            if since_best >= patience:
                stop = "plateau"
                break
    finally:
        if keep:
            (out / "workspace.txt").write_text(str(ws) + "\n", encoding="utf-8")
            if iso_home is not None:
                (out / "home.txt").write_text(str(iso_home) + "\n", encoding="utf-8")
        else:
            cleanup()
            cleanup_home()
    doc = {"task": task["name"], "task_sha256": task["_sha256"], "mode": "iterate", "arm": arm_name,
           "threshold": task["judge"]["threshold"], "stopped": stop, "iterations": iterations}
    results_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    return doc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate"); v.add_argument("task")
    r = sub.add_parser("run"); r.add_argument("task"); r.add_argument("--out", required=True)
    r.add_argument("--runs", type=int); r.add_argument("--k", type=int)
    r.add_argument("--seed", type=int); r.add_argument("--keep", action="store_true")
    r.add_argument("--overwrite", action="store_true", help="discard earlier results in --out (same task only)")
    r.add_argument("--isolate-home", action="store_true", help="run each arm with an isolated temporary HOME")
    r.add_argument("--jobs", type=int, default=1, help="number of concurrent runs (default: 1)")
    r.add_argument("--arm", action="append", dest="arms", help="run only the named arm(s); repeatable")
    r.add_argument("--max-cost-usd", type=float, help="abort remaining runs once cumulative cost exceeds this cap")
    r.add_argument("--max-tokens", type=int, help="abort remaining runs once cumulative tokens exceed this cap")
    it = sub.add_parser("iterate"); it.add_argument("task"); it.add_argument("--arm", required=True)
    it.add_argument("--out", required=True); it.add_argument("--max-iter", type=int, default=5)
    it.add_argument("--patience", type=int, default=3); it.add_argument("--keep", action="store_true")
    it.add_argument("--overwrite", action="store_true", help="discard earlier results in --out (same task only)")
    it.add_argument("--isolate-home", action="store_true", help="run the arm with an isolated temporary HOME")
    it.add_argument("--max-cost-usd", type=float, help="stop iterating once cumulative cost exceeds this cap")
    it.add_argument("--max-tokens", type=int, help="stop iterating once cumulative tokens exceed this cap")
    rp = sub.add_parser("report"); rp.add_argument("results"); rp.add_argument("--k", type=int)
    cp = sub.add_parser("compare"); cp.add_argument("results")
    cp.add_argument("--baseline"); cp.add_argument("--candidate"); cp.add_argument("--k", type=int)
    try:
        args = ap.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    try:
        if args.cmd == "report":
            doc = json.loads(Path(args.results).read_text("utf-8"))
            if doc.get("mode") != "run":
                raise TaskError("report reads results.json from a run, not an iterate")
            k = args.k or doc["runs_per_arm"]
            print(json.dumps(summarise(doc["runs"], k), indent=2))
            return 0
        if args.cmd == "compare":
            doc = json.loads(Path(args.results).read_text("utf-8"))
            k = args.k or doc.get("runs_per_arm", 1)
            print(json.dumps(compare_results(doc, args.baseline, args.candidate, k), indent=2))
            return 0
        task = load_task(args.task)
        if args.cmd == "validate":
            print(json.dumps({"ok": True, "task": task["name"], "sha256": task["_sha256"]}))
            return 0
        if args.cmd == "run":
            runs = args.runs or task.get("runs", 3)
            k = args.k or runs
            if not 1 <= k <= runs:
                raise TaskError("--k must be between 1 and the number of runs")
            if args.jobs < 1:
                raise TaskError("--jobs must be >= 1")
            if args.max_cost_usd is not None and args.max_cost_usd <= 0:
                raise TaskError("--max-cost-usd must be positive")
            if args.max_tokens is not None and args.max_tokens <= 0:
                raise TaskError("--max-tokens must be positive")
            if args.arms:
                available = {a["name"] for a in task["arms"]}
                unknown = [a for a in args.arms if a not in available]
                if unknown:
                    raise TaskError(f"unknown --arm value(s): {', '.join(unknown)} (available: {', '.join(sorted(available))})")
                wanted_arms = set(args.arms)
                task = dict(task, arms=[a for a in task["arms"] if a["name"] in wanted_arms])
            doc = cmd_run(
                task, Path(args.out), runs, k, args.seed, args.keep, args.overwrite,
                isolate_home=args.isolate_home, jobs=args.jobs,
                max_cost_usd=args.max_cost_usd, max_tokens=args.max_tokens,
            )
            print(json.dumps(doc["summary"], indent=2))
            return 0
        if args.max_cost_usd is not None and args.max_cost_usd <= 0:
            raise TaskError("--max-cost-usd must be positive")
        if args.max_tokens is not None and args.max_tokens <= 0:
            raise TaskError("--max-tokens must be positive")
        doc = cmd_iterate(
            task, args.arm, Path(args.out), args.max_iter, args.patience, args.keep, args.overwrite,
            isolate_home=args.isolate_home, max_cost_usd=args.max_cost_usd, max_tokens=args.max_tokens,
        )
        print(json.dumps({k2: doc[k2] for k2 in ("stopped", "threshold", "iterations")}, indent=2))
        return 0
    except (TaskError, OSError, subprocess.CalledProcessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
