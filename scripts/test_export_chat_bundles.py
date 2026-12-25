#!/usr/bin/env python3
"""Unit tests for scripts/export_chat_bundles.py."""
from __future__ import annotations

import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import export_chat_bundles as ecb  # noqa: E402


class ExportChatBundlesTests(unittest.TestCase):
    def test_exports_all_skills_into_five_bundles_and_zips(self) -> None:
        skills = ecb.discover_skills()
        names = {s.name for s in skills}
        self.assertGreaterEqual(len(skills), 41)
        for required in ("liu-ayi", "leadership-and-leverage", "career-navigator", "negotiation", "spec", "writing", "humanizer-zh"):
            self.assertIn(required, names)

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            summary = ecb.export_bundles(out_dir, include_zips=True, include_local=False)
            self.assertEqual(summary["total_skills"], len(skills))
            self.assertEqual(summary["zips_exported"], len(skills))
            self.assertEqual(len(summary["bundles"]), 5)  # type: ignore[arg-type]

            instr = (out_dir / "INSTRUCTIONS.md").read_text(encoding="utf-8")
            self.assertLess(len(instr), 5000, "INSTRUCTIONS.md should stay compact for Gem/Project instruction limits")
            for bname, _, _ in ecb.BUNDLE_SPECS:
                self.assertIn(bname, instr)
                bpath = out_dir / "bundles" / bname
                self.assertTrue(bpath.is_file())
                self.assertGreater(bpath.stat().st_size, 1000)

            all_bundle_text = "\n".join(
                (out_dir / "bundles" / bname).read_text(encoding="utf-8")
                for bname, _, _ in ecb.BUNDLE_SPECS
            )
            for sk in skills:
                self.assertIn(f"# SKILL: {sk.name}", all_bundle_text)
            # Ensure local preference files are NOT leaked by default
            self.assertNotIn("Personal Preferences (`personal.local.md`)", all_bundle_text)

            # Verify zip structure for Claude.ai Skills upload
            zpath = out_dir / "claude-skills-zips" / "leadership-and-leverage.zip"
            self.assertTrue(zpath.is_file())
            with zipfile.ZipFile(zpath) as zf:
                znames = set(zf.namelist())
                self.assertIn("leadership-and-leverage/SKILL.md", znames)
                self.assertIn("leadership-and-leverage/references/campaign-loop.md", znames)
                self.assertFalse(any(n.endswith(".local.md") or n.endswith(".pyc") for n in znames))


if __name__ == "__main__":
    unittest.main()
