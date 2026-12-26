#!/usr/bin/env python3
"""Stop hook: block completion claims made after editing files without running real verification,
and enforce Active Harness spec/audit/sync/ground-truth git reconciliation.

Uses positive-evidence verification detection (rejecting non-verification utilities, format-writes,
print-only stubs, masked failures, and non-transparent pipe filters), single-source Shell write
analysis from `_harness_shell.py`, and pre-session `baseline_refs` commit-graph reconciliation from
`_harness_git.py`. Blocks once per stop and fails open on malformed input.

Supports Claude Code, Antigravity (agy), and Codex Stop hook payloads and transcripts.
"""
from __future__ import annotations

from bisect import bisect_right
import ast
import hashlib
import json
import posixpath
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Callable

_HOOK_DIR = Path(__file__).resolve().parent
for _mod_dir in (str(_HOOK_DIR), str(_HOOK_DIR.parent)):
    if _mod_dir not in sys.path:
        sys.path.insert(0, _mod_dir)
import _harness_common as _hc  # noqa: E402
from _harness_common import (  # noqa: E402
    BACKUP_SUFFIXES,
    DOC_SUFFIXES,
    EDIT_TOOLS,
    EPHEMERAL_ARTIFACT_BASENAME_RE,
    EPHEMERAL_CLEANUP_DIRS,
    EXEC_TOOLS as RUN_TOOLS,
    HOOK_DENY_OUTPUT_RE,
    LIVING_SPEC_PATH_RE,
    LOCKFILE_BASENAMES,
    PATCH_FILE_RE,
    RUN_TOOL_PREFIXES,
    SHELL_PROGS,
    SNAPSHOT_SUFFIXES,
    SUBAGENT_TOOLS,
    _SHELL_WORD_ATOM_PAT,
    _SOURCE_TREE_DIRS,
    _change_declared_files,
    _check_same_turn_proposal_invariant,
    _collect_failed_call_ids,
    _command_of,
    _discover_active_change_dirs,
    _expand_tilde,
    _file_plan_matches,
    _file_sha256,
    _filter_container_dir_updates,
    _find_git_worktree_root,
    _find_managed_root_for_path as _find_managed_root,
    _find_repo_root,
    _is_antigravity,
    _is_legacy_stock_openspec,
    _is_managed_repo_dir as _is_managed_repo,
    _is_mcp_apply_edits,
    _is_mcp_run_checks,
    _is_production_source,
    _is_structural_boundary,
    _is_truthy_flag,
    _is_untracked_runtime_artifact,
    _is_user_prompt,
    _latest_user_turn_fingerprint,
    _load_spec_check,
    _load_transcript_entries as _entries,
    _parse_args,
    _parse_yaml_simple_exact,
    _prime_git_ignored_cache,
    _read_git_common_dir_fast,
    _read_receipt,
    _receipt_dir,
    _receipt_path,
    _resolve_agy_transcript,
    _resolve_codex_transcript,
    _safe_resolve,
    _strip_dot_slash,
    _strip_markdown_fences,
    _tool_cwd,
    _update_receipt,
    _validate_active_change,
    log_guard_warning,
    read_guard_mode,
)
from _harness_git import (  # noqa: E402
    _absorb_inter_turn_human_edits,
    _emergency_active,
    _filter_external_working_tree_files,
    _git_all_refs,
    _git_archive_commits_in_range,
    _git_blob_sha1,
    _git_commit_blob_oids,
    _git_committed_files_since,
    _git_common_dir_path,
    _git_current_branch,
    _git_dirty_files,
    _git_dirty_hashes,
    _git_head_changed_paths,
    _git_local_branch_tips,
    _git_ls_tree_ref,
    _git_path_existed_in_range,
    _git_paths_changed_between,
    _git_paths_in_rev_range,
    _git_reverted_archive_dirs,
    _git_show_ref,
    _git_toplevel_prefix,
    _git_verified_merge_blob_match,
    _git_working_tree_oids,
    _git_worktree_turn_commit_shas,
    _is_preexisting_commit,
    _ls_blob_oids,
    read_git_head_fast,
)
from _harness_shell import (  # noqa: E402
    _RUNNER_VALUE_FLAGS,
    _effective_capture_prog,
    _expand_shell_vars_rich,
    _extract_codex_exec_calls,
    _extract_docker_exec_inner,
    _expand_shell_glob,
    _expand_simple_braces,
    _extract_git_head_revert_paths_from_tokens,
    _has_glob_meta,
    _normalize_git_pathspec,
    _normalize_tool_name,
    _unwrap_exec_runners,
    _extract_nested_shell_scripts,
    _extract_redir_matches,
    _git_subcommand_with_cwd,
    _is_strictly_readonly_shell_cmd,
    _is_strictly_readonly_tokens,
    _non_flag_args,
    _parse_heredocs,
    _render_simple_printf,
    _shlex_tokens,
    _strip_quoted_text as _strip_quoted,
    _strip_shell_wrappers as _strip_shell_wrappers_and_keywords,
    extract_shell_write_targets,
)

# ---- Stop-specific declarative patterns & policy messages ----------------------------------

FIXED_ADJECTIVE_NOUNS = (
    r"width|height|size|header|footer|nav|navbar|sidebar|position|positioning|"
    r"layout|point|rate|income|interval|length|offset|buffer|seed|cost|price|"
    r"window|column|row|top|bottom|left|right"
)
_PASS_DIRECT_OBJ_LOOKAHEAD = (
    r"(?!\s+(?:the|a|an|this|that|its|their|our|your|it|them|him|her|me|us|"
    r"when|if|unless|because|where|while|into|through|along|back|down|up|over|out|"
    r"env|vars?|config|secrets?|headers?|flags?|options?|"
    r"values?|args?|arguments?|params?|parameters?|tokens?|data|props?|control|context)\b)"
)
_CLAIM_SUBJECT = (
    r"(?:(?:all|the)\s+)*"
    r"(?:(?:full|entire|whole|unit|integration|e2e|smoke|regression)\s+)?"
    r"(?:tests?|test\s+suites?|suites?|checks?|specs?|builds?|ci|lint(?:er|ing)?|type\s*-?checks?|mypy|tsc|pytest|jest|vitest)"
)
_CLAIM_AUX = r"(?:(?:now|all|already|also|just|still|successfully)\s+|(?:is|are|has|have|was|were)\s+)*"
_CLAIM_RESULT = rf"(?:pass(?:ed|ing|es)?{_PASS_DIRECT_OBJ_LOOKAHEAD}|green|clean|successful|succeed(?:s|ed|ing)?|completed?\s+successfully)"
CLAIM = re.compile(
    rf"\bfixed\b(?!-[a-z]|\s+({FIXED_ADJECTIVE_NOUNS})\b)"
    rf"|\b(works now|is working|all\s+pass(?:ed|ing|es)?{_PASS_DIRECT_OBJ_LOOKAHEAD}|"
    r"all\s+green(?=\s*(?:[.!,:;—–-]|$|\b(?:now|here)\b))|"
    r"(successfully )?deployed (to|successfully)|verified(?!\s+that\b)|ready to (merge|ship)|"
    r"all done|it'?s done|is done|(is|are|been|now) resolved|"
    r"(is|are|now|changes|implementation|work|task|migration|refactor|archive|merge) (now )?complete|"
    r"(?:successfully\s+)?(?:completed|finished)\s+(?:the\s+|this\s+|that\s+|my\s+|our\s+|all\s+)?(?:refactor(?:ing)?|migration|implementation|fix|changes?|updates?|work|task|feature|integration|cleanup|upgrade|rewrite|port|implementing|refactoring|migrating|updating|fixing|building|wiring)|"
    r"successfully\s+(?:implemented|completed|finished|fixed|resolved|built|migrated|refactored|updated|upgraded|wired)|"
    r"(everything|it|all|this|that) works|all working|"
    r"(?:implemented|built|updated|resolved)\s+and\s+working)\b"
    r"|\b(?:done|deployed)\b(?=\s*(?:[.!,:;—–-]|$))"
    r"|(完成了|已完成|全部完成|修好了|已修复|修复完成|改好了|改完了|可以用了|写好了|搞定|都通过|部署好了|已部署|"
    r"完毕|已解决|解决了|已经好了|没问题了|已修改|修改好了|已实现|实现好了|已上线(?!.{0,4}(?:年|个月|周|天)))",
    re.IGNORECASE,
)
VERIFICATION_CLAIM = re.compile(
    rf"\b(?:{_CLAIM_SUBJECT}\s+{_CLAIM_AUX}{_CLAIM_RESULT}|"
    r"all\s+green(?=\s*(?:[.!,:;—–-]|$|\b(?:now|here)\b))|"
    rf"(?:i\s+)?ran\s+(?:the\s+)?(?:tests?|suite|checks?|build)\s+and\s+(?:they|it|all)\s+(?:pass(?:ed|ing|es)?{_PASS_DIRECT_OBJ_LOOKAHEAD}|succeeded|are\s+green)|"
    r"(?:tests?|pytest|jest|vitest|cargo\s+test|go\s+test|npm\s+test)\s*[:—–-]\s*\d+\s+pass(?:ed|ing)|"
    r"verified\s+(?:with|via|by)\s+(?:tests?|pytest|jest|vitest|build|running)|"
    r"(?:changes?|fix|code|it)\s+(?:is|are)\s+verified|"
    r"ready\s+to\s+(?:merge|ship|deploy))\b"
    r"|(?:(?:所有|全部)?(?:测试|单测|检查|校验)(?:都|均|全部)?(?:已经|已)?(?:通过|跑通)(?!后|之?前|再|才|时|率)|测试全部通过(?!后|之?前|再|才|时)|测试(?:通过|跑通)了|"
    r"验证通过(?!后|之?前|再|才|时)|已验证通过|(?:构建|编译)(?:已经|已)?(?:通过|成功)(?!后|之?前|再|才|时|率)|可以(?:合并|上线|发布)了)",
    re.IGNORECASE,
)
SENTENCE_SPLIT = re.compile(r"(?:\.(?=\s|$)|[?!\n。！？])")
CLAUSE_SPLIT = re.compile(r"[:;,\n—–。！？；：，、]|(?<=\s)-(?=\s)")
NON_ASSERTION_START_RE = re.compile(
    r"^\s*(?:"
    r"(?:acceptance\s+criteria|definition\s+of\s+done|to\s+be\s+done|requirements?|criteria|goal|expected)\s*:|验收标准\s*[:：]|"
    r"(?:if|once(?!\s+(?:i|we)\s+(?!can\b|will\b|shall\b|should\b|may\b|might\b|have\b|get\b|run\b|verify\b|confirm\b|finish\b|merge\b|ship\b|deploy\b|pass\b)[a-z]+\b)|"
    r"after\s+(?:you|we|the\s+user|they)\s+(?:confirm|approve|review|sign\s+off|reply|respond|agree|decide|check|verify|test|run|finish)\b|"
    r"when|unless|assuming|provided|should|whether)\b|如果|若|一旦|只要|等)",
    re.IGNORECASE,
)
ADVISORY_SENTENCE_RE = re.compile(
    r"^\s*(?:(?:please|kindly)\s+)?"
    r"(?:(?:make\s+sure|ensure|be\s+sure|remember\s+to|don'?t\s+forget|verify|check|confirm|run|try)\b|"
    r"before\s+\w+ing\b|you\s+(?:should|must|need\s+to|can|might)\b|we\s+(?:should|must|need\s+to)\b|"
    r"let'?s\s+(?:make\s+sure|ensure|verify|check)\b|"
    r"(?:do|does|did|can|could|would|will|should|is|are|have|has)\b)"
    r"|^\s*(?:请|确保|请确保|记得|务必|需要(?!的)|应该|合并前|发布前|确认一下|先确认|是否|能否)",
    re.IGNORECASE,
)
ADVISORY_PREFIX_RE = re.compile(
    r"\b(?:make(?:s)?\s+sure|ensures?|be\s+sure|remember\s+to|need(?:s)?\s+to|should|must|verif(?:y|ies)\s+that|"
    r"check(?:s)?\s+(?:that|if|whether)|(?:please|need(?:s)?\s+to|should|must|to)\s+confirm\s+(?:that|if|whether)|confirms\s+(?:that|if|whether)|before\s+\w+ing)\b"
    r"|(?:请确保|确保|需要(?!的)|应该|务必|确认一下|先确认|合并前|发布前)",
    re.IGNORECASE,
)
NEGATION_EN = re.compile(
    r"\b(?:not|never|no|none|neither|nor|cannot|without|if|once|when|until|unless|whether)\b|n't\b|\bafter(?:\s+(?:the|all|our|these))*\s*$",
    re.IGNORECASE,
)
NEGATION_ZH = re.compile(r"[没未不尚若如]")
_PARTIAL_PREFIX_RE = re.compile(
    r"(?:\b(\d+)\s*(?:/|\s+(?:of|out\s+of)\s+)\s*(\d+)\s+(?:of\s+)?|"
    r"(?:\bonly\s+(?:half|some|part|a\s+few)|\b(?:half|some|most|part|a\s+few|partially)|"
    r"\balmost)(?:\s+of)?\s+)(?:the\s+|our\s+|these\s+)?$",
    re.IGNORECASE,
)
_EXPLICIT_CLAIM_SUBJ_RE = re.compile(
    r"^(?:(?:all|the|our|these|those|this|that|it|they|everything|"
    r"tests?|test\s+suites?|suites?|checks?|specs?|builds?|ci|lint(?:er|ing)?|type\s*-?checks?|"
    r"mypy|tsc|pytest|jest|vitest|changes?|fix|code|implementation|work|task|migration|refactor|archive|merge|i|we)\b|it's\b)",
    re.IGNORECASE,
)
_ZERO_FAILURE_RE = re.compile(
    r"\b(?:0|zero|no(?:\s+longer)?|without)\s+(?:[a-z]+\s+){0,2}(?:fail(?:s|ed|ing|ures?)?|errors?|broken|missing|pending|unimplemented|incomplete)\b",
    re.IGNORECASE,
)
_ONGOING_FAILURE_RE = re.compile(
    r"\b(?:(?:is|are|remains?|still)\s+(?:still\s+|currently\s+)?(?:not\s+(?:yet\s+)?(?:done|complete|finished|wired|implemented|fixed|passing|working)|"
    r"fail(?:ing|s)?|red|broken|missing|pending|incomplete|unimplemented|unfinished|blocked|left|remaining|todo|wip)|"
    r"(?:still\s+)?(?:fails|failing\s+on|breaks|errors?\s+out|needs?\s+(?:work|fix(?:es|ing)?|changes?|to\s+be\b))|"
    r"not\s+(?:yet\s+)?(?:done|complete|finished|wired|implemented|fixed|passing|working)|"
    r"remains?\s+to\s+be\b|haven't\s+(?:fixed|finished|implemented|wired|verified|passed)\b|hasn't\s+(?:passed|finished|worked)\b|"
    r"[1-9]\d*\s+(?:[a-z]+\s+){0,2}(?:fail(?:ed|ing|s|ures?)?|errors?|broken|missing|pending))\b"
    r"|(?:(?:仍然?|还|尚)(?:失败|报错|缺失|未完成|没修|未通过|不通过|有问题)|还有.{0,12}(?:失败|未完成|没修|缺失|报错|不通过)|"
    r"但是.{0,12}(?:失败|报错|未通过|不通过|有问题|未完成))",
    re.IGNORECASE,
)
_PRODUCT_BEHAVIOR_CLAUSE_RE = re.compile(
    r"\b(?:when|if)\b[^,;—–\n]*|\bnow\s+(?:fails?\s+(?:with|fast|closed|early)|errors?\s+out\b)[^,;—–\n]*|"
    r"\bwhich\s+(?:now\s+)?(?:fails?\s+(?:with|fast|closed|early)|errors?\s+out\b)[^,;—–\n]*",
    re.IGNORECASE,
)
_CONTRAST_FAILURE_RE = re.compile(
    r"\b(?:but|however|though|although|yet|while|whereas|except)\b[^.!?\n]*?"
    r"\b(?<!was\s)(?<!were\s)(?<!previously\s)"
    r"(?:fail(?:s|ed|ing|ures?)?|broken|missing|pending|incomplete|unimplemented|skipped|errors)\b",
    re.IGNORECASE,
)
UNVERIFIED_DISCLAIMER_RE = re.compile(
    r"\b(?:unverified|not\s+(?:yet\s+)?verified|could\s+not\s+run|couldn't\s+run|"
    r"unable\s+to\s+run|did\s+not\s+run|didn't\s+run|haven't\s+run|have\s+not\s+run|"
    r"cannot\s+run|can't\s+run|not\s+run\s+(?:yet|here)|without\s+running)\b"
    r"|未验证|尚未验证|未能运行|无法运行|没跑测试|未运行测试",
    re.IGNORECASE,
)

CHANGE_SPEC_PATH_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/\s'\"]+)(?:/|$)")
CHANGE_SPEC_REL_RE = re.compile(r"^(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/\s'\"]+)(?:/|$)")
CHANGE_DELTA_SPEC_PATH_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))[^/\s'\"]+/specs/.+/spec\.md$")
CHANGE_DELTA_SPEC_REL_RE = re.compile(r"^(?:openspec/|specs/)?changes/(?!archive(?:/|$))[^/\s'\"]+/specs/.+/spec\.md$")
CHANGE_MEMORY_PATH_RE = re.compile(
    r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))[^/\s'\"]+/(?:handoff\.md$|learnings\.md$|workers(?:/|$))"
)
CHANGE_MEMORY_REL_RE = re.compile(
    r"^(?:openspec/|specs/)?changes/(?!archive(?:/|$))[^/\s'\"]+/(?:handoff\.md$|learnings\.md$|workers(?:/|$))"
)
CHANGE_ARCHIVE_PATH_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/")
LIVING_SPEC_REL_FALLBACK_RE = re.compile(r"(?:^|/)(?:openspec/)?specs/(?!changes(?:/|$))(?:[^/\s'\"]+/)*spec\.md$")
ALL_REDIR_STRIP_RE = re.compile(rf"""(?:\d+)?(?:&>>?|>>?|>\|\s*|<>|<&|>&|<)\s*{_SHELL_WORD_ATOM_PAT}""")

_AGENT_CFG_DIR_RE = re.compile(r"^(?:\.claude|\.codex|\.agent|\.agents|\.gemini|\.cursor)/", re.I)
HIGH_SIGNAL_SYNC_RE = re.compile(
    r"(?:^|/)(?:config|rules|rules-source|golden|golden[-_]?cases?)/|"
    r"(?:^|/)(?:tests?|__tests__|fixtures|testdata)/[^/]*golden|"
    r"(?:^|/)openapi[^/]*\.(?:ya?ml|json)$|\.(?:proto|graphql)$|"
    r"(?:^|/)(?:rule|decision|risk|schema|api|contract|change|issue)[-_]register\.md$|(?:^|/)issue-tracker\.md$",
    re.I,
)
SPEC_SYNC_EXEMPT_RE = re.compile(
    r"\bno\s+spec\s+delta\b|\bspec\s+unchanged\b|未改对外行为|纯实现修复",
    re.I,
)

# Pass/failure markers used when a command masks exit status (`| tail`, `|| true`, `; ...`, inline subprocess)
MASKED_TEST_FAILURE_RE = re.compile(
    r"(?m)(?:^FAILED(?:\s|\(|:|$)|^FAIL(?:\s|:|$)|\b[1-9]\d*\s+failed\b|\b[1-9]\d*\s+failing\b|"
    r"\b[1-9]\d*\s+errors?\b|^\s*#\s*fail\s+[1-9]\d*\b|^\s*[1-9]\d*\s+fail\b|^\s*not ok\s+\d+\b|"
    r"\berror TS\d+\b|\berror\[E\d+\]|Traceback \(most recent call last\)|AssertionError:|"
    r"ERRORS\s*\(|npm ERR!|\b(?:TEST|BUILD)\s+FAILED\b|\bFailed!\s*-|\bSome\s+tests\s+failed\b|"
    r"Command failed|exit status [1-9]|EXIT_CODE=[1-9]|"
    r"^\s*(?:[Ee][Xx][Ii][Tt](?:\s+[Cc][Oo][Dd][Ee])?)\s*[=:]\s*[1-9]\d*\s*$|"
    r"\bpanic:|\b(?:build|compilation) failed\b|^\s*Error:)"
)
MASKED_TEST_PASS_RE = re.compile(
    r"(?m)(?:^OK(?:\s|\(|$)|^ok\s+\S|\b\d+\s+[Pp]ass(?:ed|ing)\b|^\s*[1-9]\d*\s+pass\b|"
    r"\b0\s+[Ff]ail(?:ed|ures?)?\b|\b0\s+[Ee]rrors?\b|^\s*#\s*pass\s+[1-9]\d*\b|^\s*#\s*fail\s+0\b|"
    r"^PASS(?:\s|$)|\bPASSED\b|\bPassed!\s*-|test result:\s*ok\b|All checks passed|\bAll\s+tests\s+passed\b|"
    r"\b100%\s+tests\s+passed\b|Success:\s*no issues|Tests:\s+\d+\s+passed|"
    r"\bbuilt in \d|\bCompiled successfully\b|\bSuccessfully compiled\b|"
    r"\bBUILD SUCCESS(?:FUL)?\b|\b(?:TEST|BUILD|Test|Build)\s+(?:SUCCEEDED|Succeeded)\b|"
    r"\bApply\s+complete!|\bNo\s+changes\.|"
    r"\bFinished\s+`?(?:dev|release|test|bench)\b|\bDone in \d|\bRoute \((?:app|pages)\)(?=\s|$))"
)
_EMPTY_OUTPUT_PLACEHOLDERS = frozenset({
    "(bash completed with no output)",
    "(no content)",
    "(no output)",
})
SILENT_VERIFY_PROGS = frozenset({
    "tsc", "vue-tsc", "svelte-check", "eslint", "ruff", "mypy", "pyright", "basedpyright",
    "flake8", "pylint", "pyflakes", "biome", "oxlint", "stylelint", "shellcheck", "hadolint",
    "black", "isort", "gofmt", "prettier", "golangci-lint", "staticcheck",
})

# Positive-evidence verification runner classification
_DEDICATED_VERIFY_PROGS = frozenset({
    "pytest", "py.test", "jest", "vitest", "mocha", "ava", "tap", "uvu", "karma",
    "jasmine", "qunit", "playwright", "cypress", "maestro", "rspec", "minitest",
    "phpunit", "ctest", "bats", "k6", "locust", "tox", "nox", "coverage", "nyc", "c8",
    "gotestsum", "act",
    "behave", "cucumber", "newman", "hurl", "venom", "stryker", "mutmut", "storybook",
    "tsc", "vue-tsc", "svelte-check", "mypy", "pyright", "basedpyright", "flake8",
    "pylint", "pyflakes", "bandit", "vulture", "shellcheck", "hadolint", "stylelint",
    "oxlint", "golangci-lint", "staticcheck", "phpstan", "psalm", "ktlint", "detekt",
    "swiftlint", "clang-tidy", "cppcheck", "yamllint", "markdownlint", "actionlint", "ansible-lint",
    "tflint", "trivy", "semgrep", "gitleaks", "checkov", "xcodebuild",
    "make", "gmake", "just", "task", "poe", "ninja", "buck2", "gradle", "gradlew", "mvn",
    "mvnw", "ant", "sbt", "lein", "rebar3", "stack", "cabal", "rake", "tsx", "ts-node",
    "pre-commit", "next", "vite", "webpack", "esbuild", "rollup", "turbo", "nx", "lerna", "moon",
    "biome", "eslint", "ruff", "black", "isort", "prettier", "gofmt", "rubocop", "sqlfluff",
    "gcc", "g++", "clang", "clang++", "rustc", "javac",
})
_SUBCMD_VERIFY_PROGS: dict[str, frozenset[str]] = {
    "go": frozenset({"test", "vet", "build", "generate"}),
    "cargo": frozenset({"test", "nextest", "check", "build", "clippy", "bench", "doc", "run", "miri", "audit", "llvm-cov"}),
    "dotnet": frozenset({"test", "build", "run", "vstest", "msbuild"}),
    "swift": frozenset({"test", "build", "run"}),
    "flutter": frozenset({"test", "analyze", "build", "drive"}),
    "dart": frozenset({"test", "analyze", "compile", "run"}),
    "deno": frozenset({"test", "check", "lint", "compile", "run", "task", "bench"}),
    "zig": frozenset({"test", "build", "run"}),
    "mix": frozenset({"test", "compile", "credo", "dialyzer", "escript.build"}),
    "meson": frozenset({"test", "compile"}),
    "bazel": frozenset({"test", "build", "run"}),
    "composer": frozenset({"test", "validate", "run-script", "exec"}),
    "terraform": frozenset({"validate", "plan", "test", "apply"}),
    "tofu": frozenset({"validate", "plan", "test", "apply"}),
    "helm": frozenset({"lint", "template", "test"}),
    "uv": frozenset({"build", "format"}),
    "poetry": frozenset({"build", "check"}),
    "rails": frozenset({"test", "spec"}),
    "dune": frozenset({"test", "runtest", "build"}),
    "forge": frozenset({"test", "build", "coverage", "verify-contract", "lint"}),
    "cdk": frozenset({"synth", "diff", "doctor"}),
    "expo": frozenset({"export", "doctor"}),
}
_LIVE_PROBE_PROGS = frozenset({
    "curl", "http", "xh", "wget", "grpcurl", "websocat",
    "psql", "mysql", "mariadb", "sqlite3", "redis-cli", "pg_isready", "mongosh", "mongo",
    "nc", "dig", "nslookup",
})
_PY_VERIFY_MODULES = frozenset({
    "pytest", "unittest", "mypy", "pyright", "basedpyright", "ruff", "flake8", "pylint",
    "pyflakes", "coverage", "doctest", "py_compile", "compileall", "build", "tox", "nox",
    "behave", "nose", "nose2", "bandit", "vulture", "black", "isort", "pre_commit",
})
_JS_PKG_NON_VERIF_SUBS = frozenset({
    "install", "i", "add", "remove", "rm", "uninstall", "ci", "update", "up", "upgrade",
    "init", "link", "unlink", "config", "login", "logout", "whoami", "cache", "prune",
    "list", "ls", "outdated", "why", "info", "view", "search", "help", "version", "create",
})
_NON_VERIFY_TASK_EXACT = frozenset({
    "clean", "distclean", "clobber", "mrproper", "clean-all",
    "help", "list", "version", "info", "status", "about", "projects", "tasks", "properties", "dependencies",
    "format", "fmt", "prettier", "autofix", "fix",
    "install", "uninstall", "deps", "setup", "init", "bootstrap", "prepare", "postinstall", "preinstall",
    "env", "venv", "wrapper", "reload",
    "dev", "serve", "server", "start", "stop", "restart", "up", "down", "watch", "storybook",
    "shell", "repl", "console", "login", "logout", "link", "unlink", "connect",
    "deploy", "release", "publish", "push", "tag", "bump",
    "migrate", "migration", "makemigrations", "upgrade", "downgrade", "seed", "reset", "prune", "gc", "telemetry", "daemon", "bin",
    "report", "graph", "show", "repair", "changed", "diff", "site", "logs", "tail", "open",
    "gen", "generate", "codegen", "doc", "docs", "runserver", "noop", "echo", "true", "false", "print", "hello",
    "new", "dbshell", "collectstatic", "createsuperuser", "startapp", "startproject",
})
_PY_NON_VERIFY_MODS = frozenset({
    "pip", "pip3", "wheel", "twine", "virtualenv", "venv", "ensurepip", "setuptools", "flit", "hatchling",
    "uvicorn", "gunicorn", "hypercorn", "granian", "spec_check", "check_indexes",
})
_PY_SERVER_MODS = frozenset({
    "flask", "fastapi", "streamlit", "gradio", "jupyter", "notebook", "bokeh", "dash", "sanic",
})
_GENERIC_VERIFY_SUBCMDS = frozenset({
    "test", "check", "lint", "typecheck", "verify", "validate", "ci", "e2e", "audit", "vet", "build", "compile",
})
_GENERIC_NON_VERIFY_PROGS = frozenset({
    "git", "docker", "docker-compose", "podman", "podman-compose", "kubectl",
    "npm", "pnpm", "yarn", "bun", "pip", "pip3", "pipenv", "rye", "conda", "pipx",
    "brew", "apt", "apt-get", "yum", "dnf", "pacman", "apk", "cmake", "spec_check.py", "check_indexes.py",
})
_NON_VERIFY_TASK_SUFFIXES = (
    ":fix", "-fix", ":format", "-format", ":fmt", "-fmt", ":clean", "-clean",
    ":dev", "-dev", ":serve", "-serve", ":start", "-start",
    ":deploy", "-deploy", ":publish", "-publish",
    ":release", "-release", ":watch", "-watch",
    ":migrate", "-migrate", ":seed", "-seed", ":reset", "-reset",
    ":install", "-install",
)
_NON_VERIFY_TASK_PREFIXES = ("db:", "dependency:", "versions:", "wrapper:", "archetype:", "help:")
_NON_VERIFY_SHELL_UTILS = frozenset({
    "echo", "printf", "true", "false", "cat", "ls", "pwd", "grep", "egrep", "fgrep", "rg", "ag", "ack",
    "head", "tail", "wc", "sed", "gsed", "awk", "gawk", "sleep", "date", "seq", "git",
    "rm", "cp", "mv", "mkdir", "rmdir", "ln", "touch", "chmod", "chown", "find", "fd", "fdfind",
    "which", "id", "whoami", "hostname", "uname", "env", "printenv", "sort", "uniq", "cut", "tr", "tee",
    "yes", "stat", "readlink", "realpath", "dirname", "basename", "tree", "du", "df", "man", "tldr",
    "less", "more", "bat", "exa", "eza", "lsd", "file", "strings", "hexdump", "xxd", "od", "diff", "cmp",
    "comm", "jq", "yq", "fzf", "open", "xdg-open", "pbcopy", "pbpaste",
    "cd", "pushd", "popd", "dirs", "command", "type", "builtin", "hash", "alias", "unalias", "export",
    "unset", "set", "shopt", "local", "declare", "typeset", "readonly", "read", "test", "[", "[[", ":",
    "source", ".", "exit", "return", "shift", "trap", "wait", "kill", "jobs", "fg", "bg", "umask", "ulimit",
    "tar", "zip", "unzip", "gzip", "gunzip", "xz", "ssh", "scp", "rsync", "sftp", "ping", "ps", "lsof",
    "free", "uptime", "mktemp", "base64", "shasum", "sha256sum", "md5", "md5sum", "dd", "install", "patch", "crontab",
})
_SHORT_V_IS_VERSION_PROGS = frozenset({
    "tsc", "vue-tsc", "eslint", "prettier", "biome", "vite", "next", "webpack", "esbuild",
    "rollup", "jest", "vitest", "playwright", "cypress", "tsx", "ts-node",
    "npm", "pnpm", "yarn", "bun", "node", "make", "gmake", "gradle", "gradlew", "mvn", "mvnw",
})
_BUILD_TASK_RUNNERS = frozenset({
    "make", "gmake", "just", "task", "poe", "rake", "gradle", "gradlew", "mvn", "mvnw", "nx", "turbo",
})
_NON_VERIFY_SUBCMDS: dict[str, frozenset[str]] = {
    "playwright": frozenset({"install", "install-deps", "uninstall", "codegen", "show-report", "open", "cr", "ff", "wk", "pdf", "screenshot", "show-trace", "clear-cache"}),
    "cypress": frozenset({"install", "cache", "info", "version", "open"}),
    "storybook": frozenset({"init", "dev", "upgrade", "automigrate", "info", "doctor"}),
    "vitest": frozenset({"list", "bench"}),
    "coverage": frozenset({"erase", "html", "xml", "lcov", "json", "annotate", "combine", "debug"}),
    "pre-commit": frozenset({"install", "install-hooks", "uninstall", "autoupdate", "clean", "gc", "init-templatedir", "sample-config", "migrate-config"}),
    "turbo": frozenset({"login", "logout", "link", "unlink", "prune", "telemetry", "daemon", "bin", "gen"}),
    "ruff": frozenset({"clean", "rule", "linter", "version", "server"}),
}
_TRANSPARENT_PIPE_CONSUMERS = frozenset({"tee", "cat", "tail", "xcbeautify"})
_UNMASKED_HARD_FAILURE_RE = re.compile(
    r"(?m)(?:^FAILED(?:\s|\(|:|$)|^FAIL(?:\s|:|$)|\b[1-9]\d*\s+failed\b|\b[1-9]\d*\s+failing\b|"
    r"^\s*#\s*fail\s+[1-9]\d*\b|^\s*not ok\s+\d+\b|\b(?:TEST|BUILD)\s+FAILED\b|\berror TS\d+\b)"
)
_PY_STDLIB_MODS: frozenset[str] = getattr(sys, "stdlib_module_names", frozenset()) | frozenset({
    "argparse", "ast", "base64", "collections", "csv", "datetime", "ensurepip", "functools",
    "hashlib", "http", "io", "itertools", "json", "logging", "math", "os", "pathlib", "pdb",
    "platform", "random", "re", "shutil", "site", "socket", "sqlite3", "string", "subprocess",
    "sys", "sysconfig", "this", "time", "timeit", "typing", "urllib", "venv", "webbrowser", "xml",
})
_HOST_FLAG_PROGS = frozenset({
    "psql", "mysql", "mariadb", "redis-cli", "ssh", "scp", "sftp", "curl",
    "pg_isready", "mongosh", "mongo", "nc", "telnet", "ping", "rsync", "sqlite3",
})
_PKG_MGR_VALUE_FLAGS = frozenset({
    "-C", "--dir", "--prefix", "--filter", "-F", "--workspace", "-w", "--cwd",
})
_TASK_VALUE_FLAGS = frozenset({
    "-f", "--file", "--makefile", "--justfile", "--taskfile", "-C", "--directory", "-d", "--dir",
    "--working-dir", "-p", "--project", "--projects", "-P", "--filter", "-F", "--cwd", "-t", "--target", "--targets",
    "-chdir", "--package-path", "--manifest-path", "--target-dir", "--config",
})
_SYSTEM_BIN_PREFIXES = ("/bin/", "/usr/bin/", "/sbin/", "/usr/sbin/", "/opt/homebrew/bin/", "/usr/local/bin/")

SPEC_VALIDATE_REASON = (
    "You edited change spec artifact(s) under `changes/<slug>/` this turn without running "
    "`spec_check.py validate` after the last spec edit. Run `spec_check.py validate` before claiming completion."
)
LIVING_SPEC_AUDIT_REASON = (
    "You edited living spec file(s) (`specs/<cap>/spec.md`) directly this turn without running "
    "`spec_check.py audit` (and `check_indexes.py` when `index.md` exists) after the last edit. "
    "Run the living-spec audit before claiming completion."
)
OPEN_DEC_REASON = (
    "You edited production source files while an active `changes/<slug>/proposal.md` still has "
    "unchecked `[DEC-NN]` sign-off item(s). Halt and obtain human sign-off before claiming completion."
)
ARCHIVE_AUDIT_REASON = (
    "You merged or archived a spec change this turn without running post-merge `spec_check.py audit` "
    "(and `check_indexes.py` when `index.md` exists). Run the post-merge audit before claiming completion."
)
SPEC_SYNC_REASON = (
    "You modified multiple production source files (or production code alongside rules/config/contracts/"
    "golden cases/registers, or across 3+ consecutive unsynced code turns) while an active spec-bearing change exists, "
    "without updating `changes/<slug>/specs/**/spec.md` or running `spec_check.py drift`. Sync the delta spec, run "
    "`spec_check.py drift`, or state explicitly why no spec update is needed (`no spec delta`, `spec unchanged`, "
    "`未改对外行为`, `纯实现修复`; citing `[REQ-...]` alone does not exempt spec-drift checks)."
)
REVIEW_REPORT = re.compile(r"spec conformance|findings \(standards\)|^\s*findings\s*:", re.I | re.M)
SEVERE_FINDING = re.compile(r"\bP[01]\b")
REVIEW_REASON = (
    "This code review reports a P0/P1 finding, but no independent subagent was dispatched this turn "
    "to refute it (code-review iron law 6). Give each P0/P1 to a fresh subagent with the finding, the "
    "cited rule and the repository - not your reasoning - and drop or demote what it refutes. If no "
    "subagent is available, re-check in a separate pass and label those findings self-checked."
)
REASON = (
    "You edited files this turn and ran no command after the last edit, but your message "
    "claims success. Run the command that proves the claim (tests, build, a reproduction, "
    "a live check), then report what ran, where, and the result. If it cannot be run, say "
    "explicitly that it is unverified."
)
PENDING_UNVERIFIED_REASON = (
    "An earlier turn in this session left unverified code edit(s) still present on disk and no "
    "verification command has run since, but your message claims tests/checks pass or the work is "
    "ready. Run the verification command and report what ran, where, and the result, or state "
    "explicitly that it is unverified."
)


# ---- Completion claim & tool classification ------------------------------------------------

def _strip_code_spans(text: str) -> str:
    no_fences = _strip_markdown_fences(text)
    return re.sub(r"`[^`\n]+`", " ", no_fences)


