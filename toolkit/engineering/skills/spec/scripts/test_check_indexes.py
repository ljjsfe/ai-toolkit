#!/usr/bin/env python3
"""Tests for check_indexes.py (spec/ADR/AP/TP/RFC/bounded-context collections + --sync)."""
from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_indexes  # noqa: E402

_MOD_RECEIPTS_TMP: tempfile.TemporaryDirectory[str] | None = None
_MOD_PREV_RECEIPTS_ENV: str | None = None


def setUpModule() -> None:
    global _MOD_RECEIPTS_TMP, _MOD_PREV_RECEIPTS_ENV
    _MOD_PREV_RECEIPTS_ENV = os.environ.get("TOOLKIT_SPEC_RECEIPTS_DIR")
    _MOD_RECEIPTS_TMP = tempfile.TemporaryDirectory(prefix="check-indexes-test-receipts-")
    os.environ["TOOLKIT_SPEC_RECEIPTS_DIR"] = _MOD_RECEIPTS_TMP.name


def tearDownModule() -> None:
    global _MOD_RECEIPTS_TMP
    if _MOD_PREV_RECEIPTS_ENV is None:
        os.environ.pop("TOOLKIT_SPEC_RECEIPTS_DIR", None)
    else:
        os.environ["TOOLKIT_SPEC_RECEIPTS_DIR"] = _MOD_PREV_RECEIPTS_ENV
    if _MOD_RECEIPTS_TMP is not None:
        _MOD_RECEIPTS_TMP.cleanup()
        _MOD_RECEIPTS_TMP = None


def write(root: Path, relative: str, text: str = "# Record\n") -> None:
    p = root / relative
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


