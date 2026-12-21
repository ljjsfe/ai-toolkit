#!/usr/bin/env python3
"""0-cost 4-state Stub Grader self-check across all 9 active-harness eval tasks.

1. Runs `eval_run.py validate` on every frozen task JSON under `evals/active-harness/tasks/*.json`.
2. For each task, runs `eval_run.py run --runs 1` with 4 stub arms (`reference`, `start`, `naive`,
   `decoy`) sharing the task's exact `checks`, `probes`, and rubric (with `--mode stub` judge).
3. Exits 0 if and only if EVERY task passes validation AND:
     - `reference` PASSES (1/1)
     - `start`, `naive`, `decoy` ALL FAIL (0/1)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

EVAL_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = EVAL_ROOT.parent.parent
EVAL_RUN = REPO_ROOT / "toolkit" / "ai-agents" / "skills" / "agent-evals" / "scripts" / "eval_run.py"
APPLY_STUB = EVAL_ROOT / "stubs" / "apply_stub.py"
TASKS_DIR = EVAL_ROOT / "tasks"


def main() -> int:
    task_files = sorted(TASKS_DIR.glob("*.json"))
    if not task_files:
        print("No task JSON files found", file=sys.stderr)
        return 1

    overall_failures: list[str] = []
    report: dict[str, dict] = {}

    env = dict(os.environ, EVAL_JUDGE_MODE="stub")

    with tempfile.TemporaryDirectory(prefix="stub-selfcheck-") as tmp:
        tmp_path = Path(tmp)
        for tf in task_files:
            tid = tf.stem
            # 1. Validate frozen live task JSON
            v = subprocess.run([sys.executable, str(EVAL_RUN), "validate", str(tf)], capture_output=True, text=True)
            if v.returncode != 0:
                overall_failures.append(f"{tf.name}: eval_run.py validate failed: {v.stderr or v.stdout}")
                continue

            # 2. Build 4-state stub task inheriting exact workspace, checks, probes, and judge rubric
            raw_live = tf.read_text(encoding="utf-8").replace("${TASK_DIR}", str(TASKS_DIR.resolve()))
            live_task = json.loads(raw_live)
            stub_task = {
                "name": f"stub-{live_task['name']}",
                "runs": 1,
                "timeout_s": 60,
                "workspace": live_task["workspace"],
                "arms": [
                    {
                        "name": st,
                        "command": [sys.executable, str(APPLY_STUB), "--task", tid, "--state", st],
                    }
                    for st in ("reference", "start", "naive", "decoy")
                ],
                "checks": live_task["checks"],
            }
            if "probes" in live_task:
                stub_task["probes"] = live_task["probes"]
            if "judge" in live_task:
                stub_task["judge"] = live_task["judge"]

            stub_json = tmp_path / f"{tid}-stub.json"
            stub_json.write_text(json.dumps(stub_task, indent=2), encoding="utf-8")
            out_dir = tmp_path / f"out-{tid}"

            r = subprocess.run(
                [sys.executable, str(EVAL_RUN), "run", str(stub_json), "--out", str(out_dir), "--runs", "1", "--seed", "7"],
                env=env, capture_output=True, text=True,
            )
            if r.returncode != 0:
                overall_failures.append(f"{tid}: stub run failed (exit {r.returncode}): {(r.stderr or r.stdout)[:400]}")
                continue

            results = json.loads((out_dir / "results.json").read_text(encoding="utf-8"))
            summary = results["summary"]
            states = {st: summary[st]["passes"] for st in ("reference", "start", "naive", "decoy")}
            report[tid] = states

            if states["reference"] != 1:
                overall_failures.append(f"{tid}: reference FAILED (expected PASS)")
            for bad in ("start", "naive", "decoy"):
                if states[bad] != 0:
                    overall_failures.append(f"{tid}: {bad} PASSED (expected FAIL)")

    print(json.dumps({"tasks": report, "passed": not overall_failures, "failures": overall_failures}, indent=2))
    if overall_failures:
        for f in overall_failures:
            print(f"FAIL: {f}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