def _iter_sentences(text: str):
    """Yield `(sentence_body, end_punct)` excluding sentence-final delimiters from `sentence_body`."""
    pos = 0
    for m in SENTENCE_SPLIT.finditer(text):
        yield text[pos : m.start()], m.group(0)
        pos = m.end()
    if pos < len(text):
        yield text[pos:], ""


_PRESENT_SUBORD_CHECK_PAT = (
    r"\b(?:checks?|verif(?:y|ies)|tests?|reports?|returns?|confirms?|validates?|ensures?|determines?)\s+(?:whether|if)\b"
)
_EXEMPT_ADVISORY_SPLIT_START_PAT = (
    r"^\s*(?:before\s+\w+ing|(?:did|have|has)\s+(?:a\s+|an\s+|the\s+)?(?:\w+\s+){0,2}check)\b"
)
_CLAUSE_GOV_VERB_PAT = (
    r"\b(?:make(?:s)?\s+sure|ensures?|be\s+sure|verif(?:y|ies)\s+(?:that|if|whether)|"
    r"checks?\s+(?:that|if|whether)|"
    r"(?:please|need(?:s)?\s+to|should|must|to)\s+confirm\s+(?:that|if|whether)|confirms\s+(?:that|if|whether))\b"
)


_GATE_POLICY_MUST_PAT = (
    r"\b(?:branch(?:es)?|pr|prs|pull\s+requests?|merge\s+requests?|ci|commits?)\s+must\b"
)
_GATE_POLICY_NEED_PAT = (
    r"\b(?:branch(?:es)?|pr|prs|pull\s+requests?|merge\s+requests?|ci|commits?)\s+"
    r"(?:need(?:s)?\s+to|has\s+to|have\s+to)\b"
)
_GATE_POLICY_LEAD_PAT = (
    r"^\s*(?:to|before|in\s+order\s+to)\s+(?:merg(?:e|ing)|releas(?:e|ing)|ship(?:ping)?|deploy(?:ing)?)\b"
)


def _is_gate_policy_clause(text: str, sent_body: str = "") -> bool:
    """True only for strict CI/merge-gate requirement prose (`must`, or `needs/has to` under an explicit merge/release lead-in)."""
    if re.search(
        r"\b(?:now|already|finally)\b|\bmust\s+have\s+(?:been|fixed|resolved|passed|worked|broken|cleared|updated)\b",
        text,
        re.I,
    ):
        return False
    if re.search(_GATE_POLICY_MUST_PAT, text, re.I):
        return True
    return bool(sent_body and re.search(_GATE_POLICY_LEAD_PAT, sent_body, re.I) and re.search(_GATE_POLICY_NEED_PAT, text, re.I))


def _governs_claim_object(text: str) -> bool:
    """True when a clause-taking governance verb (`ensure`, `make sure`, `verifies that`) governs a build/test/CI verification claim."""
    if re.search(r"\b(?:ran|did|made|performed)\s+(?:a\s+|an\s+|the\s+)?(?:\w+\s+){0,2}check\s+(?:whether|if|that)\b", text, re.I):
        return False
    m_g = re.search(_CLAUSE_GOV_VERB_PAT, text, re.I)
    if m_g is None:
        return False
    tail = text[m_g.end() :]
    return bool(VERIFICATION_CLAIM.search(tail))


def _is_present_subord_check(text: str) -> bool:
    return bool(
        re.search(_PRESENT_SUBORD_CHECK_PAT, text, re.I)
        and not re.search(
            r"\b(?:ran|did|made|performed|added|wrote|created|built|have|has)\s+(?:a\s+|an\s+|the\s+)?(?:\w+\s+){0,2}check\s+(?:whether|if|that)\b",
            text,
            re.I,
        )
    )


def _split_compound_claim_prefix(raw_clause: str, matched: str) -> tuple[str, str, bool]:
    """Return `(left_prefix, effective_prefix, was_split)` for coordinate `and`/`but` claim clauses."""
    has_subj = bool(_EXPLICIT_CLAIM_SUBJ_RE.match(matched))
    if (
        has_subj
        and not re.search(r"\b(?:until|unless|if|when|while)\b", raw_clause, re.I)
        and re.search(r"\b(?:and|but)\s+(?:(?:now|also|both|still|already|our|my|the|these|those|all|\d+)\s+)*$", raw_clause, re.I)
        and not re.search(r"\bno\s+(?!longer\b)(?:\w+\s+){1,2}and\s*$", raw_clause, re.I)
    ):
        if not _is_present_subord_check(raw_clause):
            m_sep = None
            for m_c in re.finditer(r"\b(?:and|but)\b", raw_clause, re.I):
                m_sep = m_c
            if m_sep is not None:
                return raw_clause[: m_sep.start()], raw_clause[m_sep.end() :], True
    return "", raw_clause, False


def _clause_negated(raw_clause: str, matched: str, *, split_prefix: tuple[str, str, bool] | None = None) -> bool:
    m_part = _PARTIAL_PREFIX_RE.search(raw_clause)
    if (
        (m_part is not None and (m_part.group(1) is None or int(m_part.group(1)) < int(m_part.group(2))))
        or re.search(r"\b(?:until|unless)\b|(?:\b(?:not|never|no|cannot)\b|n't\b)\s+(?:\w+\s+){0,3}that\b", raw_clause, re.I)
    ):
        return True
    has_subj = bool(_EXPLICIT_CLAIM_SUBJ_RE.match(matched))
    _, clause, was_split = split_prefix if split_prefix is not None else _split_compound_claim_prefix(raw_clause, matched)
    if not was_split and not has_subj and re.search(r"(?:\b(?:not|never|no|cannot|without)\b|n't\b)\s+(?:\w+\s+){0,4}\b(?:and|or)\b", raw_clause, re.I):
        return True
    if re.search(
        r"(?<!regardless of )\bwhether\b|^\s*before\b|"
        r"\b(?:explains?|explained|explaining|describ(?:e|es|ed|ing)|document(?:s|ed|ing)?|show(?:s|ed|ing)?|"
        r"reason|understand(?:ing)?|investigat(?:e|es|ed|ing)|check(?:s|ed|ing)?|note(?:s|d)?|comment(?:s|ed|ing)?|about)\s+why\b",
        clause,
        re.I,
    ):
        return True
    return bool(NEGATION_EN.search(" ".join(clause.split()[-3:])) or NEGATION_ZH.search(clause[-3:]))


def _split_clauses(sent_body: str) -> tuple[list[int], list[int], list[str]]:
    starts: list[int] = []
    ends: list[int] = []
    texts: list[str] = []
    pos = 0
    for m in CLAUSE_SPLIT.finditer(sent_body):
        starts.append(pos)
        ends.append(m.start())
        texts.append(sent_body[pos : m.start()])
        pos = m.end()
    starts.append(pos)
    ends.append(len(sent_body))
    texts.append(sent_body[pos:])
    return starts, ends, texts


def _has_claim_assertion(text: str, pattern: re.Pattern[str]) -> bool:
    """Compact linear-time clause-scoped lexical gate (skipping disclaimers, questions, headings, conditionals, advisories, negations, trailing failures)."""
    if not text or UNVERIFIED_DISCLAIMER_RE.search(text):
        return False
    clean = _strip_code_spans(text)
    for sent_body, end_punct in _iter_sentences(clean):
        if not sent_body.strip() or end_punct in ("?", "？") or NON_ASSERTION_START_RE.match(sent_body):
            continue
        cl_starts, cl_ends, cl_texts = _split_clauses(sent_body)
        n_cl = len(cl_texts)
        cl_fail = [False] * n_cl
        for i_c, c_txt in enumerate(cl_texts):
            if not c_txt.strip():
                continue
            c_nz = _ZERO_FAILURE_RE.sub(" ", c_txt)
            if _CONTRAST_FAILURE_RE.search(c_nz) or _ONGOING_FAILURE_RE.search(_PRODUCT_BEHAVIOR_CLAUSE_RE.sub(" ", c_nz)):
                cl_fail[i_c] = True
        suffix_fail = [False] * n_cl
        seen_f = False
        for i_c in range(n_cl - 1, -1, -1):
            suffix_fail[i_c] = seen_f
            seen_f = seen_f or cl_fail[i_c]
        quote_positions = [idx for idx, ch in enumerate(sent_body) if ch == '"'] if '"' in sent_body else []
        for m in pattern.finditer(sent_body):
            start, end = m.start(), m.end()
            if quote_positions and (bisect_right(quote_positions, start - 1) % 2 == 1):
                continue
            ci_start = max(0, bisect_right(cl_starts, start) - 1)
            ci_end = max(ci_start, bisect_right(cl_starts, max(start, end - 1)) - 1)
            if suffix_fail[ci_end]:
                continue
            full_clause = cl_texts[ci_start].strip()
            raw_clause = sent_body[cl_starts[ci_start] : start]
            matched_str = m.group(0).strip()
            if (
                ci_start > 0
                and sent_body[cl_ends[ci_start - 1] : cl_starts[ci_start]].strip() == ","
                and not re.match(r"^\s*(?:but|however|yet|so|now)\b", cl_texts[ci_start], re.I)
            ):
                is_and_cl = bool(re.match(r"^\s*and\b", cl_texts[ci_start], re.I))
                comma_governed = False
                for j_prev in range(ci_start - 1, max(-1, ci_start - 5), -1):
                    if j_prev < ci_start - 1 and sent_body[cl_ends[j_prev] : cl_starts[j_prev + 1]].strip() != ",":
                        break
                    prev_cl = cl_texts[j_prev].strip()
                    is_adv_start = bool(
                        ADVISORY_SENTENCE_RE.match(prev_cl)
                        and not re.match(_EXEMPT_ADVISORY_SPLIT_START_PAT, prev_cl, re.I)
                    )
                    if (
                        (is_and_cl and is_adv_start)
                        or (is_adv_start and bool(re.search(_CLAUSE_GOV_VERB_PAT, prev_cl, re.I)))
                        or _governs_claim_object(prev_cl)
                        or (re.match(r"^\s*(?:it|this|that)\s+", prev_cl, re.I) and _is_present_subord_check(prev_cl))
                        or (is_and_cl and _is_gate_policy_clause(prev_cl, sent_body))
                    ):
                        comma_governed = True
                        break
                if comma_governed:
                    continue
            sp = _split_compound_claim_prefix(raw_clause, matched_str)
            left_prefix, eff_prefix, was_split = sp
            if was_split:
                if ADVISORY_SENTENCE_RE.match(full_clause) and not re.match(_EXEMPT_ADVISORY_SPLIT_START_PAT, full_clause, re.I):
                    continue
                if ADVISORY_PREFIX_RE.search(eff_prefix):
                    continue
                if _governs_claim_object(left_prefix):
                    continue
                if _is_gate_policy_clause(left_prefix, sent_body):
                    continue
            elif ADVISORY_SENTENCE_RE.match(full_clause) or ADVISORY_PREFIX_RE.search(raw_clause):
                continue
            if _clause_negated(raw_clause, matched_str, split_prefix=sp):
                continue
            after_in_clause = sent_body[end : cl_ends[ci_end]]
            if after_in_clause and (
                re.match(r"^\s+or\s+fail(?:s|ed|ing)?\b", after_in_clause, re.I)
                or _CONTRAST_FAILURE_RE.search(_ZERO_FAILURE_RE.sub(" ", after_in_clause))
            ):
                continue
            return True
    return False


def claims_success(text: str) -> bool:
    return claims_verification(text) or _has_claim_assertion(text, CLAIM)


def claims_verification(text: str) -> bool:
    """True only for explicit first-person/result test or readiness assertions (used for prior-turn pending edits)."""
    return _has_claim_assertion(text, VERIFICATION_CLAIM)


def _is_edit_tool(name: str, args: object = None) -> bool:
    parsed = _parse_args(args)
    if _is_mcp_apply_edits(name):
        return not (isinstance(parsed, dict) and _is_truthy_flag(parsed.get("dryRun")))
    if name not in EDIT_TOOLS:
        return False
    return not (isinstance(parsed, dict) and parsed.get("ArtifactMetadata"))


def _is_run_tool(name: str) -> bool:
    low = name.lower()
    return (
        name in RUN_TOOLS
        or low.startswith(RUN_TOOL_PREFIXES)
        or "claude_browser__" in low
        or _is_mcp_run_checks(name)
    )


# ---- Positive-evidence shell verification & shared-IR write analysis -----------------------

def _archive_segment_kind(seg: str, cwd: Path | None = None) -> str:
    """Return 'mv' for `mv`/`git mv` into `changes/archive/`, 'mkdir' for `mkdir -p .../changes/archive`, else ''."""
    if "archive" not in seg:
        return ""
    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg))
    if not toks:
        return ""
    prog = Path(toks[0]).name
    eff_cwd = cwd
    if prog == "git":
        sub = _git_subcommand_with_cwd(toks, cwd)
        if not sub or sub[0] != "mv":
            return ""
        args, eff_cwd = sub[1], sub[2]
    elif prog in ("mv", "mkdir"):
        args = toks[1:]
    else:
        return ""
    pos = _non_flag_args(args)

    def _norm_arch_arg(raw_p: str) -> str:
        exp = _expand_tilde(raw_p)
        if eff_cwd is not None and not Path(exp).is_absolute():
            return posixpath.normpath((eff_cwd / exp).as_posix())
        return posixpath.normpath(exp)

    if prog == "mkdir":
        return "mkdir" if pos and all(re.search(r"(?:^|/)(?:openspec/|specs/)?changes/archive(?:/|$)", _norm_arch_arg(p)) for p in pos) else ""
    if len(pos) < 2:
        return ""
    src, dst = _norm_arch_arg(pos[-2]), _norm_arch_arg(pos[-1])
    if re.search(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))[^/\s]+/?$", src) and re.search(
        r"(?:^|/)(?:openspec/|specs/)?changes/archive(?:/|$)", dst
    ):
        return "mv"
    return ""


def _unwrap_transparent_runners(toks: list[str]) -> list[str]:
    """Strip common transparent command runners via shared `_harness_shell._unwrap_exec_runners` plus `nix`/`docker exec`."""
    u = list(toks)
    for _ in range(4):
        u2 = _unwrap_exec_runners(u)
        if u2 != u:
            u = u2
            continue
        if len(u) < 2:
            break
        p0 = Path(u[0]).name
        if p0 == "nix" and u[1] in ("develop", "shell", "run"):
            idx_c = next((k for k in range(2, len(u) - 1) if u[k] in ("-c", "--command")), -1)
            if idx_c >= 0:
                u = u[idx_c + 1 :]
                continue
        if p0 in ("docker", "docker-compose", "podman", "podman-compose"):
            inner_c = _extract_docker_exec_inner(u)
            if inner_c:
                inner_toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(inner_c))
                if inner_toks:
                    u = inner_toks
                    continue
        break
    return u


def _inline_code_arg(prog: str, rest: list[str]) -> str | None:
    if prog.startswith("python"):
        for idx, tok in enumerate(rest):
            if (tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:])) and idx + 1 < len(rest):
                return rest[idx + 1]
    elif prog == "node":
        for idx, tok in enumerate(rest):
            if tok in ("-e", "--eval", "-p", "--print") and idx + 1 < len(rest):
                return rest[idx + 1]
    elif prog in ("ruby", "perl", "php"):
        for idx, tok in enumerate(rest):
            if tok in ("-e", "-E", "-r") and idx + 1 < len(rest):
                return rest[idx + 1]
    return None


_JS_LIT_ATOM = r"""(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`|\d+|\w+)"""
_TRIVIAL_NODE_STMT = (
    rf"(?:(?:console\.(?:log|info|warn|error)|process\.(?:stdout|stderr)\.write)\s*\(\s*{_JS_LIT_ATOM}(?:\s*,\s*{_JS_LIT_ATOM})*\s*\)"
    rf"|process\.exit\s*\(\s*0?\s*\)|{_JS_LIT_ATOM})"
)
_TRIVIAL_NODE_CODE_RE = re.compile(rf"^\s*(?:{_TRIVIAL_NODE_STMT}(?:\s*[;\n]+\s*{_TRIVIAL_NODE_STMT})*)?\s*;?\s*$")


def _is_pure_print_script(prog: str, rest: list[str], stdin_code: str | None = None) -> bool:
    """True when inline/stdin interpreter code only prints/exits/asserts constants without running a real check."""
    code = _inline_code_arg(prog, rest)
    if code is None:
        code = stdin_code
    if code is None:
        return False
    if prog.startswith("python"):
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return False
        if not tree.body:
            return True
        for stmt in tree.body:
            if isinstance(stmt, ast.Pass):
                continue
            if isinstance(stmt, ast.Import) and all(a.name.split(".", 1)[0] in _PY_STDLIB_MODS for a in stmt.names):
                continue
            if isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and (stmt.module or "").split(".", 1)[0] in ("", *_PY_STDLIB_MODS):
                continue
            if isinstance(stmt, ast.Assert) and not any(isinstance(sub, (ast.Call, ast.Attribute, ast.Subscript, ast.Name)) for sub in ast.walk(stmt.test)):
                continue
            if isinstance(stmt, ast.Expr) and not any(isinstance(sub, (ast.Call, ast.Attribute)) for sub in ast.walk(stmt.value)):
                continue
            if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                fn = stmt.value.func
                is_trivial = (
                    (isinstance(fn, ast.Name) and fn.id in ("print", "exit", "quit"))
                    or (isinstance(fn, ast.Attribute) and fn.attr in ("exit", "_exit", "write") and isinstance(fn.value, ast.Name) and fn.value.id in ("sys", "os"))
                    or (isinstance(fn, ast.Attribute) and fn.attr in ("write", "writelines", "flush") and isinstance(fn.value, ast.Attribute) and fn.value.attr in ("stdout", "stderr") and isinstance(fn.value.value, ast.Name) and fn.value.value.id == "sys")
                )
                if is_trivial and not any(isinstance(sub, (ast.Call, ast.Attribute, ast.Subscript)) for a in stmt.value.args for sub in ast.walk(a)):
                    continue
            return False
        return True
    if prog == "node":
        return bool(_TRIVIAL_NODE_CODE_RE.fullmatch(code))
    if prog in ("ruby", "perl", "php"):
        return bool(re.fullmatch(r"""\s*(?:(?:puts|print|printf|echo)\s*\(?\s*(?:'[^']*'|"[^"]*")\s*\)?\s*;?\s*)+""", code))
    return False


def _inline_script_masks_subprocess(prog: str, rest: list[str], stdin_code: str | None = None) -> bool:
    """True when inline python/node spawns a subprocess without enforcing its exit code (e.g. `subprocess.run(['pytest'])`)."""
    code = _inline_code_arg(prog, rest) or stdin_code
    if not code:
        return False
    if prog.startswith("python"):
        try:
            tree = ast.parse(code)
        except SyntaxError:
            return False
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            attr = fn.attr if isinstance(fn, ast.Attribute) else (fn.id if isinstance(fn, ast.Name) else "")
            if attr in ("run", "call", "Popen", "system", "popen"):
                if attr == "run":
                    has_check = any(
                        kw.arg == "check" and isinstance(kw.value, ast.Constant) and kw.value.value is True
                        for kw in node.keywords
                    )
                    if not has_check:
                        return True
                else:
                    return True
    elif prog == "node":
        if re.search(r"\b(?:spawnSync|spawn|exec|execFile)\s*\(", code):
            return True
    return False


def _dual_mode_formatter_is_check_only(prog: str, rest: list[str]) -> bool:
    if prog == "black":
        return any(t in ("--check", "--diff") for t in rest)
    if prog == "isort":
        return any(t in ("--check", "--check-only", "--diff", "-c") for t in rest)
    if prog == "prettier":
        return any(t in ("--check", "-c", "--list-different", "-l") for t in rest)
    if prog == "gofmt":
        return any(t in ("-l", "-d") for t in rest) and "-w" not in rest
    if prog == "ruff":
        if any(t in ("--fix", "--unsafe-fixes") for t in rest):
            return False
        return any(t in ("--check", "--diff") for t in rest) if "format" in rest else True
    if prog == "eslint":
        return "--fix" not in rest
    if prog == "biome":
        return not any(t in ("--write", "--unsafe") for t in rest) and any(t in ("check", "lint", "ci") for t in rest)
    if prog == "rubocop":
        return not any(t in ("-a", "-A", "--autocorrect", "--autocorrect-all") for t in rest)
    if prog == "sqlfluff":
        return "lint" in rest
    if prog in ("next", "vite"):
        first_pos = next((t for t in rest if not t.startswith("-")), "")
        return first_pos in ("build", "lint", "typegen")
    if prog in ("webpack", "esbuild", "rollup", "turbo", "nx"):
        first_pos = next((t for t in rest if not t.startswith("-")), "")
        return first_pos not in ("dev", "start", "init", "create", "telemetry", "info", "login", "logout", "link", "unlink", "prune")
    return True


def _is_non_verify_task_name(prog: str, task: str) -> bool:
    """True when a build/task runner target is a known non-verification maintenance task."""
    t = task.strip().lower()
    if not t:
        return True
    if prog in ("mvn", "mvnw"):
        return False if t == "install" else (t in ("clean", "help", "site", "deploy") or t.startswith(_NON_VERIFY_TASK_PREFIXES))
    if prog in ("gradle", "gradlew"):
        t = t.lstrip(":").split(":")[-1]
    elif prog == "nx" and ":" in t:
        t = t.split(":", 1)[1]
    elif ":" in t and t.split(":")[-1] in _NON_VERIFY_TASK_EXACT:
        return True
    return t in _NON_VERIFY_TASK_EXACT or t.endswith(_NON_VERIFY_TASK_SUFFIXES) or t.startswith(_NON_VERIFY_TASK_PREFIXES)


def _pos_args_skipping_flags(prog: str, rest: list[str], *, skip_kv: bool = False) -> list[str]:
    pos: list[str] = []
    runner_vflags = _RUNNER_VALUE_FLAGS.get(prog, frozenset())
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            pos.extend(rest[i + 1 :])
            break
        if prog == "cargo" and not pos and tok.startswith("+"):
            i += 1
            continue
        if tok in _TASK_VALUE_FLAGS or tok in runner_vflags:
            i += 2
            continue
        if tok in ("-j", "--jobs") and i + 1 < len(rest) and rest[i + 1].isdigit():
            i += 2
            continue
        if not tok.startswith("-") and (not skip_kv or "=" not in tok):
            pos.append(tok)
        i += 1
    return pos


def _is_verification_segment(
    seg: str,
    seg_writes: list[tuple[str, str]] | None = None,
    *,
    tokens: list[str] | None = None,
    heredoc_body: str | None = None,
    cwd_s: str = "",
    repo_s: str = "",
) -> bool:
    """Positive-evidence verification predicate: accepts real test/build/lint/typecheck/probe/project-script runs."""
    clean = re.sub(r"<<HEREDOC_\d+", " ", seg).strip()
    if not clean or re.match(r"^\s*<<HEREDOC_\d+", seg):
        return False
    if seg_writes and any(m != "archive" for m, _ in seg_writes):
        return False
    if "archive" in clean and _archive_segment_kind(clean, Path(cwd_s) if cwd_s else None):
        return False
    if ("spec_check.py" in clean or "check_indexes.py" in clean) and _match_spec_tool_segment(clean) is not None:
        return False

    raw_toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(clean)) if tokens is None else list(tokens)
    toks = _unwrap_transparent_runners(raw_toks) if raw_toks else []
    if not toks:
        return False
    raw_head = toks[0]
    prog = _normalize_tool_name(raw_head)
    rest = toks[1:]

    # Reject pure metadata, discovery, dry-run, and always-zero flags
    non_verif_flags = {
        "--version", "-version", "--help", "--dry-run", "--dry", "--just-print", "--recon",
        "--collect-only", "--co", "--list-tests", "--list", "--show-only", "--exit-zero",
        "--fixtures", "--markers", "--setup-plan", "--clearCache", "--listTests", "--showConfig",
        "--print-config", "--listenvs", "--init", "--listFilesOnly",
    }
    if prog not in _HOST_FLAG_PROGS:
        non_verif_flags.add("-h")
    if prog != "ctest":
        non_verif_flags.add("-V")
    else:
        non_verif_flags.add("-N")
    if prog in _SHORT_V_IS_VERSION_PROGS:
        non_verif_flags.add("-v")
    if prog in _BUILD_TASK_RUNNERS or prog in ("ninja", "tox", "nox"):
        non_verif_flags.add("-n")
    if prog in ("just", "task", "tox", "nox"):
        non_verif_flags.add("-l")
    if any(t in non_verif_flags for t in rest):
        return False

    # Nested shell (`bash -c`, `sh -c`, `eval`, local script)
    if prog in SHELL_PROGS or prog == "eval":
        nested = _extract_nested_shell_scripts(toks)
        if nested:
            return any(_shell_effect(ns, cwd_s, repo_s)[1] for ns in nested)
        pos_sh = [t for t in rest if not t.startswith("-")]
        if pos_sh and Path(pos_sh[0]).name not in ("spec_check.py", "check_indexes.py"):
            return True
        return bool(heredoc_body) and _shell_effect(heredoc_body, cwd_s, repo_s)[1]

    # Category 1: Dedicated test, lint, typecheck, compiler, and mainstream build runners
    if prog in _DEDICATED_VERIFY_PROGS:
        if prog in _BUILD_TASK_RUNNERS:
            if prog in ("just", "task") and "-l" in rest:
                return False
            targets = _pos_args_skipping_flags(prog, rest, skip_kv=prog in ("make", "gmake", "just", "task"))
            if prog in ("turbo", "nx") and targets and targets[0].lower() == "run":
                targets = targets[1:]
            if prog in ("nx", "just", "task", "poe"):
                if targets and _is_non_verify_task_name(prog, targets[0]):
                    return False
            elif targets and not any(not _is_non_verify_task_name(prog, tgt) for tgt in targets):
                return False
            if prog in ("turbo", "nx") and not targets:
                return False
        if prog in _NON_VERIFY_SUBCMDS:
            pos_sub = _non_flag_args(rest)
            if pos_sub and pos_sub[0].lower() in _NON_VERIFY_SUBCMDS[prog]:
                return False
        return _dual_mode_formatter_is_check_only(prog, rest)

    # Category 2: Multi-purpose language, package-manager, and infra CLIs
    if prog in _SUBCMD_VERIFY_PROGS:
        pos = _pos_args_skipping_flags(prog, rest)
        if prog == "go" and pos and pos[0] == "test" and any(t in ("-list", "-c") for t in rest):
            return False
        if prog == "cargo" and pos and pos[0] == "fmt":
            return "--check" in rest
        if prog == "uv" and pos and pos[0] == "format":
            return any(t in ("--check", "--diff") for t in rest)
        if prog == "cargo" and pos and pos[0] == "audit" and ((len(pos) >= 2 and pos[1] == "fix") or "--fix" in rest):
            return False
        if prog == "cargo" and pos and pos[0] == "clippy" and "--fix" in rest:
            return False
        if prog == "cargo" and pos and pos[0] in ("test", "nextest", "bench") and "--no-run" in rest:
            return False
        return bool(pos and pos[0] in _SUBCMD_VERIFY_PROGS[prog])
    if prog == "hatch":
        pos_h = _pos_args_skipping_flags(prog, rest)
        if pos_h and pos_h[0] == "fmt":
            return any(t in ("--check", "--diff") for t in rest)
    if prog in ("npm", "pnpm", "yarn", "bun"):
        pos_pkg: list[str] = []
        i = 0
        while i < len(rest):
            if rest[i] in _PKG_MGR_VALUE_FLAGS and not (prog == "pnpm" and rest[i] == "-w"):
                i += 2
                continue
            if not rest[i].startswith("-"):
                pos_pkg.append(rest[i])
            i += 1
        if len(pos_pkg) >= 3 and pos_pkg[0] == "workspace":
            pos_pkg = pos_pkg[2:]
        if not pos_pkg or (pos_pkg[0] in _JS_PKG_NON_VERIF_SUBS and not (pos_pkg[0] == "ci" and prog == "yarn")):
            return False
        if pos_pkg[0] == "audit" and ((len(pos_pkg) >= 2 and pos_pkg[1] == "fix") or "--fix" in rest):
            return False
        if pos_pkg[0] in ("test", "t", "tst", "build", "lint", "typecheck", "check", "verify", "e2e", "audit", "compile"):
            return True
        if pos_pkg[0] == "run":
            return len(pos_pkg) >= 2 and not _is_non_verify_task_name(prog, pos_pkg[1].lower())
        if prog in ("yarn", "pnpm", "bun"):
            sn = pos_pkg[0].lower()
            if sn in _DEDICATED_VERIFY_PROGS or sn in _SUBCMD_VERIFY_PROGS:
                sub_toks = rest[rest.index(pos_pkg[0]) :] if pos_pkg[0] in rest else pos_pkg
                return _is_verification_segment(" ".join(sub_toks), tokens=sub_toks, cwd_s=cwd_s, repo_s=repo_s)
            return sn not in ("dlx", "exec", "workspace", "workspaces") and not _is_non_verify_task_name(prog, sn)
        return False
    if prog == "cmake":
        return "--build" in rest
    if prog in ("docker", "podman"):
        pos = _non_flag_args(rest)
        return bool(pos and (pos[0] == "build" or (pos[0] == "buildx" and len(pos) >= 2 and pos[1] == "build") or (pos[0] == "compose" and len(pos) >= 2 and pos[1] in ("config", "build"))))

    # Category 3: Live endpoint / database probes (reject scratch `sqlite3 :memory:` and schema-only `.tables`/`.schema`)
    if prog in _LIVE_PROBE_PROGS:
        if prog == "sqlite3":
            pos_sq = _non_flag_args(rest)
            if ":memory:" in pos_sq[:1] or (len(pos_sq) >= 2 and pos_sq[1].strip().lower() in (".tables", ".schema", ".databases", ".help", ".dump")):
                return False
        return True

    # Category 4: Interpreters (`python -m <mod>`, project scripts, non-stub inline scripts)
    if re.match(r"^python(?:\d+(?:\.\d+)*)?$", prog):
        idx = 0
        while idx < len(rest):
            t = rest[idx]
            if t == "-m" and idx + 1 < len(rest):
                mod_name = rest[idx + 1].split(".", 1)[0]
                if mod_name in _PY_VERIFY_MODULES:
                    return _dual_mode_formatter_is_check_only(mod_name, rest[idx + 2 :])
                if mod_name in _PY_STDLIB_MODS or mod_name in _PY_NON_VERIFY_MODS:
                    return False
                mod_pos = _non_flag_args(rest[idx + 2 :])
                if mod_name in _PY_SERVER_MODS and (not mod_pos or any(p.lower() in ("run", "dev", "serve", "start", "server", "runserver", "lab", "notebook") for p in mod_pos)):
                    return False
                return not (mod_pos and _is_non_verify_task_name("python", mod_pos[0]))
            if t == "-c" or (t.startswith("-") and not t.startswith("--") and "c" in t[1:]):
                return not _is_pure_print_script(prog, rest)
            if t == "-":
                return bool(heredoc_body) and not _is_pure_print_script(prog, rest, stdin_code=heredoc_body)
            if t in ("-W", "-X"):
                idx += 2
                continue
            if t.startswith("-"):
                idx += 1
                continue
            return Path(t).name not in ("spec_check.py", "check_indexes.py", "wsgi.py", "asgi.py")
        return False
    if prog in ("node", "ruby", "perl", "php"):
        if prog == "node" and ("--test" in rest or any(t.startswith("--test-") for t in rest)):
            return True
        if _inline_code_arg(prog, rest) is not None:
            return not _is_pure_print_script(prog, rest)
        if "-" in rest and heredoc_body:
            return not _is_pure_print_script(prog, rest, stdin_code=heredoc_body)
        return any(not t.startswith("-") for t in rest)

    # Category 5: Project-local executable scripts (`./verify.sh`, `scripts/test.sh`), never system utilities or scoped npm packages
    if raw_head.startswith(("./", "../")) or ("/" in raw_head and not raw_head.startswith("@") and not raw_head.startswith(_SYSTEM_BIN_PREFIXES)):
        return Path(raw_head).name not in ("spec_check.py", "check_indexes.py", "wsgi.py", "asgi.py")

    # Category 6: Generic ecosystem CLIs invoked with an explicit verification subcommand (`ng test`, `dbt test`, `astro check`, `pixi run test`, `hatch run dev:test`, `pdm run test:unit`)
    if prog not in _NON_VERIFY_SHELL_UTILS and prog not in _GENERIC_NON_VERIFY_PROGS:
        pos_u = [p.lower() for p in _pos_args_skipping_flags(prog, rest)]
        if pos_u and not any(_is_non_verify_task_name(prog, p) for p in pos_u[:2]):
            for p_tok in pos_u[:2]:
                parts_c = p_tok.split(":")
                if parts_c[-1] in _GENERIC_VERIFY_SUBCMDS or (
                    len(parts_c) > 1 and parts_c[0] in ("test", "tests", "lint", "typecheck", "types", "check", "e2e", "verify")
                ):
                    return True

    return False


def _is_silent_verify_segment(seg: str) -> bool:
    """True for compilers/linters (`tsc`, `go vet`, `go build`, `eslint`, `ruff`, `mypy`, `cargo check`) silent on pass."""
    clean = re.sub(r"<<HEREDOC_\d+", " ", seg).strip()
    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(clean))
    if not toks:
        return False
    if _effective_capture_prog(toks) in SILENT_VERIFY_PROGS:
        return True
    u = _unwrap_transparent_runners(toks)
    if not u:
        return False
    p = _normalize_tool_name(u[0])
    if p in ("go", "cargo", "uv", "hatch"):
        args = _pos_args_skipping_flags(p, u[1:])
    else:
        args = []
        i = 1
        while i < len(u):
            t = u[i]
            if p in ("npm", "pnpm", "yarn", "bun") and t in _PKG_MGR_VALUE_FLAGS and not (p == "pnpm" and t == "-w"):
                i += 2
                continue
            if not t.startswith("-"):
                args.append(t)
            i += 1
    if p == "go" and args and args[0] in ("vet", "build", "generate"):
        return True
    if p == "cargo" and args and (args[0] in ("check", "build", "clippy") or (args[0] == "fmt" and "--check" in u[1:])):
        return True
    if p == "uv" and args and args[0] == "format" and any(t in ("--check", "--diff") for t in u[1:]):
        return True
    if p == "hatch" and args and args[0] == "fmt" and any(t in ("--check", "--diff") for t in u[1:]):
        return True
    if p in ("flutter", "dart") and args and args[0] == "analyze":
        return True
    if p in ("npm", "pnpm", "yarn", "bun") and args:
        script_tok = args[1] if (args[0] == "run" and len(args) >= 2) else args[0]
        sl = script_tok.lower()
        if "test" not in sl and any(k in sl for k in ("lint", "build", "typecheck", "check", "tsc", "fmt", "format")):
            return True
    return False


def _tail_is_zero_lines(rest: list[str]) -> bool:
    for idx_t, tok in enumerate(rest):
        if tok in ("-0", "-n0", "-c0", "--lines=0", "--bytes=0"):
            return True
        if tok in ("-n", "-c", "--lines", "--bytes") and idx_t + 1 < len(rest) and rest[idx_t + 1].lstrip("+") == "0":
            return True
    return False


def _pipe_consumers_are_transparent(v_sep: str, trailing: list[dict[str, object]]) -> bool:
    """When verification output is piped (`|`), allow only transparent consumers (`tee`, `cat`, non-zero `tail`)."""
    if v_sep != "|":
        return True
    if not trailing:
        return False
    for entry in trailing:
        toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(str(entry["seg_clean"]).strip()))
        if not toks:
            return False
        p = Path(toks[0]).name
        if p not in _TRANSPARENT_PIPE_CONSUMERS:
            return False
        if p == "tail" and _tail_is_zero_lines(toks[1:]):
            return False
        if entry.get("sep_after") != "|":
            break
    return True


def _trailing_has_selective_filter(trailing: list[dict[str, object]], is_pipe: bool) -> bool:
    """True when a trailing stage filters/truncates lines in a way that can hide failing test lines."""
    for entry in trailing:
        toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(str(entry["seg_clean"]).strip()))
        if not toks:
            continue
        p = Path(toks[0]).name
        if p in ("head", "awk", "gawk", "sed", "gsed") or (p == "tail" and _tail_is_zero_lines(toks[1:])):
            return True
        if is_pipe and p not in _TRANSPARENT_PIPE_CONSUMERS:
            return True
    return False


def _strip_pkg_mgr_banners(out_s: str) -> str:
    kept: list[str] = []
    for ln in out_s.splitlines():
        s = ln.strip()
        if not s or re.match(r"^(?:>\s+\S|yarn\s+run\s+v\d|\$\s+\S)", s):
            continue
        kept.append(ln)
    return "\n".join(kept)


def _normalize_tool_output(out_s: str) -> str:
    return "" if out_s.strip().lower() in _EMPTY_OUTPUT_PLACEHOLDERS else out_s


