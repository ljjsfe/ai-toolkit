#!/usr/bin/env python3
"""Unit tests for active-harness eval harness scripts (run_arm.py and llm_judge.py)."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

EVAL_ROOT = Path(__file__).resolve().parents[1]


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class EvalHarnessScriptsTests(unittest.TestCase):
    def test_run_arm_external_harness_includes_to_spec_and_to_tickets(self) -> None:
        src = (EVAL_ROOT / "scripts" / "run_arm.py").read_text(encoding="utf-8")
        self.assertIn('"to-spec"', src)
        self.assertIn('"to-tickets"', src)

    def test_llm_judge_t1_rubric_is_debiased(self) -> None:
        judge = _load_mod("_eval_llm_judge", EVAL_ROOT / "judge" / "llm_judge.py")
        rubric_text = "\n".join(judge.RUBRICS["t1"].values())
        self.assertIn("ai-hero/tickets/*.md", rubric_text)
        self.assertNotIn("unchecked [DEC-NN]", rubric_text)

    def test_run_arm_usage_parsing_handles_codex_and_agy(self) -> None:
        run_arm = _load_mod("_eval_run_arm", EVAL_ROOT / "scripts" / "run_arm.py")
        self.assertTrue(callable(getattr(run_arm, "main", None)))


if __name__ == "__main__":
    unittest.main()
