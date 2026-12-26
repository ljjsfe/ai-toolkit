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

            # Verify ALL exported zips conform to Claude.ai upload frontmatter schema and exclude test/stray/local files
            zips_dir = out_dir / "claude-skills-zips"
            for sk in skills:
                zp = zips_dir / f"{sk.name}.zip"
                self.assertTrue(zp.is_file(), f"Missing zip for {sk.name}")
                with zipfile.ZipFile(zp) as zf:
                    znames = set(zf.namelist())
                    self.assertIn(f"{sk.name}/SKILL.md", znames)
                    self.assertFalse(
                        any(
                            Path(n).name.startswith("test_") and n.endswith(".py")
                            or Path(n).name == ".DS_Store"
                            or ".local." in Path(n).name
                            or "__pycache__" in Path(n).parts
                            or ".pytest_cache" in Path(n).parts
                            or n.endswith((".pyc", ".pyo"))
                            for n in znames
                        ),
                        f"Stray/test/local file bundled in {sk.name}.zip: {sorted(znames)}",
                    )
                    smd_txt = zf.read(f"{sk.name}/SKILL.md").decode("utf-8")
                    m_fm = ecb._FM_RE.match(smd_txt)
                    self.assertIsNotNone(m_fm, f"Missing frontmatter in {sk.name}.zip")
                    top_keys = [
                        ln.split(":", 1)[0].strip()
                        for ln in m_fm.group(1).splitlines()  # type: ignore[union-attr]
                        if ln and not ln[0].isspace() and ":" in ln and not ln.lstrip().startswith("#")
                    ]
                    self.assertTrue(
                        set(top_keys).issubset(ecb._CLAUDE_ALLOWED_FM_KEYS),
                        f"Disallowed Claude.ai frontmatter keys in {sk.name}.zip: {top_keys}",
                    )
                    self.assertIn("name", top_keys)
                    self.assertIn("description", top_keys)
                    if not sk.vendored:
                        self.assertIn("metadata", top_keys)

            # Re-running with include_zips=False MUST clear stale claude-skills-zips/ directory
            summary_no_zips = ecb.export_bundles(out_dir, include_zips=False, include_local=False)
            self.assertEqual(summary_no_zips["zips_exported"], 0)
            self.assertFalse(zips_dir.exists(), "Stale claude-skills-zips/ survived --no-zips")


if __name__ == "__main__":
    unittest.main()