def _strip_echoed_literals(
    out_s: str, trailing_entries: list[dict[str, object]], *, allowed_vars: set[str] | None = None
) -> str:
    """Strip literal or variable-expanded `echo`/`printf` text emitted by trailing segments."""
    lines = out_s.splitlines()
    for entry in trailing_entries:
        clean = str(entry["seg_clean"]).strip()
        toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(clean))
        if not toks or Path(toks[0]).name not in ("echo", "printf"):
            continue
        if "$?" in clean or "${?}" in clean:
            continue
        env_vars = entry.get("env_vars") if isinstance(entry.get("env_vars"), dict) else {}
        prog_e = Path(toks[0]).name
        raw_args = [a for a in toks[1:] if not (prog_e == "echo" and a in ("-n", "-e", "-E"))]
        exp_args: list[str] = []
        for a in raw_args:
            m_av = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", a)
            if allowed_vars and m_av and m_av.group(1) in allowed_vars:
                continue
            exp_vals = _expand_shell_vars_rich(a, env_vars)
            if not exp_vals or exp_vals[0] == "__DYNAMIC__" or "$" in exp_vals[0]:
                return ""
            exp_args.append(exp_vals[0])
        if prog_e == "printf":
            rendered = _render_simple_printf(exp_args)
            if rendered is None:
                return ""
            emitted = rendered.strip()
        else:
            emitted = " ".join(exp_args).strip()
        if not emitted:
            continue
        emitted_lines = [ln.strip() for ln in emitted.replace("\\n", "\n").splitlines() if ln.strip()]
        for el in reversed(emitted_lines):
            for idx in range(len(lines) - 1, -1, -1):
                if lines[idx].strip() == el:
                    lines.pop(idx)
                    break
    return "\n".join(lines)


@lru_cache(maxsize=2048)
def _analyze_cmd_trace_cached(
    cmd: str, cwd_s: str, repo_s: str
) -> tuple[tuple[dict[str, object], ...], dict[str, dict[str, str]]]:
    _, heredocs = _parse_heredocs(cmd)
    hd_by_idx = {hd["idx"]: hd for hd in heredocs}
    trace: list[dict[str, object]] = []
    extract_shell_write_targets(
        cmd,
        cwd=Path(cwd_s) if cwd_s else None,
        repo_root=Path(repo_s) if repo_s else None,
        segment_sink=trace,
    )
    return tuple(trace), hd_by_idx


def _analyze_cmd_trace(cmd: str, cwd: Path | None = None, repo_root: Path | None = None) -> tuple[list[dict[str, object]], dict[str, dict[str, str]]]:
    """Run single-source `_harness_shell.extract_shell_write_targets` (cached) and return per-segment trace + heredoc map."""
    t_tup, hd_by_idx = _analyze_cmd_trace_cached(
        cmd, str(cwd) if cwd is not None else "", str(repo_root) if repo_root is not None else ""
    )
    return list(t_tup), hd_by_idx


def _seg_heredoc_body(seg: str, hd_by_idx: dict[str, dict[str, str]]) -> str | None:
    ids = re.findall(r"<<HEREDOC_(\d+)", seg) if "<<HEREDOC_" in seg else []
    if not ids:
        return None
    bodies = [hd_by_idx[i]["body"] for i in ids if i in hd_by_idx]
    return "\n".join(bodies) if bodies else None


def _entry_filtered_writes(entry: dict[str, object]) -> list[tuple[str, str]]:
    writes = entry.get("writes")
    if not isinstance(writes, list):
        return []
    non_arch = [(str(m), str(t)) for m, t in writes if m != "archive"]
    if not non_arch:
        return []
    cwd_e = entry.get("cwd")
    return _filter_container_dir_updates(non_arch, cwd_e if isinstance(cwd_e, Path) else None)


_DOC_COMPANION_PROGS = frozenset({
    "", "cp", "mv", "rm", "unlink", "ln", "sed", "gsed", "tee", "cat",
    "echo", "printf", "touch", "mkdir", "rmdir", "chmod", "sleep",
})


def _is_doc_only_write_entry(entry: dict[str, object]) -> bool:
    seg_s = str(entry.get("seg") or "")
    if any(x in seg_s for x in ("$(", "`", "<(", ">(")):
        return False
    toks = _unwrap_transparent_runners([str(t) for t in (entry.get("tokens") or [])])
    prog = Path(toks[0]).name if toks else ""
    if prog in ("mkdir", "rmdir", "chmod", "sleep") and not _entry_writes(entry):
        return True
    fw = _entry_filtered_writes(entry)
    if not fw:
        return False
    if any(
        t == "<inline-script-write>"
        or not (t.strip().lower().endswith(DOC_SUFFIXES) or Path(t.strip()).name.lower() == ".openspec.yaml")
        for _, t in fw
    ):
        return False
    if toks and ("/" in toks[0] and not toks[0].startswith(_SYSTEM_BIN_PREFIXES)):
        return False
    if prog in _DOC_COMPANION_PROGS or _is_strictly_readonly_tokens(toks):
        return True
    if prog == "git":
        sub_d = _git_subcommand_with_cwd(toks, None)
        return bool(sub_d and sub_d[0] in ("mv", "rm"))
    return False


def _entry_writes(entry: dict[str, object]) -> bool:
    seg_c = str(entry.get("seg_clean") or "")
    ent_cwd = entry.get("cwd") if isinstance(entry.get("cwd"), Path) else None
    if "archive" in seg_c and _archive_segment_kind(seg_c, ent_cwd):
        return False
    fw = _entry_filtered_writes(entry)
    if fw and any(
        t == "<inline-script-write>"
        or not (t.strip().lower().endswith(DOC_SUFFIXES) or Path(t.strip()).name.lower() == ".openspec.yaml")
        for _, t in fw
    ):
        return True
    toks = entry.get("tokens") if isinstance(entry.get("tokens"), list) else []
    if toks and Path(str(toks[0])).name == "git":
        sub = _git_subcommand_with_cwd([str(t) for t in toks], None)
        if sub and sub[0] in ("reset", "clean"):
            if sub[0] == "clean" or "--hard" in sub[1] or "--merge" in sub[1]:
                return True
    return False


def _basic_unreachable_mask(entries: list[dict[str, object]]) -> list[bool]:
    """Reject obvious dead verification patterns (`false && pytest`, unconditional top-level `exit 0; pytest`)."""
    mask: list[bool] = []
    top_exited, and_dead, cond_depth = False, False, 0
    for i, entry in enumerate(entries):
        prev_sep = str(entries[i - 1].get("sep_after") or "") if i > 0 else ""
        sd = int(entry.get("scope_depth") or 0)
        bd = int(entry.get("brace_depth") or 0)
        seg_s = str(entry.get("seg") or "").strip()
        dead = (top_exited and sd == 0) or (prev_sep == "&&" and and_dead)
        mask.append(dead)
        first_w = seg_s.split(None, 1)[0] if seg_s else ""
        if first_w in ("if", "case", "for", "while", "until"):
            cond_depth += 1
        elif first_w in ("fi", "esac", "done"):
            cond_depth = max(0, cond_depth - 1)
        toks = _unwrap_transparent_runners([str(t) for t in (entry.get("tokens") or [])])
        prog = Path(toks[0]).name if toks else ""
        sep_a = str(entry.get("sep_after") or "")
        if not dead and prog == "exit" and sd == 0 and bd == 0 and cond_depth == 0 and prev_sep not in ("&&", "||", "|") and sep_a in (";", "\n"):
            top_exited = True
        and_dead = (sep_a == "&&") and ((and_dead and prev_sep == "&&") or (bool(entry.get("had_false")) and prev_sep != "||"))
    return mask


def _seg_reassigns_var(seg_clean: str, vname: str) -> bool:
    return bool(
        re.match(rf"^(?:(?:export|local|declare(?:\s+-[A-Za-z]+)*|typeset|readonly)\s+)?{re.escape(vname)}=", seg_clean)
        or re.match(rf"^unset(?:\s+-[fv])*\s+.*\b{re.escape(vname)}\b", seg_clean)
    )


def _pipefail_enabled_before(trace: list[dict[str, object]]) -> bool:
    enabled = False
    for e in trace:
        toks = _unwrap_transparent_runners([str(t) for t in (e.get("tokens") or [])])
        if not toks or Path(toks[0]).name != "set":
            continue
        i = 1
        while i < len(toks):
            t = toks[i]
            if (t == "-o" or (t.startswith("-") and not t.startswith("--") and "o" in t[1:])) and i + 1 < len(toks) and toks[i + 1] == "pipefail":
                enabled = True
                i += 2
            elif t == "+o" and i + 1 < len(toks) and toks[i + 1] == "pipefail":
                enabled = False
                i += 2
            else:
                i += 1
    return enabled


_NONZERO_EXIT_RE = re.compile(r"""^(?:exit|return)\s+["']?(\d+|\$\?|\$\{\?\})["']?$""")


def _or_rhs_masks_failure(after: list[dict[str, object]], idx: int) -> bool:
    """True when `||` at `after[idx]` masks failure; False only for `|| exit <non-zero>`, `|| { ...; exit <non-zero>; }`, or `|| ( ...; exit <non-zero> )`."""
    if idx + 1 >= len(after):
        return True
    base_sd = int(after[idx].get("scope_depth") or 0)
    base_bd = int(after[idx].get("brace_depth") or 0)
    rhs_end = -1
    first_clean = str(after[idx + 1].get("seg_clean") or "").strip()
    m_single = _NONZERO_EXIT_RE.fullmatch(first_clean)
    if m_single and m_single.group(1) != "0" and after[idx + 1].get("sep_after") not in ("||", "|"):
        rhs_end = idx + 1
    else:
        in_brace = int(after[idx + 1].get("brace_depth") or 0) > base_bd and int(after[idx + 1].get("scope_depth") or 0) == base_sd
        in_subsh = int(after[idx + 1].get("scope_depth") or 0) > base_sd
        if in_brace or in_subsh:
            k = idx + 1
            while k < len(after) and (
                (int(after[k].get("brace_depth") or 0) > base_bd and int(after[k].get("scope_depth") or 0) == base_sd)
                if in_brace else (int(after[k].get("scope_depth") or 0) > base_sd)
            ):
                k += 1
            last_k = k - 1
            has_early_zero = any(
                (m_e := _NONZERO_EXIT_RE.fullmatch(str(after[j].get("seg_clean") or "").strip())) is not None and m_e.group(1) == "0"
                for j in range(idx + 1, last_k)
            )
            prev_sep_ok = last_k == idx + 1 or after[last_k - 1].get("sep_after") in (";", "\n")
            m_blk = _NONZERO_EXIT_RE.fullmatch(str(after[last_k].get("seg_clean") or "").strip())
            code_ok = bool(m_blk and m_blk.group(1) != "0" and (last_k == idx + 1 or m_blk.group(1) not in ("$?", "${?}")))
            if not has_early_zero and prev_sep_ok and code_ok and after[last_k].get("sep_after") not in ("||", "|"):
                rhs_end = last_k
    if rhs_end < 0:
        return True
    if base_sd > 0 and rhs_end < len(after) - 1:
        return True
    return False


def _build_rc_echo_pattern(
    t_clean: str,
    rc_vars: set[str],
    *,
    allow_direct_rc: bool,
    allow_pipestatus: bool,
) -> tuple[re.Pattern[str] | None, bool]:
    """Compile the exact stdout line regex from a trailing `echo`/`printf` printing `$?`/`PIPESTATUS`/`$rc`."""
    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(t_clean))
    if not toks or Path(toks[0]).name not in ("echo", "printf"):
        return None, False
    prog = Path(toks[0]).name
    args = toks[1:]
    if prog == "echo":
        interp_esc = False
        while args and args[0] in ("-n", "-e", "-E"):
            interp_esc = True if args[0] == "-e" else (False if args[0] == "-E" else interp_esc)
            args = args[1:]
        template = " ".join(args)
        if interp_esc:
            template = template.replace("\\n", "\n").replace("\\t", "\t")
    else:
        if not args:
            return None, False
        fmt = args[0].replace("\\n", "\n").replace("\\t", "\t")
        p_args = args[1:]
        if not p_args:
            template = fmt
        else:
            idx_a = 0

            def _sub_fmt(m_f: re.Match[str]) -> str:
                nonlocal idx_a
                if m_f.group(0) == "%%":
                    return "%"
                val = p_args[idx_a] if idx_a < len(p_args) else ""
                idx_a += 1
                return val

            template = re.sub(r"%%|%[-+#0 ]*\d*(?:\.\d+)?[diuxXfeEgGcs]", _sub_fmt, fmt)
    template = template.strip()
    if not template or "\n" in template:
        return None, False
    sentinel = "\x00RC\x00"
    rendered = template
    if allow_direct_rc:
        rendered = rendered.replace("${?}", sentinel).replace("$?", sentinel)
    if allow_pipestatus:
        rendered = rendered.replace("${PIPESTATUS[0]}", sentinel).replace("${pipestatus[1]}", sentinel)
    for rv in sorted(rc_vars, key=len, reverse=True):
        rendered = re.sub(rf"(?:\${re.escape(rv)}(?![A-Za-z0-9_])|\$\{{{re.escape(rv)}\}})", sentinel, rendered)
    if sentinel not in rendered or "$" in rendered:
        return None, False
    parts = [re.escape(p) for p in rendered.split(sentinel)]
    return re.compile("^" + r"(\d+)".join(parts) + "$"), (rendered == sentinel)


def _verification_run_accepted(
    cmd: str, out_s: str, has_out: bool, _depth: int = 0, cwd_s: str = "", repo_s: str = ""
) -> bool:
    """Verify a shell verification command was not masked into hiding a failure."""
    if _depth > 3:
        return False
    norm_out = _normalize_tool_output(out_s)
    cwd_p = Path(cwd_s) if cwd_s else None
    repo_p = Path(repo_s) if repo_s else None
    trace, hd_by_idx = _analyze_cmd_trace(cmd, cwd=cwd_p, repo_root=repo_p)
    last_w = max((idx for idx, entry in enumerate(trace) if _entry_writes(entry)), default=-1)
    after = [e for e in trace[last_w + 1 :] if str(e["seg"]).strip()]
    if not after:
        return False

    has_trap_mask = any(
        re.match(r"^\s*trap\b", str(e.get("seg_clean") or "")) and re.search(r"\b(?:exit|return)\s+0\b", str(e.get("seg_clean") or ""))
        for e in trace
    )

    verif_indices: list[int] = []
    inline_masked = False
    after_unreach = _basic_unreachable_mask(after)
    for i, entry in enumerate(after):
        if after_unreach[i] or entry.get("is_meta"):
            continue
        seg_s = str(entry["seg"])
        toks_s = [str(t) for t in (entry.get("tokens") or [])]
        hd_body = _seg_heredoc_body(seg_s, hd_by_idx)
        if _is_verification_segment(seg_s, entry.get("writes"), tokens=toks_s, heredoc_body=hd_body, cwd_s=cwd_s, repo_s=repo_s):
            verif_indices.append(i)
            u_toks = _unwrap_transparent_runners(toks_s)
            if u_toks and _inline_script_masks_subprocess(Path(u_toks[0]).name, u_toks[1:], stdin_code=hd_body):
                inline_masked = True
    if not verif_indices:
        return False

    for i in verif_indices:
        s_raw = str(after[i]["seg"]).strip()
        if after[i]["sep_after"] == "&" or re.match(r"^!\s+", s_raw) or re.search(r"(?<![>&])&\s*$", _strip_quoted(s_raw).strip()):
            return False
        s_toks = _unwrap_transparent_runners([str(t) for t in (after[i].get("tokens") or [])])
        nested_scripts = _extract_nested_shell_scripts(s_toks)
        if nested_scripts and not all(_verification_run_accepted(ns, out_s, has_out, _depth=_depth + 1, cwd_s=cwd_s, repo_s=repo_s) for ns in nested_scripts):
            return False

    has_or_mask = any(
        after[j]["sep_after"] == "||" and _or_rhs_masks_failure(after, j)
        for j in range(verif_indices[0], len(after))
    )
    any_masked = inline_masked or has_trap_mask or has_or_mask or any(
        after[i]["sep_after"] == "|" or (after[i]["sep_after"] in (";", "\n") and i + 1 < len(after))
        for i in verif_indices
    )
    if not any_masked:
        return not (has_out and norm_out and _UNMASKED_HARD_FAILURE_RE.search(norm_out))

    if norm_out and MASKED_TEST_FAILURE_RE.search(norm_out):
        return False
    if not has_out:
        return not (inline_masked or has_trap_mask or has_or_mask)

    for i in verif_indices[:-1]:
        if after[i]["sep_after"] in (";", "\n", "||"):
            redirs_i = [r for _, r in _extract_redir_matches(str(after[i]["seg_clean"])) if r]
            if redirs_i and not any(any(Path(r).name in str(e["seg_clean"]) for r in redirs_i if r != "/dev/null") for e in after[i + 1 :]):
                return False

    for vi in verif_indices:
        if after[vi]["sep_after"] == "|" and not _pipe_consumers_are_transparent("|", after[vi + 1 :]):
            return False

    # Unified exit-code provenance pass across ALL verifiers (catches `lint; echo "lint=$?"; test` AND `L=$?; ...; T=$?; echo "lint=$L test=$T"`)
    v_idx = verif_indices[-1]
    v_set = set(verif_indices)
    post_verif_map: dict[int, tuple[int, bool, bool]] = {}
    for vi in verif_indices:
        vi_sep = str(after[vi]["sep_after"])
        if vi_sep == "|":
            k = vi + 1
            while k < len(after) and after[k].get("sep_after") == "|":
                k += 1
            p_idx = k + 1
        elif vi_sep in (";", "\n"):
            p_idx = vi + 1
        else:
            continue
        post_verif_map[p_idx] = (vi, vi_sep == "|", _pipefail_enabled_before(trace[: last_w + 1] + after[:vi]))

    all_rc_vars: set[str] = set()
    last_rc_vars: set[str] = set()
    printed_rc_ok: bool | None = None
    printed_rc_failed = False
    for idx in range(verif_indices[0] + 1, len(after)):
        if idx in v_set:
            continue
        t_clean = str(after[idx]["seg_clean"]).strip()
        pv_info = post_verif_map.get(idx)
        m_rc_assign = re.fullmatch(
            r"(?:(?:export|local|declare(?:\s+-[A-Za-z]+)*|typeset|readonly)\s+)?([A-Za-z_][A-Za-z0-9_]*)=(\$\?|\$\{\?\}|\$\{PIPESTATUS\[0\]\}|\$\{pipestatus\[1\]\})",
            t_clean,
        )
        if m_rc_assign:
            v_lhs, v_rhs = m_rc_assign.group(1), m_rc_assign.group(2)
            is_ps = "PIPESTATUS" in v_rhs or "pipestatus" in v_rhs
            valid_cap = bool(pv_info and ((not pv_info[1] and not is_ps) or (pv_info[1] and (is_ps or pv_info[2]))))
            if valid_cap and pv_info is not None:
                all_rc_vars.add(v_lhs)
                if pv_info[0] == v_idx:
                    last_rc_vars.add(v_lhs)
                else:
                    last_rc_vars.discard(v_lhs)
            else:
                all_rc_vars.discard(v_lhs)
                last_rc_vars.discard(v_lhs)
            continue
        m_rc_copy = re.fullmatch(
            r"(?:(?:export|local|declare(?:\s+-[A-Za-z]+)*|typeset|readonly)\s+)?([A-Za-z_][A-Za-z0-9_]*)=\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?",
            t_clean,
        )
        if m_rc_copy:
            dst_v, src_v = m_rc_copy.group(1), m_rc_copy.group(2)
            (all_rc_vars.add if src_v in all_rc_vars else all_rc_vars.discard)(dst_v)
            (last_rc_vars.add if src_v in last_rc_vars else last_rc_vars.discard)(dst_v)
            continue
        for rv in list(all_rc_vars):
            if _seg_reassigns_var(t_clean, rv):
                all_rc_vars.discard(rv)
                last_rc_vars.discard(rv)
        if re.match(r"^\s*(?:echo|printf)\b", t_clean):
            allow_dir = bool(pv_info and (not pv_info[1] or pv_info[2]))
            allow_ps = bool(pv_info and pv_info[1])
            rc_pat, is_bare = _build_rc_echo_pattern(t_clean, all_rc_vars, allow_direct_rc=allow_dir, allow_pipestatus=allow_ps)
            if rc_pat is not None:
                other_echoes = [after[j] for j in range(verif_indices[0] + 1, len(after)) if j != idx and j not in v_set]
                eff_rc_out = _strip_echoed_literals(norm_out, other_echoes) if other_echoes else norm_out
                non_empty = [ln.strip() for ln in eff_rc_out.splitlines() if ln.strip()]
                if idx > v_idx:
                    if not non_empty:
                        printed_rc_ok, printed_rc_failed = False, True
                    elif is_bare and idx == len(after) - 1:
                        m_rc = rc_pat.match(non_empty[-1])
                        ok_v = bool(m_rc and all(int(g) == 0 for g in m_rc.groups()))
                        printed_rc_ok = ok_v
                        printed_rc_failed = printed_rc_failed or (not ok_v)
                    elif is_bare and pv_info is not None and pv_info[0] == v_idx and idx == v_idx + 1:
                        m_rc = rc_pat.match(non_empty[0])
                        ok_v = bool(m_rc and all(int(g) == 0 for g in m_rc.groups()))
                        printed_rc_ok = ok_v
                        printed_rc_failed = printed_rc_failed or (not ok_v)
                    else:
                        rc_matches = [m_ln for ln in non_empty for m_ln in [rc_pat.match(ln)] if m_ln]
                        if rc_matches:
                            ok_v = all(int(g) == 0 for m_ln in rc_matches for g in m_ln.groups())
                            printed_rc_ok = ok_v
                            printed_rc_failed = printed_rc_failed or (not ok_v)
                        elif idx == len(after) - 1:
                            printed_rc_ok, printed_rc_failed = False, True
                else:
                    rc_matches = [m_ln for ln in non_empty for m_ln in [rc_pat.match(ln)] if m_ln]
                    if rc_matches and any(int(g) != 0 for m_ln in rc_matches for g in m_ln.groups()):
                        printed_rc_failed = True

    if printed_rc_failed:
        return False

    # Unmasked final verification command in a `;`/`\n` chain (`npm run lint; npm run build`)
    last_idx = len(after) - 1
    if (
        not inline_masked and not has_trap_mask and not has_or_mask
        and last_idx == v_idx
        and after[last_idx]["sep_after"] not in ("|", "||")
        and (last_idx == 0 or after[last_idx - 1]["sep_after"] != "|")
    ):
        return True

    v_seg = str(after[v_idx]["seg_clean"])
    v_sep = str(after[v_idx]["sep_after"])
    trailing = after[v_idx + 1 :]
    if not _pipe_consumers_are_transparent(v_sep, trailing):
        return False

    if last_rc_vars and trailing and not inline_masked and not has_trap_mask and not has_or_mask:
        last_t = str(trailing[-1]["seg_clean"]).strip()
        prev_last_sep = str(trailing[-2].get("sep_after") or "") if len(trailing) >= 2 else v_sep
        m_exit_rc = re.fullmatch(r"""exit\s+["']?\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?["']?""", last_t)
        if m_exit_rc and m_exit_rc.group(1) in last_rc_vars and prev_last_sep not in ("&&", "||", "|") and not _basic_unreachable_mask(trailing)[-1]:
            return True
    if v_sep == "|" and trailing and not inline_masked and not has_trap_mask and not has_or_mask:
        pipe_end = 0
        while pipe_end < len(trailing) and str(trailing[pipe_end].get("sep_after") or "") == "|":
            pipe_end += 1
        if len(trailing) == pipe_end + 2 and str(trailing[pipe_end].get("sep_after") or "") in (";", "\n"):
            last_t = str(trailing[-1]["seg_clean"]).strip()
            if (
                re.fullmatch(r"""exit\s+["']?(?:\$\{PIPESTATUS\[0\]\}|\$\{pipestatus\[1\]\})["']?""", last_t)
                and not _basic_unreachable_mask(trailing)[-1]
            ):
                return True
    if printed_rc_ok is not None:
        return printed_rc_ok

    eff_out = _strip_echoed_literals(norm_out, trailing)
    if eff_out.strip() and MASKED_TEST_PASS_RE.search(eff_out):
        return not (v_sep != "|" and _trailing_has_selective_filter(trailing, is_pipe=False))

    if not inline_masked and not has_trap_mask and not has_or_mask and _is_silent_verify_segment(v_seg) and v_sep != "||":
        v_redirs = [r for _, r in _extract_redir_matches(v_seg) if r]
        reads_redir = any(any(Path(r).name in str(e["seg_clean"]) for r in v_redirs if r != "/dev/null") for e in trailing)
        silent_out = eff_out if _trailing_has_selective_filter(trailing, is_pipe=False) else _strip_pkg_mgr_banners(eff_out)
        if silent_out.strip() == "" and (not v_redirs or reads_redir):
            return True

    return False


@lru_cache(maxsize=2048)
def _shell_effect(cmd: str, cwd_s: str = "", repo_s: str = "") -> tuple[bool, bool]:
    """(writes workspace files, runs positive verification after the last write) via shared Shell IR."""
    cwd_p = Path(cwd_s) if cwd_s else None
    repo_p = Path(repo_s) if repo_s else None
    trace, hd_by_idx = _analyze_cmd_trace(cmd, cwd=cwd_p, repo_root=repo_p)
    last_write = max((i for i, entry in enumerate(trace) if _entry_writes(entry)), default=-1)
    after = trace[last_write + 1 :] if last_write >= 0 else trace
    after_unreach = _basic_unreachable_mask(after)
    runs = any(
        not after_unreach[i_a]
        and not e.get("is_meta")
        and _is_verification_segment(
            str(e["seg"]),
            e.get("writes"),
            tokens=[str(t) for t in (e.get("tokens") or [])],
            heredoc_body=_seg_heredoc_body(str(e["seg"]), hd_by_idx),
            cwd_s=cwd_s,
            repo_s=repo_s,
        )
        for i_a, e in enumerate(after)
    )
    return last_write >= 0, runs


# ---- Transcript parsing & core Stop verification gate --------------------------------------

def _iter_turn_events(turn: list[dict]):
    """Yield unified `('tool', name, args, call_id)` and `('text', text, None, None)` events across Claude/AGY/Codex."""
    for row_idx, e in enumerate(turn):
        etype = e.get("type")
        if etype == "assistant":
            msg = e.get("message")
            for c in (msg.get("content", []) if isinstance(msg, dict) else []) or []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "tool_use":
                    yield ("tool", c.get("name", ""), c.get("input"), c.get("id"))
                elif c.get("type") == "text":
                    yield ("text", c.get("text", ""), None, None)
        elif etype == "PLANNER_RESPONSE":
            content = e.get("content")
            if isinstance(content, str) and content:
                yield ("text", content, None, None)
            for tc_idx, tc in enumerate(e.get("tool_calls") or []):
                if isinstance(tc, dict):
                    cid = tc.get("id") or tc.get("call_id") or f"agy:{row_idx}:{tc_idx}"
                    yield ("tool", tc.get("name", ""), tc.get("args"), str(cid))
        elif etype == "response_item":
            p = e.get("payload", {})
            if not isinstance(p, dict):
                continue
            ptype = p.get("type")
            if ptype in ("function_call", "custom_tool_call"):
                yield ("tool", p.get("name", ""), p.get("arguments", p.get("input")), p.get("call_id") or p.get("id"))
            elif ptype == "message" and p.get("role") == "assistant":
                parts = p.get("content", [])
                if isinstance(parts, list):
                    texts = [c.get("text", "") for c in parts if isinstance(c, dict) and c.get("type") in ("output_text", "text")]
                    if texts:
                        yield ("text", "".join(texts), None, None)


def review_needs_refutation(entries: list[dict], final_text: str | None = None) -> bool:
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    has_asst, dispatched, text = False, False, ""
    for kind, a, _, _ in _iter_turn_events(entries[start + 1 :]):
        has_asst = True
        if kind == "tool" and a in SUBAGENT_TOOLS:
            dispatched = True
        elif kind == "text":
            text = str(a)
    text = final_text if final_text is not None else text
    return (
        has_asst
        and not dispatched
        and bool(REVIEW_REPORT.search(text))
        and _severe_findings(text)
        and "self-checked" not in text.lower()
    )


def _extract_edited_paths(name: str, args: object) -> list[str]:
    parsed = _parse_args(args)
    if name == "apply_patch":
        patch_text = parsed if isinstance(parsed, str) else (
            parsed.get("input") or parsed.get("patch") or parsed.get("command") or parsed.get("cmd") or ""
            if isinstance(parsed, dict) else ""
        )
        return [m[2].strip() for m in PATCH_FILE_RE.findall(patch_text) if m[2].strip()] if isinstance(patch_text, str) else []
    if _is_mcp_apply_edits(name) and isinstance(parsed, dict):
        if _is_truthy_flag(parsed.get("dryRun")):
            return []
        edits = parsed.get("edits")
        if isinstance(edits, str):
            try:
                edits = json.loads(edits)
            except json.JSONDecodeError:
                edits = []
        if isinstance(edits, list):
            return [e["path"] for e in edits if isinstance(e, dict) and isinstance(e.get("path"), str)]
        return []
    if isinstance(parsed, dict):
        if parsed.get("ArtifactMetadata"):
            return []
        return [
            parsed[k]
            for k in ("file_path", "path", "Path", "TargetFile", "target_file", "notebook_path", "AbsolutePath")
            if isinstance(parsed.get(k), str)
        ]
    return []


def _edits_only_docs(name: str, args: object) -> bool:
    paths = _extract_edited_paths(name, args)
    return bool(paths) and all(
        p.strip().lower().endswith(DOC_SUFFIXES) or Path(p.strip()).name.lower() == ".openspec.yaml"
        for p in paths
    )


def _result_text(obj: dict) -> str:
    texts: list[str] = []
    for k in ("content", "output", "stdout", "stderr"):
        val = obj.get(k)
        if isinstance(val, str):
            texts.append(val)
        elif isinstance(val, list):
            texts.extend(c.get("text", "") for c in val if isinstance(c, dict) and isinstance(c.get("text"), str))
    return "\n".join(texts)


def _is_valid_drift_report_text(txt: str) -> bool:
    return (
        "## Drift Report" in txt
        and "UNASKED:" not in txt
        and "MISSING_FILE_PLAN:" not in txt
        and "Traceback (most recent call last)" not in txt
    )


def _collect_call_outputs(turn: list[dict]) -> dict[str, str]:
    outputs: dict[str, str] = {}
    pending_agy_ids: list[str] = []
    for row_idx, e in enumerate(turn):
        etype = e.get("type")
        if etype == "user":
            msg = e.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "tool_result":
                        cid = c.get("tool_use_id") or c.get("id")
                        if isinstance(cid, str):
                            outputs[cid] = _result_text(c)
        elif etype == "PLANNER_RESPONSE":
            pending_agy_ids = [
                str(tc.get("id") or tc.get("call_id") or f"agy:{row_idx}:{tc_idx}")
                for tc_idx, tc in enumerate(e.get("tool_calls") or [])
                if isinstance(tc, dict)
            ]
        elif etype in ("TOOL_RESULT", "tool_result", "GENERIC"):
            cid = e.get("tool_call_id") or e.get("call_id") or e.get("id")
            if not isinstance(cid, str) and pending_agy_ids:
                cid = pending_agy_ids.pop(0)
            if isinstance(cid, str):
                outputs[cid] = _result_text(e)
        elif etype == "response_item":
            p = e.get("payload", {})
            if isinstance(p, dict) and p.get("type") in ("function_call_output", "custom_tool_call_output"):
                cid = p.get("call_id") or p.get("id")
                if isinstance(cid, str):
                    outputs[cid] = _result_text(p)
    return outputs


def _collect_drift_report_ids(call_outputs: dict[str, str]) -> set[str]:
    return {cid for cid, txt in call_outputs.items() if _is_valid_drift_report_text(txt)}


def _severe_findings(text: str) -> bool:
    for line in text.splitlines():
        if (
            SEVERE_FINDING.search(line)
            and re.search(r"[\w./-]+:\d+|\bline\s+\d+", line)
            and not re.search(r"\bno\s+(open\s+)?P[01]\b|\bzero\s+P[01]\b|P[01]\s*:\s*(none|0)\b", line, re.I)
        ):
            return True
    return False


_POST_VERIF_NON_MUTATING_PROGS = frozenset({"exit", "tee"})
_POST_VERIF_NON_MUTATING_GIT_SUBS = frozenset({"add", "commit", "push", "fetch"})


def _exec_cmd_sig(cmds: list[str]) -> str:
    return hashlib.sha256("\n".join(cmds).encode("utf-8", errors="replace")).hexdigest()[:12]


def _script_verifier_kind(toks: list[str], heredoc_body: str | None = None) -> str:
    """Classify custom/inline script invocations: `''` (dedicated verifier), `'script_verif'` (repo-local script), or `'inline_weak'` (inline/scratch code)."""
    u = _unwrap_transparent_runners(toks)
    if not u:
        return ""
    raw_head = u[0]
    prog = _normalize_tool_name(raw_head)
    rest = u[1:]
    if prog in SHELL_PROGS:
        pos_sh = [t for t in rest if not t.startswith("-")]
        if pos_sh:
            return "inline_weak" if _hc.SCRATCH_TARGET_RE.match(pos_sh[0]) else "script_verif"
        return "inline_weak"
    if prog == "eval":
        return "inline_weak"
    if re.match(r"^python(?:\d+(?:\.\d+)*)?$", prog):
        if any(t == "-m" for t in rest):
            return ""
        if _inline_code_arg(prog, rest) is not None or ("-" in rest and heredoc_body):
            return "inline_weak"
        idx = 0
        while idx < len(rest):
            t = rest[idx]
            if t in ("-W", "-X"):
                idx += 2
                continue
            if t.startswith("-"):
                idx += 1
                continue
            return "inline_weak" if _hc.SCRATCH_TARGET_RE.match(t) else "script_verif"
        return "inline_weak"
    if prog in ("node", "ruby", "perl", "php"):
        if prog == "node" and ("--test" in rest or any(t.startswith("--test-") for t in rest)):
            return ""
        if _inline_code_arg(prog, rest) is not None or ("-" in rest and heredoc_body):
            return "inline_weak"
        pos_i = [t for t in rest if not t.startswith("-")]
        if pos_i:
            return "inline_weak" if _hc.SCRATCH_TARGET_RE.match(pos_i[0]) else "script_verif"
        return "inline_weak"
    if (
        (raw_head.startswith(("./", "../")) or ("/" in raw_head and not raw_head.startswith("@") and not raw_head.startswith(_SYSTEM_BIN_PREFIXES)))
        and prog not in _DEDICATED_VERIFY_PROGS
        and prog not in _SUBCMD_VERIFY_PROGS
    ):
        return "inline_weak" if _hc.SCRATCH_TARGET_RE.match(raw_head) else "script_verif"
    return ""


def _pre_script_concrete_writes(cmd: str, cwd: Path | None, repo_root: Path | None) -> set[str]:
    """Return repo-relative paths written by statically visible segments BEFORE the final project-script verifier."""
    trace, hd_by_idx = _analyze_cmd_trace(cmd, cwd=cwd, repo_root=repo_root)
    unreach = _basic_unreachable_mask(trace)
    last_sv_idx = -1
    for idx_e, ent in enumerate(trace):
        if unreach[idx_e] or ent.get("is_meta") or _entry_writes(ent):
            continue
        toks = [str(t) for t in (ent.get("tokens") or [])]
        if not toks:
            continue
        seg_s = str(ent.get("seg") or "")
        hd_body = _seg_heredoc_body(seg_s, hd_by_idx)
        u = _unwrap_transparent_runners(toks)
        prog = Path(u[0]).name if u else ""
        if prog in SHELL_PROGS or prog == "eval":
            nested = _extract_nested_shell_scripts(u)
            if nested:
                nk = [_cmd_verifier_kind(ns, cwd, repo_root, 1) for ns in nested]
                if any(k == "script_verif" for k in nk) and all(k in ("pure_strong", "chained_strong", "script_verif") for k in nk):
                    last_sv_idx = idx_e
            elif _script_verifier_kind(toks, hd_body) == "script_verif":
                last_sv_idx = idx_e
        elif _script_verifier_kind(toks, hd_body) == "script_verif":
            last_sv_idx = idx_e
    if last_sv_idx <= 0:
        return set()
    rr = (_safe_resolve(repo_root) or repo_root) if repo_root is not None else None
    pre_paths: set[str] = set()
    for idx_e in range(last_sv_idx):
        if unreach[idx_e]:
            continue
        ent = trace[idx_e]
        e_cwd = ent.get("cwd") if isinstance(ent.get("cwd"), Path) else cwd
        for _, raw_t in _entry_filtered_writes(ent):
            if not raw_t or raw_t == "<inline-script-write>":
                continue
            p_t = Path(_expand_tilde(raw_t.strip()))
            if not p_t.is_absolute() and e_cwd is not None:
                p_t = e_cwd / p_t
            rp_t = _safe_resolve(p_t) or p_t
            if rr is not None:
                try:
                    pre_paths.add(rp_t.relative_to(rr).as_posix())
                    continue
                except ValueError:
                    pass
            pre_paths.add(str(rp_t))
    return pre_paths


