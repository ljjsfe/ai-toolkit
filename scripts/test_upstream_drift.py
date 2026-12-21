#!/usr/bin/env python3
"""Tests for upstream_drift.py; the GitHub API is replaced by a fake."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import upstream_drift as ud  # noqa: E402


class ParseTests(unittest.TestCase):
    def test_brace_expansion(self) -> None:
        self.assertEqual(ud.expand_braces("a/{x,y}.md"), ["a/x.md", "a/y.md"])
        self.assertEqual(ud.expand_braces("{p,q}/{1,2}"), ["p/1", "p/2", "q/1", "q/2"])

    def test_credited_paths(self) -> None:
        got = ud.credited_paths([
            'upstream/gstack/{review,cso} (MIT) — x [port "abcdefghijklm"]',
            "upstream/{blader-humanizer,op7418-humanizer-zh} (MIT) — y [idea]",
            "upstream/vila-lab/docs/architecture.md (CC BY-NC-SA 4.0) — z [idea]",
        ])
        self.assertEqual(got["gstack"], {"review", "cso"})
        self.assertEqual(got["blader-humanizer"], {""})
        self.assertEqual(got["vila-lab"], {"docs/architecture.md"})
        more = ud.credited_paths([
            "upstream/x/docs/{a/one.md, b/two.md} (MIT) — y [idea]",
            "upstream/y/skills/review/references/personas/* (MIT) — z [idea]",
            "upstream/z/plugins/p/skills/*/SKILL.md (MIT) — w [idea]",
        ])
        self.assertEqual(more["x"], {"docs/a/one.md", "docs/b/two.md"})
        self.assertEqual(more["y"], {"skills/review/references/personas"})
        self.assertEqual(more["z"], {"plugins/p/skills"})

    def test_credited_paths_with_version_and_multi_paths(self) -> None:
        got = ud.credited_paths([
            "upstream/fission-ai-openspec v2.4.1 docs/specs.md (MIT) — x [idea]",
            "upstream/foo/skills/a/SKILL.md, skills/b/SKILL.md and docs/c.md (MIT) — y [idea]",
        ])
        self.assertEqual(got["fission-ai-openspec"], {"docs/specs.md"})
        self.assertEqual(got["foo"], {"skills/a/SKILL.md", "skills/b/SKILL.md", "docs/c.md"})


def fake_api(existing: set[str], commits: dict[str, list[dict]], fail_compare: bool = False):
    def api(args: list[str]) -> tuple[int, str]:
        q = args[0]
        if "/contents/" in q:
            return (0, "{}") if q.split("/contents/")[1] in existing else (1, "Not Found")
        if "/compare/" in q:
            if fail_compare:
                return 1, "API rate limit exceeded"
            files = [{"filename": p + "/SKILL.md"} for p in commits]
            return 0, json.dumps({"files": files, "commits": [c for cs in commits.values() for c in cs]})
        path = q.split("&path=")[1].split("&")[0] if "&path=" in q else ""
        return 0, json.dumps(commits.get(path, []))
    return api


def commit(sha: str, msg: str) -> dict:
    return {"sha": sha * 10, "commit": {"message": msg, "committer": {"date": "2026-11-20T00:00:00Z"}}}


class DriftTests(unittest.TestCase):
    entry = {"repo": "o/r", "reviewed_on": "2026-11-14", "reviewed_sha": "a" * 40}

    def test_removed_path_is_reported(self) -> None:
        r = ud.drift("gstack", self.entry, {"investigate", "review"}, fake_api({"review"}, {}))
        self.assertEqual(r["status"], "removed paths")

    def test_acknowledged_retirement_is_not_an_alarm(self) -> None:
        entry = dict(self.entry, retired_paths={"investigate": "cut upstream", "old-dir": "moved"})
        r = ud.drift("gstack", entry, {"investigate", "old-dir/sub/SKILL.md"}, fake_api(set(), {}))
        self.assertEqual(r["status"], "unchanged")
        self.assertEqual(r["paths"][0]["retired"], "cut upstream")
        self.assertEqual(r["paths"][1]["retired"], "moved")

    def test_subpath_queries_path_specific_commits_not_whole_repo(self) -> None:
        calls: list[str] = []
        def api(args: list[str]) -> tuple[int, str]:
            q = args[0]
            calls.append(q)
            if "/contents/" in q:
                return 0, "{}"
            if "/compare/" in q:
                return 0, json.dumps({
                    "files": [{"filename": "review/SKILL.md"}, {"filename": "unrelated/foo.md"}],
                    "commits": [commit("1", "unrelated commit"), commit("2", "review: specific fix")],
                    "base_commit": {"commit": {"committer": {"date": "2026-11-14T08:00:00Z"}}},
                })
            if "&path=review" in q:
                return 0, json.dumps([commit("2", "review: specific fix")])
            return 0, "[]"
        r = ud.drift("gstack", self.entry, {"review"}, api)
        self.assertEqual(r["status"], "changed")
        self.assertEqual([c["subject"] for c in r["paths"][0]["commits"]], ["review: specific fix"])
        self.assertTrue(any("&path=review" in q for q in calls), calls)

    def test_changed_and_unchanged(self) -> None:
        api = fake_api({"review"}, {"review": [commit("a", "review: add enum check")]})
        self.assertEqual(ud.drift("gstack", self.entry, {"review"}, api)["status"], "changed")
        self.assertEqual(ud.drift("gstack", self.entry, {"review"}, fake_api({"review"}, {}))["status"], "unchanged")

    def test_api_failure_is_an_error_not_unchanged(self) -> None:
        r = ud.drift("gstack", self.entry, {"review"}, fake_api({"review"}, {}, fail_compare=True))
        self.assertEqual(r["status"], "error")

    def test_truncated_compare_falls_back_to_path_history(self) -> None:
        def api(args: list[str]) -> tuple[int, str]:
            q = args[0]
            if "/compare/" in q:
                files = [{"filename": f"other/{i}.md"} for i in range(300)]
                return 0, json.dumps({"files": files, "commits": [commit("c", "big sync")],
                                      "base_commit": {"commit": {"committer": {"date": "2026-11-14T08:00:00Z"}}}})
            if "&path=review" in q:
                return 0, json.dumps([commit("d", "review: new rule")])
            return 0, "[]"
        r = ud.drift("gstack", self.entry, {"review"}, api)
        self.assertEqual(r["status"], "changed")

    def test_unlocatable_and_unreviewed(self) -> None:
        self.assertEqual(ud.drift("x", {"repo": None, "note": "n"}, {""})["status"], "unlocatable")
        r = ud.drift("y", {"repo": "o/r", "reviewed_on": None}, {""}, fake_api(set(), {}))
        self.assertEqual(r["status"], "unreviewed baseline")


class ExternalTests(unittest.TestCase):
    def test_externals_report_release_and_commits(self) -> None:
        def api(args: list[str]) -> tuple[int, str]:
            q = args[0]
            if q.endswith("/releases/latest"):
                return 0, json.dumps({"tag_name": "v4.0.0", "published_at": "2026-11-10T00:00:00Z",
                                      "body": "No longer forbids adding facts"})
            return 0, json.dumps([commit("b", "Release 4.0.0")])
        rows = ud.external_changes("2026-11-01", api)
        names = {r["name"] for r in rows}
        self.assertIn("impeccable", names)
        self.assertNotIn("taste-skill", names)  # optional entries are not installed
        h = next(r for r in rows if r["name"] == "impeccable")
        self.assertEqual(h["release"]["tag"], "v4.0.0")
        self.assertEqual(h["commits"][0]["subject"], "Release 4.0.0")

    def test_externals_watch_filter_and_include_optional(self) -> None:
        queries: list[str] = []
        def api(args: list[str]) -> tuple[int, str]:
            q = args[0]
            queries.append(q)
            if q.endswith("/releases/latest"):
                return 0, json.dumps({"tag_name": "v1.0.0", "published_at": "2026-11-10T00:00:00Z", "body": ""})
            return 0, json.dumps([commit("b", "scoped change")])
        rows = ud.external_changes("2026-11-01", api, include_optional=True)
        names = {r["name"] for r in rows}
        self.assertIn("taste-skill", names)
        self.assertTrue(any("&path=skills/webapp-testing" in q for q in queries), queries)

    def test_http_fallback_api_uses_github_token(self) -> None:
        from unittest import mock

        captured: dict[str, object] = {}

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"ok": true}'

        def _fake_urlopen(req, timeout=15):
            captured["url"] = req.full_url
            captured["auth"] = req.get_header("Authorization")
            return _FakeResp()

        with mock.patch.dict("os.environ", {"GITHUB_TOKEN": "ghp_test_token_123"}, clear=False):
            with mock.patch.object(ud, "urlopen", side_effect=_fake_urlopen):
                rc, body = ud.github_http_api(["repos/o/r/commits"])
        self.assertEqual(rc, 0)
        self.assertEqual(body, '{"ok": true}')
        self.assertEqual(captured["url"], "https://api.github.com/repos/o/r/commits")
        self.assertEqual(captured["auth"], "Bearer ghp_test_token_123")


if __name__ == "__main__":
    unittest.main()