class CheckIndexesTests(unittest.TestCase):
    def test_empty_repo_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(check_indexes.index_problems(Path(tmp)), [])

    def test_openspec_and_specs_collections_ignore_changes_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "openspec/specs/billing/spec.md", "# Billing\n")
            write(root, "specs/auth/spec.md", "# Auth\n")
            # Delta under specs/changes must NOT be treated as a living spec record
            write(root, "specs/changes/feat-x/specs/billing/spec.md", "# Delta\n")

            probs = check_indexes.index_problems(root)
            self.assertIn("Spec records exist under openspec/specs but openspec/specs/index.md is missing", probs)
            self.assertIn("Spec records exist under specs but specs/index.md is missing", probs)

            write(root, "openspec/specs/index.md", "| Capability | Spec |\n|---|---|\n| Billing | [billing](./billing/spec.md#purpose \"Billing\") |\n")
            write(root, "specs/index.md", "| Capability | Spec |\n|---|---|\n| Auth | [auth](auth/spec.md) |\n")
            self.assertEqual(check_indexes.index_problems(root), [])

    def test_all_standard_collections_and_context_adr(self) -> None:
        cases = [
            ("openspec/specs/billing/spec.md", "openspec/specs/index.md", "billing/spec.md"),
            ("specs/auth/spec.md", "specs/index.md", "auth/spec.md"),
            ("docs/adr/0001-sqlite.md", "docs/adr/index.md", "0001-sqlite.md"),
            ("docs/architecture-principles/AP-0001-ddd.md", "docs/architecture-principles/index.md", "AP-0001-ddd.md"),
            ("docs/technology-principles/TP-0001-py.md", "docs/technology-principles/index.md", "TP-0001-py.md"),
            ("docs/rfcs/RFC-0001-sync.md", "docs/rfcs/index.md", "RFC-0001-sync.md"),
            ("src/billing/docs/adr/0001-stripe.md", "src/billing/docs/adr/index.md", "0001-stripe.md"),
        ]
        for rec, idx, link in cases:
            with self.subTest(rec=rec), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                write(root, rec, "# Title\n")
                probs = check_indexes.index_problems(root)
                self.assertEqual(len(probs), 1)
                self.assertIn(f"{idx} is missing", probs[0])

                write(root, idx, "# Empty\n")
                probs = check_indexes.index_problems(root)
                self.assertEqual(probs, [f"{idx} has no entry for {link}"])

                write(root, idx, f"- [Title]({link})\n- [External](https://example.com/a.md)\n- [Up](../x.md)\n")
                self.assertEqual(check_indexes.index_problems(root), [])

    def test_stale_entry_and_readme_forbidden(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "docs/adr/0001-a.md", "# A\n")
            write(root, "docs/adr/README.md", "- [A](0001-a.md)\n")
            probs = check_indexes.index_problems(root)
            self.assertIn("docs/adr/README.md must be docs/adr/index.md; rename the file", probs)
            self.assertIn("ADR records exist under docs/adr but docs/adr/index.md is missing", probs)

            (root / "docs/adr/README.md").unlink()
            write(root, "docs/adr/index.md", "- [A](0001-a.md)\n- [Ghost](0002-ghost.md)\n")
            self.assertEqual(
                check_indexes.index_problems(root),
                ["docs/adr/index.md lists 0002-ghost.md, but that ADR file is missing"],
            )

    def test_sync_generates_deterministic_sorted_indexes_and_clears_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write(root, "specs/zeta/spec.md", "# Zeta Capability\n")
            write(root, "specs/alpha/spec.md", "---\nowner: core\n---\n# Alpha Capability\n")
            write(root, "docs/adr/0002-second.md", "# Second Decision\n")
            write(root, "docs/adr/0001-first.md", "# First Decision\n")

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = check_indexes.main(["--root", str(root), "--sync"])
            self.assertEqual(rc, 0)
            self.assertEqual(check_indexes.index_problems(root), [])

            specs_idx = (root / "specs/index.md").read_text(encoding="utf-8")
            self.assertLess(specs_idx.index("alpha/spec.md"), specs_idx.index("zeta/spec.md"))
            self.assertIn("Alpha Capability", specs_idx)

            adr_idx = (root / "docs/adr/index.md").read_text(encoding="utf-8")
            self.assertLess(adr_idx.index("0001-first.md"), adr_idx.index("0002-second.md"))

            # Idempotent on rerun
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(check_indexes.main(["--root", str(root), "--sync"]), 0)
            self.assertEqual((root / "specs/index.md").read_text(encoding="utf-8"), specs_idx)

            # Removing a record and re-syncing removes stale entry
            (root / "docs/adr/0002-second.md").unlink()
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(check_indexes.main(["--root", str(root), "--sync"]), 0)
            self.assertEqual(check_indexes.index_problems(root), [])
            self.assertNotIn("0002-second.md", (root / "docs/adr/index.md").read_text(encoding="utf-8"))

    def test_p1_4_sync_preserves_custom_prose_supports_markers_and_escapes_pipes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Custom clean ADR index with Status/Date columns must NOT be overwritten by --sync
            write(root, "docs/adr/0001-sqlite.md", "# SQLite | WAL Mode\n")
            custom_adr = (
                "# Architecture Decisions\n\nCustom intro prose.\n\n"
                "| ID | Title | Status | Date |\n|---|---|---|---|\n"
                "| 0001 | [SQLite](0001-sqlite.md) | Accepted | 2026-12-01 |\n"
            )
            write(root, "docs/adr/index.md", custom_adr)

            # 2) Marked specs/index.md replaces ONLY the marked block and escapes '|' in titles
            write(root, "specs/billing/spec.md", "# Billing | Quotas\n")
            marked_spec = (
                "# Product Specs\n\nKeep this intro intact.\n\n"
                "<!-- check-indexes:start -->\nold table\n<!-- check-indexes:end -->\n\n"
                "Footer note.\n"
            )
            write(root, "specs/index.md", marked_spec)

            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = check_indexes.main(["--root", str(root), "--sync"])
            self.assertEqual(rc, 0)
            self.assertEqual((root / "docs/adr/index.md").read_text(encoding="utf-8"), custom_adr)
            updated_spec = (root / "specs/index.md").read_text(encoding="utf-8")
            self.assertIn("Keep this intro intact.", updated_spec)
            self.assertIn("Footer note.", updated_spec)
            self.assertIn("Billing \\| Quotas", updated_spec)

            # 3) Drifted custom index without markers is NOT clobbered without --force
            write(root, "docs/adr/0002-new.md", "# New\n")
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc_skip = check_indexes.main(["--root", str(root), "--sync", "--collection", "docs/adr"])
            self.assertEqual(rc_skip, 1)
            self.assertEqual((root / "docs/adr/index.md").read_text(encoding="utf-8"), custom_adr)

            # 4) Carbon P1-4: Hand-curated 2-column table with custom titles & reversed markers MUST NOT be overwritten or crash!
            write(root, "openspec/specs/auth/spec.md", "# Auth\n")
            write(root, "openspec/specs/billing/spec.md", "# Billing\n")
            curated = (
                "# Custom Product Architecture Index\n\n"
                "| Capability | Spec |\n|---|---|\n"
                "| Hand-curated Auth note (Team Security) | [auth](auth/spec.md) |\n"
            )
            write(root, "openspec/specs/index.md", curated)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc_cur = check_indexes.main(["--root", str(root), "--sync", "--collection", "openspec/specs"])
            self.assertEqual(rc_cur, 1)
            self.assertEqual((root / "openspec/specs/index.md").read_text(encoding="utf-8"), curated)

            reversed_markers = "<!-- check-indexes:end -->\nCustom\n<!-- check-indexes:start -->\n"
            write(root, "openspec/specs/index.md", reversed_markers)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc_rev = check_indexes.main(["--root", str(root), "--sync", "--collection", "openspec/specs"])
            self.assertEqual(rc_rev, 1)


if __name__ == "__main__":
    unittest.main()