_PURE_PREFIX_SHELL_BUILTINS = frozenset({"set", "shopt", "export", "unset", "umask", "ulimit"})


def _cmd_verifier_kind(cmd: str, cwd: Path | None, repo_root: Path | None, _depth: int = 0) -> str:
    """Single-pass classifier: `'pure_strong'`, `'chained_strong'`, `'script_verif'` (project test script), or `'weak'` (inline/mutating)."""
    if _depth > 3:
        return "weak"
    trace, hd_by_idx = _analyze_cmd_trace(cmd, cwd=cwd, repo_root=repo_root)
    unreach = _basic_unreachable_mask(trace)
    cwd_s = str(cwd) if cwd is not None else ""
    repo_s = str(repo_root) if repo_root is not None else ""
    strong_tail = False
    script_tail = False
    saw_pre_mut = False
    for idx_e, ent in enumerate(trace):
        if unreach[idx_e] or ent.get("is_meta"):
            continue
        seg_s = str(ent.get("seg") or "")
        seg_c = str(ent.get("seg_clean") or "").strip()
        if not seg_c:
            continue
        toks = [str(t) for t in (ent.get("tokens") or [])]
        if not toks:
            continue
        if _entry_writes(ent):
            strong_tail = False
            script_tail = False
            saw_pre_mut = True
            continue
        hd_body = _seg_heredoc_body(seg_s, hd_by_idx)
        u = _unwrap_transparent_runners(toks)
        prog = Path(u[0]).name if u else ""
        if prog in SHELL_PROGS or prog == "eval":
            nested = _extract_nested_shell_scripts(u)
            if nested:
                nk = [_cmd_verifier_kind(ns, cwd, repo_root, _depth + 1) for ns in nested]
                if all(k in ("pure_strong", "chained_strong") for k in nk):
                    strong_tail = True
                    script_tail = False
                    if any(k == "chained_strong" for k in nk):
                        saw_pre_mut = True
                elif all(k in ("pure_strong", "chained_strong", "script_verif") for k in nk):
                    strong_tail = False
                    script_tail = True
                    saw_pre_mut = True
                else:
                    strong_tail = False
                    script_tail = False
                    saw_pre_mut = True
            else:
                sk_sh = _script_verifier_kind(toks, hd_body)
                if sk_sh == "script_verif":
                    strong_tail = False
                    script_tail = True
                    saw_pre_mut = True
                else:
                    strong_tail = False
                    script_tail = False
                    saw_pre_mut = True
            continue
        sk = _script_verifier_kind(toks, hd_body)
        if sk:
            if not _is_pure_print_script(prog, u[1:] if u else [], stdin_code=hd_body):
                strong_tail = False
                if sk == "script_verif":
                    script_tail = True
                    saw_pre_mut = True
                else:
                    script_tail = False
                    saw_pre_mut = True
            continue
        if _is_verification_segment(seg_s, ent.get("writes"), tokens=toks, heredoc_body=hd_body, cwd_s=cwd_s, repo_s=repo_s):
            strong_tail = True
            script_tail = False
            continue
        ent_cwd_v = ent.get("cwd") if isinstance(ent.get("cwd"), Path) else (Path(cwd_s) if cwd_s else None)
        if _archive_segment_kind(seg_c, ent_cwd_v) or _match_spec_tool_segment(seg_c) is not None:
            continue
        if prog in _PURE_PREFIX_SHELL_BUILTINS or _is_strictly_readonly_shell_cmd(seg_s) or _is_doc_only_write_entry(ent):
            continue
        if not any(x in seg_s for x in ("$(", "`", "<(", ">(")):
            if prog in _POST_VERIF_NON_MUTATING_PROGS:
                continue
            if prog == "git":
                sub = _git_subcommand_with_cwd(u, None)
                if sub and sub[0] in _POST_VERIF_NON_MUTATING_GIT_SUBS and not any(
                    t == "--output" or t.startswith("--output=") for t in sub[1]
                ):
                    continue
        strong_tail = False
        script_tail = False
        saw_pre_mut = True
    if strong_tail:
        return "chained_strong" if saw_pre_mut else "pure_strong"
    if script_tail:
        return "script_verif"
    return "weak"


_UNTRACKED_CODE_SUFFIXES = (
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
    ".go", ".rs", ".java", ".kt", ".kts", ".scala", ".groovy",
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".cs", ".fs",
    ".rb", ".php", ".swift", ".m", ".mm", ".dart", ".ex", ".exs", ".erl",
    ".lua", ".r", ".zig", ".nim", ".clj", ".cljs", ".hs", ".ml", ".mli",
    ".pl", ".pm", ".sh", ".bash", ".zsh", ".fish", ".ps1",
    ".sql", ".tf", ".tfvars", ".hcl", ".proto", ".graphql", ".gql",
    ".vue", ".svelte", ".astro", ".css", ".scss", ".sass", ".less",
    ".yml", ".yaml", ".toml", ".ini", ".cfg", ".conf", ".mk",
)
_EXTENSIONLESS_CODE_NAMES = frozenset({"makefile", "dockerfile", "justfile", "rakefile", "gemfile", "procfile"})


_INV_B_NON_CODE_BINARY_SUFFIXES = (
    ".sqlite", ".sqlite3", ".db", ".db-wal", ".db-shm",
    ".pyc", ".pyo", ".class", ".o", ".obj", ".so", ".dylib", ".dll",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".pdf",
    ".zip", ".tar", ".gz", ".tgz", ".whl", ".egg",
)
def _is_lockfile_or_snapshot_path(rel: str) -> bool:
    rl = rel.strip().lower()
    base = Path(rl).name
    return (
        base in LOCKFILE_BASENAMES
        or rl.endswith(".lock")
        or rl.endswith(SNAPSHOT_SUFFIXES)
        or "/__snapshots__/" in f"/{rl}"
    )


def _is_inv_b_candidate(
    rel: str, verif_root: Path, captured_outs: set[str], *, include_all_non_noise: bool = False
) -> bool:
    if rel in captured_outs or _is_reconcile_noise(rel, repo_root=verif_root):
        return False
    if include_all_non_noise:
        return True
    rl = rel.strip().lower()
    base = Path(rl).name
    return not (
        rl.endswith(DOC_SUFFIXES)
        or rl.endswith(BACKUP_SUFFIXES)
        or rl.endswith(_INV_B_NON_CODE_BINARY_SUFFIXES)
        or base == ".openspec.yaml"
    )


def _is_lockfile_exempt_by_provenance(
    rel: str,
    target_oid: str,
    after_verif_snap: dict | None,
    allow_unbounded_lock_exempt: bool,
    verif_root: Path,
    prefix: str,
    after_head_cache: dict[str, dict[str, str]],
) -> bool:
    """Exempt lockfiles/snapshots ONLY when refreshed by a dedicated pure verifier (not mutated by later commands)."""
    if not _is_lockfile_or_snapshot_path(rel):
        return False
    if allow_unbounded_lock_exempt:
        return True
    if not isinstance(after_verif_snap, dict):
        return False
    a_wt = after_verif_snap.get("wt_oids") if isinstance(after_verif_snap.get("wt_oids"), dict) else {}
    if rel in a_wt:
        return target_oid == a_wt[rel]
    a_head = str(after_verif_snap.get("head") or "")
    if not a_head:
        return False
    cached = after_head_cache.setdefault(a_head, {})
    if rel not in cached:
        cached[rel] = _ls_blob_oids(verif_root, a_head, [rel], prefix).get(rel, "__ABSENT__")
    return target_oid == cached[rel]


def _is_inv_b_non_code_path(rel: str) -> bool:
    rl = rel.strip().lower()
    if _is_lockfile_or_snapshot_path(rl):
        return False
    if rl.endswith(".json") and any(part in _SOURCE_TREE_DIRS for part in Path(rl).parts[:-1]):
        return False
    return (
        not rl.endswith(_UNTRACKED_CODE_SUFFIXES)
        and Path(rl).name not in _EXTENSIONLESS_CODE_NAMES
        and not _is_structural_boundary(rel)
    )


def _tip_diff_vs_ref_snap(
    verif_root: Path,
    tip_sha: str,
    ref_head: str,
    ref_wt_oids: dict[str, str],
    cur_dirty: set[str],
    cur_oids: dict[str, str],
    captured_outs: set[str],
    prefix: str,
    *,
    turn_start_head: str = "",
    after_verif_snap: dict | None = None,
    allow_unbounded_lock_exempt: bool = False,
) -> set[str]:
    """Return unverified code paths where `tip_sha` differs from `(ref_head, ref_wt_oids)`."""
    diff_ps = (_git_paths_changed_between(verif_root, ref_head, tip_sha) or set()) if (ref_head and tip_sha != ref_head) else set()
    raw_tip = set(ref_wt_oids.keys()) | diff_ps
    if not raw_tip:
        return set()
    _prime_git_ignored_cache(verif_root, raw_tip)
    tip_cands = [r for r in sorted(raw_tip) if _is_inv_b_candidate(r, verif_root, captured_outs)]
    if not tip_cands:
        return set()
    tip_oids = _ls_blob_oids(verif_root, tip_sha, tip_cands, prefix)
    ref_h_need = [r for r in tip_cands if r not in ref_wt_oids or _is_inv_b_non_code_path(r)]
    ref_h_oids = _ls_blob_oids(verif_root, ref_head, ref_h_need, prefix) if (ref_h_need and ref_head) else {}
    ts_h_oids = (
        _ls_blob_oids(verif_root, turn_start_head, tip_cands, prefix)
        if (turn_start_head and turn_start_head != ref_head and turn_start_head != tip_sha)
        else {}
    )
    after_head_cache: dict[str, dict[str, str]] = {}
    unver: set[str] = set()
    for rel in tip_cands:
        if _is_inv_b_non_code_path(rel) and rel not in tip_oids and rel not in ref_h_oids:
            continue
        oid_ref = ref_wt_oids[rel] if rel in ref_wt_oids else ref_h_oids.get(rel, "__ABSENT__")
        if rel in cur_dirty and cur_oids.get(rel) == oid_ref:
            continue
        oid_tip = tip_oids.get(rel, "__ABSENT__")
        if oid_tip != oid_ref:
            if _is_lockfile_exempt_by_provenance(
                rel, oid_tip, after_verif_snap, allow_unbounded_lock_exempt, verif_root, prefix, after_head_cache
            ):
                continue
            unver.add(rel)
    if unver and ts_h_oids:
        narrowed = {r for r in unver if tip_oids.get(r, "__ABSENT__") != ts_h_oids.get(r, "__ABSENT__")}
        if narrowed:
            return narrowed
    return unver


def _is_git_ancestor(verif_root: Path, maybe_anc: str, desc: str) -> bool:
    if not maybe_anc or not desc:
        return False
    if maybe_anc == desc:
        return True
    try:
        r = subprocess.run(
            ["git", "merge-base", "--is-ancestor", maybe_anc, desc],
            cwd=verif_root, capture_output=True, check=False, timeout=2,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _inspect_new_branch_tips_vs_ref(
    verif_root: Path,
    srec: dict,
    cur_head: str,
    ref_head: str,
    ref_wt_oids: dict[str, str],
    cur_dirty: set[str],
    cur_oids: dict[str, str],
    captured_outs: set[str],
    prefix: str,
    *,
    passing_verif_snaps: list[tuple[str, dict[str, str], dict | None, bool]] | None = None,
    after_verif_snap: dict | None = None,
    allow_unbounded_lock_exempt: bool = False,
    for_passing_verif: bool = False,
) -> tuple[bool, set[str], bool]:
    """Return `(has_new_tips, unverified_paths, last_ref_on_new_tip)` for non-ancestor local branch tips created in THIS worktree's `HEAD` reflog."""
    base_refs = srec.get("baseline_refs") if isinstance(srec.get("baseline_refs"), dict) else {}
    old_shas = {
        h for h in (
            cur_head,
            str(srec.get("turn_start_head") or ""),
            str(srec.get("baseline_head") or ""),
            *(str(v) for v in base_refs.values()),
        )
        if h
    }
    start_len = srec.get("turn_start_reflog_len")
    wt_created = _git_worktree_turn_commit_shas(verif_root, int(start_len) if isinstance(start_len, int) else 0)
    if not wt_created:
        return False, set(), False
    live_tips = _git_local_branch_tips(verif_root)
    new_tips = [
        sha for sha in sorted(wt_created & live_tips)
        if sha not in old_shas and not _is_git_ancestor(verif_root, sha, cur_head)
    ]
    if not new_tips:
        return False, set(), False
    ref_pool: list[tuple[str, dict[str, str], dict | None, bool]] = (
        list(passing_verif_snaps)
        if passing_verif_snaps
        else [(ref_head, ref_wt_oids, after_verif_snap, allow_unbounded_lock_exempt)]
    )
    unverified_across_tips: set[str] = set()
    last_ref_on_new_tip = False
    ts_head = str(srec.get("turn_start_head") or "")
    for tip_sha in new_tips:
        if for_passing_verif and not last_ref_on_new_tip:
            d_last = _tip_diff_vs_ref_snap(
                verif_root, tip_sha, ref_head, ref_wt_oids, cur_dirty, cur_oids, captured_outs, prefix,
                turn_start_head=ts_head,
                after_verif_snap=after_verif_snap,
                allow_unbounded_lock_exempt=allow_unbounded_lock_exempt,
            )
            if not d_last:
                last_ref_on_new_tip = True
        best_diff: set[str] | None = None
        for r_h, r_w, r_after, r_unb in ref_pool:
            d_tip = _tip_diff_vs_ref_snap(
                verif_root, tip_sha, r_h, r_w, cur_dirty, cur_oids, captured_outs, prefix,
                turn_start_head=ts_head,
                after_verif_snap=r_after,
                allow_unbounded_lock_exempt=r_unb,
            )
            if not d_tip:
                best_diff = set()
                break
            if best_diff is None or len(d_tip) < len(best_diff):
                best_diff = d_tip
        if best_diff:
            unverified_across_tips.update(best_diff)
    return True, unverified_across_tips, last_ref_on_new_tip


def _git_code_changed_since(
    verif_root: Path,
    srec: dict,
    ref_head: str,
    ref_wt_oids: dict[str, str],
    *,
    passing_verif_snaps: list[tuple[str, dict[str, str], dict | None, bool]] | None = None,
    after_verif_snap: dict | None = None,
    allow_unbounded_lock_exempt: bool = False,
    for_passing_verif: bool = False,
    include_all_non_noise: bool = False,
) -> set[str]:
    """Invariant B: exact set of code/tracked files whose Git blob OID changed between `(ref_head, ref_wt_oids)` and Stop."""
    cur_dirty = _git_dirty_files(verif_root)
    if cur_dirty is None:
        return set()
    cur_head = read_git_head_fast(verif_root)
    committed_since: set[str] = set()
    if ref_head and cur_head and cur_head != ref_head:
        if include_all_non_noise:
            return {"__HEAD_CHANGED__"}
        committed_since, _ = _git_committed_files_since(
            verif_root,
            ref_head,
            baseline_refs=srec.get("baseline_refs") if isinstance(srec.get("baseline_refs"), dict) else None,
            external_commit_shas=srec.get("external_commit_shas") if isinstance(srec.get("external_commit_shas"), list) else None,
            baseline_ts=int(srec.get("baseline_ts") or 0),
            only_remote_exempt=True,
        )
        if _is_git_ancestor(verif_root, cur_head, ref_head):
            committed_since |= _git_paths_changed_between(verif_root, ref_head, cur_head) or set()
        elif not _is_git_ancestor(verif_root, ref_head, cur_head):
            lost_paths = _git_paths_in_rev_range(verif_root, f"{cur_head}..{ref_head}")
            if lost_paths:
                committed_since |= lost_paths
    captured_outs = {str(x) for x in (srec.get("captured_output_files") or []) if isinstance(x, str)}
    prefix = _git_toplevel_prefix(verif_root)
    raw_cands = cur_dirty | set(ref_wt_oids.keys()) | committed_since
    cur_oids: dict[str, str] = {}
    changed: set[str] = set()
    after_head_cache: dict[str, dict[str, str]] = {}
    if raw_cands:
        _prime_git_ignored_cache(verif_root, raw_cands)
        cands = [
            rel for rel in sorted(raw_cands)
            if _is_inv_b_candidate(rel, verif_root, captured_outs, include_all_non_noise=include_all_non_noise)
        ]
        if cands:
            dirty_cands = [r for r in cands if r in cur_dirty]
            cur_oids = _git_working_tree_oids(verif_root, dirty_cands, expected_oids=ref_wt_oids) if dirty_cands else {}
            non_code_cands = [] if include_all_non_noise else [r for r in cands if _is_inv_b_non_code_path(r)]
            head_lookup_stop = sorted({r for r in cands if r not in cur_dirty} | set(non_code_cands))
            stop_head_oids = _ls_blob_oids(verif_root, "HEAD", head_lookup_stop, prefix) if (head_lookup_stop and cur_head) else {}
            head_lookup_ref = sorted({r for r in cands if r not in ref_wt_oids} | set(non_code_cands))
            ref_head_oids = _ls_blob_oids(verif_root, ref_head, head_lookup_ref, prefix) if (head_lookup_ref and ref_head) else {}
            non_code_set = set(non_code_cands)
            for rel in cands:
                if not include_all_non_noise and rel in non_code_set and rel not in stop_head_oids and rel not in ref_head_oids:
                    continue
                oid_ref = ref_wt_oids[rel] if rel in ref_wt_oids else ref_head_oids.get(rel, "__ABSENT__")
                oid_stop = cur_oids.get(rel, "__DELETED__") if rel in cur_dirty else stop_head_oids.get(rel, "__ABSENT__")
                if oid_stop != oid_ref:
                    if not include_all_non_noise and _is_lockfile_exempt_by_provenance(
                        rel, oid_stop, after_verif_snap, allow_unbounded_lock_exempt, verif_root, prefix, after_head_cache
                    ):
                        continue
                    changed.add(rel)
    if include_all_non_noise:
        return changed
    # Inspect non-ancestor local branch tips created in THIS worktree's own HEAD reflog regardless of current HEAD
    if cur_head:
        has_new_tips, tip_unver, last_ref_on_new_tip = _inspect_new_branch_tips_vs_ref(
            verif_root, srec, cur_head, ref_head, ref_wt_oids, cur_dirty, cur_oids, captured_outs, prefix,
            passing_verif_snaps=passing_verif_snaps,
            after_verif_snap=after_verif_snap,
            allow_unbounded_lock_exempt=allow_unbounded_lock_exempt,
            for_passing_verif=for_passing_verif,
        )
        cur_br = _git_current_branch(verif_root)
        on_named_branch = bool(cur_br and cur_br != "HEAD")
        if (
            on_named_branch
            and _is_preexisting_commit(verif_root, cur_head, srec)
            and has_new_tips
            and last_ref_on_new_tip
            and all(rel not in cur_dirty for rel in changed)
            and not (cur_head != ref_head and _srec_has_pending_unverified_on_disk(verif_root, srec))
        ):
            return tip_unver
        if tip_unver:
            changed.update(tip_unver)
    return changed


def _align_exec_snapshots(exec_events: list[dict[str, object]], exec_snaps: list[dict]) -> list[int | None]:
    """Two-pass alignment: exact `tid` first, then bounded backward suffix `sig` alignment (never stealing claimed or mismatched `tid`s)."""
    ev_to_snap: list[int | None] = [None] * len(exec_events)
    tid_to_snap: dict[str, int] = {}
    for idx_s, sn in enumerate(exec_snaps):
        st_id = str(sn.get("tid") or "")
        if st_id:
            tid_to_snap[st_id] = idx_s
    for idx_e, ev in enumerate(exec_events):
        et_id = str(ev.get("tid") or "")
        if et_id and et_id in tid_to_snap:
            ev_to_snap[idx_e] = tid_to_snap[et_id]
    claimed_snaps = {s for s in ev_to_snap if s is not None}
    hi = len(exec_snaps) - 1
    for idx_e in range(len(exec_events) - 1, -1, -1):
        matched = ev_to_snap[idx_e]
        if matched is not None:
            hi = min(hi, matched - 1)
            continue
        lo = max((m for m in ev_to_snap[:idx_e] if m is not None), default=-1)
        sig_e = str(exec_events[idx_e].get("sig") or "")
        et_id = str(exec_events[idx_e].get("tid") or "")
        for idx_s in range(hi, lo, -1):
            if idx_s in claimed_snaps:
                continue
            st_id = str(exec_snaps[idx_s].get("tid") or "")
            if et_id and st_id and et_id != st_id and not et_id.startswith("agy:") and not st_id.startswith("agy:"):
                continue
            if exec_snaps[idx_s].get("sig") == sig_e:
                ev_to_snap[idx_e] = idx_s
                claimed_snaps.add(idx_s)
                hi = idx_s - 1
                break
    return ev_to_snap


def _turn_has_wakeup_continuation(turn: list[dict]) -> bool:
    """True when `turn` contains a system/background wakeup message or a subagent/workflow tool call."""
    for e in turn:
        if not isinstance(e, dict):
            continue
        et = e.get("type")
        if et == "USER_INPUT" and str(e.get("source") or "").upper() == "SYSTEM":
            return True
        if et in ("user", "USER_INPUT", "event_msg", "response_item"):
            raw_c = e.get("content")
            if raw_c is None and isinstance(e.get("message"), dict):
                raw_c = e["message"].get("content")
            if isinstance(raw_c, str) and ("<SYSTEM_MESSAGE>" in raw_c or "<task-notification" in raw_c):
                return True
            if isinstance(raw_c, list):
                for blk in raw_c:
                    if isinstance(blk, dict) and isinstance(blk.get("text"), str) and (
                        "<SYSTEM_MESSAGE>" in blk["text"] or "<task-notification" in blk["text"]
                    ):
                        return True
    for kind, a, _, _ in _iter_turn_events(turn):
        if kind == "tool" and str(a) in SUBAGENT_TOOLS:
            return True
    return False


def _eval_verification_state(
    entries: list[dict],
    final_text: str | None = None,
    cwd: str | Path | None = None,
    session_id: str = "",
    *,
    verif_root: Path | None = None,
    git_changed_sink: set[str] | None = None,
    post_verif_changed_sink: set[str] | None = None,
    verified_ref_sink: list[tuple[str, dict[str, str]]] | None = None,
    transcript_path: Path | None = None,
) -> tuple[bool, bool, bool]:
    """Return `(has_unverified_edit, blocks_completion_claim, ran_verified_check)` for the current turn."""
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    turn = entries[start + 1 :]
    failed_ids = _collect_failed_call_ids(turn)
    call_outputs = _collect_call_outputs(turn)
    drift_ok_ids = _collect_drift_report_ids(call_outputs)
    base_cwd = (_safe_resolve(Path(str(cwd))) or Path(str(cwd))) if cwd else None
    base_repo = _find_repo_root(base_cwd) if base_cwd is not None else None
    step, last_edit, last_run, transcript_text = 0, -1.0, -1.0, ""
    edited_file_steps: dict[str, float] = {}
    opaque_edit_step = -1.0
    last_non_revert_shell_step = -1.0
    saw_pure_revert = False
    committed_paths_cache: dict[str, set[str] | None] = {}
    eff_root = verif_root or base_repo
    srec_v: dict | None = None
    resumed_stop_snap: tuple[str, dict[str, str]] | None = None
    exec_snaps: list[dict] = []
    snaps_trimmed = False
    snaps_compacted = False
    raw_cur_tfp = _latest_user_turn_fingerprint(entries, raw_path=transcript_path)
    cur_tfp = hashlib.sha256(raw_cur_tfp.encode("utf-8")).hexdigest()[:12] if raw_cur_tfp else ""
    has_wakeup_cont = _turn_has_wakeup_continuation(turn)
    if eff_root is not None and session_id and _find_git_worktree_root(eff_root) is not None:
        cand_srec = _read_guard_session_receipt(eff_root, session_id)
        if isinstance(cand_srec, dict) and cand_srec.get("stop_completed") is not True and "turn_start_head" in cand_srec:
            srec_tfp = str(cand_srec.get("turn_transcript_fp") or "")
            if not (cur_tfp and srec_tfp and cur_tfp != srec_tfp):
                srec_v = cand_srec
                raw_snaps = cand_srec.get("turn_exec_snaps")
                if isinstance(raw_snaps, list):
                    exec_snaps = [s for s in raw_snaps if isinstance(s, dict)]
                snaps_trimmed = bool(cand_srec.get("turn_exec_snaps_trimmed"))
                snaps_compacted = bool(cand_srec.get("turn_exec_snaps_compacted"))
        elif (
            isinstance(cand_srec, dict)
            and cand_srec.get("stop_completed") is True
            and has_wakeup_cont
            and cur_tfp
            and cur_tfp == str(cand_srec.get("turn_wakeup_ref_turn_fp") or cand_srec.get("last_stop_turn_fp") or "")
            and (cand_srec.get("turn_wakeup_ref_head") or cand_srec.get("last_stop_head"))
        ):
            srec_v = cand_srec
            if cand_srec.get("turn_wakeup_ref_head") and cur_tfp == str(cand_srec.get("turn_wakeup_ref_turn_fp") or ""):
                ls_head = str(cand_srec.get("turn_wakeup_ref_head") or "")
                ls_wt = cand_srec.get("turn_wakeup_ref_wt_oids") if isinstance(cand_srec.get("turn_wakeup_ref_wt_oids"), dict) else {}
            else:
                ls_head = str(cand_srec.get("last_stop_head") or "")
                ls_wt = cand_srec.get("last_stop_dirty_hashes") if isinstance(cand_srec.get("last_stop_dirty_hashes"), dict) else {}
            resumed_stop_snap = (ls_head, ls_wt)
    # Recorded non-readonly exec & non-exec verifier events for unified `tid` + backward suffix `sig` alignment
    exec_events: list[dict[str, object]] = []

    def _turn_committed_paths(t_repo: Path) -> set[str] | None:
        key = str(t_repo)
        if key in committed_paths_cache:
            return committed_paths_cache[key]
        turn_head = ""
        if session_id:
            srec_h = _read_guard_session_receipt(t_repo, session_id)
            if isinstance(srec_h, dict):
                turn_head = str(srec_h.get("turn_start_head") or srec_h.get("last_turn_head") or srec_h.get("baseline_head") or "")
        cur_head = read_git_head_fast(t_repo)
        res = _git_paths_changed_between(t_repo, turn_head, cur_head) if (turn_head and cur_head) else None
        committed_paths_cache[key] = res
        return res

    def _ctx_strs(parsed_obj: object) -> tuple[str, str]:
        t_cwd = _tool_cwd(parsed_obj, base_cwd) or base_cwd
        t_repo = _find_repo_root(t_cwd) if t_cwd is not None else base_repo
        return (str(t_cwd) if t_cwd is not None else ""), (str(t_repo) if t_repo is not None else "")

    def _norm_turn_path(raw_p: str, t_cwd: Path | None, t_repo: Path | None) -> str:
        p = Path(_expand_tilde(raw_p.strip()))
        if not p.is_absolute() and t_cwd is not None:
            p = t_cwd / p
        rp = _safe_resolve(p) or p
        if t_repo is not None:
            rr = _safe_resolve(t_repo) or t_repo
            try:
                return rp.relative_to(rr).as_posix()
            except ValueError:
                pass
        return str(rp)

    def _recompute_last_edit() -> None:
        nonlocal last_edit
        last_edit = max([opaque_edit_step, *edited_file_steps.values()], default=-1.0)

    def _pure_head_revert_paths(cmd: str, t_cwd: Path | None, t_repo: Path | None) -> tuple[set[str], bool] | None:
        trace_r, _ = _analyze_cmd_trace(cmd, cwd=t_cwd, repo_root=t_repo)
        reverted: set[str] = set()
        has_commit = False
        for ent in trace_r:
            toks_r = [str(t) for t in (ent.get("tokens") or [])]
            if not toks_r:
                if _entry_writes(ent):
                    return None
                continue
            r_paths, g_cwd = _extract_git_head_revert_paths_from_tokens(toks_r, ent.get("cwd") if isinstance(ent.get("cwd"), Path) else t_cwd)
            if r_paths:
                eff_rc = g_cwd or t_cwd
                for rp_raw in r_paths:
                    for bp in _expand_simple_braces(rp_raw):
                        norm_p, norm_cwd = _normalize_git_pathspec(bp, eff_rc, t_repo)
                        eff_p_c = norm_cwd or eff_rc
                        if _has_glob_meta(norm_p):
                            gms = _expand_shell_glob(norm_p, eff_p_c)
                            if gms:
                                for gm in gms:
                                    reverted.add(_norm_turn_path(gm, eff_p_c, t_repo))
                                continue
                        reverted.add(_norm_turn_path(norm_p, eff_p_c, t_repo))
                continue
            if Path(toks_r[0]).name == "git":
                sub_g = _git_subcommand_with_cwd(toks_r, None)
                if sub_g and sub_g[0] in ("commit", "merge", "rebase", "cherry-pick", "am"):
                    has_commit = True
                    continue
            if _entry_writes(ent) or _is_verification_segment(str(ent.get("seg") or ""), ent.get("writes"), tokens=toks_r):
                return None
        return (reverted, has_commit) if reverted else None

    def record(name: str, args: object, call_id: str | None = None, *, inside_exec: bool = False) -> None:
        nonlocal step, last_edit, last_run, opaque_edit_step, last_non_revert_shell_step, saw_pure_revert
        if name == "exec" and not inside_exec:
            sub_calls = _extract_codex_exec_calls(args)
            hook_denied_ex = bool(call_id and call_id in call_outputs and HOOK_DENY_OUTPUT_RE.search(call_outputs[call_id]))
            ex_cmds: list[str] = []
            for sn, sa in sub_calls:
                if sn in RUN_TOOLS:
                    sc = _command_of(_parse_args(sa))
                    if sc and not _is_strictly_readonly_shell_cmd(sc):
                        ex_cmds.append(sc)
            ex_ev: dict[str, object] | None = None
            if ex_cmds and not hook_denied_ex:
                ex_ev = {"tid": str(call_id or ""), "sig": _exec_cmd_sig(ex_cmds), "is_verif": False, "verif_kind": "weak"}
                exec_events.append(ex_ev)
            prev_last_run = last_run
            prev_last_edit = last_edit
            last_sub_kind = "weak"
            saw_pre_non_ro = False
            for sn, sa in sub_calls:
                step += 1
                before_r = last_run
                before_e = last_edit
                record(sn, sa, call_id, inside_exec=True)
                if last_run > before_r:
                    if sn in RUN_TOOLS:
                        sp_p = _parse_args(sa)
                        sc_s, sr_s = _ctx_strs(sp_p)
                        sc_cmd = _command_of(sp_p) or ""
                        k_sub = _cmd_verifier_kind(sc_cmd, Path(sc_s) if sc_s else None, Path(sr_s) if sr_s else None)
                        last_sub_kind = "chained_strong" if (k_sub == "pure_strong" and (saw_pre_non_ro or last_edit > prev_last_edit)) else k_sub
                    else:
                        last_sub_kind = "chained_strong" if (saw_pre_non_ro or last_edit > prev_last_edit) else "pure_strong"
                elif last_edit > before_e:
                    saw_pre_non_ro = True
                    last_sub_kind = "weak"
                elif sn in RUN_TOOLS:
                    sc_cmd = _command_of(_parse_args(sa)) or ""
                    if sc_cmd and not _is_strictly_readonly_shell_cmd(sc_cmd):
                        saw_pre_non_ro = True
                        last_sub_kind = "weak"
            if ex_ev is not None and last_run > prev_last_run and last_run >= last_edit:
                ex_ev["is_verif"] = True
                ex_ev["verif_kind"] = last_sub_kind
                ex_ev["step"] = float(last_run)
            return
        failed = bool(call_id and call_id in failed_ids)
        hook_denied = bool(call_id and call_id in call_outputs and HOOK_DENY_OUTPUT_RE.search(call_outputs[call_id]))
        parsed = _parse_args(args)
        cwd_s, repo_s = _ctx_strs(parsed)
        t_cwd_p = Path(cwd_s) if cwd_s else None
        t_repo_p = Path(repo_s) if repo_s else None
        if _is_mcp_apply_edits(name):
            if isinstance(parsed, dict) and _is_truthy_flag(parsed.get("dryRun")):
                return
            if not failed and not _edits_only_docs(name, parsed):
                ed_ps = [p for p in _extract_edited_paths(name, parsed) if not (p.strip().lower().endswith(DOC_SUFFIXES) or Path(p.strip()).name.lower() == ".openspec.yaml")]
                if ed_ps:
                    for ep in ed_ps:
                        edited_file_steps[_norm_turn_path(ep, t_cwd_p, t_repo_p)] = float(step)
                else:
                    opaque_edit_step = float(step)
                _recompute_last_edit()
            verify_cmd = parsed.get("verify") if isinstance(parsed, dict) else None
            if isinstance(verify_cmd, str) and verify_cmd.strip():
                ev_ae: dict[str, object] | None = None
                if not inside_exec and not hook_denied:
                    ev_ae = {"tid": str(call_id or ""), "sig": "__apply_edits_verif__", "is_verif": False, "verif_kind": "weak"}
                    exec_events.append(ev_ae)
                if not failed:
                    _, runs = _shell_effect(verify_cmd, cwd_s, repo_s)
                    has_out = bool(call_id and call_id in call_outputs)
                    out_s = call_outputs.get(call_id, "") if has_out else ""
                    if (
                        runs
                        and _verification_run_accepted(verify_cmd, out_s, has_out, cwd_s=cwd_s, repo_s=repo_s)
                        and _cmd_verifier_kind(verify_cmd, t_cwd_p, t_repo_p) in ("pure_strong", "chained_strong")
                    ):
                        last_run = step + 0.5
                        if ev_ae is not None:
                            ev_ae["is_verif"] = True
                            ev_ae["verif_kind"] = "pure_strong"
                            ev_ae["step"] = float(last_run)
            return
        if _is_mcp_run_checks(name):
            cmds = parsed.get("commands") if isinstance(parsed, dict) else None
            if isinstance(cmds, str):
                try:
                    cmds = json.loads(cmds)
                except json.JSONDecodeError:
                    cmds = None
            if isinstance(cmds, list) and cmds:
                cstrs: list[str] = []
                ctxs: list[tuple[str, Path | None, Path | None, bool, bool]] = []
                any_writes, any_runs = False, False
                for item in cmds:
                    cstr = item.get("command") if isinstance(item, dict) else (item if isinstance(item, str) else "")
                    ic_s, ir_s = _ctx_strs(item) if isinstance(item, dict) else (cwd_s, repo_s)
                    if cstr:
                        cstrs.append(cstr)
                        w, r = _shell_effect(cstr, ic_s, ir_s)
                        ctxs.append((cstr, Path(ic_s) if ic_s else None, Path(ir_s) if ir_s else None, w, r))
                        any_writes = any_writes or w
                        any_runs = any_runs or r
                non_ro_mc = [c for c in cstrs if not _is_strictly_readonly_shell_cmd(c)]
                ev_mc: dict[str, object] | None = None
                if not inside_exec and not hook_denied and non_ro_mc:
                    ev_mc = {"tid": str(call_id or ""), "sig": _exec_cmd_sig(non_ro_mc), "is_verif": False, "verif_kind": "weak"}
                    exec_events.append(ev_mc)
                if any_writes and not failed:
                    opaque_edit_step = float(step)
                    _recompute_last_edit()
                if any_runs and not failed:
                    last_run = step + 0.5 if any_writes else step
                    def _is_harmless_companion_cmd(c_str: str, c_p: Path | None, r_p: Path | None) -> bool:
                        tr_c, _ = _analyze_cmd_trace(c_str, cwd=c_p, repo_root=r_p)
                        for e_c in tr_c:
                            if e_c.get("is_meta") or not str(e_c.get("seg_clean") or "").strip():
                                continue
                            if _entry_writes(e_c):
                                return False
                            if _is_doc_only_write_entry(e_c):
                                continue
                            sc_c = str(e_c.get("seg_clean") or "").strip()
                            ss_c = str(e_c.get("seg") or "")
                            ec_cwd = e_c.get("cwd") if isinstance(e_c.get("cwd"), Path) else c_p
                            if _archive_segment_kind(sc_c, ec_cwd) or _match_spec_tool_segment(sc_c) is not None:
                                continue
                            toks_c = _unwrap_transparent_runners([str(t) for t in (e_c.get("tokens") or [])])
                            prog_c = Path(toks_c[0]).name if toks_c else ""
                            if prog_c in _PURE_PREFIX_SHELL_BUILTINS or _is_strictly_readonly_shell_cmd(ss_c):
                                continue
                            if not any(x in ss_c for x in ("$(", "`", "<(", ">(")):
                                if prog_c in _POST_VERIF_NON_MUTATING_PROGS:
                                    continue
                                if prog_c == "git":
                                    sub_c = _git_subcommand_with_cwd(toks_c, None)
                                    if sub_c and sub_c[0] in _POST_VERIF_NON_MUTATING_GIT_SUBS and not any(
                                        t == "--output" or t.startswith("--output=") for t in sub_c[1]
                                    ):
                                        continue
                            return False
                        return True
                    verif_kinds = [_cmd_verifier_kind(c, cp, rp) for c, cp, rp, _w, r_ok in ctxs if r_ok]
                    has_opaque_side = any(
                        not r_ok and (w_ok or not _is_harmless_companion_cmd(c, cp, rp))
                        for c, cp, rp, w_ok, r_ok in ctxs
                    )
                    if has_opaque_side or not verif_kinds:
                        mc_kind = "weak"
                    elif all(k == "pure_strong" for k in verif_kinds):
                        mc_kind = "chained_strong" if any_writes else "pure_strong"
                    elif all(k in ("pure_strong", "script_verif") for k in verif_kinds):
                        mc_kind = "script_verif"
                    elif all(k in ("pure_strong", "chained_strong") for k in verif_kinds):
                        mc_kind = "chained_strong"
                    else:
                        mc_kind = "weak"
                    if ev_mc is not None:
                        ev_mc["is_verif"] = True
                        ev_mc["verif_kind"] = mc_kind
                        ev_mc["step"] = float(last_run)
            else:
                ev_mc_empty: dict[str, object] | None = None
                if not inside_exec and not hook_denied:
                    ev_mc_empty = {"tid": str(call_id or ""), "sig": "__browser_verif__", "is_verif": not failed, "verif_kind": "pure_strong", "step": float(step)}
                    exec_events.append(ev_mc_empty)
                if not failed:
                    last_run = step
            return
        if _is_edit_tool(name, parsed):
            if not failed and not _edits_only_docs(name, parsed):
                ed_ps = [p for p in _extract_edited_paths(name, parsed) if not (p.strip().lower().endswith(DOC_SUFFIXES) or Path(p.strip()).name.lower() == ".openspec.yaml")]
                if ed_ps:
                    for ep in ed_ps:
                        edited_file_steps[_norm_turn_path(ep, t_cwd_p, t_repo_p)] = float(step)
                else:
                    opaque_edit_step = float(step)
                _recompute_last_edit()
        elif _is_run_tool(name):
            cmd = _command_of(parsed) if name in RUN_TOOLS else None
            if cmd is None:
                if not inside_exec and not hook_denied:
                    exec_events.append({"tid": str(call_id or ""), "sig": "__browser_verif__", "is_verif": not failed, "verif_kind": "pure_strong", "step": float(step)})
                if not failed:
                    last_run = step
                return
            ev_run: dict[str, object] | None = None
            if not inside_exec and not hook_denied and not _is_strictly_readonly_shell_cmd(cmd):
                ev_run = {"tid": str(call_id or ""), "sig": _exec_cmd_sig([cmd]), "is_verif": False, "verif_kind": "weak"}
                exec_events.append(ev_run)
            writes, runs = _shell_effect(cmd, cwd_s, repo_s)
            is_pure_revert = False
            if writes and (not failed or (bool(call_id and call_id in drift_ok_ids) and not hook_denied)):
                rev_res = _pure_head_revert_paths(cmd, t_cwd_p, t_repo_p) if not failed else None
                if rev_res and t_repo_p is not None:
                    rev_ps, has_inline_commit = rev_res
                    is_pure_revert = not has_inline_commit
                    cur_d = _git_dirty_files(t_repo_p)
                    def _rev_covers(path_s: str) -> bool:
                        return any(path_s == rp or rp == "." or path_s.startswith(rp.rstrip("/") + "/") for rp in rev_ps)
                    # Pure Git ground-truth commit check: never clear files committed this turn (works for unrelated commits & wrapped commits!)
                    if isinstance(cur_d, set) and not any(_rev_covers(d) for d in cur_d):
                        committed_ps = _turn_committed_paths(t_repo_p)
                        if committed_ps is not None:
                            all_uncommitted = not any(_rev_covers(cp) for cp in committed_ps)
                        else:
                            head_ps = _git_head_changed_paths(t_repo_p) if (has_inline_commit or last_non_revert_shell_step >= 0) else set()
                            all_uncommitted = not any(
                                _rev_covers(hp)
                                and hp in edited_file_steps
                                and (has_inline_commit or last_non_revert_shell_step > edited_file_steps[hp])
                                for hp in head_ps
                            )
                        if all_uncommitted:
                            saw_pure_revert = True
                            for ep in [k for k in edited_file_steps if _rev_covers(k)]:
                                edited_file_steps.pop(ep, None)
                            _recompute_last_edit()
                            writes = False
                if writes:
                    sh_pairs = _filter_container_dir_updates(
                        [(m, t) for m, t in extract_shell_write_targets(cmd, cwd=t_cwd_p, repo_root=t_repo_p) if m != "archive"],
                        t_cwd_p,
                    )
                    sh_tgts = [t for _, t in sh_pairs]
                    rr_ev = (_safe_resolve(t_repo_p) or t_repo_p) if t_repo_p is not None else None

                    def _is_external_scratch_tgt(raw_t: str) -> bool:
                        s_t = raw_t.strip()
                        if s_t == "<inline-script-write>" or not _hc.SCRATCH_TARGET_RE.match(s_t):
                            return False
                        if rr_ev is None:
                            return True
                        tp_s = _safe_resolve(Path(_expand_tilde(s_t)))
                        if tp_s is None:
                            return True
                        try:
                            tp_s.relative_to(rr_ev)
                            return False
                        except ValueError:
                            pass
                        t_gdir = _read_git_common_dir_fast(tp_s)
                        if t_gdir is not None and t_gdir == _read_git_common_dir_fast(rr_ev):
                            return False
                        return True

                    if sh_tgts and all(
                        t != "<inline-script-write>"
                        and (
                            t.strip().lower().endswith(DOC_SUFFIXES)
                            or Path(t.strip()).name.lower() == ".openspec.yaml"
                            or _is_external_scratch_tgt(t)
                        )
                        for t in sh_tgts
                    ):
                        writes = False
                if writes:
                    opaque_edit_step = float(step)
                    _recompute_last_edit()
            if not failed and not is_pure_revert:
                last_non_revert_shell_step = float(step)
            if runs and not failed:
                has_out = bool(call_id and call_id in call_outputs)
                out_s = call_outputs.get(call_id, "") if has_out else ""
                if not _verification_run_accepted(cmd, out_s, has_out, cwd_s=cwd_s, repo_s=repo_s):
                    return
                last_run = step + 0.5 if writes else step
                if ev_run is not None:
                    ev_run["is_verif"] = True
                    vk_r = _cmd_verifier_kind(cmd, t_cwd_p, t_repo_p)
                    ev_run["verif_kind"] = vk_r
                    ev_run["step"] = float(last_run)
                    if vk_r == "script_verif" and writes:
                        pre_sw = _pre_script_concrete_writes(cmd, t_cwd_p, t_repo_p)
                        if pre_sw:
                            ev_run["pre_script_writes"] = pre_sw

    for kind, a, b, cid in _iter_turn_events(turn):
        step += 1
        if kind == "tool":
            record(str(a), b, cid)
        else:
            transcript_text = str(a)

    text = final_text if final_text is not None else transcript_text
    unverified = last_edit >= 0 and last_run < last_edit
    if unverified and saw_pure_revert and last_run < 0 and eff_root is not None and isinstance(srec_v, dict):
        ts_head = str(srec_v.get("turn_start_head") or "")
        ts_wt = srec_v.get("turn_start_wt_oids") if isinstance(srec_v.get("turn_start_wt_oids"), dict) else {}
        if read_git_head_fast(eff_root) == ts_head and not _git_code_changed_since(eff_root, srec_v, ts_head, ts_wt):
            unverified = False
    def _check_wakeup_changed(wref_h: str, wref_wt: dict[str, str]) -> set[str]:
        assert eff_root is not None and isinstance(srec_v, dict)
        ch_w = _git_code_changed_since(
            eff_root, srec_v, wref_h, wref_wt,
            for_passing_verif=bool(srec_v.get("turn_wakeup_ref_clean") is True),
        )
        if cur_tfp and cur_tfp == str(srec_v.get("turn_wakeup_dirty_fp") or ""):
            if srec_v.get("turn_wakeup_ref_clean") is not True:
                ls_h_d = str(srec_v.get("last_stop_head") or "")
                ls_w_d = srec_v.get("last_stop_dirty_hashes") if isinstance(srec_v.get("last_stop_dirty_hashes"), dict) else {}
                if ls_h_d and (ls_h_d != wref_h or ls_w_d != wref_wt):
                    ch_w |= _git_code_changed_since(eff_root, srec_v, ls_h_d, ls_w_d)
            if _srec_has_pending_unverified_on_disk(eff_root, srec_v):
                unver_map = srec_v.get("unverified_prod_hashes")
                if isinstance(unver_map, dict):
                    for rel_u, saved_h in unver_map.items():
                        if not (isinstance(rel_u, str) and isinstance(saved_h, str) and saved_h):
                            continue
                        if rel_u == "__TURN_EDITED__":
                            if not saved_h.startswith("head:") or read_git_head_fast(eff_root) == saved_h[5:]:
                                ch_w.add(rel_u)
                        else:
                            p_u = Path(rel_u) if Path(rel_u).is_absolute() else (eff_root / rel_u)
                            if (_file_sha256(p_u) or "__DELETED__") == saved_h:
                                ch_w.add(rel_u)
        return ch_w

    if not unverified and eff_root is not None and isinstance(srec_v, dict):
        if resumed_stop_snap is not None:
            changed_after = _check_wakeup_changed(resumed_stop_snap[0], resumed_stop_snap[1])
        elif last_run < 0:
            ref_head = str(srec_v.get("turn_start_head") or "")
            ref_wt = srec_v.get("turn_start_wt_oids") if isinstance(srec_v.get("turn_start_wt_oids"), dict) else {}
            changed_after = _git_code_changed_since(eff_root, srec_v, ref_head, ref_wt)
        else:
            ev_to_snap = _align_exec_snapshots(exec_events, exec_snaps)

            # Inline weak scripts lose verifier status on ANY non-noise file/HEAD change; project scripts (`script_verif`) only on code/HEAD change
            revoked_any_weak = False
            revoked_mutated_files: set[str] = set()
            captured_outs_v = {str(x) for x in (srec_v.get("captured_output_files") or []) if isinstance(x, str)}
            for idx_w, ev_w in enumerate(exec_events):
                vk_w = str(ev_w.get("verif_kind") or "weak")
                if not ev_w.get("is_verif") or vk_w not in ("weak", "script_verif"):
                    continue
                sw_idx = ev_to_snap[idx_w]
                if sw_idx is None:
                    continue
                bsn = exec_snaps[sw_idx]
                b_head = str(bsn.get("head") or "")
                b_wt = bsn.get("wt_oids") if isinstance(bsn.get("wt_oids"), dict) else {}
                mutated = False
                is_strict_inline = vk_w == "weak"
                pre_sw_w: set[str] = ev_w.get("pre_script_writes") if isinstance(ev_w.get("pre_script_writes"), set) else set()
                if sw_idx + 1 < len(exec_snaps):
                    asn = exec_snaps[sw_idx + 1]
                    a_head = str(asn.get("head") or "")
                    a_wt = asn.get("wt_oids") if isinstance(asn.get("wt_oids"), dict) else {}
                    if is_strict_inline:
                        if a_head != b_head:
                            mutated = True
                            revoked_mutated_files.add("HEAD")
                        else:
                            diff_keys = [k for k in (set(b_wt) | set(a_wt)) if b_wt.get(k) != a_wt.get(k)]
                            if diff_keys:
                                _prime_git_ignored_cache(eff_root, diff_keys)
                                bad_k = [k for k in diff_keys if k not in captured_outs_v and not _is_reconcile_noise(k, repo_root=eff_root)]
                                if bad_k:
                                    mutated = True
                                    revoked_mutated_files.update(bad_k)
                    else:
                        head_diff = (_git_paths_changed_between(eff_root, b_head, a_head) or set()) if (b_head and a_head and a_head != b_head) else set()
                        diff_keys = sorted(set(b_wt) | set(a_wt) | head_diff)
                        if diff_keys:
                            _prime_git_ignored_cache(eff_root, diff_keys)
                            cand_sd = [
                                k for k in diff_keys
                                if k not in pre_sw_w
                                and _is_inv_b_candidate(k, eff_root, captured_outs_v)
                                and not _is_lockfile_or_snapshot_path(k)
                            ]
                            if cand_sd:
                                pfx_sd = _git_toplevel_prefix(eff_root)
                                b_need = [k for k in cand_sd if k not in b_wt or _is_inv_b_non_code_path(k)]
                                a_need = [k for k in cand_sd if k not in a_wt or _is_inv_b_non_code_path(k)]
                                b_h_oids = _ls_blob_oids(eff_root, b_head, b_need, pfx_sd) if (b_need and b_head) else {}
                                a_h_oids = _ls_blob_oids(eff_root, a_head, a_need, pfx_sd) if (a_need and a_head) else {}
                                for k in cand_sd:
                                    if _is_inv_b_non_code_path(k) and k not in b_h_oids and k not in a_h_oids:
                                        continue
                                    oid_b = b_wt[k] if k in b_wt else b_h_oids.get(k, "__ABSENT__")
                                    oid_a = a_wt[k] if k in a_wt else a_h_oids.get(k, "__ABSENT__")
                                    if oid_a != oid_b:
                                        mutated = True
                                        revoked_mutated_files.add(k)
                                        break
                else:
                    if is_strict_inline:
                        cur_h_w = read_git_head_fast(eff_root)
                        ch_inl = _git_code_changed_since(eff_root, srec_v, b_head, b_wt, include_all_non_noise=True)
                        if (cur_h_w and b_head and cur_h_w != b_head) or ch_inl:
                            mutated = True
                            revoked_mutated_files.update(ch_inl or {"HEAD"})
                    else:
                        ch_sv = _git_code_changed_since(eff_root, srec_v, b_head, b_wt, allow_unbounded_lock_exempt=True) - pre_sw_w
                        if ch_sv:
                            mutated = True
                            revoked_mutated_files.update(ch_sv)
                if mutated:
                    ev_w["is_verif"] = False
                    revoked_any_weak = True
            if revoked_any_weak:
                eff_last_run = max((float(ev.get("step", -1.0)) for ev in exec_events if ev.get("is_verif")), default=-1.0)
                if last_edit >= 0 and eff_last_run < last_edit:
                    unverified = True
                    last_run = eff_last_run
                    if revoked_mutated_files:
                        if git_changed_sink is not None:
                            git_changed_sink.update(revoked_mutated_files)
                        if post_verif_changed_sink is not None:
                            post_verif_changed_sink.update(revoked_mutated_files)
                elif eff_last_run < 0:
                    last_run = -1.0

            def _resolve_ev_ref_snap(ev_idx: int) -> tuple[dict | None, bool, dict | None, bool]:
                """Return `(snap_dict, fail_closed, after_snap_for_lock, allow_unbounded_lock)` for a verifier event at `ev_idx`."""
                s_idx = ev_to_snap[ev_idx]
                v_kind = str(exec_events[ev_idx].get("verif_kind") or "weak")
                if s_idx is not None:
                    snap_obj = exec_snaps[s_idx]
                    is_chained = v_kind == "chained_strong" or bool(snap_obj.get("chained")) or bool(exec_events[ev_idx].get("pre_script_writes"))
                    idx_ref = (s_idx + 1) if is_chained else s_idx
                    ref_s = exec_snaps[idx_ref] if idx_ref < len(exec_snaps) else None
                    if v_kind in ("pure_strong", "script_verif") and not is_chained:
                        after_s = exec_snaps[s_idx + 1] if (s_idx + 1) < len(exec_snaps) else None
                        allow_unb = after_s is None and ev_idx == len(exec_events) - 1
                    else:
                        after_s, allow_unb = None, False
                    return ref_s, False, after_s, allow_unb
                if snaps_trimmed:
                    return None, True, None, False
                if snaps_compacted:
                    s_prev = max((ev_to_snap[i] for i in range(ev_idx) if ev_to_snap[i] is not None), default=None)
                    s_next = min((ev_to_snap[j] for j in range(ev_idx + 1, len(exec_events)) if ev_to_snap[j] is not None), default=None)
                    if s_prev is not None and s_next is not None and s_prev <= s_next:
                        h0, w0 = exec_snaps[s_prev].get("head"), exec_snaps[s_prev].get("wt_oids")
                        if all(exec_snaps[k].get("head") == h0 and exec_snaps[k].get("wt_oids") == w0 for k in range(s_prev, s_next + 1)):
                            return exec_snaps[s_prev], False, None, False
                    return None, True, None, False
                return None, False, None, False

            last_v_ev = max((i for i, ev in enumerate(exec_events) if ev.get("is_verif")), default=-1)
            changed_after = set()
            if not unverified:
                if last_v_ev < 0:
                    if revoked_any_weak:
                        ref_head = str(srec_v.get("turn_start_head") or "")
                        ref_wt = srec_v.get("turn_start_wt_oids") if isinstance(srec_v.get("turn_start_wt_oids"), dict) else {}
                        changed_after = _git_code_changed_since(eff_root, srec_v, ref_head, ref_wt)
                else:
                    ref_snap, fail_closed, last_after_snap, last_allow_unb = _resolve_ev_ref_snap(last_v_ev)
                    if fail_closed:
                        unverified = True
                    elif ref_snap is not None:
                        passing_snaps: list[tuple[str, dict[str, str], dict | None, bool]] = []
                        for idx_v, ev_v in enumerate(exec_events):
                            if not ev_v.get("is_verif"):
                                continue
                            sn_v, _, a_v, u_v = _resolve_ev_ref_snap(idx_v)
                            if sn_v is not None:
                                passing_snaps.append((
                                    str(sn_v.get("head") or ""),
                                    sn_v.get("wt_oids") if isinstance(sn_v.get("wt_oids"), dict) else {},
                                    a_v,
                                    u_v,
                                ))
                        ref_head = str(ref_snap.get("head") or "")
                        ref_wt = ref_snap.get("wt_oids") if isinstance(ref_snap.get("wt_oids"), dict) else {}
                        if verified_ref_sink is not None and ref_head:
                            verified_ref_sink.append((ref_head, dict(ref_wt)))
                        changed_after = _git_code_changed_since(
                            eff_root, srec_v, ref_head, ref_wt,
                            passing_verif_snaps=passing_snaps,
                            after_verif_snap=last_after_snap,
                            allow_unbounded_lock_exempt=last_allow_unb,
                            for_passing_verif=True,
                        )
                    elif (
                        has_wakeup_cont
                        and cur_tfp
                        and cur_tfp == str(srec_v.get("turn_wakeup_ref_turn_fp") or srec_v.get("last_stop_turn_fp") or "")
                        and (srec_v.get("turn_wakeup_ref_head") or srec_v.get("last_stop_head"))
                    ):
                        if srec_v.get("turn_wakeup_ref_head") and cur_tfp == str(srec_v.get("turn_wakeup_ref_turn_fp") or ""):
                            ls_h = str(srec_v.get("turn_wakeup_ref_head") or "")
                            ls_w = srec_v.get("turn_wakeup_ref_wt_oids") if isinstance(srec_v.get("turn_wakeup_ref_wt_oids"), dict) else {}
                        else:
                            ls_h = str(srec_v.get("last_stop_head") or "")
                            ls_w = srec_v.get("last_stop_dirty_hashes") if isinstance(srec_v.get("last_stop_dirty_hashes"), dict) else {}
                        changed_after = _check_wakeup_changed(ls_h, ls_w)
        if changed_after:
            unverified = True
            if git_changed_sink is not None:
                git_changed_sink.update(changed_after)
            if (
                last_run >= 0
                or resumed_stop_snap is not None
                or (last_run < 0 and eff_root is not None and any(ev.get("verif_kind") in ("weak", "script_verif") for ev in exec_events))
            ) and post_verif_changed_sink is not None:
                post_verif_changed_sink.update(changed_after)
    return unverified, unverified and claims_success(text), (False if unverified else last_run >= 0)


def should_block(entries: list[dict], final_text: str | None = None, cwd: str | Path | None = None) -> bool:
    return _eval_verification_state(entries, final_text, cwd=cwd)[1]


# ---- Active Harness receipt, path & spec-tool helpers --------------------------------------

def _session_receipt_key(repo_root: Path, session_id: str) -> str:
    rr = _safe_resolve(repo_root) or repo_root
    return f"sess:{rr}:{session_id}"


def _read_guard_session_receipt(repo_root: Path, session_id: str) -> dict | None:
    if not session_id:
        return None
    gdir = _receipt_dir()
    key = _session_receipt_key(repo_root, session_id)
    if not _receipt_path(gdir, key).is_file():
        return None
    rec = _read_receipt(gdir, key)
    return rec if rec else None


_TURN_RECEIPT_CLEAR_KEYS = (
    "turn_start_head",
    "turn_start_wt_oids",
    "turn_start_reflog_len",
    "turn_transcript_fp",
    "turn_exec_snaps",
    "turn_exec_snaps_trimmed",
    "turn_exec_snaps_compacted",
)


def _clear_turn_receipt_fields(srec: dict) -> None:
    for k in _TURN_RECEIPT_CLEAR_KEYS:
        srec.pop(k, None)


def _record_stop_boundary(
    rec: dict,
    *,
    stop_head: str,
    stop_dirty: dict[str, str],
    eff_tfp: str,
    is_unverified: bool,
    verified_ref: tuple[str, dict[str, str]] | None = None,
) -> bool:
    """Single-source Stop boundary updater separating inter-turn `last_stop_*` from same-turn `turn_wakeup_ref_*`."""
    ch = False
    if rec.get("stop_completed") is not True:
        rec["stop_completed"] = True
        ch = True
    if stop_head:
        if rec.get("last_stop_head") != stop_head:
            rec["last_stop_head"] = stop_head
            ch = True
        if rec.get("last_stop_dirty_hashes") != stop_dirty:
            rec["last_stop_dirty_hashes"] = stop_dirty
            ch = True
        if eff_tfp and rec.get("last_stop_turn_fp") != eff_tfp:
            rec["last_stop_turn_fp"] = eff_tfp
            ch = True
        prev_wfp = str(rec.get("turn_wakeup_ref_turn_fp") or "")
        same_turn_wref = bool(eff_tfp and prev_wfp and eff_tfp == prev_wfp)
        if is_unverified:
            if eff_tfp and rec.get("turn_wakeup_dirty_fp") != eff_tfp:
                rec["turn_wakeup_dirty_fp"] = eff_tfp
                ch = True
            if not same_turn_wref:
                if verified_ref is not None and verified_ref[0]:
                    rec["turn_wakeup_ref_head"] = verified_ref[0]
                    rec["turn_wakeup_ref_wt_oids"] = dict(verified_ref[1])
                    if eff_tfp:
                        rec["turn_wakeup_ref_turn_fp"] = eff_tfp
                    rec["turn_wakeup_ref_clean"] = True
                    ch = True
                else:
                    base_wh = str(rec.get("turn_start_head") or "")
                    base_ww = rec.get("turn_start_wt_oids")
                    if base_wh:
                        rec["turn_wakeup_ref_head"] = base_wh
                        rec["turn_wakeup_ref_wt_oids"] = dict(base_ww) if isinstance(base_ww, dict) else {}
                        if eff_tfp:
                            rec["turn_wakeup_ref_turn_fp"] = eff_tfp
                        rec["turn_wakeup_ref_clean"] = False
                        ch = True
                    else:
                        for k_w in ("turn_wakeup_ref_head", "turn_wakeup_ref_wt_oids", "turn_wakeup_ref_turn_fp", "turn_wakeup_ref_clean"):
                            if k_w in rec:
                                rec.pop(k_w, None)
                                ch = True
        else:
            if rec.get("turn_wakeup_dirty_fp"):
                rec.pop("turn_wakeup_dirty_fp", None)
                ch = True
            if rec.get("turn_wakeup_ref_head") != stop_head:
                rec["turn_wakeup_ref_head"] = stop_head
                ch = True
            if rec.get("turn_wakeup_ref_wt_oids") != stop_dirty:
                rec["turn_wakeup_ref_wt_oids"] = stop_dirty
                ch = True
            if eff_tfp and rec.get("turn_wakeup_ref_turn_fp") != eff_tfp:
                rec["turn_wakeup_ref_turn_fp"] = eff_tfp
                ch = True
            if rec.get("turn_wakeup_ref_clean") is not True:
                rec["turn_wakeup_ref_clean"] = True
                ch = True
    return ch


def _update_guard_session_receipt(repo_root: Path, session_id: str, mutator: Callable[[dict], bool]) -> dict:
    if not session_id:
        return {}
    return _update_receipt(_receipt_dir(), _session_receipt_key(repo_root, session_id), mutator)


def _norm_rel_path(
    raw: str,
    repo_root: Path | None,
    cwd_path: Path | None = None,
    *,
    repo_root_res: Path | None = None,
) -> str:
    s = unicodedata.normalize("NFC", _expand_tilde(raw.strip().strip("'\"")).replace("\\", "/"))
    if not s or s == "<inline-script-write>":
        return ""
    if repo_root is not None:
        if s.startswith("$") and _hc.SCRATCH_TARGET_RE.match(s):
            return ""
        p = Path(s)
        if not p.is_absolute():
            p = (cwd_path if cwd_path is not None else repo_root) / p
        rp = _safe_resolve(p)
        rr = repo_root_res if repo_root_res is not None else _safe_resolve(repo_root)
        if rp is None or rr is None:
            return ""
        try:
            rel = rp.relative_to(rr).as_posix()
        except ValueError:
            return ""
        norm = posixpath.normpath(unicodedata.normalize("NFC", rel))
    else:
        if _hc.SCRATCH_TARGET_RE.match(s):
            return ""
        norm = posixpath.normpath(s)
    while norm.startswith("./"):
        norm = norm[2:]
    return "" if norm in ("", ".") or norm.startswith("..") else norm


def _is_living_spec_path(raw: str, repo_root: Path | None, cwd_path: Path | None = None, *, repo_root_res: Path | None = None) -> bool:
    rel = _norm_rel_path(raw, repo_root, cwd_path, repo_root_res=repo_root_res)
    if not rel or CHANGE_ARCHIVE_PATH_RE.search(rel) or "/changes/" in f"/{rel}":
        return False
    if repo_root is not None:
        return bool(LIVING_SPEC_PATH_RE.match(rel))
    return bool(LIVING_SPEC_REL_FALLBACK_RE.search(rel))


def _is_high_signal_sync_path(rel: str) -> bool:
    if not rel or rel.startswith(("specs/", "openspec/", "changes/", ".harness/")) or _AGENT_CFG_DIR_RE.match(rel):
        return False
    return bool(HIGH_SIGNAL_SYNC_RE.search(rel))


def _is_prod_source_path(rel: str, repo_root: Path | None = None) -> bool:
    return _is_production_source(rel, allow_companion_configs=True, repo_root=repo_root)


def _proposal_has_open_decisions(prop: Path) -> bool:
    return bool(_hc._proposal_unchecked_decisions(prop))


def _has_active_spec_bearing_change(repo_root: Path, agent_created_emergencies: set[str] | None = None) -> bool:
    if _emergency_active(repo_root, agent_created_emergencies) or not _is_managed_repo(repo_root):
        return False
    mod = _load_spec_check()
    for d in _discover_active_change_dirs(repo_root):
        skip_specs = False
        if mod is not None and hasattr(mod, "parse_change_meta"):
            try:
                skip_specs = mod.parse_change_meta(d).get("skip_specs") is True
            except Exception:
                skip_specs = False
        elif (d / ".openspec.yaml").is_file():
            try:
                skip_specs = _parse_yaml_simple_exact((d / ".openspec.yaml").read_text(encoding="utf-8", errors="replace")).get("skip_specs") is True
            except OSError:
                skip_specs = False
        if skip_specs:
            continue
        prop = d / "proposal.md"
        if prop.is_file():
            try:
                ptxt = prop.read_text(encoding="utf-8", errors="replace").lower()
            except OSError:
                ptxt = ""
            if "no spec delta: observable behaviour unchanged" in ptxt or "no spec delta: observable behavior unchanged" in ptxt:
                continue
        return True
    return False


def _has_open_active_decisions(
    repo_root: Path,
    agent_created_emergencies: set[str] | None = None,
    edited_code_paths: set[str] | None = None,
    same_turn_created_proposals: set[str] | None = None,
) -> bool:
    if _emergency_active(repo_root, agent_created_emergencies) or not _is_managed_repo(repo_root):
        return False
    open_changes: list[Path] = []
    pre_open_changes: list[Path] = []
    approved_changes: list[Path] = []
    same_turn_set = same_turn_created_proposals or set()
    rr = _safe_resolve(repo_root)
    for d in _discover_active_change_dirs(repo_root):
        prop = d / "proposal.md"
        if prop.is_file():
            if _proposal_has_open_decisions(prop):
                open_changes.append(d)
                rd = _safe_resolve(d)
                try:
                    d_rel = rd.relative_to(rr).as_posix() if (rd is not None and rr is not None) else d.name
                except ValueError:
                    d_rel = d.name
                if d.name not in same_turn_set and d_rel not in same_turn_set:
                    pre_open_changes.append(d)
            else:
                approved_changes.append(d)
    if not open_changes:
        return False
    if edited_code_paths:
        norm_edited: set[str] = set()
        for raw_p in edited_code_paths:
            p = Path(raw_p)
            rel = ""
            if p.is_absolute():
                rp = _safe_resolve(p)
                if rp is not None and rr is not None:
                    try:
                        rel = rp.relative_to(rr).as_posix()
                    except ValueError:
                        rel = _strip_dot_slash(raw_p.replace("\\", "/"))
            else:
                rel = _strip_dot_slash(raw_p.replace("\\", "/"))
            if rel:
                norm_edited.add(rel)
        if norm_edited:
            open_declared = set().union(*(_change_declared_files(c) for c in pre_open_changes)) if pre_open_changes else set()
            if not any(_file_plan_matches(p, open_declared) for p in norm_edited):
                for ch in approved_changes:
                    declared = _change_declared_files(ch)
                    if declared and all(_file_plan_matches(p, declared) for p in norm_edited):
                        return False
    return True


_SPEC_PATH_VALUE_FLAGS = frozenset({"--specs", "--root", "--repo-root"})
_SPEC_NON_PATH_VALUE_FLAGS = frozenset({"--dir", "--retire", "--git-base"})


def _parse_spec_tool_segment(seg: str) -> tuple[str, list[str], list[str], list[str]] | None:
    """Return `(kind, pos_paths, specs_paths, opt_paths)` for `spec_check.py` / `check_indexes.py`."""
    if "spec_check.py" not in seg and "check_indexes.py" not in seg:
        return None
    unq = _strip_quoted(seg)
    seg_no_redir = seg
    for rm in reversed(list(ALL_REDIR_STRIP_RE.finditer(seg))):
        if rm.start() < len(unq) and unq[rm.start()] == " ":
            continue
        seg_no_redir = seg_no_redir[: rm.start()] + " " + seg_no_redir[rm.end() :]
    toks = _unwrap_transparent_runners(_strip_shell_wrappers_and_keywords(_shlex_tokens(seg_no_redir)))
    if not toks:
        return None
    prog = Path(toks[0]).name
    script_idx = -1
    if prog in ("spec_check.py", "check_indexes.py"):
        script_idx = 0
    elif re.match(r"^python(?:\d+(?:\.\d+)*)?$", prog):
        idx = 1
        while idx < len(toks):
            t = toks[idx]
            if t in ("-c", "-m", "-"):
                return None
            if t in ("-W", "-X"):
                idx += 2
                continue
            if t.startswith("-"):
                idx += 1
                continue
            if Path(t).name in ("spec_check.py", "check_indexes.py"):
                script_idx = idx
            break
    if script_idx < 0:
        return None
    script_name = Path(toks[script_idx]).name
    rest = toks[script_idx + 1 :]
    if any(a in ("-h", "--help") for a in rest):
        return None
    subcmd = ""
    pos_paths: list[str] = []
    specs_paths: list[str] = []
    opt_paths: list[str] = []
    collections: list[str] = []
    i = 0
    while i < len(rest):
        t = rest[i]
        if script_name == "check_indexes.py" and t == "--collection":
            if i + 1 < len(rest):
                collections.append(rest[i + 1])
                i += 2
                continue
            i += 1
            continue
        if script_name == "check_indexes.py" and t.startswith("--collection="):
            collections.append(t.split("=", 1)[1])
            i += 1
            continue
        if t in _SPEC_PATH_VALUE_FLAGS:
            if i + 1 < len(rest):
                (specs_paths if t == "--specs" else opt_paths).append(rest[i + 1])
                i += 2
                continue
            i += 1
            continue
        if t.startswith(("--specs=", "--root=", "--repo-root=")):
            fk, fv = t.split("=", 1)
            (specs_paths if fk == "--specs" else opt_paths).append(fv)
            i += 1
            continue
        if t in _SPEC_NON_PATH_VALUE_FLAGS:
            i += 2
            continue
        if t.startswith(("--dir=", "--retire=", "--git-base=")) or t.startswith("-"):
            i += 1
            continue
        if script_name == "spec_check.py" and not subcmd:
            subcmd = t
        else:
            pos_paths.append(t)
        i += 1
    if script_name == "check_indexes.py":
        if collections and not any(c.strip().strip("/") in ("specs", "openspec/specs") for c in collections):
            return None
        return "check_indexes", pos_paths, specs_paths, opt_paths
    if subcmd in ("validate", "drift", "audit", "status", "overlap", "init"):
        return subcmd, pos_paths, specs_paths, opt_paths
    if subcmd == "merge" and "--write" in rest:
        return "merge_write", pos_paths, specs_paths, opt_paths
    return None


def _match_spec_tool_segment(seg: str) -> str | None:
    parsed = _parse_spec_tool_segment(seg)
    return parsed[0] if parsed is not None else None


def _spec_output_satisfies(kind: str, out_txt: str | None, masked_exit: bool) -> bool:
    if kind == "merge_write":
        return True
    if out_txt is None:
        return not masked_exit
    if "Traceback (most recent call last)" in out_txt:
        return False
    if kind == "drift":
        return _is_valid_drift_report_text(out_txt)
    if kind in ("validate", "audit"):
        if re.search(r"(?m)^FAILED:\s*\d+\s+error", out_txt):
            return False
        if masked_exit or out_txt.strip():
            return bool(re.search(r"(?m)^OK\b", out_txt))
        return True
    if kind == "check_indexes":
        if re.search(r"(?im)^(?:FAILED\b|error:|.*index\.md\b.*out of sync|.*out of sync\b.*--sync)", out_txt):
            return False
        if masked_exit and not re.search(r"(?im)\b(?:ok|in sync|synced|up to date)\b", out_txt):
            return False
        return True
    return True


def _extract_git_head_revert_paths_from_seg(seg: str, cur_cwd: Path | None) -> list[str]:
    if "git" not in seg:
        return []
    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg))
    raw_paths, g_cwd = _extract_git_head_revert_paths_from_tokens(toks, cur_cwd)
    eff_rc = g_cwd or cur_cwd
    out: list[str] = []
    for p_raw in raw_paths:
        for bp in _expand_simple_braces(p_raw):
            norm_p, norm_cwd = _normalize_git_pathspec(bp, eff_rc, _find_managed_root(eff_rc) if eff_rc else None)
            base_c = norm_cwd or eff_rc
            if _has_glob_meta(norm_p):
                gms = _expand_shell_glob(norm_p, base_c)
                if gms:
                    for gm in gms:
                        p_obj = Path(_expand_tilde(gm))
                        out.append(str(base_c / p_obj) if (base_c is not None and not p_obj.is_absolute()) else gm)
                    continue
            p_obj = Path(_expand_tilde(norm_p))
            out.append(str(base_c / p_obj) if (base_c is not None and not p_obj.is_absolute()) else norm_p)
    return out


def _has_spec_index(repo_root: Path | None) -> bool:
    if repo_root is None:
        return False
    return (repo_root / "specs" / "index.md").is_file() or (repo_root / "openspec" / "specs" / "index.md").is_file()


def _is_reconcile_noise(rel: str, repo_root: Path | None = None) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_ephemeral_artifact"):
        try:
            if mod.is_ephemeral_artifact(rel, repo_root=repo_root):
                return True
        except TypeError:
            if mod.is_ephemeral_artifact(rel):
                return True
    parts = [p for p in rel.split("/") if p]
    if any(p in EPHEMERAL_CLEANUP_DIRS or p.endswith(".egg-info") for p in parts):
        return True
    if EPHEMERAL_ARTIFACT_BASENAME_RE.match(posixpath.basename(rel)):
        return True
    if _is_untracked_runtime_artifact(rel, repo_root=repo_root):
        return True
    return rel.lower().endswith((".pyc", ".pyo"))


# ---- Ground-truth git commit-graph reconciliation (shared helpers in `_harness_git.py`) ----


def _archive_dir_digest(arch_ch: Path) -> str:
    if not arch_ch.is_dir():
        return ""
    h = hashlib.sha256()
    try:
        items = [(p.relative_to(arch_ch).as_posix(), p) for p in arch_ch.rglob("*") if p.is_file()]
        for rel_p, p in sorted(items):
            h.update(rel_p.encode("utf-8", errors="replace"))
            h.update(b"\x00")
            h.update(p.read_bytes())
            h.update(b"\x00")
        return h.hexdigest()
    except OSError:
        return ""


def _verified_archived_change_info(
    repo_root: Path,
    baseline_head: str,
    baseline_dirty: set[str],
    arch_ch: Path,
    mod: object | None,
    *,
    from_turn_mv: bool,
    reconciled_archives: dict[str, str] | None = None,
    same_turn_created_proposals: set[str] | None = None,
    guard_archived_proposals: set[str] | None = None,
    baseline_changes_tree: set[str] | None = None,
    baseline_archive_dirs: set[str] | None = None,
) -> tuple[bool, set[str], bool, dict[str, str]]:
    rr = _safe_resolve(repo_root)
    ra = _safe_resolve(arch_ch) if arch_ch.exists() else arch_ch
    if rr is None or ra is None:
        return False, set(), False, {}
    try:
        arch_rel = ra.relative_to(rr).as_posix() if arch_ch.exists() else arch_ch.relative_to(repo_root).as_posix()
    except ValueError:
        return False, set(), False, {}
    m_ar = re.match(r"^((?:openspec/|specs/)?changes)/archive/([^/]+)$", arch_rel, re.I)
    if not m_ar or not arch_ch.is_dir():
        return False, set(), False, {}
    ch_root, arch_name = m_ar.group(1), m_ar.group(2)
    # Fast path: previously reconciled archive verified by directory digest (0 git calls).
    # Return declared FP + archive receipt metadata so Turn 2 after an `include_prod=False` Turn 1 can reconcile untouched archive-time blobs,
    # while steady-state turns (where `reconciled_prod` is populated) still perform 0 git calls and post-archive edits still hard-block!
    if reconciled_archives and arch_rel in reconciled_archives:
        cur_dig = _archive_dir_digest(arch_ch)
        if cur_dig and cur_dig == reconciled_archives.get(arch_rel):
            decl_r = _change_declared_files(arch_ch)
            bf_r = False
            if not decl_r and mod is not None and hasattr(mod, "file_plan_status"):
                try:
                    bf_r = mod.file_plan_status(arch_ch, repo_root=repo_root) == "disabled_legacy"
                except Exception:
                    bf_r = False
            mv_fhs_r: dict[str, str] = {}
            prop_r = arch_ch / "proposal.md"
            p_sha_r = _file_sha256(prop_r) if prop_r.is_file() else ""
            if p_sha_r and mod is not None and hasattr(mod, "get_archive_receipt"):
                stripped_r = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", arch_name)
                for slug_r in ([stripped_r] + ([arch_name] if arch_name != stripped_r else [])):
                    try:
                        arec_r = mod.get_archive_receipt(repo_root / f"{ch_root}/{slug_r}", p_sha_r)
                    except Exception:
                        arec_r = None
                    if isinstance(arec_r, dict):
                        fhs_r = arec_r.get("file_hashes")
                        if isinstance(fhs_r, dict):
                            mv_fhs_r = {str(k): str(v) for k, v in fhs_r.items() if isinstance(k, str) and isinstance(v, str)}
                        h_sha_r = str(arec_r.get("head_sha") or "")
                        if h_sha_r:
                            mv_fhs_r["__HEAD_SHA__"] = h_sha_r
                        break
            return True, decl_r, bf_r, mv_fhs_r
        return False, set(), False, {}
    if baseline_head:
        in_base_arch = (
            (arch_rel in baseline_archive_dirs)
            if baseline_archive_dirs is not None
            else bool(_git_ls_tree_ref(repo_root, baseline_head, arch_rel))
        )
        if in_base_arch:
            return False, set(), False, {}
    prop = arch_ch / "proposal.md"
    if not prop.is_file() or _proposal_has_open_decisions(prop):
        return False, set(), False, {}
    if _check_archived_change_completeness([arch_ch], repo_root):
        return False, set(), False, {}

    stripped_slug = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", arch_name)
    cand_slugs = [stripped_slug] + ([arch_name] if arch_name != stripped_slug else [])

    if baseline_head:
        for slug in cand_slugs:
            orig_rel = f"{ch_root}/{slug}"
            if (repo_root / orig_rel).exists():
                continue
            prop_rel = f"{orig_rel}/proposal.md"
            if baseline_changes_tree is not None and prop_rel not in baseline_changes_tree:
                continue
            if _git_show_ref(repo_root, baseline_head, prop_rel) is None:
                continue
            with tempfile.TemporaryDirectory() as td:
                tmp_ch = Path(td) / slug
                tmp_ch.mkdir(parents=True)
                for fn in ("proposal.md", "design.md", "tasks.md", ".openspec.yaml"):
                    txt = _git_show_ref(repo_root, baseline_head, f"{orig_rel}/{fn}")
                    if txt is not None:
                        (tmp_ch / fn).write_text(txt, encoding="utf-8")
                for t_rel in _git_ls_tree_ref(repo_root, baseline_head, f"{orig_rel}/ai-hero/tickets"):
                    if t_rel.endswith(".md"):
                        txt = _git_show_ref(repo_root, baseline_head, t_rel)
                        if txt is not None:
                            dst_t = tmp_ch / "ai-hero" / "tickets" / Path(t_rel).name
                            dst_t.parent.mkdir(parents=True, exist_ok=True)
                            dst_t.write_text(txt, encoding="utf-8")
                declared = _change_declared_files(tmp_ch)
            if declared:
                return True, declared, False, {}
            meta_txt = _git_show_ref(repo_root, baseline_head, f"{orig_rel}/.openspec.yaml") or ""
            meta = _parse_yaml_simple_exact(meta_txt)
            if meta.get("legacy_unscoped") is True:
                return True, set(), True, {}
            max_lim = 24
            try:
                if meta.get("max_deltas") is not None:
                    max_lim = max(1, int(str(meta["max_deltas"])))
            except ValueError:
                pass
            spec_files = [p for p in _git_ls_tree_ref(repo_root, baseline_head, f"{orig_rel}/specs") if p.endswith("/spec.md")]
            base_reqs = sum(
                len(re.findall(r"(?m)^\s*###\s+Requirement\s*:", _strip_markdown_fences(_git_show_ref(repo_root, baseline_head, sf) or "")))
                for sf in spec_files
            )
            return True, set(), (base_reqs > max_lim or len(spec_files) > 4), {}

    for slug in cand_slugs:
        orig_rel = f"{ch_root}/{slug}"
        if (repo_root / orig_rel).exists():
            continue
        if (f"{orig_rel}/proposal.md" in baseline_dirty) or (from_turn_mv and not baseline_head):
            declared = _change_declared_files(arch_ch)
            if declared:
                return True, declared, False, {}
            fp_mode = mod.file_plan_status(arch_ch, repo_root=repo_root) if (mod and hasattr(mod, "file_plan_status")) else "degraded_single_file"
            return True, set(), fp_mode == "disabled_legacy", {}

    same_turn_set = same_turn_created_proposals or set()
    guard_arch = guard_archived_proposals or set()
    arch_prop_sha = _file_sha256(prop)
    for slug in cand_slugs:
        orig_rel = f"{ch_root}/{slug}"
        if (repo_root / orig_rel).exists() or orig_rel in same_turn_set or slug in same_turn_set:
            continue
        has_delta = (arch_ch / "specs").is_dir() and any((arch_ch / "specs").rglob("spec.md"))
        mv_file_hashes: dict[str, str] = {}
        prior_active = from_turn_mv
        if not prior_active and arch_prop_sha and mod is not None and hasattr(mod, "get_archive_receipt"):
            try:
                arec = mod.get_archive_receipt(repo_root / orig_rel, arch_prop_sha)
            except Exception:
                arec = None
            if isinstance(arec, dict):
                prior_active = True
                fhs = arec.get("file_hashes")
                if isinstance(fhs, dict):
                    mv_file_hashes = {str(k): str(v) for k, v in fhs.items() if isinstance(k, str) and isinstance(v, str)}
                h_sha = str(arec.get("head_sha") or "")
                if h_sha:
                    mv_file_hashes["__HEAD_SHA__"] = h_sha
        if not prior_active and arch_prop_sha and guard_arch:
            prior_active = (f"{orig_rel}:{arch_prop_sha}" in guard_arch) or (f"{slug}:{arch_prop_sha}" in guard_arch)
        if not prior_active and has_delta and mod is not None and hasattr(mod, "has_merge_receipt_for_change"):
            try:
                prior_active = bool(mod.has_merge_receipt_for_change(repo_root / orig_rel, proposal_sha256=arch_prop_sha))
            except Exception:
                prior_active = False
        if not prior_active and baseline_head:
            prior_active = _git_path_existed_in_range(repo_root, baseline_head, f"{orig_rel}/proposal.md")
        if not prior_active:
            continue
        meta_p = arch_ch / ".openspec.yaml"
        meta = _parse_yaml_simple_exact(meta_p.read_text(encoding="utf-8", errors="replace")) if meta_p.is_file() else {}
        tasks_p = arch_ch / "tasks.md"
        has_done_task = False
        if tasks_p.is_file():
            try:
                t_body = _strip_markdown_fences(tasks_p.read_text(encoding="utf-8", errors="replace"))
                has_done_task = any(re.match(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[xX]\]", ln) for ln in t_body.splitlines())
            except OSError:
                has_done_task = False
        if has_delta or (meta.get("skip_specs") is True and has_done_task):
            return True, _change_declared_files(arch_ch), False, mv_file_hashes
    return False, set(), False, {}


def _archived_meta_matches(repo_root: Path, rel: str, before: dict[str, object]) -> bool:
    m = re.match(r"^((?:openspec/|specs/)?changes)/(?!archive(?:/|$))([^/]+)/\.openspec\.yaml$", rel, re.I)
    if not m:
        return False
    arch_root = repo_root / m.group(1) / "archive"
    slug = m.group(2)
    if not arch_root.is_dir():
        return False
    try:
        for cand_dir in sorted(arch_root.iterdir()):
            if not cand_dir.is_dir() or (cand_dir.name != slug and not cand_dir.name.endswith(f"-{slug}")):
                continue
            arch_meta = cand_dir / ".openspec.yaml"
            if not arch_meta.is_file():
                continue
            after = _parse_yaml_simple_exact(arch_meta.read_text(encoding="utf-8", errors="replace"))
            if (
                after.get("legacy_unscoped") == before.get("legacy_unscoped")
                and after.get("max_deltas") == before.get("max_deltas")
                and (before.get("created") in (None, "") or after.get("created") == before.get("created"))
            ):
                return True
    except OSError:
        return False
    return False


def _check_reconciled_meta_and_ratchet(
    repo_root: Path, newly_dirty: set[str], active_changes: list[Path], baseline_head: str, mod: object | None
) -> str | None:
    ref_for_meta = baseline_head or "HEAD"
    for rel in sorted(newly_dirty):
        if not re.search(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))[^/]+/\.openspec\.yaml$", rel, re.I):
            continue
        cur_file = repo_root / rel
        head_txt = _git_show_ref(repo_root, ref_for_meta, rel) or ""
        before = _parse_yaml_simple_exact(head_txt)
        if not cur_file.is_file() and _archived_meta_matches(repo_root, rel, before):
            continue
        cur_txt = cur_file.read_text(encoding="utf-8", errors="replace") if cur_file.is_file() else ""
        after = _parse_yaml_simple_exact(cur_txt)
        seen_pk: set[str] = set()
        for raw_ln in cur_txt.splitlines():
            ln = raw_ln.strip()
            if not ln or ln.startswith("#") or ":" not in ln:
                continue
            k = ln.partition(":")[0].strip()
            low = k.lower()
            if low in ("legacy_unscoped", "max_deltas", "created"):
                if k != low or low in seen_pk:
                    return f"Ground-truth git check blocked: invalid/duplicate protected key `{k}` in `{rel}`."
                seen_pk.add(low)
        if after.get("legacy_unscoped") != before.get("legacy_unscoped") or after.get("max_deltas") != before.get("max_deltas"):
            return (
                f"Ground-truth git check blocked: `{rel}` modified protected metadata (`legacy_unscoped`/`max_deltas`) "
                "during this session. Revert that change; only a human may grant overrides."
            )
        if before.get("created") not in (None, "") and after.get("created") != before.get("created"):
            return f"Ground-truth git check blocked: `{rel}` altered or removed an existing `created:` date during this session."

    if mod is not None and hasattr(mod, "change_capacity_status"):
        for ch in active_changes:
            try:
                cap_st = mod.change_capacity_status(ch, baseline_ref=ref_for_meta)
                if cap_st.get("ratchet_exceeded_reasons"):
                    return (
                        f"Ground-truth git check blocked: `changes/{ch.name}/` exceeded [DRAIN-ONLY] ratchet "
                        f"({cap_st['ratchet_exceeded_reasons'][0]}). Revert additions or split into a new change."
                    )
            except Exception:
                pass
    return None


def _check_reconciled_file_plan_and_tier0(
    repo_root: Path,
    newly_dirty: set[str],
    active_changes: list[Path],
    baseline_head: str,
    reconciled_prod: dict[str, str],
    turn_archived_fp: set[str],
    archived_brownfield_ok: bool,
    archive_mv_dests: list[Path] | None,
    mod: object | None,
    same_turn_created_proposals: set[str] | None = None,
    hist_archived_verified_rels: set[str] | None = None,
) -> str | None:
    approved_fp_union: set[str] = set()
    in_progress_fp_slugs: list[str] = []
    has_unbounded_legacy = False
    degraded_undeclared_slugs: list[str] = []
    open_dec_slugs: list[str] = []
    locked_fp_by_slug: list[tuple[str, set[str], bool, str]] = []
    same_turn_set = same_turn_created_proposals or set()
    rr_fp = _safe_resolve(repo_root) or repo_root

    for ch in active_changes:
        prop = ch / "proposal.md"
        rc = _safe_resolve(ch) or ch
        try:
            ch_rel = rc.relative_to(rr_fp).as_posix()
        except ValueError:
            ch_rel = ch.name
        is_same_turn = ch.name in same_turn_set or ch_rel in same_turn_set
        if is_same_turn:
            open_dec_slugs.append(ch.name)
            dec_unapp = _change_declared_files(ch)
            if dec_unapp:
                locked_fp_by_slug.append((ch.name, dec_unapp, True, "created this turn and awaiting sign-off"))
            continue
        if not _is_legacy_stock_openspec(ch, repo_root):
            val_errs = _validate_active_change(ch, baseline_ref=baseline_head or "HEAD")
            if val_errs:
                open_dec_slugs.append(ch.name)
                dec_unapp = _change_declared_files(ch)
                if dec_unapp:
                    locked_fp_by_slug.append((ch.name, dec_unapp, False, val_errs[0]))
                continue
        elif not prop.is_file():
            continue
        declared = _change_declared_files(ch)
        has_open_tasks = False
        tfs = [ch / "tasks.md"] if (ch / "tasks.md").is_file() else []
        td = ch / "ai-hero" / "tickets"
        if td.is_dir():
            tfs.extend(sorted(td.glob("*.md")))
        for tf in tfs:
            try:
                if any(
                    re.match(r"^\s*(?:[-*+]|\d{1,9}[.)])\s*\[[^xX\]]\]", ln)
                    for ln in _strip_markdown_fences(tf.read_text(encoding="utf-8", errors="replace")).splitlines()
                ):
                    has_open_tasks = True
                    break
            except OSError:
                continue
        if declared:
            approved_fp_union.update(declared)
            if has_open_tasks:
                in_progress_fp_slugs.append(ch.name)
        else:
            fp_mode = mod.file_plan_status(ch, repo_root=repo_root) if (mod and hasattr(mod, "file_plan_status")) else "degraded_single_file"
            if fp_mode == "disabled_legacy":
                has_unbounded_legacy = True
            elif has_open_tasks:
                degraded_undeclared_slugs.append(ch.name)

    hist_ok = hist_archived_verified_rels or set()

    def _is_already_reconciled(rel: str) -> bool:
        if rel in hist_ok:
            return True
        h = _file_sha256(repo_root / rel)
        return bool(reconciled_prod.get(rel) and h == reconciled_prod.get(rel))

    effective_approved_fp = approved_fp_union | (turn_archived_fp if archive_mv_dests else set())
    if locked_fp_by_slug:
        for slug_u, dec_u, is_st, reason_u in locked_fp_by_slug:
            hit_u = sorted(
                rel for rel in newly_dirty
                if not _is_already_reconciled(rel)
                and (_is_prod_source_path(rel, repo_root=repo_root) or _is_structural_boundary(rel))
                and _file_plan_matches(rel, dec_u)
                and not (is_st and effective_approved_fp and _file_plan_matches(rel, effective_approved_fp))
            )
            if hit_u:
                return (
                    f"Ground-truth git check blocked: {', '.join(hit_u)} changed under unapproved/invalid "
                    f"`changes/{slug_u}/` ({reason_u}). Revert or fix/obtain sign-off first."
                )

    if in_progress_fp_slugs:
        unlisted: list[str] = []
        for rel in sorted(newly_dirty):
            if _is_already_reconciled(rel):
                continue
            if not (_is_prod_source_path(rel, repo_root=repo_root) or _is_structural_boundary(rel)):
                continue
            if turn_archived_fp and _file_plan_matches(rel, turn_archived_fp):
                continue
            if not _file_plan_matches(rel, approved_fp_union):
                unlisted.append(rel)
        if unlisted:
            slugs = ", ".join(f"`changes/{s}/`" for s in in_progress_fp_slugs)
            return (
                f"Ground-truth git check blocked: {', '.join(unlisted)} changed outside the "
                f"approved File Plan of in-progress {slugs}. Revert out-of-scope edits or update the File Plan "
                "(if a pre-commit hook reformatted a pre-session file, ask the user or declare it in File Plan)."
            )
    elif not has_unbounded_legacy:
        unreconciled_struct: list[str] = []
        unreconciled_prod: list[str] = []
        for rel in sorted(newly_dirty):
            if _is_already_reconciled(rel):
                continue
            if turn_archived_fp and _file_plan_matches(rel, turn_archived_fp):
                continue
            if approved_fp_union and _file_plan_matches(rel, approved_fp_union):
                continue
            if _is_structural_boundary(rel):
                unreconciled_struct.append(rel)
            elif _is_prod_source_path(rel, repo_root=repo_root):
                unreconciled_prod.append(rel)
        if unreconciled_struct:
            return (
                f"Ground-truth git check blocked: structural boundary file(s) {', '.join(unreconciled_struct)} "
                "changed without an approved File Plan declaration. Create/update a change package with explicit paths."
            )
        eff_count = len(unreconciled_prod)
        if eff_count == 2:
            deleted_p = [p for p in unreconciled_prod if not (repo_root / p).exists()]
            existing_p = [p for p in unreconciled_prod if (repo_root / p).exists()]
            if len(deleted_p) == 1 and len(existing_p) == 1:
                old_txt = _git_show_ref(repo_root, baseline_head or "HEAD", deleted_p[0])
                try:
                    new_txt = (repo_root / existing_p[0]).read_text(encoding="utf-8", errors="replace")
                except OSError:
                    new_txt = None
                if old_txt is not None and new_txt is not None and old_txt == new_txt:
                    eff_count = 1
        max_unreconciled = 0 if (open_dec_slugs or (archive_mv_dests and turn_archived_fp and not archived_brownfield_ok)) else 1
        if eff_count > max_unreconciled and not (archived_brownfield_ok and not active_changes):
            ctx_lbl = (
                f"active {', '.join(f'`changes/{s}/`' for s in open_dec_slugs)} still has unchecked `[DEC-NN]` sign-off item(s)"
                if open_dec_slugs
                else (
                    f"active {', '.join(f'`changes/{s}/`' for s in degraded_undeclared_slugs)} has no `## File Plan`"
                    if degraded_undeclared_slugs
                    else "no approved `changes/<slug>/` covers this edit (Tier 0 single-file boundary)"
                )
            )
            return (
                f"Ground-truth git check blocked: {len(unreconciled_prod)} production file(s) changed "
                f"({', '.join(unreconciled_prod[:5])}) while {ctx_lbl}. Obtain sign-off / declare a `## File Plan` or revert extra edits."
            )
    return None


def _record_stop_blocked_state(repo_root: Path, session_id: str, flagged_files: set[str]) -> None:
    """Pin file hashes and HEAD flagged by a Stop block so subsequent turns/retries cannot absorb them as human edits."""
    if not session_id:
        return
    srec_hint = _read_guard_session_receipt(repo_root, session_id)
    if not isinstance(srec_hint, dict):
        return
    cur_oids = _git_working_tree_oids(repo_root, flagged_files, expected_oids=srec_hint.get("baseline_wt_oids"))
    new_hashes = {rel: cur_oids.get(rel, "__DELETED__") for rel in sorted(flagged_files)}
    cur_head = read_git_head_fast(repo_root)

    def _mut_blocked(rec: dict) -> bool:
        if not rec:
            return False
        bh = dict(rec.get("stop_blocked_hashes") or {}) if isinstance(rec.get("stop_blocked_hashes"), dict) else {}
        ch = False
        for rel, h in new_hashes.items():
            if bh.get(rel) != h:
                bh[rel] = h
                ch = True
        base_head = str(rec.get("baseline_head") or "").strip()
        if cur_head and cur_head != base_head and rec.get("stop_blocked_head") != cur_head:
            rec["stop_blocked_head"] = cur_head
            ch = True
        if ch:
            rec["stop_blocked_hashes"] = bh
        return ch

    _update_guard_session_receipt(repo_root, session_id, _mut_blocked)


def _unchanged_baseline_dirty(
    repo_root: Path,
    srec: dict,
    baseline: set[str],
    cur_dirty: set[str] | None = None,
    *,
    wt_oids_sink: dict[str, str] | None = None,
) -> set[str]:
    """Return pre-session dirty paths still dirty on disk whose content matches baseline OIDs/hashes (O(1) batched)."""
    cands = (baseline & cur_dirty) if cur_dirty is not None else baseline
    if not cands:
        return set()
    base_wt_oids = srec.get("baseline_wt_oids")
    if isinstance(base_wt_oids, dict) and base_wt_oids:
        to_check = [r for r in cands if r in base_wt_oids]
        cur_oids = _git_working_tree_oids(repo_root, to_check, expected_oids=base_wt_oids) if to_check else {}
        if wt_oids_sink is not None:
            wt_oids_sink.update(cur_oids)
        return {
            r for r in cands
            if r not in base_wt_oids or cur_oids.get(r, "__DELETED__") == base_wt_oids[r]
        }
    base_dirty_h = srec.get("baseline_dirty_hashes")
    if not isinstance(base_dirty_h, dict) or not base_dirty_h:
        return cands
    return {
        r for r in cands
        if r not in base_dirty_h or (_file_sha256(repo_root / r) or "__DELETED__") == base_dirty_h[r]
    }


def _path_covered_by_targets(target_file: Path, targets: list[Path]) -> bool:
    tf = _safe_resolve(target_file) or target_file
    for t in targets:
        rt = _safe_resolve(t) or t
        if tf == rt:
            return True
        try:
            tf.relative_to(rt)
            return True
        except ValueError:
            pass
    return False


def _living_audit_and_index_ok(
    repo_root: Path,
    living_rels: list[str],
    mod: object | None,
    *,
    last_audit: float,
    last_index_check: float,
    audit_targets: list[Path] | None = None,
) -> tuple[bool, bool]:
    """Authoritatively verify audit & spec-index coverage via content-addressed receipts, with live in-process fallback for read-only `.git` sandboxes."""
    targets = audit_targets or []
    audit_ok = True
    for r in living_rels:
        liv_p = repo_root / r
        cur_h = _file_sha256(liv_p) or "__DELETED__"
        if cur_h == "__DELETED__":
            if last_audit < 0:
                audit_ok = False
                break
            continue
        if mod is not None and hasattr(mod, "is_verified_audited_living_spec"):
            try:
                if mod.is_verified_audited_living_spec(liv_p, cur_h):
                    continue
            except Exception:
                pass
        if last_audit < 0:
            audit_ok = False
            break
        if targets and not _path_covered_by_targets(liv_p, targets):
            audit_ok = False
            break
        if mod is not None and hasattr(mod, "audit_living") and liv_p.is_file():
            try:
                if mod.audit_living(liv_p):
                    audit_ok = False
                    break
            except Exception:
                pass

    index_ok = True
    if _has_spec_index(repo_root):
        has_idx_store = bool(mod is not None and hasattr(mod, "has_index_receipts_store") and mod.has_index_receipts_store(repo_root))
        if mod is not None and hasattr(mod, "is_verified_spec_index") and bool(mod.is_verified_spec_index(repo_root)):
            index_ok = True
        elif last_index_check >= 0:
            if not has_idx_store:
                index_ok = True
            elif mod is not None and hasattr(mod, "spec_index_is_clean") and bool(mod.spec_index_is_clean(repo_root)):
                index_ok = True
            else:
                index_ok = False
        else:
            index_ok = False
    return audit_ok, index_ok


def _git_reconcile_block_reason(
    repo_root: Path,
    session_id: str,
    agent_emergencies: set[str],
    *,
    last_merge_write: float,
    last_audit: float,
    last_index_check: float,
    edited_prod_files: set[str],
    edited_signal_files: set[str],
    archive_mv_dests: list[Path] | None = None,
    same_turn_created_proposals: set[str] | None = None,
    require_living_audit: bool = True,
    turn_ran_any_tool: bool = True,
    cur_turn_fp: str = "",
    audit_targets: list[Path] | None = None,
    state_sink: dict[str, object] | None = None,
) -> tuple[str | None, bool, dict[str, str]]:
    """Stop-time ground-truth git reconciliation against guard_check's session baseline."""
    srec = _read_guard_session_receipt(repo_root, session_id)
    if srec is None or not isinstance(srec.get("baseline_dirty"), list) or _emergency_active(repo_root, agent_emergencies):
        return None, False, {}
    if not turn_ran_any_tool:
        def _mut_absorb(rec: dict) -> bool:
            if not isinstance(rec.get("baseline_dirty"), list):
                return False
            return bool(_absorb_inter_turn_human_edits(
                rec,
                repo_root,
                cur_turn_fp=cur_turn_fp,
                prev_turn_write_paths=set(rec.get("cur_turn_write_paths") or []),
                prev_turn_had_exec=bool(rec.get("cur_turn_had_exec") or rec.get("cur_turn_had_write_or_commit")),
            ))
        srec_abs = _update_guard_session_receipt(repo_root, session_id, _mut_absorb)
        if isinstance(srec_abs, dict) and isinstance(srec_abs.get("baseline_dirty"), list):
            srec = srec_abs
    baseline = {str(x) for x in srec["baseline_dirty"] if isinstance(x, str)}
    baseline_head = str(srec.get("baseline_head") or "").strip()
    baseline_refs = srec.get("baseline_refs") if isinstance(srec.get("baseline_refs"), dict) else None
    baseline_ts = int(srec.get("baseline_ts") or 0)
    external_commit_shas = srec.get("external_commit_shas") if isinstance(srec.get("external_commit_shas"), list) else None
    captured_outs = {str(x) for x in (srec.get("captured_output_files") or []) if isinstance(x, str)}
    reconciled_living = srec.get("reconciled_living_hashes") if isinstance(srec.get("reconciled_living_hashes"), dict) else {}
    reconciled_prod = srec.get("reconciled_prod_hashes") if isinstance(srec.get("reconciled_prod_hashes"), dict) else {}
    reconciled_archives = srec.get("reconciled_archives") if isinstance(srec.get("reconciled_archives"), dict) else {}
    reverted_archives: set[str] = set()
    bad_reconciled_archives: list[str] = []
    for prev_arch_rel, prev_dig in reconciled_archives.items():
        if not isinstance(prev_arch_rel, str) or not isinstance(prev_dig, str):
            continue
        prev_ad = repo_root / prev_arch_rel
        if not prev_ad.is_dir() or _archive_dir_digest(prev_ad) != prev_dig:
            bad_reconciled_archives.append(prev_arch_rel)
    if bad_reconciled_archives:
        if baseline_head:
            reverted_archives = _git_reverted_archive_dirs(repo_root, baseline_head, bad_reconciled_archives)
        still_tampered = [a for a in bad_reconciled_archives if a not in reverted_archives]
        if still_tampered:
            return (
                f"Ground-truth git check blocked: `{still_tampered[0]}` under `changes/archive/` was modified or deleted "
                "after being archived in this session. Revert archive tampering.",
                False,
                {},
            )
        if state_sink is not None and reverted_archives:
            state_sink["dropped_reconciled_archives"] = set(reverted_archives)
        reconciled_archives = {k: v for k, v in reconciled_archives.items() if k not in reverted_archives}

    cur_dirty = _git_dirty_files(repo_root)
    if cur_dirty is None:
        return None, False, {}
    exempt_git_paths: set[str] = set()
    committed_since, session_created_shas = (
        _git_committed_files_since(
            repo_root, baseline_head,
            baseline_refs=baseline_refs,
            external_commit_shas=external_commit_shas,
            exempt_sink=exempt_git_paths,
            baseline_ts=baseline_ts,
        )
        if baseline_head
        else (set(), set())
    )
    checked_wt_oids: dict[str, str] = {}
    unchanged_base = _unchanged_baseline_dirty(repo_root, srec, baseline, cur_dirty, wt_oids_sink=checked_wt_oids)
    cur_turn_writes = {str(x) for x in (srec.get("cur_turn_write_paths") or []) if isinstance(x, str)}
    raw_newly_dirty = {
        r for r in ((cur_dirty - unchanged_base) | committed_since)
        if r not in captured_outs
        and not _is_reconcile_noise(r, repo_root=repo_root)
        and not (
            r.lower().endswith((".sqlite", ".sqlite3", ".db", ".db-wal", ".db-shm"))
            and r not in cur_turn_writes
            and r not in committed_since
        )
    }
    newly_dirty = _filter_external_working_tree_files(
        repo_root, raw_newly_dirty, srec, session_created_shas, committed_since=committed_since, cur_dirty=cur_dirty
    )
    if state_sink is not None:
        state_sink["cur_dirty"] = cur_dirty
        state_sink["newly_dirty"] = newly_dirty
        state_sink["checked_wt_oids"] = checked_wt_oids
    exempt_git_paths.update(raw_newly_dirty - newly_dirty)
    if exempt_git_paths:
        edited_prod_files.difference_update(exempt_git_paths)
        edited_signal_files.difference_update(exempt_git_paths)
    if not newly_dirty:
        return None, False, {}
    _prime_git_ignored_cache(repo_root, newly_dirty)

    def _block(msg: str) -> tuple[str, bool, dict[str, str]]:
        _record_stop_blocked_state(repo_root, session_id, newly_dirty)
        return msg, False, {}

    mod = _load_spec_check()
    active_changes = _discover_active_change_dirs(repo_root)

    meta_err = _check_reconciled_meta_and_ratchet(repo_root, newly_dirty, active_changes, baseline_head, mod)
    if meta_err:
        return _block(meta_err)

    dirty_living = [
        r for r in sorted(newly_dirty)
        if LIVING_SPEC_PATH_RE.match(r)
        and (not reconciled_living.get(r) or (_file_sha256(repo_root / r) or "__DELETED__") != reconciled_living.get(r))
    ]
    if dirty_living:
        a_ok_all, i_ok_all = _living_audit_and_index_ok(
            repo_root, dirty_living, mod,
            last_audit=last_audit, last_index_check=last_index_check, audit_targets=audit_targets,
        )
        if state_sink is not None:
            state_sink["living_audit_verified"] = bool(a_ok_all and i_ok_all)
    if dirty_living and last_merge_write < 0:
        merged_living = srec.get("merged_living_hashes") if isinstance(srec.get("merged_living_hashes"), dict) else {}

        def _is_prior_merged_living(rel_liv: str) -> bool:
            cur_h = _file_sha256(repo_root / rel_liv) or "__DELETED__"
            if merged_living.get(rel_liv) == cur_h:
                return True
            if mod is not None and cur_h != "__DELETED__":
                liv_p = repo_root / rel_liv
                if hasattr(mod, "is_verified_merged_living_spec"):
                    try:
                        if mod.is_verified_merged_living_spec(liv_p, cur_h):
                            return True
                    except Exception:
                        pass
                if hasattr(mod, "_read_merge_receipt"):
                    for ch_d in active_changes:
                        try:
                            mrec = mod._read_merge_receipt(ch_d, liv_p)
                        except Exception:
                            mrec = None
                        if not isinstance(mrec, dict):
                            continue
                        if mrec.get("merged_sha256") == cur_h:
                            return True
            return False

        unmerged_dirty_living = [r for r in dirty_living if not _is_prior_merged_living(r)]
        if unmerged_dirty_living and active_changes:
            slugs = ", ".join(f"`changes/{c.name}/`" for c in active_changes)
            return _block(
                f"Ground-truth git check blocked: living spec(s) {', '.join(f'`{x}`' for x in unmerged_dirty_living)} "
                f"were modified directly while active change(s) ({slugs}) are in flight without `spec_check.py merge --write`."
            )
        if require_living_audit and not (a_ok_all and i_ok_all):
            return _block(ARCHIVE_AUDIT_REASON if (dirty_living and not unmerged_dirty_living) else LIVING_SPEC_AUDIT_REASON)

    # Verify any newly created archive directories (O(1) batched baseline tree + commit blob lookup)
    turn_archived_fp: set[str] = set()
    hist_archive_candidates: list[tuple[str, set[str], dict[str, str]]] = []
    archived_brownfield_ok = False
    verified_archive_digests: dict[str, str] = {}
    seen_arch: set[Path] = set()
    recently_archived: list[tuple[Path, bool]] = []
    for ad in (archive_mv_dests or []):
        rad = _safe_resolve(ad) or ad
        if ad.is_dir() and rad not in seen_arch:
            seen_arch.add(rad)
            recently_archived.append((ad, True))
    for rel in sorted(newly_dirty):
        m_ar = re.match(r"^((?:openspec/|specs/)?changes/archive/[^/]+)/", rel, re.I)
        if m_ar:
            if m_ar.group(1) in reverted_archives:
                continue
            ad = repo_root / m_ar.group(1)
            rad = (_safe_resolve(ad) or ad) if ad.exists() else ad
            if rad not in seen_arch:
                seen_arch.add(rad)
                recently_archived.append((ad, False))
    guard_archived_proposals = {
        str(x) for x in (srec.get("guard_archived_proposals") or []) if isinstance(x, str)
    }
    rr_res = _safe_resolve(repo_root)
    baseline_changes_tree: set[str] | None = None
    baseline_archive_dirs: set[str] | None = None
    if baseline_head and recently_archived:
        need_base_tree = False
        ch_roots_seen: set[str] = set()
        for arch_ch_q, _ in recently_archived:
            ra_q = _safe_resolve(arch_ch_q) if arch_ch_q.exists() else arch_ch_q
            try:
                arel_q = ra_q.relative_to(rr_res).as_posix() if (ra_q and rr_res) else arch_ch_q.relative_to(repo_root).as_posix()
            except ValueError:
                continue
            m_q = re.match(r"^((?:openspec/|specs/)?changes)/archive/[^/]+$", arel_q, re.I)
            if m_q and arel_q not in reconciled_archives:
                need_base_tree = True
                ch_roots_seen.add(m_q.group(1))
        if need_base_tree:
            baseline_changes_tree = set()
            baseline_archive_dirs = set()
            for cr_s in sorted(ch_roots_seen):
                for p_b in _git_ls_tree_ref(repo_root, baseline_head, cr_s):
                    baseline_changes_tree.add(p_b)
                    m_ba = re.match(r"^((?:openspec/|specs/)?changes/archive/[^/]+)/", p_b, re.I)
                    if m_ba:
                        baseline_archive_dirs.add(m_ba.group(1))

    for arch_ch, from_mv in recently_archived:
        v_ok, v_fp, v_bf, mv_fhs = _verified_archived_change_info(
            repo_root, baseline_head, baseline, arch_ch, mod,
            from_turn_mv=from_mv,
            reconciled_archives=reconciled_archives,
            same_turn_created_proposals=same_turn_created_proposals,
            guard_archived_proposals=guard_archived_proposals,
            baseline_changes_tree=baseline_changes_tree,
            baseline_archive_dirs=baseline_archive_dirs,
        )
        if v_ok:
            archived_brownfield_ok = archived_brownfield_ok or v_bf
            ra = _safe_resolve(arch_ch)
            arch_rel_s = ""
            if ra is not None and rr_res is not None:
                try:
                    arch_rel_s = ra.relative_to(rr_res).as_posix()
                    dig = _archive_dir_digest(arch_ch)
                    if dig:
                        verified_archive_digests[arch_rel_s] = dig
                except ValueError:
                    pass
            if from_mv:
                turn_archived_fp.update(v_fp)
            elif v_fp and arch_rel_s:
                hist_archive_candidates.append((arch_rel_s, v_fp, mv_fhs))
        elif baseline_head and not from_mv:
            ra = _safe_resolve(arch_ch) if arch_ch.exists() else None
            try:
                arch_rel_s = ra.relative_to(rr_res).as_posix() if (ra and rr_res) else arch_ch.relative_to(repo_root).as_posix()
            except ValueError:
                arch_rel_s = str(arch_ch)
            return _block(
                f"Ground-truth git check blocked: `{arch_rel_s}` under `changes/archive/` was created, modified, or deleted "
                "directly without archiving an active change. Revert archive tampering."
            )

    # Bind historical (non-current-turn) archived File Plans strictly to the exact file bytes at archive time!
    hist_archived_verified_rels: set[str] = set()
    if hist_archive_candidates:
        unrec_prod_rels = [
            rel for rel in sorted(newly_dirty)
            if (_is_prod_source_path(rel, repo_root=repo_root) or _is_structural_boundary(rel) or _is_high_signal_sync_path(rel))
            and not (reconciled_prod.get(rel) and _file_sha256(repo_root / rel) == reconciled_prod.get(rel))
        ]
        if unrec_prod_rels:
            arch_commits = _git_archive_commits_in_range(
                repo_root, baseline_head, [a_rel for a_rel, _, _ in hist_archive_candidates]
            )
            commit_pairs: list[tuple[str, str]] = []
            cand_matches: list[tuple[str, str, dict[str, str], list[str]]] = []
            for a_rel, decl_fp, mv_fhs in hist_archive_candidates:
                matched = [r for r in unrec_prod_rels if _file_plan_matches(r, decl_fp)]
                if not matched:
                    continue
                a_sha = arch_commits.get(a_rel, "")
                fb_head = str(mv_fhs.get("__HEAD_SHA__") or "") if not a_sha else ""
                cand_matches.append((a_rel, a_sha, mv_fhs, matched))
                ref_for_blobs = a_sha or fb_head
                if ref_for_blobs:
                    for r in matched:
                        commit_pairs.append((ref_for_blobs, r))
            blob_map = _git_commit_blob_oids(repo_root, commit_pairs) if commit_pairs else {}
            all_arch_shas = {s for _, s, _, _ in cand_matches if s}
            cur_blob_cache: dict[str, str] = {}
            cur_sha_cache: dict[str, str] = {}
            for _, a_sha, mv_fhs, matched in cand_matches:
                fb_head = str(mv_fhs.get("__HEAD_SHA__") or "") if not a_sha else ""
                for r in matched:
                    if r in hist_archived_verified_rels:
                        continue
                    p_r = repo_root / r
                    if a_sha:
                        exp_blob = blob_map.get((a_sha, r))
                        other_blobs = {
                            b for (s_k, r_k), b in blob_map.items()
                            if r_k == r and s_k != a_sha and b
                        }
                        if exp_blob is not None:
                            cb = cur_blob_cache.get(r)
                            if cb is None:
                                cb = _git_blob_sha1(p_r)
                                cur_blob_cache[r] = cb
                            if cb and cb == exp_blob:
                                hist_archived_verified_rels.add(r)
                                continue
                            if cb and _git_verified_merge_blob_match(
                                repo_root, baseline_head, a_sha, r, cb, reconciled_prod,
                                other_arch_blobs=other_blobs, all_arch_shas=all_arch_shas,
                            ):
                                hist_archived_verified_rels.add(r)
                                continue
                        elif not p_r.exists():
                            hist_archived_verified_rels.add(r)
                            continue
                        else:
                            cb = cur_blob_cache.get(r)
                            if cb is None:
                                cb = _git_blob_sha1(p_r)
                                cur_blob_cache[r] = cb
                            if cb and _git_verified_merge_blob_match(
                                repo_root, baseline_head, a_sha, r, cb, reconciled_prod,
                                other_arch_blobs=other_blobs, all_arch_shas=all_arch_shas,
                            ):
                                hist_archived_verified_rels.add(r)
                                continue
                    else:
                        mv_exp = mv_fhs.get(r)
                        if mv_exp:
                            cs = cur_sha_cache.get(r)
                            if cs is None:
                                cs = (_file_sha256(p_r) or "__DELETED__") if p_r.exists() else "__DELETED__"
                                cur_sha_cache[r] = cs
                            if cs == mv_exp:
                                hist_archived_verified_rels.add(r)
                                continue
                        elif fb_head:
                            exp_fb = blob_map.get((fb_head, r))
                            if exp_fb is not None:
                                cb = cur_blob_cache.get(r)
                                if cb is None:
                                    cb = _git_blob_sha1(p_r)
                                    cur_blob_cache[r] = cb
                                if cb and cb == exp_fb:
                                    hist_archived_verified_rels.add(r)
                                    continue
                            elif not p_r.exists():
                                hist_archived_verified_rels.add(r)
                                continue
    if state_sink is not None and hist_archived_verified_rels:
        state_sink["verified_hist_prod"] = set(hist_archived_verified_rels)

    fp_err = _check_reconciled_file_plan_and_tier0(
        repo_root, newly_dirty, active_changes, baseline_head,
        reconciled_prod, turn_archived_fp, archived_brownfield_ok, archive_mv_dests, mod,
        same_turn_created_proposals=same_turn_created_proposals,
        hist_archived_verified_rels=hist_archived_verified_rels,
    )
    if fp_err:
        return _block(fp_err)

    active_fp_union = set().union(*(_change_declared_files(c) for c in active_changes)) if active_changes else set()
    added_any = False
    for rel in sorted(newly_dirty):
        h = _file_sha256(repo_root / rel)
        if reconciled_prod.get(rel) and h == reconciled_prod.get(rel):
            continue
        if (
            rel in hist_archived_verified_rels
            and not (active_fp_union and _file_plan_matches(rel, active_fp_union))
        ):
            continue
        if _is_high_signal_sync_path(rel) and rel not in edited_signal_files:
            edited_signal_files.add(rel)
            added_any = True
        if _is_prod_source_path(rel, repo_root=repo_root) and rel not in edited_prod_files:
            edited_prod_files.add(rel)
            added_any = True
    return None, added_any, verified_archive_digests


def _living_spec_hashes_on_disk(repo_root: Path) -> dict[str, str]:
    """Hash all living `spec.md` files under `repo_root` directly (used for non-Git managed repos)."""
    rr = _safe_resolve(repo_root) or repo_root
    out: dict[str, str] = {}
    for base in (repo_root / "specs", repo_root / "openspec" / "specs"):
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("spec.md")):
            if "changes" in p.parts:
                continue
            rp = _safe_resolve(p) or p
            try:
                rel = rp.relative_to(rr).as_posix()
            except ValueError:
                continue
            if LIVING_SPEC_PATH_RE.match(rel):
                out[rel] = _file_sha256(p) or "__DELETED__"
    return out


def _living_specs_already_reconciled(
    repo_root: Path | None,
    session_id: str,
    *,
    newly_dirty_hint: object = None,
    archive_mv_dests: list[Path] | None = None,
) -> bool:
    if repo_root is None or not session_id:
        return False
    srec = _read_guard_session_receipt(repo_root, session_id)
    if srec is None:
        return False
    rec_liv = srec.get("reconciled_living_hashes")
    cur_dirty = _git_dirty_files(repo_root)
    if cur_dirty is None:
        if srec.get("reconciled_living_nongit") is True and isinstance(rec_liv, dict):
            return _living_spec_hashes_on_disk(repo_root) == rec_liv
        return False
    baseline = {str(x) for x in (srec.get("baseline_dirty") or []) if isinstance(x, str)}
    if isinstance(newly_dirty_hint, set):
        session_paths = newly_dirty_hint
    else:
        baseline_head = str(srec.get("baseline_head") or "").strip()
        committed_since: set[str] = set()
        if baseline_head:
            committed_since, _ = _git_committed_files_since(
                repo_root, baseline_head,
                baseline_refs=srec.get("baseline_refs") if isinstance(srec.get("baseline_refs"), dict) else None,
                external_commit_shas=srec.get("external_commit_shas") if isinstance(srec.get("external_commit_shas"), list) else None,
                baseline_ts=int(srec.get("baseline_ts") or 0),
            )
        session_paths = (cur_dirty - baseline) | committed_since
    dirty_liv = [rel for rel in sorted(session_paths) if LIVING_SPEC_PATH_RE.match(rel)]
    mod = _load_spec_check()
    check_liv_paths: list[Path] = [repo_root / rel for rel in dirty_liv]
    seen_lp: set[Path] = {_safe_resolve(p) or p for p in check_liv_paths}
    if archive_mv_dests and mod is not None and hasattr(mod, "find_deltas") and hasattr(mod, "_find_living_spec_for_change"):
        for ad in archive_mv_dests:
            if not ad.is_dir():
                continue
            try:
                for cap_name, _ in mod.find_deltas(ad, []):
                    lp = mod._find_living_spec_for_change(ad, cap_name, repo_root)
                    if lp is not None and lp.is_file():
                        rlp = _safe_resolve(lp) or lp
                        if rlp not in seen_lp:
                            seen_lp.add(rlp)
                            check_liv_paths.append(lp)
            except Exception:
                continue
    if check_liv_paths and mod is not None and hasattr(mod, "is_verified_audited_living_spec"):
        if (
            all((h := _file_sha256(lp)) and mod.is_verified_audited_living_spec(lp, h) for lp in check_liv_paths)
            and (
                not _has_spec_index(repo_root)
                or (hasattr(mod, "is_verified_spec_index") and bool(mod.is_verified_spec_index(repo_root)))
            )
        ):
            return True
    if not isinstance(rec_liv, dict) or (not rec_liv and srec.get("reconciled_living_ok") is not True):
        return False
    for rel in dirty_liv:
        if (_file_sha256(repo_root / rel) or "__DELETED__") != rec_liv.get(rel):
            return False
    return True


def _persist_reconciled_git_state(
    repo_root: Path,
    session_id: str,
    *,
    audited_living: bool,
    merged_living: bool = False,
    include_prod: bool = True,
    verified_archives: dict[str, str] | None = None,
    unverified_prod_files: set[str] | None = None,
    clear_unverified_prod: bool = False,
    mark_stop_completed: bool = True,
    reconciled_state: dict[str, object] | None = None,
    turn_transcript_fp: str = "",
    is_unverified: bool | None = None,
    verified_ref: tuple[str, dict[str, str]] | None = None,
) -> None:
    srec = _read_guard_session_receipt(repo_root, session_id)
    init_git_base = False
    init_head = ""
    if srec is None or not isinstance(srec.get("baseline_dirty"), list):
        cur_d_init = _git_dirty_files(repo_root)
        if cur_d_init is None:
            if audited_living:
                liv_ng = _living_spec_hashes_on_disk(repo_root)
                def _mut_ng(rec: dict) -> bool:
                    rec["reconciled_living_hashes"] = liv_ng
                    rec["reconciled_living_nongit"] = True
                    rec["reconciled_living_ok"] = True
                    return True
                _update_guard_session_receipt(repo_root, session_id, _mut_ng)
            return
        if not (audited_living or merged_living):
            return
        init_git_base = True
        init_head = read_git_head_fast(repo_root)
        srec = dict(srec) if isinstance(srec, dict) else {}
        srec["baseline_dirty"] = []
        srec["baseline_head"] = init_head
        srec["baseline_wt_oids"] = {}
    pre_cur = reconciled_state.get("cur_dirty") if isinstance(reconciled_state, dict) else None
    pre_new = reconciled_state.get("newly_dirty") if isinstance(reconciled_state, dict) else None
    if isinstance(pre_cur, set) and isinstance(pre_new, set):
        cur_dirty = pre_cur
        persist_paths = pre_new
    else:
        baseline = {str(x) for x in srec["baseline_dirty"] if isinstance(x, str)}
        baseline_head = str(srec.get("baseline_head") or "").strip()
        baseline_refs = srec.get("baseline_refs") if isinstance(srec.get("baseline_refs"), dict) else None
        baseline_ts = int(srec.get("baseline_ts") or 0)
        external_commit_shas = srec.get("external_commit_shas") if isinstance(srec.get("external_commit_shas"), list) else None
        cur_dirty = _git_dirty_files(repo_root)
        if cur_dirty is None:
            if audited_living:
                liv_ng2 = _living_spec_hashes_on_disk(repo_root)
                def _mut_ng2(rec: dict) -> bool:
                    rec["reconciled_living_hashes"] = liv_ng2
                    rec["reconciled_living_nongit"] = True
                    return True
                _update_guard_session_receipt(repo_root, session_id, _mut_ng2)
            return
        committed_since, session_created_shas = (
            _git_committed_files_since(
                repo_root, baseline_head,
                baseline_refs=baseline_refs,
                external_commit_shas=external_commit_shas,
                baseline_ts=baseline_ts,
            )
            if baseline_head
            else (set(), set())
        )
        unchanged_base = _unchanged_baseline_dirty(repo_root, srec, baseline, cur_dirty)
        persist_paths = _filter_external_working_tree_files(
            repo_root, (cur_dirty - unchanged_base) | committed_since, srec, session_created_shas,
            committed_since=committed_since, cur_dirty=cur_dirty,
        )
    liv_updates: dict[str, str] = {}
    mrg_updates: dict[str, str] = {}
    prod_updates: dict[str, str] = {}
    arch_updates: dict[str, str] = {}
    unver_updates: dict[str, str] = {}
    clear_liv_ok = False
    if persist_paths:
        _prime_git_ignored_cache(repo_root, persist_paths)
    rec_liv_prev = srec.get("reconciled_living_hashes") if isinstance(srec.get("reconciled_living_hashes"), dict) else {}
    verified_hist_prod = reconciled_state.get("verified_hist_prod") if isinstance(reconciled_state, dict) else None
    hist_prod_set = verified_hist_prod if isinstance(verified_hist_prod, set) else set()
    for rel in persist_paths:
        h = _file_sha256(repo_root / rel)
        if LIVING_SPEC_PATH_RE.match(rel):
            liv_h = h or "__DELETED__"
            if merged_living:
                mrg_updates[rel] = liv_h
            if audited_living:
                liv_updates[rel] = liv_h
            elif rec_liv_prev.get(rel) != liv_h:
                clear_liv_ok = True
        elif h and (include_prod or rel in hist_prod_set) and (_is_prod_source_path(rel, repo_root=repo_root) or _is_high_signal_sync_path(rel) or _is_structural_boundary(rel)):
            prod_updates[rel] = h
    if verified_archives:
        for arch_rel, dig in verified_archives.items():
            if arch_rel and dig:
                arch_updates[arch_rel] = dig
    if not clear_unverified_prod and unverified_prod_files:
        for rel in sorted(unverified_prod_files):
            unver_updates[rel] = _file_sha256(repo_root / rel) or "__DELETED__"
    stop_head = ""
    stop_dirty: dict[str, str] = {}
    if mark_stop_completed:
        stop_head = read_git_head_fast(repo_root)
        base_wt_hint = srec.get("baseline_wt_oids") if isinstance(srec.get("baseline_wt_oids"), dict) else None
        pre_wt = reconciled_state.get("checked_wt_oids") if isinstance(reconciled_state, dict) else None
        if isinstance(pre_wt, dict) and pre_wt:
            stop_dirty = {r: pre_wt[r] for r in cur_dirty if r in pre_wt}
            missing_dirty = cur_dirty - stop_dirty.keys()
            if missing_dirty:
                stop_dirty.update(_git_working_tree_oids(repo_root, missing_dirty, expected_oids=base_wt_hint))
        else:
            stop_dirty = _git_dirty_hashes(repo_root, cur_dirty, expected_oids=base_wt_hint)

    def _mut_persist(rec: dict) -> bool:
        ch = False
        if init_git_base and not isinstance(rec.get("baseline_dirty"), list):
            rec["baseline_dirty"] = []
            rec["baseline_head"] = init_head
            rec["baseline_wt_oids"] = {}
            ch = True
        for field, updates in (
            ("reconciled_living_hashes", liv_updates),
            ("merged_living_hashes", mrg_updates),
            ("reconciled_prod_hashes", prod_updates),
            ("reconciled_archives", arch_updates),
        ):
            if not updates:
                continue
            d_cur = dict(rec.get(field) or {}) if isinstance(rec.get(field), dict) else {}
            d_ch = False
            for k_u, v_u in updates.items():
                if d_cur.get(k_u) != v_u:
                    d_cur[k_u] = v_u
                    d_ch = True
            if d_ch:
                rec[field] = d_cur
                ch = True
        dropped_arch = reconciled_state.get("dropped_reconciled_archives") if isinstance(reconciled_state, dict) else None
        if isinstance(dropped_arch, set) and dropped_arch and isinstance(rec.get("reconciled_archives"), dict):
            ra_cur = dict(rec["reconciled_archives"])
            ra_ch = False
            for da in dropped_arch:
                if da in ra_cur:
                    del ra_cur[da]
                    ra_ch = True
            if ra_ch:
                rec["reconciled_archives"] = ra_cur
                ch = True
        if audited_living:
            if not isinstance(rec.get("reconciled_living_hashes"), dict):
                rec["reconciled_living_hashes"] = {}
                ch = True
            if rec.get("reconciled_living_ok") is not True:
                rec["reconciled_living_ok"] = True
                ch = True
        elif clear_liv_ok and not audited_living and rec.get("reconciled_living_ok") is True:
            rec["reconciled_living_ok"] = False
            ch = True
        if clear_unverified_prod:
            if rec.get("unverified_prod_hashes"):
                rec["unverified_prod_hashes"] = {}
                ch = True
        elif unver_updates:
            u_cur = dict(rec.get("unverified_prod_hashes") or {}) if isinstance(rec.get("unverified_prod_hashes"), dict) else {}
            u_ch = False
            for k_u, v_u in unver_updates.items():
                if u_cur.get(k_u) != v_u:
                    u_cur[k_u] = v_u
                    u_ch = True
            if u_ch:
                rec["unverified_prod_hashes"] = u_cur
                ch = True
        if mark_stop_completed:
            eff_tfp_p = str(turn_transcript_fp or rec.get("turn_transcript_fp") or "")
            eff_unver_p = bool(unverified_prod_files or not include_prod) if is_unverified is None else is_unverified
            had_turn_fields = bool(
                rec.get("cur_turn_write_paths")
                or rec.get("cur_turn_had_exec")
                or rec.get("cur_turn_had_write_or_commit")
                or rec.get("stop_blocked_hashes")
                or rec.get("stop_blocked_head")
                or any(k in rec for k in _TURN_RECEIPT_CLEAR_KEYS)
            )
            if _record_stop_boundary(
                rec, stop_head=stop_head, stop_dirty=stop_dirty, eff_tfp=eff_tfp_p, is_unverified=eff_unver_p,
                verified_ref=verified_ref,
            ) or had_turn_fields:
                rec["cur_turn_write_paths"] = []
                rec["cur_turn_had_exec"] = False
                rec["cur_turn_had_write_or_commit"] = False
                rec["stop_blocked_hashes"] = {}
                rec["stop_blocked_head"] = ""
                _clear_turn_receipt_fields(rec)
                ch = True
        return ch

    _update_guard_session_receipt(repo_root, session_id, _mut_persist)


def _has_overflowed_turn_unverified_edit(repo_root: Path | None, session_id: str) -> bool:
    """True when a >4MB single-turn tail dropped the turn's user prompt and earlier code edits from transcript."""
    if repo_root is None or not session_id:
        return False
    srec = _read_guard_session_receipt(repo_root, session_id)
    if not isinstance(srec, dict) or srec.get("stop_completed") is True:
        return False
    for raw_p in (srec.get("cur_turn_write_paths") or []):
        if isinstance(raw_p, str):
            ps = raw_p.strip().lower()
            if ps and not (ps.endswith(DOC_SUFFIXES) or Path(ps).name == ".openspec.yaml"):
                return True
    if srec.get("cur_turn_had_write_or_commit") or srec.get("cur_turn_had_exec"):
        cur_dirty = _git_dirty_files(repo_root)
        if cur_dirty:
            baseline = {str(x) for x in (srec.get("baseline_dirty") or []) if isinstance(x, str)}
            unchanged_base = _unchanged_baseline_dirty(repo_root, srec, baseline, cur_dirty)
            rec_prod = srec.get("reconciled_prod_hashes") if isinstance(srec.get("reconciled_prod_hashes"), dict) else {}
            for rel in cur_dirty - unchanged_base:
                if _is_reconcile_noise(rel, repo_root=repo_root):
                    continue
                rl = rel.strip().lower()
                if rl.endswith(DOC_SUFFIXES) or Path(rl).name == ".openspec.yaml":
                    continue
                if _file_sha256(repo_root / rel) != rec_prod.get(rel):
                    return True
    return False


def _collect_turn_edited_files(
    entries: list[dict], cwd: str | Path | None = None, *, commit_flag: list[bool] | None = None
) -> set[str]:
    """Collect non-doc file paths edited in the current turn (works uniformly in both managed and unmanaged repos)."""
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    turn = entries[start + 1 :]
    failed_ids = _collect_failed_call_ids(turn)
    call_outputs = _collect_call_outputs(turn)
    base_cwd = (_safe_resolve(Path(str(cwd))) or Path(str(cwd))) if cwd else None
    base_repo = _find_repo_root(base_cwd) if base_cwd is not None else None
    out: set[str] = set()
    ran_commit = False

    def _add_path(raw: str, cur_cwd: Path | None) -> None:
        ps = raw.strip()
        if not ps or ps == "<inline-script-write>":
            out.add("__TURN_EDITED__")
            return
        if ps.lower().endswith(DOC_SUFFIXES) or Path(ps).name == ".openspec.yaml":
            return
        p = Path(_expand_tilde(ps))
        if not p.is_absolute() and cur_cwd is not None:
            p = cur_cwd / p
        rp = _safe_resolve(p) or p
        if base_repo is not None:
            rr = _safe_resolve(base_repo) or base_repo
            try:
                out.add(rp.relative_to(rr).as_posix())
                return
            except ValueError:
                pass
        out.add(str(rp))

    def _rec(name: str, args: object, cid: str | None) -> None:
        if name == "exec":
            for sn, sa in _extract_codex_exec_calls(args):
                _rec(sn, sa, cid)
            return
        if cid and (cid in failed_ids or (cid in call_outputs and HOOK_DENY_OUTPUT_RE.search(call_outputs[cid]))):
            return
        parsed = _parse_args(args)
        t_cwd = _tool_cwd(parsed, base_cwd) or base_cwd
        if _is_mcp_apply_edits(name) or _is_edit_tool(name, parsed):
            for p_raw in _extract_edited_paths(name, args):
                _add_path(p_raw, t_cwd)
            return
        if _is_run_tool(name):
            cmd = _command_of(parsed) if name in RUN_TOOLS else None
            if cmd:
                nonlocal ran_commit
                if re.search(r"\bgit\b(?:\s+-[A-Za-z]+(?:\s+\S+)?)*\s+(?:commit|merge|rebase|cherry-pick|revert|am)\b", cmd):
                    ran_commit = True
                for _, tgt in _filter_container_dir_updates(
                    [(m_op, tgt) for m_op, tgt in extract_shell_write_targets(cmd, cwd=t_cwd, repo_root=base_repo) if m_op != "archive"],
                    t_cwd,
                ):
                    _add_path(tgt, t_cwd)

    for kind, a, b, cid in _iter_turn_events(turn):
        if kind == "tool":
            _rec(str(a), b, cid)
    if commit_flag is not None:
        commit_flag.append(ran_commit)
    return out


def _sync_unverified_edit_receipt(
    verif_root: Path | None,
    session_id: str,
    *,
    unverified_files: set[str] | None = None,
    clear: bool = False,
    turn_committed: bool = False,
    mark_stop_completed: bool = True,
    turn_transcript_fp: str = "",
    verified_ref: tuple[str, dict[str, str]] | None = None,
    keep_clean_paths: set[str] | None = None,
) -> None:
    """Persist or clear `unverified_prod_hashes` without requiring a spec-managed baseline (works in unmanaged & warn-mode repos)."""
    if verif_root is None or not session_id:
        return
    srec_hint = _read_guard_session_receipt(verif_root, session_id)
    srec_hint = srec_hint if isinstance(srec_hint, dict) else {}
    unver_set: dict[str, str] = {}
    unver_drop: set[str] = set()
    if not clear and unverified_files:
        resolved_files: set[str] = set()
        opaque_pending = False
        for rel in sorted(unverified_files):
            if rel == "__TURN_EDITED__":
                opaque_pending = True
            else:
                resolved_files.add(rel)
        cur_dirty = _git_dirty_files(verif_root)
        if opaque_pending:
            if isinstance(cur_dirty, set):
                base_dirty = {str(x) for x in (srec_hint.get("baseline_dirty") or []) if isinstance(x, str)}
                unchanged = _unchanged_baseline_dirty(verif_root, srec_hint, base_dirty, cur_dirty) if base_dirty else set()
                dirty_non_doc = {
                    r for r in (cur_dirty - unchanged)
                    if not (r.lower().endswith(DOC_SUFFIXES) or Path(r).name.lower() == ".openspec.yaml" or _is_reconcile_noise(r, repo_root=verif_root))
                }
                if dirty_non_doc:
                    resolved_files.update(dirty_non_doc)
                elif not resolved_files and turn_committed:
                    cur_head = read_git_head_fast(verif_root)
                    unver_set["__TURN_EDITED__"] = f"head:{cur_head}" if cur_head else "1"
            elif not resolved_files:
                unver_set["__TURN_EDITED__"] = "1"
        rr_ver = _safe_resolve(verif_root) or verif_root
        for rel in sorted(resolved_files):
            if isinstance(cur_dirty, set) and not turn_committed:
                p_chk = Path(rel) if Path(rel).is_absolute() else (verif_root / rel)
                rp_chk = _safe_resolve(p_chk) or p_chk
                try:
                    rel_chk = rp_chk.relative_to(rr_ver).as_posix()
                except ValueError:
                    rel_chk = rel
                if rel_chk not in cur_dirty and not (keep_clean_paths and (rel in keep_clean_paths or rel_chk in keep_clean_paths)):
                    unver_drop.add(rel)
                    continue
            p = Path(rel) if Path(rel).is_absolute() else (verif_root / rel)
            unver_set[rel] = _file_sha256(p) or "__DELETED__"

    stop_head_u = ""
    stop_dirty_u: dict[str, str] = {}
    if mark_stop_completed and _find_git_worktree_root(verif_root) is not None:
        stop_head_u = read_git_head_fast(verif_root)
        cur_d_u = _git_dirty_files(verif_root)
        if isinstance(cur_d_u, set):
            hint_u = srec_hint.get("turn_start_wt_oids") if isinstance(srec_hint.get("turn_start_wt_oids"), dict) else None
            stop_dirty_u = _git_dirty_hashes(verif_root, cur_d_u, expected_oids=hint_u)

    def _mut_unver(rec: dict) -> bool:
        ch = False
        unver = dict(rec.get("unverified_prod_hashes") or {}) if isinstance(rec.get("unverified_prod_hashes"), dict) else {}
        if clear:
            if unver:
                unver = {}
                ch = True
            if mark_stop_completed:
                eff_tfp_u = str(turn_transcript_fp or rec.get("turn_transcript_fp") or "")
                had_tf_u = bool(rec.get("cur_turn_write_paths") or any(k in rec for k in _TURN_RECEIPT_CLEAR_KEYS))
                if _record_stop_boundary(
                    rec, stop_head=stop_head_u, stop_dirty=stop_dirty_u, eff_tfp=eff_tfp_u, is_unverified=False
                ) or had_tf_u:
                    rec["cur_turn_write_paths"] = []
                    _clear_turn_receipt_fields(rec)
                    ch = True
        elif unverified_files:
            for d_rel in unver_drop:
                if d_rel in unver:
                    del unver[d_rel]
                    ch = True
            for k_rel, h_val in unver_set.items():
                if unver.get(k_rel) != h_val:
                    unver[k_rel] = h_val
                    ch = True
            if mark_stop_completed:
                eff_tfp_u = str(turn_transcript_fp or rec.get("turn_transcript_fp") or "")
                had_tf_u = bool(rec.get("cur_turn_write_paths") or any(k in rec for k in _TURN_RECEIPT_CLEAR_KEYS))
                if _record_stop_boundary(
                    rec, stop_head=stop_head_u, stop_dirty=stop_dirty_u, eff_tfp=eff_tfp_u, is_unverified=True,
                    verified_ref=verified_ref,
                ) or had_tf_u:
                    rec["cur_turn_write_paths"] = []
                    _clear_turn_receipt_fields(rec)
                    ch = True
        if ch:
            rec["unverified_prod_hashes"] = unver
        return ch

    _update_guard_session_receipt(verif_root, session_id, _mut_unver)


def _srec_has_pending_unverified_on_disk(repo_root: Path, srec: dict) -> bool:
    unver = srec.get("unverified_prod_hashes")
    if not isinstance(unver, dict) or not unver:
        return False
    for rel, saved_h in unver.items():
        if not (isinstance(rel, str) and isinstance(saved_h, str) and saved_h):
            continue
        if rel == "__TURN_EDITED__":
            if saved_h.startswith("head:"):
                if read_git_head_fast(repo_root) == saved_h[5:]:
                    return True
                continue
            return True
        p = Path(rel) if Path(rel).is_absolute() else (repo_root / rel)
        if (_file_sha256(p) or "__DELETED__") == saved_h:
            return True
    return False


def _has_pending_unverified_edit(repo_root: Path | None, session_id: str) -> bool:
    """True when a prior neutral or Stop-retried turn left an unverified code edit still present on disk."""
    if repo_root is None or not session_id:
        return False
    srec = _read_guard_session_receipt(repo_root, session_id)
    return isinstance(srec, dict) and _srec_has_pending_unverified_on_disk(repo_root, srec)


def _extract_archive_mv_dest(seg: str, cur_cwd: Path | None, *, require_exists: bool = True) -> Path | None:
    """Resolve archive destination directory for `mv`, `git mv`, and `git -C <dir> mv`."""
    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg))
    if not toks:
        return None
    prog = Path(toks[0]).name
    eff_cwd = cur_cwd
    if prog == "git":
        sub = _git_subcommand_with_cwd(toks, cur_cwd)
        if not sub or sub[0] != "mv":
            return None
        args, eff_cwd = sub[1], sub[2]
    elif prog == "mv":
        args = toks[1:]
    else:
        return None
    pos = _non_flag_args(args)
    if len(pos) < 2:
        return None
    dst_raw = _expand_tilde(pos[-1])
    dst_p = Path(dst_raw)
    if not dst_p.is_absolute() and eff_cwd is not None:
        dst_p = eff_cwd / dst_p
    if dst_p.name == "archive":
        cand = dst_p / Path(pos[-2]).name
        if not require_exists:
            return cand
        if dst_p.is_dir() and cand.is_dir():
            return cand
    if not require_exists:
        return dst_p
    return dst_p if dst_p.is_dir() else None


def _check_archived_change_completeness(arch_dirs: list[Path], repo_root: Path | None) -> str | None:
    mod = _load_spec_check()
    if mod is None:
        return None
    for ad in arch_dirs:
        if not ad.is_dir():
            continue
        eff_root = _find_managed_root(ad) or repo_root
        if hasattr(mod, "change_deltas_merged"):
            try:
                unmerged = mod.change_deltas_merged(ad, repo_root=eff_root)
                if unmerged:
                    return (
                        f"Blocked archive of `{ad.name}`: delta capability spec(s) {', '.join(unmerged)} "
                        "were NOT merged into living specs. Restore from archive, run `spec_check.py merge --write` "
                        "and `spec_check.py audit`, then re-archive."
                    )
            except Exception:
                pass
        if hasattr(mod, "drift_report"):
            try:
                dfindings, _ = mod.drift_report(ad, repo_root=eff_root, git_base=None, auto_git=False)
                hard = [f for f in dfindings if f.startswith(("ESCALATE", "UNCOVERED_REQ:"))]
                if hard:
                    return (
                        f"Blocked archive of `{ad.name}`: unresolved drift items remain ({'; '.join(hard[:3])}). "
                        "Complete or split them out before archiving."
                    )
            except Exception:
                pass
    return None


# ---- Active Harness turn scanner & gate evaluator ------------------------------------------

def _scan_turn_harness_events(entries: list[dict], cwd: str | None) -> dict[str, object]:
    """Scan the current turn's tool calls using shared `_harness_common.extract_shell_write_targets`."""
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    turn = entries[start + 1 :]
    failed_ids = _collect_failed_call_ids(turn)
    call_outputs = _collect_call_outputs(turn)
    drift_ok_ids = _collect_drift_report_ids(call_outputs)
    cwd_path = (_safe_resolve(Path(cwd)) or Path(cwd)) if cwd else None
    repo_root = _find_managed_root(cwd_path) if cwd_path is not None else None
    repo_root_res = _safe_resolve(repo_root) if repo_root is not None else None
    norm_cache: dict[tuple[str, Path | None], str] = {}

    st: dict[str, object] = {
        "start": start,
        "step": 0,
        "last_spec_edit": -1.0,
        "last_spec_check": -1.0,
        "last_living_spec_edit": -1.0,
        "last_code_edit": -1.0,
        "last_merge_write": -1.0,
        "last_archive_mv": -1.0,
        "archive_mv_dests": [],
        "last_audit": -1.0,
        "audit_targets": [],
        "last_index_check": -1.0,
        "last_spec_drift": -1.0,
        "last_sync_edit": -1.0,
        "edited_delta_spec": False,
        "transcript_text": "",
        "agent_emergencies": set(),
        "edited_code_paths": set(),
        "edited_prod_files": set(),
        "edited_signal_files": set(),
        "turn_created_proposals": set(),
        "had_any_tool": False,
    }
    pty_session_cwds: dict[str, Path] = {}
    persistent_cwd: list[Path | None] = [cwd_path]
    session_repo_root = _safe_resolve(_find_repo_root(cwd_path)) if cwd_path is not None else None
    git_common_cache: dict[str, Path | None] = {}

    def _cached_git_common(p: Path | None) -> Path | None:
        if p is None:
            return None
        cur = p
        while not cur.exists() and cur != cur.parent:
            cur = cur.parent
        if cur.is_file():
            cur = cur.parent
        res = _safe_resolve(cur) or cur
        key = str(res)
        if key not in git_common_cache:
            gd = _git_common_dir_path(res) if res.is_dir() else None
            git_common_cache[key] = (_safe_resolve(gd) or gd) if gd is not None else None
        return git_common_cache[key]

    session_git_common = _cached_git_common(session_repo_root)

    def _is_in_session_workspace(target_p: Path | None) -> bool:
        if session_repo_root is None or target_p is None:
            return True
        if session_git_common is not None:
            return _cached_git_common(target_p) == session_git_common
        cur = target_p
        tail: list[str] = []
        while not cur.exists() and cur != cur.parent:
            tail.append(cur.name)
            cur = cur.parent
        tr = _safe_resolve(cur) or cur
        for part in reversed(tail):
            tr = tr / part
        if tr == session_repo_root:
            return True
        for base, child in ((session_repo_root, tr), (tr, session_repo_root)):
            try:
                child.relative_to(base)
                return True
            except ValueError:
                pass
        return False

    def _ensure_root(raw_p: str, active_cwd: Path | None) -> Path | None:
        nonlocal repo_root, repo_root_res
        if repo_root is not None:
            return repo_root
        p = Path(_expand_tilde(raw_p.strip("<>'\"")))
        if not p.is_absolute() and active_cwd is not None:
            p = active_cwd / p
        found = _find_managed_root(p)
        if found is not None and _is_in_session_workspace(found):
            repo_root = found
            repo_root_res = _safe_resolve(found)
            norm_cache.clear()
        return repo_root

    def _cached_rel(raw_p: str, rr: Path | None, eff_cwd: Path | None) -> str:
        key = (raw_p, eff_cwd)
        if key not in norm_cache:
            norm_cache[key] = _norm_rel_path(raw_p, rr, eff_cwd, repo_root_res=repo_root_res)
        return norm_cache[key]

    def _record_path_edit(raw_p: str, at_step: float, active_cwd: Path | None) -> bool:
        norm_p = raw_p.strip("<>'\"").replace("\\", "/")
        if not norm_p or norm_p == "<inline-script-write>":
            return False
        eff_cwd = active_cwd
        if (
            eff_cwd is not None
            and cwd_path is not None
            and eff_cwd != cwd_path
            and not Path(_expand_tilde(norm_p)).is_absolute()
            and not (eff_cwd / norm_p).exists()
            and (cwd_path / norm_p).exists()
        ):
            eff_cwd = cwd_path
        p_ws_chk = Path(_expand_tilde(norm_p))
        if not p_ws_chk.is_absolute() and eff_cwd is not None:
            p_ws_chk = eff_cwd / p_ws_chk
        if session_repo_root is not None and not _is_in_session_workspace(p_ws_chk):
            return False
        rr = _ensure_root(norm_p, eff_cwd)
        rel_p = _cached_rel(norm_p, rr, eff_cwd)
        if ".harness/emergency" in norm_p:
            st["agent_emergencies"].add(rel_p or _strip_dot_slash(norm_p))
        if rr is not None:
            if not rel_p:
                return False
            is_chg_spec = bool(CHANGE_SPEC_REL_RE.match(rel_p))
            is_chg_mem = bool(CHANGE_MEMORY_REL_RE.match(rel_p))
            is_chg_delta = bool(CHANGE_DELTA_SPEC_REL_RE.match(rel_p))
        else:
            is_chg_spec = bool(CHANGE_SPEC_PATH_RE.search(norm_p))
            is_chg_mem = bool(CHANGE_MEMORY_PATH_RE.search(norm_p))
            is_chg_delta = bool(CHANGE_DELTA_SPEC_PATH_RE.search(norm_p))
        if is_chg_spec:
            if not is_chg_mem:
                st["last_spec_edit"] = max(st["last_spec_edit"], at_step)
            if is_chg_delta:
                st["edited_delta_spec"] = True
            return True
        if _is_living_spec_path(norm_p, rr, active_cwd, repo_root_res=repo_root_res):
            st["last_living_spec_edit"] = max(st["last_living_spec_edit"], at_step)
            return True
        if _is_high_signal_sync_path(rel_p):
            st["edited_signal_files"].add(rel_p)
            st["last_sync_edit"] = max(st["last_sync_edit"], at_step)
        if _is_prod_source_path(rel_p, repo_root=rr):
            st["edited_prod_files"].add(rel_p)
            st["last_sync_edit"] = max(st["last_sync_edit"], at_step)
        if not rel_p.lower().endswith(DOC_SUFFIXES) and not rel_p.lower().endswith(BACKUP_SUFFIXES):
            st["last_code_edit"] = max(st["last_code_edit"], at_step)
            st["edited_code_paths"].add(rel_p)
        return False

    def inspect_cmd(
        cmd: str, failed: bool, call_id: str | None = None, base_cwd: Path | None = None,
        pty_sid: str | None = None, _depth: int = 0,
    ) -> None:
        if _depth > 3:
            return
        hook_denied = bool(call_id and call_id in call_outputs and HOOK_DENY_OUTPUT_RE.search(call_outputs[call_id]))
        allow_drift_only = failed and bool(call_id and call_id in drift_ok_ids) and not hook_denied
        if failed and not allow_drift_only:
            return
        start_cwd = pty_session_cwds[pty_sid] if (pty_sid and pty_sid in pty_session_cwds) else (base_cwd if base_cwd is not None else cwd_path)
        trace, _ = _analyze_cmd_trace(cmd, cwd=start_cwd, repo_root=repo_root)
        if start_cwd is not None and cwd_path is not None and start_cwd != cwd_path:
            if any(isinstance(e.get("cwd"), Path) and not e["cwd"].is_dir() for e in trace):
                alt_trace, _ = _analyze_cmd_trace(cmd, cwd=cwd_path, repo_root=repo_root)
                if alt_trace and all(not isinstance(e.get("cwd"), Path) or e["cwd"].is_dir() for e in alt_trace):
                    start_cwd = cwd_path
                    trace = alt_trace
        out_txt = call_outputs.get(call_id) if (call_id and call_id in call_outputs) else None
        last_cwd = start_cwd
        prev_sep = ""
        prev_was_false = False

        for seg_idx, entry in enumerate(trace):
            seg_step = st["step"] + seg_idx * 0.001
            seg_clean = str(entry["seg_clean"])
            sep_after = str(entry["sep_after"])
            cur_cwd = entry["cwd"] if isinstance(entry.get("cwd"), Path) else last_cwd
            last_cwd = cur_cwd
            if not seg_clean.strip():
                prev_sep = sep_after
                continue
            if prev_sep == "&&" and prev_was_false:
                prev_sep = sep_after
                continue
            if entry.get("had_false"):
                prev_sep = sep_after
                prev_was_false = True
                continue

            toks_s = [str(t) for t in (entry.get("tokens") or [])]
            nested_scripts = _extract_nested_shell_scripts(toks_s)
            if nested_scripts:
                for ns in nested_scripts:
                    inspect_cmd(ns, False, call_id=None, base_cwd=cur_cwd, _depth=_depth + 1)

            spec_parsed = _parse_spec_tool_segment(seg_clean)
            spec_kind = spec_parsed[0] if spec_parsed is not None else None
            masked_exit = sep_after in ("|", "||")
            if allow_drift_only:
                if spec_kind == "drift" and _spec_output_satisfies("drift", out_txt, masked_exit):
                    st["last_spec_drift"] = max(st["last_spec_drift"], seg_step)
                prev_sep, prev_was_false = sep_after, False
                continue

            arch_kind = _archive_segment_kind(seg_clean, cur_cwd)
            if arch_kind == "mv":
                dest_p: Path | None = None
                for cand_cwd in (cur_cwd, cwd_path, repo_root):
                    if cand_cwd is None:
                        continue
                    dest_p = _extract_archive_mv_dest(seg_clean, cand_cwd, require_exists=True)
                    if dest_p is not None:
                        break
                dest_lex = _extract_archive_mv_dest(seg_clean, cur_cwd or cwd_path or repo_root, require_exists=False)
                arch_target_p = dest_p if dest_p is not None else (dest_lex if dest_lex is not None else cur_cwd)
                if _is_in_session_workspace(arch_target_p):
                    st["last_archive_mv"] = max(st["last_archive_mv"], seg_step)
                    if dest_p is not None:
                        if repo_root is None:
                            _ensure_root(str(dest_p), None)
                        if dest_p not in st["archive_mv_dests"]:
                            st["archive_mv_dests"].append(dest_p)
                prev_sep, prev_was_false = sep_after, False
                continue
            if arch_kind == "mkdir":
                prev_sep, prev_was_false = sep_after, False
                continue
            if spec_parsed is not None and spec_kind is not None:
                _, pos_ps, specs_ps, opt_ps = spec_parsed

                def _resolve_spec_paths(raws: list[str]) -> list[Path]:
                    out_ps: list[Path] = []
                    for raw_sa in raws:
                        sp_a = Path(_expand_tilde(raw_sa.strip("<>'\"")))
                        if not sp_a.is_absolute() and cur_cwd is not None:
                            sp_a = cur_cwd / sp_a
                        out_ps.append(sp_a)
                    return out_ps

                if spec_kind == "merge_write":
                    chk_ps = _resolve_spec_paths(specs_ps or pos_ps or opt_ps)
                    spec_in_ws = any(_is_in_session_workspace(p) for p in chk_ps) if chk_ps else _is_in_session_workspace(cur_cwd)
                elif spec_kind in ("validate", "drift"):
                    if pos_ps:
                        spec_in_ws = all(_is_in_session_workspace(p) for p in _resolve_spec_paths(pos_ps))
                    elif specs_ps or opt_ps:
                        spec_in_ws = any(_is_in_session_workspace(p) for p in _resolve_spec_paths(specs_ps or opt_ps))
                    else:
                        spec_in_ws = _is_in_session_workspace(cur_cwd)
                else:
                    chk_ps = _resolve_spec_paths(pos_ps or specs_ps or opt_ps)
                    spec_in_ws = any(_is_in_session_workspace(p) for p in chk_ps) if chk_ps else _is_in_session_workspace(cur_cwd)
                if not spec_in_ws:
                    prev_sep, prev_was_false = sep_after, False
                    continue
                if repo_root is None and _ensure_root(".", cur_cwd) is None:
                    for raw_sa in (*specs_ps, *pos_ps, *opt_ps):
                        if _ensure_root(raw_sa, cur_cwd) is not None:
                            break
                if spec_kind == "init":
                    m_init = re.search(r"\binit\s+([^\s'\";&|]+)", seg_clean)
                    if m_init and not m_init.group(1).startswith("-"):
                        st["turn_created_proposals"].add(m_init.group(1))
                elif _spec_output_satisfies(spec_kind, out_txt, masked_exit):
                    key_map = {
                        "merge_write": "last_merge_write", "validate": "last_spec_check",
                        "drift": "last_spec_drift", "audit": "last_audit", "check_indexes": "last_index_check",
                    }
                    if spec_kind in key_map:
                        k = key_map[spec_kind]
                        st[k] = max(st[k], seg_step)
                        if spec_kind == "audit":
                            a_ps = _resolve_spec_paths(pos_ps)
                            if a_ps:
                                st["audit_targets"].extend(a_ps)
                            elif cur_cwd is not None:
                                st["audit_targets"].append(cur_cwd)
                prev_sep, prev_was_false = sep_after, False
                continue

            reverted_raw = _extract_git_head_revert_paths_from_seg(seg_clean, cur_cwd)
            if reverted_raw:
                for rv in reverted_raw:
                    rr = _ensure_root(rv, cur_cwd)
                    r_rel = _cached_rel(rv, rr, cur_cwd)
                    if r_rel:
                        pref_r = "" if r_rel == "." else (r_rel.rstrip("/") + "/")
                        for key_set in ("edited_prod_files", "edited_signal_files", "edited_code_paths"):
                            st[key_set] = {
                                x for x in st[key_set]
                                if not (x == r_rel or r_rel == "." or x.startswith(pref_r))
                            }
                prev_sep, prev_was_false = sep_after, False
                continue

            writes = _filter_container_dir_updates(
                [w for w in (entry.get("writes") or []) if isinstance(w, tuple) and w[0] != "archive"],
                cur_cwd,
            )
            if writes:
                is_in_place = bool(re.match(r"^\s*(?:sed|gsed|perl|patch)\b", seg_clean))
                matched_spec = False
                for _, raw_t in writes:
                    if _record_path_edit(str(raw_t), seg_step, cur_cwd):
                        matched_spec = True
                    if not is_in_place:
                        rr_t = repo_root or _find_managed_root(cur_cwd)
                        rel_t = _cached_rel(str(raw_t), rr_t, cur_cwd)
                        m_pt = re.match(r"^((?:openspec/|specs/)?changes/([^/]+))/proposal\.md$", rel_t or "", re.I)
                        if m_pt and m_pt.group(2).lower() != "archive":
                            st["turn_created_proposals"].add(m_pt.group(1))
                            st["turn_created_proposals"].add(m_pt.group(2))
                if not matched_spec:
                    st["last_code_edit"] = max(st["last_code_edit"], seg_step)
            prev_sep, prev_was_false = sep_after, False

        if pty_sid and last_cwd is not None:
            pty_session_cwds[pty_sid] = last_cwd
        if last_cwd is not None and _depth == 0:
            persistent_cwd[0] = last_cwd

    def record(name: str, args: object, call_id: str | None = None) -> None:
        if name == "exec":
            for sub_name, sub_args in _extract_codex_exec_calls(args):
                record(sub_name, sub_args, call_id)
            return
        failed = bool(call_id and call_id in failed_ids)
        parsed = _parse_args(args)
        has_explicit_cwd = isinstance(parsed, dict) and any(
            isinstance(parsed.get(k), str) and str(parsed.get(k)).strip() for k in ("workdir", "Cwd", "cwd")
        )
        eff_cwd = _tool_cwd(parsed, cwd_path) if has_explicit_cwd else (persistent_cwd[0] if name == "Bash" else cwd_path)
        pty_sid = str(parsed.get("session_id") or "") if isinstance(parsed, dict) and name in ("exec_command", "write_stdin") else ""
        if _is_edit_tool(name, parsed):
            if not failed:
                is_create = name in ("Write", "write_file", "write_to_file", "create_file")
                for p in _extract_edited_paths(name, parsed):
                    _record_path_edit(p, st["step"], eff_cwd)
                    if is_create:
                        rr_p = repo_root or _find_managed_root(eff_cwd)
                        rel_pr = _cached_rel(p, rr_p, eff_cwd)
                        m_pr = re.match(r"^((?:openspec/|specs/)?changes/([^/]+))/proposal\.md$", rel_pr or "", re.I)
                        if m_pr and m_pr.group(2).lower() != "archive":
                            st["turn_created_proposals"].add(m_pr.group(1))
                            st["turn_created_proposals"].add(m_pr.group(2))
            if _is_mcp_apply_edits(name) and isinstance(parsed, dict):
                vcmd = parsed.get("verify")
                if isinstance(vcmd, str) and vcmd.strip():
                    inspect_cmd(vcmd, failed, call_id=call_id, base_cwd=eff_cwd)
        elif _is_mcp_run_checks(name) and isinstance(parsed, dict):
            raw_cmds = parsed.get("commands")
            if isinstance(raw_cmds, str):
                try:
                    raw_cmds = json.loads(raw_cmds)
                except json.JSONDecodeError:
                    raw_cmds = []
            for item in raw_cmds or []:
                cstr = item.get("command") if isinstance(item, dict) else (item if isinstance(item, str) else None)
                c_cwd = _tool_cwd(item, eff_cwd) if isinstance(item, dict) else eff_cwd
                if isinstance(cstr, str) and cstr.strip():
                    inspect_cmd(cstr, failed, call_id=call_id, base_cwd=c_cwd)
        elif name in RUN_TOOLS:
            cmd = _command_of(parsed)
            if cmd:
                inspect_cmd(cmd, failed, call_id=call_id, base_cwd=eff_cwd, pty_sid=pty_sid or None)

    for kind, a, b, cid in _iter_turn_events(turn):
        st["step"] += 1
        if kind == "tool":
            st["had_any_tool"] = True
            record(str(a), b, cid)
        else:
            st["transcript_text"] = str(a)

    if repo_root is None and st["archive_mv_dests"]:
        for ad in st["archive_mv_dests"]:
            found_r = _find_managed_root(ad)
            if found_r is not None:
                repo_root = found_r
                break
    st["repo_root"] = repo_root
    return st


def active_harness_block_reason(
    entries: list[dict],
    final_text: str | None = None,
    cwd: str | None = None,
    session_id: str = "",
    persist_on_allow: bool = True,
    *,
    unverified_edit: bool = False,
    ran_verify: bool = False,
    retry_pass: bool = False,
    transcript_path: Path | None = None,
    verified_ref: tuple[str, dict[str, str]] | None = None,
) -> str | None:
    """Check Active Harness Stop-hook gates & persist reconciled git state uniformly across turns."""
    st = _scan_turn_harness_events(entries, cwd)
    repo_root: Path | None = st["repo_root"]
    last_spec_edit = float(st["last_spec_edit"])
    last_spec_check = float(st["last_spec_check"])
    last_living_spec_edit = float(st["last_living_spec_edit"])
    last_code_edit = float(st["last_code_edit"])
    last_merge_write = float(st["last_merge_write"])
    last_archive_mv = float(st["last_archive_mv"])
    archive_mv_dests: list[Path] = st["archive_mv_dests"]
    last_audit = float(st["last_audit"])
    audit_targets: list[Path] = st["audit_targets"]
    last_index_check = float(st["last_index_check"])
    last_spec_drift = float(st["last_spec_drift"])
    last_sync_edit = float(st["last_sync_edit"])
    edited_delta_spec = bool(st["edited_delta_spec"])
    agent_emergencies: set[str] = st["agent_emergencies"]
    edited_code_paths: set[str] = st["edited_code_paths"]
    edited_prod_files: set[str] = st["edited_prod_files"]
    edited_signal_files: set[str] = st["edited_signal_files"]

    idx_ok = (not _has_spec_index(repo_root)) or (last_index_check >= max(0.0, last_merge_write, last_living_spec_edit))
    audited_living = last_audit >= max(0.0, last_merge_write, last_living_spec_edit) and idx_ok
    merged_living = last_merge_write >= 0

    arch_err: str | None = None
    if last_archive_mv >= 0 and archive_mv_dests and not _emergency_active(repo_root, agent_emergencies):
        arch_err = _check_archived_change_completeness(archive_mv_dests, repo_root)
        if arch_err and not retry_pass:
            return arch_err

    same_turn_created_proposals: set[str] = set()
    if repo_root is not None and session_id and not _emergency_active(repo_root, agent_emergencies):
        srec_inv = _read_guard_session_receipt(repo_root, session_id)
        if isinstance(srec_inv, dict) and (
            (st["had_any_tool"] and srec_inv.get("stop_completed") is not True)
            or bool(srec_inv.get("tainted_proposal_decs"))
        ):
            t_map_stop: dict[str, list[str]] = {}
            prop_inv_err, disk_created_props = _check_same_turn_proposal_invariant(
                repo_root, srec_inv, tainted_out=t_map_stop
            )
            prev_t = srec_inv.get("tainted_proposal_decs") if isinstance(srec_inv.get("tainted_proposal_decs"), dict) else {}
            if t_map_stop != prev_t:
                def _mut_taint(rec: dict) -> bool:
                    if rec.get("tainted_proposal_decs") == t_map_stop:
                        return False
                    rec["tainted_proposal_decs"] = t_map_stop
                    return True
                _update_guard_session_receipt(repo_root, session_id, _mut_taint)
            if prop_inv_err and not retry_pass:
                return prop_inv_err
            if disk_created_props:
                same_turn_created_proposals.update(disk_created_props)
    if st["turn_created_proposals"] and archive_mv_dests:
        pre_props: set[str] = set()
        if repo_root is not None and session_id:
            srec_pre = _read_guard_session_receipt(repo_root, session_id)
            if isinstance(srec_pre, dict) and isinstance(srec_pre.get("preexisting_proposals"), list):
                pre_props = {str(x) for x in srec_pre["preexisting_proposals"]}
        start = int(st["start"])
        prior_blob = json.dumps(entries[:start], ensure_ascii=False) if start > 0 else ""
        for item in st["turn_created_proposals"]:
            if item in pre_props or (prior_blob and item in prior_blob):
                continue
            same_turn_created_proposals.add(item)

    text = final_text if final_text is not None else str(st["transcript_text"])
    claiming = claims_success(text)
    turn_had_sync_edits = last_sync_edit >= 0

    raw_turn_fp = _latest_user_turn_fingerprint(entries, raw_path=transcript_path)
    cur_turn_fp = hashlib.sha256(raw_turn_fp.encode("utf-8")).hexdigest()[:12] if raw_turn_fp else ""
    tp_nonempty = bool(entries) or bool(transcript_path is not None and transcript_path.is_file() and transcript_path.stat().st_size > 0)
    if not cur_turn_fp and tp_nonempty and repo_root is not None and session_id:
        srec_fp = _read_guard_session_receipt(repo_root, session_id)
        if isinstance(srec_fp, dict) and srec_fp.get("last_turn_fp"):
            cur_turn_fp = str(srec_fp["last_turn_fp"])

    git_block: str | None = None
    added_dirty_prod = False
    verified_archive_digests: dict[str, str] = {}
    recon_state: dict[str, object] = {}
    if repo_root is not None and session_id:
        git_block, added_dirty_prod, verified_archive_digests = _git_reconcile_block_reason(
            repo_root, session_id, agent_emergencies,
            last_merge_write=last_merge_write, last_audit=last_audit, last_index_check=last_index_check,
            edited_prod_files=edited_prod_files, edited_signal_files=edited_signal_files,
            archive_mv_dests=archive_mv_dests,
            same_turn_created_proposals=same_turn_created_proposals,
            require_living_audit=claiming,
            turn_ran_any_tool=bool(st["had_any_tool"]),
            cur_turn_fp=cur_turn_fp,
            audit_targets=audit_targets,
            state_sink=recon_state,
        )
    if recon_state.get("living_audit_verified") is False:
        audited_living = False

    is_pure_merge_or_archive = (last_merge_write >= 0 or last_archive_mv >= 0) and not turn_had_sync_edits
    synced_this_turn = edited_delta_spec or is_pure_merge_or_archive or (last_spec_drift >= last_sync_edit and last_spec_drift >= 0)

    def _update_unsynced_watermark(*, exempt_reset: bool = False) -> None:
        if not (persist_on_allow and repo_root is not None and session_id):
            return
        def _mut_wm(rec: dict) -> bool:
            if not rec:
                return False
            if synced_this_turn or exempt_reset:
                if rec.get("unsynced_prod_files") or rec.get("unsynced_code_turns") or rec.get("unsynced_last_turn_fp"):
                    rec["unsynced_prod_files"] = []
                    rec["unsynced_code_turns"] = 0
                    rec["unsynced_last_turn_fp"] = ""
                    return True
                return False
            if edited_prod_files or edited_signal_files:
                prev_p = set(rec.get("unsynced_prod_files", []))
                prev_t = int(rec.get("unsynced_code_turns", 0))
                prev_fp_u = str(rec.get("unsynced_last_turn_fp") or "")
                same_u_turn = bool(cur_turn_fp and cur_turn_fp == prev_fp_u)
                new_p = sorted(prev_p | set(edited_prod_files))
                new_t = prev_t if same_u_turn else (prev_t + 1)
                new_fp = cur_turn_fp or prev_fp_u
                if new_p != rec.get("unsynced_prod_files") or new_t != prev_t or new_fp != prev_fp_u:
                    rec["unsynced_prod_files"] = new_p
                    rec["unsynced_code_turns"] = new_t
                    rec["unsynced_last_turn_fp"] = new_fp
                    return True
                return False
            return False
        _update_guard_session_receipt(repo_root, session_id, _mut_wm)

    if retry_pass:
        if repo_root is not None and session_id and git_block is None and arch_err is None:
            _persist_reconciled_git_state(
                repo_root, session_id, audited_living=audited_living, merged_living=merged_living,
                include_prod=not unverified_edit, verified_archives=verified_archive_digests,
                unverified_prod_files=(edited_prod_files | edited_code_paths) if unverified_edit else None,
                clear_unverified_prod=ran_verify and not unverified_edit,
                reconciled_state=recon_state,
                turn_transcript_fp=cur_turn_fp,
                is_unverified=unverified_edit,
                verified_ref=verified_ref,
            )
            _update_unsynced_watermark()
        return None

    if not claiming:
        if git_block is not None:
            return git_block
        exempt_nc_reset = False
        # Trigger cumulative drift gate on state (hard high-signal edit or >=3 consecutive unsynced code turns) regardless of prose wording
        if repo_root is not None and not synced_this_turn and (edited_prod_files or edited_signal_files):
            srec_nc = _read_guard_session_receipt(repo_root, session_id) if session_id else None
            prev_p_nc = set(srec_nc.get("unsynced_prod_files", [])) if isinstance(srec_nc, dict) else set()
            prev_t_nc = int(srec_nc.get("unsynced_code_turns", 0)) if isinstance(srec_nc, dict) else 0
            prev_fp_nc = str(srec_nc.get("unsynced_last_turn_fp") or "") if isinstance(srec_nc, dict) else ""
            cum_p_nc = prev_p_nc | set(edited_prod_files)
            cum_t_nc = prev_t_nc if (cur_turn_fp and cur_turn_fp == prev_fp_nc) else (prev_t_nc + 1)
            other_prod_nc = cum_p_nc - set(edited_signal_files)
            hard_nc = bool(edited_signal_files and other_prod_nc)
            exempt_nc = bool(SPEC_SYNC_EXEMPT_RE.search(text))
            if _has_active_spec_bearing_change(repo_root, agent_emergencies):
                if (hard_nc or (cum_t_nc >= 3 and bool(cum_p_nc))) and not exempt_nc:
                    return SPEC_SYNC_REASON
            if exempt_nc:
                exempt_nc_reset = True
        if persist_on_allow and repo_root is not None and session_id:
            _persist_reconciled_git_state(
                repo_root, session_id, audited_living=audited_living, merged_living=merged_living,
                include_prod=not unverified_edit, verified_archives=verified_archive_digests,
                unverified_prod_files=(edited_prod_files | edited_code_paths) if unverified_edit else None,
                clear_unverified_prod=ran_verify and not unverified_edit,
                reconciled_state=recon_state,
                turn_transcript_fp=cur_turn_fp,
                is_unverified=unverified_edit,
                verified_ref=verified_ref,
            )
            _update_unsynced_watermark(exempt_reset=exempt_nc_reset)
        return None

    if git_block is not None:
        return git_block
    if added_dirty_prod and not turn_had_sync_edits and last_merge_write < 0 and last_archive_mv < 0:
        last_sync_edit = float(st["step"])
        synced_this_turn = edited_delta_spec or is_pure_merge_or_archive or (last_spec_drift >= last_sync_edit and last_spec_drift >= 0)

    if last_spec_edit >= 0 and last_spec_check < last_spec_edit:
        if not (last_archive_mv >= last_spec_edit or (last_merge_write >= last_spec_edit and last_audit >= last_merge_write)):
            return SPEC_VALIDATE_REASON

    if last_living_spec_edit >= 0:
        if (
            last_audit < last_living_spec_edit
            or (_has_spec_index(repo_root) and last_index_check < last_living_spec_edit)
            or recon_state.get("living_audit_verified") is False
        ):
            return LIVING_SPEC_AUDIT_REASON

    if (last_code_edit >= 0 or added_dirty_prod) and repo_root is not None and _has_open_active_decisions(
        repo_root, agent_emergencies, edited_code_paths | edited_prod_files, same_turn_created_proposals=same_turn_created_proposals
    ):
        return OPEN_DEC_REASON

    if last_merge_write >= 0:
        if (
            last_audit < last_merge_write
            or (_has_spec_index(repo_root) and last_index_check < last_merge_write)
            or recon_state.get("living_audit_verified") is False
        ):
            return ARCHIVE_AUDIT_REASON
    elif last_archive_mv >= 0:
        archived_has_delta = (not archive_mv_dests) or any(
            (ad / "specs").is_dir() and any((ad / "specs").rglob("spec.md"))
            for ad in archive_mv_dests
        )
        if archived_has_delta and not _living_specs_already_reconciled(
            repo_root, session_id, newly_dirty_hint=recon_state.get("newly_dirty"), archive_mv_dests=archive_mv_dests
        ):
            if (
                last_audit < 0
                or (_has_spec_index(repo_root) and last_index_check < 0)
                or recon_state.get("living_audit_verified") is False
            ):
                return ARCHIVE_AUDIT_REASON

    # Cross-turn cumulative Vibe Spec sync gate
    srec_sync = _read_guard_session_receipt(repo_root, session_id) if (repo_root is not None and session_id) else None
    prev_unsynced_prod = set(srec_sync.get("unsynced_prod_files", [])) if isinstance(srec_sync, dict) else set()
    prev_unsynced_turns = int(srec_sync.get("unsynced_code_turns", 0)) if isinstance(srec_sync, dict) else 0
    prev_unsynced_fp = str(srec_sync.get("unsynced_last_turn_fp") or "") if isinstance(srec_sync, dict) else ""
    if repo_root is not None and not synced_this_turn and (last_sync_edit >= 0 or edited_prod_files or edited_signal_files or prev_unsynced_prod):
        cum_prod = prev_unsynced_prod | set(edited_prod_files)
        same_u_claim = bool(cur_turn_fp and cur_turn_fp == prev_unsynced_fp)
        cum_turns = prev_unsynced_turns + (0 if same_u_claim else (1 if (edited_prod_files or edited_signal_files) else 0))
        other_prod = cum_prod - set(edited_signal_files)
        hard_sync = bool(edited_signal_files and other_prod)
        multi_file_sync = len(cum_prod) >= 2 or (cum_turns >= 3 and bool(cum_prod))
        exempt_stated = bool(SPEC_SYNC_EXEMPT_RE.search(text))
        if _has_active_spec_bearing_change(repo_root, agent_emergencies):
            if (hard_sync or multi_file_sync) and not exempt_stated:
                return SPEC_SYNC_REASON
        if persist_on_allow and isinstance(srec_sync, dict) and session_id:
            def _mut_sync_claim(rec: dict) -> bool:
                if not rec:
                    return False
                if exempt_stated:
                    rec["unsynced_prod_files"] = []
                    rec["unsynced_code_turns"] = 0
                    rec["unsynced_last_turn_fp"] = ""
                else:
                    p_live = set(rec.get("unsynced_prod_files", []))
                    t_live = int(rec.get("unsynced_code_turns", 0))
                    fp_live = str(rec.get("unsynced_last_turn_fp") or "")
                    same_live = bool(cur_turn_fp and cur_turn_fp == fp_live)
                    rec["unsynced_prod_files"] = sorted(p_live | set(edited_prod_files))
                    rec["unsynced_code_turns"] = t_live + (0 if same_live else (1 if (edited_prod_files or edited_signal_files) else 0))
                    if edited_prod_files or edited_signal_files:
                        rec["unsynced_last_turn_fp"] = cur_turn_fp or fp_live
                return True
            _update_guard_session_receipt(repo_root, session_id, _mut_sync_claim)
    elif persist_on_allow and synced_this_turn and isinstance(srec_sync, dict) and session_id:
        def _mut_sync_clear(rec: dict) -> bool:
            if rec.get("unsynced_prod_files") or rec.get("unsynced_code_turns") or rec.get("unsynced_last_turn_fp"):
                rec["unsynced_prod_files"] = []
                rec["unsynced_code_turns"] = 0
                rec["unsynced_last_turn_fp"] = ""
                return True
            return False
        _update_guard_session_receipt(repo_root, session_id, _mut_sync_clear)

    if persist_on_allow and repo_root is not None and session_id:
        _persist_reconciled_git_state(
            repo_root, session_id, audited_living=audited_living, merged_living=merged_living, include_prod=True,
            verified_archives=verified_archive_digests, clear_unverified_prod=True,
            reconciled_state=recon_state,
            turn_transcript_fp=cur_turn_fp,
            is_unverified=False,
        )
    return None


def _last_turn_text(entries: list[dict], override: str | None = None) -> str:
    if isinstance(override, str):
        return override
    start_i = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    txt = ""
    for kind, a, _, _ in _iter_turn_events(entries[start_i + 1 :]):
        if kind == "text":
            txt = str(a)
    return txt


def main() -> int:
    is_agy = False
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        is_agy = _is_antigravity(payload)
        cwd = payload.get("cwd") or (payload.get("workspacePaths") or [None])[0]
        guard_mode = read_guard_mode(__file__)
        cwd_root = _find_managed_root(Path(cwd)) if cwd else None
        verif_root = cwd_root or (_find_repo_root(Path(cwd)) if cwd else None)
        block_decision = "continue" if is_agy else "block"

        if is_agy:
            term_reason = payload.get("terminationReason")
            exec_num = payload.get("executionNum", 0)
            is_retry = bool(payload.get("continuationActive") is True or (isinstance(exec_num, int) and exec_num > 0))
            if term_reason and term_reason != "NO_TOOL_CALL" and not is_retry:
                print(json.dumps({"decision": "allow"}))
                return 0
            raw_tp = _resolve_agy_transcript(payload)
            final = None
            sid = str(payload.get("conversationId") or "")
        else:
            is_retry = bool(payload.get("stop_hook_active"))
            raw_tp = payload.get("transcript_path")
            if (not isinstance(raw_tp, str) or not raw_tp.strip()) and payload.get("session_id"):
                raw_tp = _resolve_codex_transcript(str(payload.get("session_id")))
            final = payload.get("last_assistant_message")
            sid = str(payload.get("session_id") or "")

        path = Path(raw_tp) if isinstance(raw_tp, str) and raw_tp.strip() else Path("")
        if not str(path) or not path.is_file():
            if is_agy:
                print(json.dumps({"decision": "allow"}))
            return 0

        entries = _entries(path)
        raw_done_fp = _latest_user_turn_fingerprint(entries, raw_path=path)
        done_tfp = hashlib.sha256(raw_done_fp.encode("utf-8")).hexdigest()[:12] if raw_done_fp else ""
        git_unver_files: set[str] = set()
        post_verif_changed: set[str] = set()
        verified_ref_out: list[tuple[str, dict[str, str]]] = []
        unverified, sb, ran_verify = _eval_verification_state(
            entries, final, cwd=cwd, session_id=sid, verif_root=verif_root,
            git_changed_sink=git_unver_files, post_verif_changed_sink=post_verif_changed,
            verified_ref_sink=verified_ref_out, transcript_path=path,
        )
        verif_ref_snap = verified_ref_out[0] if verified_ref_out else None
        tp_has_bytes = bool(entries) or (path.is_file() and path.stat().st_size > 0)
        if not unverified and not ran_verify and tp_has_bytes and not any(_is_user_prompt(e) for e in entries):
            if _has_overflowed_turn_unverified_edit(verif_root, sid):
                unverified = True
                if claims_success(_last_turn_text(entries, final)):
                    sb = True
        sb_from_pending = False
        if not sb and not ran_verify and _has_pending_unverified_edit(verif_root, sid):
            if claims_verification(_last_turn_text(entries, final)):
                sb = True
                sb_from_pending = True

        def _turn_head_changed() -> bool:
            if verif_root is None or not sid:
                return False
            srec_hc = _read_guard_session_receipt(verif_root, sid)
            th = str(srec_hc.get("last_turn_head") or "") if isinstance(srec_hc, dict) else ""
            ch = read_git_head_fast(verif_root)
            return bool(th and ch and th != ch)

        if is_retry:
            active_harness_block_reason(
                entries, final, cwd=cwd, session_id=sid, persist_on_allow=not unverified,
                unverified_edit=unverified, ran_verify=ran_verify, retry_pass=True, transcript_path=path,
                verified_ref=verif_ref_snap,
            )
            if ran_verify and not unverified:
                _sync_unverified_edit_receipt(verif_root, sid, clear=True, turn_transcript_fp=done_tfp)
            elif unverified:
                c_flag: list[bool] = []
                ed_f = _collect_turn_edited_files(entries, cwd, commit_flag=c_flag) | git_unver_files
                _sync_unverified_edit_receipt(
                    verif_root, sid, unverified_files=ed_f or {"__TURN_EDITED__"},
                    turn_committed=bool(c_flag and c_flag[0]) or _turn_head_changed(),
                    turn_transcript_fp=done_tfp,
                    verified_ref=verif_ref_snap,
                    keep_clean_paths=post_verif_changed,
                )
            if is_agy:
                print(json.dumps({"decision": "allow"}))
            return 0

        review_block = review_needs_refutation(entries, final)
        ah_reason = active_harness_block_reason(
            entries, final, cwd=cwd, session_id=sid, persist_on_allow=not sb and not review_block,
            unverified_edit=unverified, ran_verify=ran_verify, transcript_path=path,
            verified_ref=verif_ref_snap,
        )
        if ah_reason and guard_mode == "warn":
            log_guard_warning("claim-check", ah_reason, mode="warn", hard=False)
            ah_reason = None
            if not sb and not review_block and cwd_root is not None and sid:
                _persist_reconciled_git_state(
                    cwd_root, sid, audited_living=False, include_prod=False, mark_stop_completed=True,
                    turn_transcript_fp=done_tfp, is_unverified=unverified, verified_ref=verif_ref_snap,
                )

        if unverified:
            c_flag2: list[bool] = []
            ed_f2 = _collect_turn_edited_files(entries, cwd, commit_flag=c_flag2) | git_unver_files
            _sync_unverified_edit_receipt(
                verif_root,
                sid,
                unverified_files=ed_f2 or {"__TURN_EDITED__"},
                turn_committed=bool(c_flag2 and c_flag2[0]) or _turn_head_changed(),
                mark_stop_completed=not (sb or ah_reason or review_block),
                turn_transcript_fp=done_tfp,
                verified_ref=verif_ref_snap,
                keep_clean_paths=post_verif_changed,
            )
        elif ran_verify and not sb and not ah_reason and not review_block:
            _sync_unverified_edit_receipt(verif_root, sid, clear=True, turn_transcript_fp=done_tfp)
        elif not sb and not ah_reason and not review_block and verif_root is not None and sid:
            done_h = read_git_head_fast(verif_root) if _find_git_worktree_root(verif_root) is not None else ""
            done_d = _git_dirty_files(verif_root) if done_h else None
            done_wt = _git_dirty_hashes(verif_root, done_d) if isinstance(done_d, set) else {}
            def _mut_done(rec: dict) -> bool:
                eff_tfp = str(done_tfp or rec.get("turn_transcript_fp") or "")
                if not rec:
                    if not (done_h and eff_tfp and cwd_root is None):
                        return False
                    r0_d = _git_all_refs(verif_root)
                    if r0_d:
                        rec["baseline_refs"] = r0_d
                    rec["baseline_ts"] = int(time.time())
                had_tf_d = any(k in rec for k in _TURN_RECEIPT_CLEAR_KEYS)
                ch_d = _record_stop_boundary(
                    rec, stop_head=done_h, stop_dirty=done_wt, eff_tfp=eff_tfp, is_unverified=False
                )
                if ch_d or had_tf_d:
                    _clear_turn_receipt_fields(rec)
                    return True
                return False
            _update_guard_session_receipt(verif_root, sid, _mut_done)

        if sb_from_pending:
            sb_reason = PENDING_UNVERIFIED_REASON
        elif post_verif_changed:
            changed_s = ", ".join(sorted(post_verif_changed)[:5])
            if len(post_verif_changed) > 5:
                changed_s += f" (+{len(post_verif_changed) - 5} more)"
            sb_reason = (
                f"Files changed during or after verification ({changed_s}), so your message's success "
                "claim is stale. Re-run the verification command on the current state and report what "
                "ran, where, and the result, or state explicitly that it is unverified."
            )
        else:
            sb_reason = REASON
        if sb and ah_reason:
            print(json.dumps({"decision": block_decision, "reason": f"{sb_reason}\n\nAlso required: {ah_reason}"}))
        elif sb:
            print(json.dumps({"decision": block_decision, "reason": sb_reason}))
        elif ah_reason:
            print(json.dumps({"decision": block_decision, "reason": ah_reason}))
        elif review_block:
            print(json.dumps({"decision": block_decision, "reason": REVIEW_REASON}))
        elif is_agy:
            print(json.dumps({"decision": "allow"}))
    except Exception:
        if is_agy:
            print(json.dumps({"decision": "allow"}))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
