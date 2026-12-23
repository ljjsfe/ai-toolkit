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

import ast
import hashlib
import json
import posixpath
import re
import sys
import tempfile
import unicodedata
from functools import lru_cache
from pathlib import Path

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
    PATCH_FILE_RE,
    RUN_TOOL_PREFIXES,
    SHELL_PROGS,
    _SHELL_WORD_ATOM_PAT,
    _change_declared_files,
    _collect_failed_call_ids,
    _command_of,
    _discover_active_change_dirs,
    _expand_tilde,
    _file_plan_matches,
    _file_sha256,
    _find_managed_root_for_path as _find_managed_root,
    _find_repo_root,
    _is_antigravity,
    _is_managed_repo_dir as _is_managed_repo,
    _is_mcp_apply_edits,
    _is_mcp_run_checks,
    _is_production_source,
    _is_structural_boundary,
    _is_truthy_flag,
    _is_user_prompt,
    _latest_user_turn_fingerprint,
    _load_spec_check,
    _load_transcript_entries as _entries,
    _parse_args,
    _parse_yaml_simple_exact,
    _prime_git_ignored_cache,
    _read_receipt,
    _receipt_dir,
    _receipt_path,
    _resolve_agy_transcript,
    _resolve_codex_transcript,
    _safe_resolve,
    _strip_dot_slash,
    _strip_markdown_fences,
    _tool_cwd,
    _write_receipt,
    log_guard_warning,
    read_guard_mode,
)
from _harness_git import (  # noqa: E402
    _absorb_inter_turn_human_edits,
    _emergency_active,
    _filter_external_working_tree_files,
    _git_committed_files_since,
    _git_dirty_files,
    _git_dirty_hashes,
    _git_ls_tree_ref,
    _git_show_ref,
    _git_working_tree_oids,
    read_git_head_fast,
)
from _harness_shell import (  # noqa: E402
    _effective_capture_prog,
    _expand_shell_vars_rich,
    _extract_codex_exec_calls,
    _extract_docker_exec_inner,
    _extract_git_head_revert_paths_from_tokens,
    _extract_kubectl_exec_inner,
    _extract_nested_shell_scripts,
    _extract_redir_matches,
    _format_printf_args,
    _git_subcommand_with_cwd,
    _non_flag_args,
    _parse_heredocs,
    _shlex_tokens,
    _skip_backtick_subst,
    _skip_cmd_subst,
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
_CLAIM_RESULT = rf"(?:pass(?:ed|ing|es)?{_PASS_DIRECT_OBJ_LOOKAHEAD}|green|clean|successful|succeed(?:ed|ing)?|completed?\s+successfully)"
CLAIM = re.compile(
    rf"\bfixed\b(?!-[a-z]|\s+({FIXED_ADJECTIVE_NOUNS})\b)"
    rf"|\b(works now|is working|all\s+pass(?:ed|ing|es)?{_PASS_DIRECT_OBJ_LOOKAHEAD}|"
    r"(successfully )?deployed (to|successfully)|verified(?!\s+that\b)|ready to (merge|ship)|"
    r"all done|it'?s done|is done|(is|are|been|now) resolved|"
    r"(is|are|now|changes|implementation|work|task|migration|refactor|archive|merge) (now )?complete|"
    r"(everything|it|all|this|that) works|all working|"
    r"(?:implemented|built|updated|resolved)\s+and\s+working)\b"
    r"|\b(done|deployed)\s*([.!,:;—–-]|$)"
    r"|(完成了|已完成|全部完成|修好了|已修复|修复完成|改好了|改完了|可以用了|写好了|搞定|都通过|部署好了|已部署|"
    r"完毕|已解决|解决了|已经好了|没问题了|已修改|修改好了|已实现|实现好了|已上线(?!.{0,4}(?:年|个月|周|天)))",
    re.IGNORECASE,
)
VERIFICATION_CLAIM = re.compile(
    rf"\b(?:{_CLAIM_SUBJECT}\s+{_CLAIM_AUX}{_CLAIM_RESULT}|"
    rf"(?:i\s+)?ran\s+(?:the\s+)?(?:tests?|suite|checks?|build)\s+and\s+(?:they|it|all)\s+(?:pass(?:ed|ing|es)?{_PASS_DIRECT_OBJ_LOOKAHEAD}|succeeded|are\s+green)|"
    r"(?:tests?|pytest|jest|vitest|cargo\s+test|go\s+test|npm\s+test)\s*[:—–-]\s*\d+\s+pass(?:ed|ing)|"
    r"verified\s+(?:with|via|by)\s+(?:tests?|pytest|jest|vitest|build|running)|"
    r"(?:changes?|fix|code|it)\s+(?:is|are)\s+verified|"
    r"ready\s+to\s+(?:merge|ship|deploy))\b"
    r"|(?:(?:所有|全部)?(?:测试|单测|检查|校验)(?:都|均|全部)?(?:已经|已)?(?:通过|跑通)(?!后|之?前|再|才|时|率)|测试全部通过(?!后|之?前|再|才|时)|测试(?:通过|跑通)了|"
    r"验证通过(?!后|之?前|再|才|时)|已验证通过|(?:构建|编译)(?:已经|已)?(?:通过|成功)(?!后|之?前|再|才|时|率)|可以(?:合并|上线|发布)了)",
    re.IGNORECASE,
)
HEADING_LABEL_RE = re.compile(
    r"^\s*(?:acceptance\s+criteria|definition\s+of\s+done|requirements?|criteria|goal|expected)\s*:|^\s*验收标准\s*[:：]",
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
    r"\b(?:make\s+sure|ensure|be\s+sure|remember\s+to|need(?:s)?\s+to|should|must|verify\s+that|"
    r"check\s+(?:that|if|whether)|(?:please|need\s+to|should|must|to)\s+confirm\s+(?:that|if|whether)|before\s+\w+ing)\b"
    r"|(?:请确保|确保|需要(?!的)|应该|务必|确认一下|先确认|合并前|发布前)",
    re.IGNORECASE,
)
NEGATION_EN = re.compile(
    r"\b(not|never|no|none|cannot|without|if|once|when|until|after|whether)\b|n't\b",
    re.IGNORECASE,
)
NEGATION_ZH = re.compile(r"[没未不尚若如]")
CLAUSE_SPLIT = re.compile(r"[.!?;:,\n—–。！？；：，、]")
SENTENCE_SPLIT = re.compile(r"[.!?\n。！？]")
CONDITIONAL_SENTENCE_RE = re.compile(
    r"^\s*(?:if|once|when|unless|assuming|provided|should|whether)\b|^\s*(?:如果|若|一旦|只要|等)",
    re.IGNORECASE,
)
UNVERIFIED_DISCLAIMER_RE = re.compile(
    r"\b(?:unverified|not\s+(?:yet\s+)?verified|could\s+not\s+run|couldn't\s+run|"
    r"unable\s+to\s+run|did\s+not\s+run|didn't\s+run|haven't\s+run|have\s+not\s+run|"
    r"cannot\s+run|can't\s+run|not\s+run\s+(?:yet|here)|without\s+running)\b"
    r"|未验证|尚未验证|未能运行|无法运行|没跑测试|未运行测试",
    re.IGNORECASE,
)

SUBAGENT_TOOLS = frozenset({
    "Agent", "Task", "SendMessage",
    "invoke_subagent", "send_message", "swarm",
    "spawn_agent", "subagent", "dispatch_agent",
})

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

HIGH_SIGNAL_SYNC_RE = re.compile(
    r"(?:^|/)(?:config|rules|rules-source)/|golden|(?:^|/)openapi[^/]*$|\.(?:proto|graphql)$|"
    r"(?:^|/)[^/]*register[^/]*\.md$|(?:^|/)issue-tracker\.md$",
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
    "hatch": frozenset({"test", "build"}),
    "uv": frozenset({"build"}),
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
    "make", "gmake", "just", "task", "poe", "rake", "gradle", "gradlew",
    "mvn", "mvnw", "nx", "turbo", "lerna", "moon", "sbt", "ant",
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
    "__future__", "__hello__", "abc", "aifc", "antigravity", "argparse", "array", "ast", "asynchat",
    "asyncio", "asyncore", "atexit", "audioop", "base64", "bdb", "binascii", "binhex", "bisect",
    "builtins", "bz2", "calendar", "cgi", "cgitb", "chunk", "cmath", "cmd", "code", "codecs", "codeop",
    "collections", "colorsys", "compileall", "concurrent", "configparser", "contextlib", "contextvars",
    "copy", "copyreg", "cProfile", "crypt", "csv", "ctypes", "curses", "dataclasses", "datetime", "dbm",
    "decimal", "difflib", "dis", "distutils", "doctest", "email", "encodings", "ensurepip", "enum",
    "errno", "faulthandler", "fcntl", "filecmp", "fileinput", "fnmatch", "formatter", "fractions",
    "ftplib", "functools", "gc", "getopt", "getpass", "gettext", "glob", "graphlib", "grp", "gzip",
    "hashlib", "heapq", "hmac", "html", "http", "idlelib", "imaplib", "imghdr", "imp", "importlib",
    "inspect", "io", "ipaddress", "itertools", "json", "keyword", "lib2to3", "linecache", "locale",
    "logging", "lzma", "mailbox", "mailcap", "marshal", "math", "mimetypes", "mmap", "modulefinder",
    "msilib", "msvcrt", "multiprocessing", "netrc", "nis", "nntplib", "ntpath", "numbers", "operator",
    "optparse", "os", "ossaudiodev", "parser", "pathlib", "pdb", "pickle", "pickletools", "pipes",
    "pkgutil", "platform", "plistlib", "poplib", "posix", "posixpath", "pprint", "profile", "pstats",
    "pty", "pwd", "py_compile", "pyclbr", "pydoc", "queue", "quopri", "random", "re", "readline",
    "reprlib", "resource", "rlcompleter", "runpy", "sched", "secrets", "select", "selectors", "shelve",
    "shlex", "shutil", "signal", "site", "smtpd", "smtplib", "sndhdr", "socket", "socketserver", "spwd",
    "sqlite3", "ssl", "stat", "statistics", "string", "stringprep", "struct", "subprocess", "sunau",
    "symbol", "symtable", "sys", "sysconfig", "syslog", "tabnanny", "tarfile", "telnetlib", "tempfile",
    "termios", "textwrap", "this", "threading", "time", "timeit", "tkinter", "token", "tokenize",
    "tomllib", "trace", "traceback", "tracemalloc", "tty", "turtle", "turtledemo", "types", "typing",
    "unicodedata", "unittest", "urllib", "uu", "uuid", "venv", "warnings", "wave", "weakref",
    "webbrowser", "winreg", "winsound", "wsgiref", "xdrlib", "xml", "xmlrpc", "zipapp", "zipfile",
    "zipimport", "zlib", "zoneinfo",
})
_HOST_FLAG_PROGS = frozenset({
    "psql", "mysql", "mariadb", "redis-cli", "ssh", "scp", "sftp", "curl",
    "pg_isready", "mongosh", "mongo", "nc", "telnet", "ping", "rsync", "sqlite3",
})
_PKG_MGR_VALUE_FLAGS = frozenset({
    "-C", "--dir", "--prefix", "--filter", "-F", "--workspace", "-w", "--cwd",
})
_RUNNER_VALUE_FLAGS = frozenset({
    "-p", "--package", "--extra", "--with", "--python", "--directory", "--project",
    "--group", "--env-file", "-C", "--cwd", "--from", "-n", "--name", "-e", "--env",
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


def _negated(text: str, start: int) -> bool:
    prefix = text[:start]
    clause = CLAUSE_SPLIT.split(prefix)[-1]
    if NEGATION_EN.search(" ".join(clause.split()[-5:])) or NEGATION_ZH.search(clause[-3:]):
        return True
    sent = SENTENCE_SPLIT.split(prefix)[-1]
    return bool(CONDITIONAL_SENTENCE_RE.match(sent))


def _non_assertion_sentence(text: str, start: int, end: int) -> bool:
    """True when match at `[start, end)` sits inside a question, heading label, quoted speech, or advisory clause."""
    sent_cut = max((m.end() for m in SENTENCE_SPLIT.finditer(text, 0, start)), default=0)
    next_s = SENTENCE_SPLIT.search(text, end)
    sent = text[sent_cut : (next_s.end() if next_s else len(text))].strip()
    if sent.endswith(("?", "？")) or HEADING_LABEL_RE.match(sent):
        return True
    if text[sent_cut:start].count('"') % 2 == 1:
        return True
    clause_cut = max((m.end() for m in CLAUSE_SPLIT.finditer(text, 0, start)), default=0)
    next_c = CLAUSE_SPLIT.search(text, end)
    clause = text[clause_cut : (next_c.start() if next_c else len(text))].strip()
    prefix_in_clause = text[clause_cut:start]
    return bool(ADVISORY_SENTENCE_RE.match(clause) or ADVISORY_PREFIX_RE.search(prefix_in_clause))


def claims_success(text: str) -> bool:
    if not text or UNVERIFIED_DISCLAIMER_RE.search(text):
        return False
    if claims_verification(text):
        return True
    clean = _strip_code_spans(text)
    return any(
        not _negated(clean, m.start()) and not _non_assertion_sentence(clean, m.start(), m.end())
        for m in CLAIM.finditer(clean)
    )


def claims_verification(text: str) -> bool:
    """True only for explicit first-person/result test or readiness assertions (used for prior-turn pending edits)."""
    if not text or UNVERIFIED_DISCLAIMER_RE.search(text):
        return False
    clean = _strip_code_spans(text)
    return any(
        not _negated(clean, m.start()) and not _non_assertion_sentence(clean, m.start(), m.end())
        for m in VERIFICATION_CLAIM.finditer(clean)
    )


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

def _archive_segment_kind(seg: str) -> str:
    """Return 'mv' for `mv`/`git mv` into `changes/archive/`, 'mkdir' for `mkdir -p .../changes/archive`, else ''."""
    if "archive" not in seg:
        return ""
    toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(seg))
    if not toks:
        return ""
    prog = Path(toks[0]).name
    if prog == "git":
        sub = _git_subcommand_with_cwd(toks, None)
        if not sub or sub[0] != "mv":
            return ""
        args = sub[1]
    elif prog in ("mv", "mkdir"):
        args = toks[1:]
    else:
        return ""
    pos = _non_flag_args(args)
    if prog == "mkdir":
        return "mkdir" if pos and all(re.search(r"(?:^|/)(?:openspec/|specs/)?changes/archive(?:/|$)", p) for p in pos) else ""
    if len(pos) < 2:
        return ""
    src, dst = pos[-2], pos[-1]
    if re.search(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))[^/\s]+/?$", src) and re.search(
        r"(?:^|/)(?:openspec/|specs/)?changes/archive(?:/|$)", dst
    ):
        return "mv"
    return ""


def _unwrap_transparent_runners(toks: list[str]) -> list[str]:
    """Strip transparent command runners (`uv run`, `poetry run`, `npx`, `bundle exec`, etc.)."""
    u = list(toks)
    sub_runners = {
        "run": frozenset({"uv", "poetry", "pipenv", "rye", "conda", "pipx"}),
        "exec": frozenset({"bundle", "npm", "pnpm", "yarn", "asdf", "mise"}),
        "dlx": frozenset({"yarn", "pnpm"}),
    }
    for _ in range(4):
        if len(u) < 2:
            break
        p0 = Path(u[0]).name
        if u[1] in sub_runners and p0 in sub_runners[u[1]]:
            idx = 2
            extra = frozenset({"--package", "-p"}) if u[1] == "dlx" else frozenset()
            while idx < len(u) and (u[idx].startswith("-") or (u[1] == "exec" and u[idx] == "--")):
                if u[idx] == "--":
                    idx += 1
                    break
                idx += 2 if (u[idx] in _RUNNER_VALUE_FLAGS or u[idx] in extra) else 1
            if idx < len(u):
                u = u[idx:]
                continue
        if p0 in ("npx", "pnpx", "bunx", "uvx", "dotenv"):
            idx = 1
            while idx < len(u) and (u[idx].startswith("-") or (p0 == "dotenv" and u[idx] == "--")):
                if u[idx] == "--":
                    idx += 1
                    break
                idx += 2 if u[idx] in _RUNNER_VALUE_FLAGS else 1
            if idx < len(u):
                u = u[idx:]
                continue
        if p0 == "cross-env":
            idx = 1
            while idx < len(u) and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", u[idx]) or u[idx].startswith("-")):
                idx += 1
            if idx < len(u):
                u = u[idx:]
                continue
        if p0 == "nix" and u[1] in ("develop", "shell", "run"):
            idx_c = next((k for k in range(2, len(u) - 1) if u[k] in ("-c", "--command")), -1)
            if idx_c >= 0:
                u = u[idx_c + 1 :]
                continue
        if p0 == "ssh":
            idx = 1
            while idx < len(u) and u[idx].startswith("-"):
                idx += 2 if u[idx] in ("-i", "-p", "-l", "-o", "-F", "-J", "-L", "-R", "-D", "-W") else 1
            if idx + 1 < len(u):
                u = u[idx + 1 :]
                continue
        if p0 in ("docker", "docker-compose", "podman", "podman-compose", "kubectl"):
            inner_c = _extract_kubectl_exec_inner(u) if p0 == "kubectl" else _extract_docker_exec_inner(u)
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


def _is_pure_print_script(prog: str, rest: list[str], stdin_code: str | None = None) -> bool:
    """True when inline/stdin interpreter code only prints/assigns constants without executing a real check."""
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
        const_vars: set[str] = set()
        for stmt in tree.body:
            if isinstance(stmt, ast.Pass):
                continue
            if isinstance(stmt, ast.Import):
                if any(a.name.split(".", 1)[0] not in _PY_STDLIB_MODS for a in stmt.names):
                    return False
            elif isinstance(stmt, ast.ImportFrom):
                if stmt.level > 0 or ((stmt.module or "").split(".", 1)[0] not in ("", *_PY_STDLIB_MODS)):
                    return False
            elif isinstance(stmt, ast.Assign):
                if any(isinstance(sub, (ast.Call, ast.Attribute, ast.Subscript)) for sub in ast.walk(stmt.value)):
                    return False
                if all(isinstance(t, ast.Name) for t in stmt.targets) and all(not isinstance(sub, ast.Name) or sub.id in const_vars for sub in ast.walk(stmt.value)):
                    const_vars.update(t.id for t in stmt.targets if isinstance(t, ast.Name))
            elif isinstance(stmt, ast.Assert):
                if any(isinstance(sub, (ast.Call, ast.Attribute, ast.Subscript)) for sub in ast.walk(stmt.test)) or not all(not isinstance(sub, ast.Name) or sub.id in const_vars for sub in ast.walk(stmt.test)):
                    return False
            elif isinstance(stmt, ast.Raise):
                exc = stmt.exc
                ok_se = (isinstance(exc, ast.Name) and exc.id == "SystemExit") or (isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name) and exc.func.id == "SystemExit" and not exc.keywords and len(exc.args) <= 1 and (not exc.args or isinstance(exc.args[0], ast.Constant)))
                if not ok_se:
                    return False
            elif isinstance(stmt, ast.Expr) and not any(isinstance(sub, (ast.Call, ast.Attribute)) for sub in ast.walk(stmt.value)):
                continue
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                fn = stmt.value.func
                is_trivial = (
                    (isinstance(fn, ast.Name) and fn.id in ("print", "exit", "quit"))
                    or (isinstance(fn, ast.Attribute) and fn.attr in ("exit", "_exit", "write") and isinstance(fn.value, ast.Name) and fn.value.id in ("sys", "os"))
                    or (isinstance(fn, ast.Attribute) and fn.attr in ("write", "writelines", "flush") and isinstance(fn.value, ast.Attribute) and fn.value.attr in ("stdout", "stderr") and isinstance(fn.value.value, ast.Name) and fn.value.value.id == "sys")
                )
                if not is_trivial or any(isinstance(sub, (ast.Call, ast.Attribute, ast.Subscript)) for a in (*stmt.value.args, *(kw.value for kw in stmt.value.keywords)) for sub in ast.walk(a)):
                    return False
            else:
                return False
        return True
    if prog == "node":
        js_str = r"""(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`)"""
        js_atom = rf"(?:{js_str}|\d+|\w+)"
        trivial_js = re.compile(
            rf"^(?:(?:console\.(?:log|info|warn|error)|process\.(?:stdout|stderr)\.write)\s*\(\s*{js_atom}(?:\s*,\s*{js_atom})*\s*\)|process\.exit\s*\(\s*0?\s*\)|(?:const|let|var)\s+\w+\s*=\s*(?:{js_str}|\d+|true|false|null|undefined)|{js_str}|true|false|null|undefined|\d+(?:\s*[+\-*/]\s*\d+)*)$"
        )
        stmts, cur_s, q_js, i_js, n_js = [], [], None, 0, len(code)
        while i_js < n_js:
            c_js = code[i_js]
            if q_js:
                cur_s.append(c_js)
                if c_js == "\\" and i_js + 1 < n_js:
                    cur_s.append(code[i_js + 1])
                    i_js += 2
                    continue
                if c_js == q_js:
                    q_js = None
            elif c_js in ("'", '"', "`"):
                q_js = c_js
                cur_s.append(c_js)
            elif c_js in (";", "\n"):
                if "".join(cur_s).strip():
                    stmts.append("".join(cur_s).strip())
                cur_s = []
            else:
                cur_s.append(c_js)
            i_js += 1
        if "".join(cur_s).strip():
            stmts.append("".join(cur_s).strip())
        return not stmts or all(bool(trivial_js.fullmatch(s)) for s in stmts)
    if prog in ("ruby", "perl", "php"):
        return bool(re.fullmatch(r"""\s*(?:(?:puts|print|printf|echo)\s*\(?\s*(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")\s*\)?\s*;?\s*)+""", code))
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
        if "format" in rest:
            return any(t in ("--check", "--diff") for t in rest)
        return True
    if prog == "eslint":
        return "--fix" not in rest
    if prog == "biome":
        if any(t in ("--write", "--unsafe") for t in rest):
            return False
        return any(t in ("check", "lint", "ci") for t in rest)
    if prog == "rubocop":
        return not any(t in ("-a", "-A", "--autocorrect", "--autocorrect-all") for t in rest)
    if prog == "sqlfluff":
        return "lint" in rest
    if prog in ("next", "vite"):
        first_pos = next((t for t in rest if not t.startswith("-")), "")
        return first_pos in ("build", "lint", "typegen")
    if prog in ("webpack", "esbuild", "rollup", "turbo", "nx", "lerna"):
        first_pos = next((t for t in rest if not t.startswith("-")), "")
        return first_pos not in ("dev", "start", "init", "create", "telemetry", "info", "login", "logout", "link", "unlink", "prune")
    return True


def _is_non_verify_task_name(prog: str, task: str) -> bool:
    """True when a build/task runner target is a known non-verification maintenance task."""
    t = task.strip().lower()
    if not t:
        return True
    if prog in ("mvn", "mvnw"):
        if t == "install":
            return False
        return t in ("clean", "help", "site", "deploy") or t.startswith(_NON_VERIFY_TASK_PREFIXES)
    if prog in ("gradle", "gradlew"):
        t = t.lstrip(":").split(":")[-1]
    elif prog in ("nx", "moon") and ":" in t:
        parts = t.split(":")
        t_rest = ":".join(parts[1:])
        if t_rest.endswith(_NON_VERIFY_TASK_SUFFIXES):
            return True
        t = parts[1]
    return (
        t in _NON_VERIFY_TASK_EXACT
        or t.endswith(_NON_VERIFY_TASK_SUFFIXES)
        or t.startswith(_NON_VERIFY_TASK_PREFIXES)
    )


_RUNNER_VFLAGS: dict[str, frozenset[str]] = {
    "go": frozenset({"-C"}),
    "cargo": frozenset({"-C", "-Z", "--config", "--color", "--target-dir", "--manifest-path"}),
    "terraform": frozenset({"-chdir"}),
    "tofu": frozenset({"-chdir"}),
    "composer": frozenset({"-d", "--working-dir"}),
    "swift": frozenset({"--package-path", "--scratch-path", "--build-path"}),
    "meson": frozenset({"-C"}),
    "uv": frozenset({"--directory", "--project", "--python", "--config-file"}),
    "poetry": frozenset({"-C", "--directory", "-P", "--project"}),
    "make": frozenset({"-f", "--file", "--makefile", "-C", "--directory", "-I", "--include-dir", "-o", "--old-file", "--assume-old", "-W", "--what-if", "--new-file", "--assume-new", "-E", "--eval"}),
    "gmake": frozenset({"-f", "--file", "--makefile", "-C", "--directory", "-I", "--include-dir", "-o", "--old-file", "--assume-old", "-W", "--what-if", "--new-file", "--assume-new", "-E", "--eval"}),
    "gradle": frozenset({"-b", "--build-file", "-c", "--settings-file", "-D", "-P", "-I", "--init-script", "-p", "--project-dir", "-g", "--gradle-user-home", "--max-workers", "--console", "--warning-mode"}),
    "gradlew": frozenset({"-b", "--build-file", "-c", "--settings-file", "-D", "-P", "-I", "--init-script", "-p", "--project-dir", "-g", "--gradle-user-home", "--max-workers", "--console", "--warning-mode"}),
    "mvn": frozenset({"-f", "--file", "-pl", "--projects", "-P", "--activate-profiles", "-s", "--settings", "-gs", "--global-settings", "-T", "--threads", "-l", "--log-file", "-rf", "--resume-from", "-t", "--toolchains"}),
    "mvnw": frozenset({"-f", "--file", "-pl", "--projects", "-P", "--activate-profiles", "-s", "--settings", "-gs", "--global-settings", "-T", "--threads", "-l", "--log-file", "-rf", "--resume-from", "-t", "--toolchains"}),
    "sbt": frozenset({"-mem", "-java-home", "-sbt-version", "-sbt-dir", "-ivy", "-jvm-debug"}),
    "nx": frozenset({"-p", "--projects", "--exclude", "--base", "--head", "--configuration", "-c", "--runner", "--parallel"}),
    "turbo": frozenset({"--filter", "-F", "--cwd", "--concurrency", "--output-logs", "--cache-dir", "--framework-inference", "--token", "--team"}),
    "lerna": frozenset({"--scope", "--ignore", "--since", "--concurrency"}),
    "just": frozenset({"-f", "--justfile", "-d", "--working-directory"}),
    "task": frozenset({"-t", "--taskfile", "-d", "--dir"}),
    "poe": frozenset({"--root", "--directory"}),
}


def _pos_args_skipping(
    rest: list[str],
    vflags: frozenset[str],
    *,
    opt_num_flags: frozenset[str] = frozenset(),
    skip_kv: bool = False,
    stop_at_dd: bool = False,
    cargo_plus: bool = False,
) -> list[str]:
    pos: list[str] = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            if not stop_at_dd:
                pos.extend(rest[i + 1 :])
            break
        if cargo_plus and not pos and tok.startswith("+"):
            i += 1
            continue
        if tok in vflags:
            i += 2
            continue
        if tok in opt_num_flags:
            i += 2 if (i + 1 < len(rest) and re.fullmatch(r"\d+(?:\.\d+)?", rest[i + 1])) else 1
            continue
        if not tok.startswith("-") and (not skip_kv or "=" not in tok):
            pos.append(tok)
        i += 1
    return pos


def _subcmd_positional_args(prog: str, rest: list[str]) -> list[str]:
    """Extract positional subcommand/args while skipping runner-specific global value flags and cargo +toolchain."""
    return _pos_args_skipping(rest, _RUNNER_VFLAGS.get(prog, frozenset()), cargo_plus=(prog == "cargo"))


def _build_runner_accepts(prog: str, rest: list[str], cwd_s: str, repo_s: str) -> bool:
    """Evaluate generic build/task runners by excluding known maintenance/dry-run invocations."""
    if any(t in ("-n", "--dry-run", "--dry", "--just-print", "--recon") or t.startswith(("--dry=", "--dry-run=")) for t in rest):
        return False
    if prog in ("just", "task", "tox") and any(t in ("-l", "--list") for t in rest):
        return False
    vflags = _RUNNER_VFLAGS.get(prog, frozenset())
    if prog in ("make", "gmake"):
        for t in rest:
            if t in ("-q", "--question", "-t", "--touch"):
                return False
            if t.startswith("-") and not t.startswith("--") and len(t) > 1:
                idx_m = 1
                while idx_m < len(t):
                    ch_m = t[idx_m]
                    if ch_m in ("f", "C", "I", "o", "W", "E"):
                        break
                    if ch_m in ("j", "l"):
                        idx_m += 1
                        while idx_m < len(t) and (t[idx_m].isdigit() or (ch_m == "l" and t[idx_m] == ".")):
                            idx_m += 1
                        continue
                    if ch_m in ("n", "q", "t"):
                        return False
                    idx_m += 1
        targets = _pos_args_skipping(rest, vflags, opt_num_flags=frozenset({"-j", "--jobs", "-l", "--load-average"}), skip_kv=True)
        return not targets or any(not _is_non_verify_task_name(prog, tgt) for tgt in targets)
    if prog in ("gradle", "gradlew"):
        if "-m" in rest:
            return False
        excluded: set[str] = set()
        for idx_g, tok_g in enumerate(rest):
            if tok_g in ("-x", "--exclude-task") and idx_g + 1 < len(rest):
                excluded.add(rest[idx_g + 1].lstrip(":").split(":")[-1].lower())
            elif tok_g.startswith("--exclude-task="):
                excluded.add(tok_g.split("=", 1)[1].lstrip(":").split(":")[-1].lower())
        targets = _pos_args_skipping(rest, vflags | frozenset({"-x", "--exclude-task"}))
        if excluded and targets:
            targets = [t for t in targets if t.lstrip(":").split(":")[-1].lower() not in excluded]
            if not targets:
                return False
        return not targets or any(not _is_non_verify_task_name(prog, tgt) for tgt in targets)
    if prog in ("mvn", "mvnw"):
        targets = _pos_args_skipping(rest, vflags)
        skip_tests = any(t in ("-DskipTests", "-DskipTests=true", "-Dmaven.test.skip", "-Dmaven.test.skip=true") for t in rest)
        if skip_tests and targets and all(t.lower() in ("clean", "test", "surefire:test", "failsafe:integration-test") for t in targets):
            return False
        return not targets or any(not _is_non_verify_task_name(prog, tgt) for tgt in targets)
    if prog == "sbt":
        targets = [w[0] for raw_t in _pos_args_skipping(rest, vflags) for sub_c in raw_t.split(";") for w in [sub_c.strip().split()] if w]
        return not targets or any(not _is_non_verify_task_name(prog, tgt) for tgt in targets)
    if prog == "nx":
        if any(t == "--graph" or t.startswith("--graph=") for t in rest):
            return False
        explicit_targets: list[str] = []
        for idx_n, tok_n in enumerate(rest):
            if tok_n in ("-t", "--target", "--targets") and idx_n + 1 < len(rest):
                explicit_targets.extend(x for x in rest[idx_n + 1].split(",") if x)
            elif tok_n.startswith(("--target=", "--targets=")):
                explicit_targets.extend(x for x in tok_n.split("=", 1)[1].split(",") if x)
        pos = _pos_args_skipping(rest, vflags | frozenset({"-t", "--target", "--targets"}))
        if not pos and not explicit_targets:
            return False
        if pos and pos[0].lower() in ("run-many", "affected"):
            return bool(explicit_targets) and any(not _is_non_verify_task_name(prog, tgt) for tgt in explicit_targets)
        if pos and pos[0].lower().startswith("affected:"):
            return not _is_non_verify_task_name(prog, pos[0].split(":", 1)[1])
        if pos and pos[0].lower() == "run":
            return len(pos) >= 2 and not _is_non_verify_task_name(prog, pos[1])
        return bool(pos) and pos[0].lower() not in ("g", "generate", "add") and not _is_non_verify_task_name(prog, pos[0])
    if prog in ("turbo", "moon"):
        pos = _pos_args_skipping(rest, vflags)
        if pos and pos[0].lower() == "run":
            pos = pos[1:]
        return bool(pos) and any(not _is_non_verify_task_name(prog, tgt) for tgt in pos)
    if prog == "lerna":
        pos = _pos_args_skipping(rest, vflags, stop_at_dd=True)
        if not pos:
            return False
        if pos[0].lower() == "run":
            return len(pos) >= 2 and not _is_non_verify_task_name(prog, pos[1])
        if pos[0].lower() == "exec":
            sub_toks = rest[rest.index("--") + 1 :] if "--" in rest else pos[1:]
            return bool(sub_toks) and _is_verification_segment(" ".join(sub_toks), tokens=sub_toks, cwd_s=cwd_s, repo_s=repo_s)
        return not _is_non_verify_task_name(prog, pos[0])
    if prog in ("just", "task", "poe"):
        pos = _pos_args_skipping(rest, vflags, skip_kv=True)
        if not pos:
            return True
        if prog == "just" and pos[0].lower() == "clean" and len(pos) >= 2 and "/" not in pos[1] and "." not in pos[1]:
            return not _is_non_verify_task_name(prog, pos[1])
        return not _is_non_verify_task_name(prog, pos[0])
    targets = [t for t in _non_flag_args(rest) if "=" not in t]
    return not targets or any(not _is_non_verify_task_name(prog, tgt) for tgt in targets)


def _is_verification_segment(
    seg: str,
    seg_writes: list[tuple[str, str]] | None = None,
    *,
    tokens: list[str] | None = None,
    heredoc_body: str | None = None,
    cwd_s: str = "",
    repo_s: str = "",
) -> bool:
    """Positive-evidence verification predicate: only real test/build/lint/typecheck/probe/project-script runs pass."""
    clean = re.sub(r"<<HEREDOC_\d+", " ", seg).strip()
    if not clean or re.match(r"^\s*<<HEREDOC_\d+", seg):
        return False
    if seg_writes and any(m != "archive" for m, _ in seg_writes):
        return False
    if "archive" in clean and _archive_segment_kind(clean):
        return False
    if ("spec_check.py" in clean or "check_indexes.py" in clean) and _match_spec_tool_segment(clean) is not None:
        return False

    raw_toks = _strip_shell_wrappers_and_keywords(_shlex_tokens(clean)) if tokens is None else list(tokens)
    if not raw_toks:
        return False
    toks = _unwrap_transparent_runners(raw_toks)
    if not toks:
        return False
    raw_head = toks[0]
    prog = Path(raw_head).name
    rest = toks[1:]

    # Never accept pure metadata/discovery/always-zero flags as verification
    non_verif_flags = {
        "--version", "-version", "--help", "--collect-only", "--co", "--list-tests", "--list",
        "--show-only", "--exit-zero", "--fixtures", "--markers", "--fixtures-per-test", "--setup-plan",
        "--clearCache", "--listTests", "--showConfig", "--print-config", "--listenvs",
        "--init", "--listFilesOnly", "--list-rules", "--list-tags", "--list-profiles",
    }
    if prog not in _HOST_FLAG_PROGS:
        non_verif_flags.add("-h")
    if prog != "ctest":
        non_verif_flags.add("-V")
    else:
        non_verif_flags.add("-N")
    if prog in _SHORT_V_IS_VERSION_PROGS:
        non_verif_flags.add("-v")
    if any(t in non_verif_flags for t in rest):
        return False

    # Nested shell (`bash -c`, `sh -c`, `eval`): require positive verification inside
    if prog in SHELL_PROGS or prog == "eval":
        nested = _extract_nested_shell_scripts(toks)
        if nested:
            return any(_shell_effect(ns, cwd_s, repo_s)[1] for ns in nested)
        # Local shell script execution (`bash scripts/verify.sh`)
        pos_sh = [t for t in rest if not t.startswith("-")]
        if pos_sh and Path(pos_sh[0]).name not in ("spec_check.py", "check_indexes.py"):
            return True
        if heredoc_body:
            return _shell_effect(heredoc_body, cwd_s, repo_s)[1]
        return False

    # Category 1: Dedicated test, lint, typecheck, compiler, build runners
    if prog in _DEDICATED_VERIFY_PROGS:
        if prog in _BUILD_TASK_RUNNERS:
            if not _build_runner_accepts(prog, rest, cwd_s, repo_s):
                return False
        elif prog in ("ninja", "tox", "nox"):
            if any(t in ("-n", "--dry-run", "--just-print", "--recon") for t in rest):
                return False
            if prog in ("tox", "nox") and any(t in ("-l", "--list") for t in rest):
                return False
        elif prog in ("rspec", "mocha") and "--dry-run" in rest:
            return False
        if prog in _NON_VERIFY_SUBCMDS:
            pos_sub = _non_flag_args(rest)
            if pos_sub and pos_sub[0].lower() in _NON_VERIFY_SUBCMDS[prog]:
                return False
        return _dual_mode_formatter_is_check_only(prog, rest)

    # Category 2: Multi-purpose language, package-manager, and infra CLIs
    if prog in ("mise", "pixi", "hatch", "pdm"):
        vflags_tr = frozenset({"-e", "--env", "-p", "--project", "-c", "--config", "-g", "--group"})
        pos_m: list[str] = []
        pos_idx: list[int] = []
        i = 0
        while i < len(rest):
            t = rest[i]
            if t in vflags_tr:
                i += 2
                continue
            if not t.startswith("-"):
                pos_m.append(t)
                pos_idx.append(i)
            i += 1
        if prog == "hatch" and pos_m and pos_m[0] in ("test", "build"):
            return True
        if len(pos_m) < 2 or pos_m[0] != "run":
            return False
        sub_toks = rest[pos_idx[1] :]
        t_head = Path(sub_toks[0]).name
        if (t_head in _NON_VERIFY_SHELL_UTILS and t_head not in _GENERIC_VERIFY_SUBCMDS) or t_head in ("spec_check.py", "check_indexes.py"):
            return False
        if (
            t_head in _DEDICATED_VERIFY_PROGS
            or t_head in _SUBCMD_VERIFY_PROGS
            or t_head in _LIVE_PROBE_PROGS
            or t_head in SHELL_PROGS
            or re.match(r"^python(?:\d+(?:\.\d+)*)?$", t_head)
            or t_head in ("node", "ruby", "perl", "php", "npx", "uv", "poetry", "bundle", "npm", "pnpm", "yarn", "bun", "docker", "podman", "kubectl", "cmake")
        ):
            return _is_verification_segment(" ".join(sub_toks), tokens=sub_toks, cwd_s=cwd_s, repo_s=repo_s)
        return not _is_non_verify_task_name(prog, pos_m[1])
    if prog in _SUBCMD_VERIFY_PROGS:
        pos = _subcmd_positional_args(prog, rest)
        if prog == "go" and pos and pos[0] == "test" and any(t in ("-list", "-c") for t in rest):
            return False
        if prog == "cargo" and pos and pos[0] == "fmt":
            return "--check" in rest
        if prog == "cargo" and pos and pos[0] in ("test", "nextest", "bench") and "--no-run" in rest:
            return False
        return bool(pos and pos[0] in _SUBCMD_VERIFY_PROGS[prog])
    if prog in ("clojure", "clj"):
        return any(re.match(r"^-[MXAT]:.*(?:test|check|lint|build)", t, re.I) for t in rest)
    if prog in ("npm", "pnpm", "yarn", "bun"):
        pos_pkg: list[str] = []
        i = 0
        while i < len(rest):
            if rest[i] in _PKG_MGR_VALUE_FLAGS:
                i += 2
                continue
            if not rest[i].startswith("-"):
                pos_pkg.append(rest[i])
            i += 1
        if len(pos_pkg) >= 3 and pos_pkg[0] == "workspace":
            pos_pkg = pos_pkg[2:]
        if not pos_pkg or (pos_pkg[0] in _JS_PKG_NON_VERIF_SUBS and not (pos_pkg[0] == "ci" and prog == "yarn")):
            return False
        if pos_pkg[0] in ("test", "t", "tst", "build", "lint", "typecheck", "check", "verify", "e2e", "audit", "compile"):
            return True
        if pos_pkg[0] == "run":
            if len(pos_pkg) < 2:
                return False
            return not _is_non_verify_task_name(prog, pos_pkg[1].lower())
        if prog in ("yarn", "pnpm", "bun"):
            sn = pos_pkg[0].lower()
            if sn in _DEDICATED_VERIFY_PROGS or sn in _SUBCMD_VERIFY_PROGS:
                # Preserve all flags after the binary name so e.g. `yarn jest --clearCache` is still rejected
                try:
                    bin_idx = rest.index(pos_pkg[0])
                    sub_toks = rest[bin_idx:]
                except ValueError:
                    sub_toks = pos_pkg
                return _is_verification_segment(" ".join(sub_toks), tokens=sub_toks, cwd_s=cwd_s, repo_s=repo_s)
            return sn not in ("dlx", "exec", "workspace", "workspaces") and not _is_non_verify_task_name(prog, sn)
        return False
    if prog == "cmake":
        return "--build" in rest
    if prog in ("docker", "podman"):
        pos = _non_flag_args(rest)
        return bool(pos and (pos[0] == "build" or (pos[0] == "buildx" and len(pos) >= 2 and pos[1] == "build") or (pos[0] == "compose" and len(pos) >= 2 and pos[1] in ("config", "build"))))
    if prog == "kubectl":
        pos = _non_flag_args(rest)
        return bool(pos and (pos[0] == "diff" or (pos[0] == "apply" and any(t.startswith("--dry-run") for t in rest))))

    # Category 3: Live endpoint / database probes (reject scratch `sqlite3 :memory:` and schema-only `.tables`/`.schema`)
    if prog in _LIVE_PROBE_PROGS:
        if prog == "sqlite3":
            pos_sq = _non_flag_args(rest)
            if ":memory:" in pos_sq[:1]:
                return False
            if len(pos_sq) >= 2 and pos_sq[1].strip().lower() in (".tables", ".schema", ".databases", ".help", ".dump"):
                return False
        return True

    # Category 4: Interpreters (`python -m <mod>`, project test scripts, non-stub inline scripts)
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
                if mod_name in _PY_SERVER_MODS and (
                    not mod_pos
                    or any(p.lower() in ("run", "dev", "serve", "start", "server", "runserver", "lab", "notebook") for p in mod_pos)
                ):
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
            script_base = Path(t).name
            if script_base in ("spec_check.py", "check_indexes.py", "wsgi.py", "asgi.py"):
                return False
            if script_base == "manage.py":
                return _is_django_manage_verify(rest[idx + 1 :])
            return True
        return False
    if prog in ("node", "ruby", "perl", "php"):
        if prog == "node" and ("--test" in rest or any(t.startswith("--test-") for t in rest)):
            return True
        if _inline_code_arg(prog, rest) is not None:
            return not _is_pure_print_script(prog, rest)
        if "-" in rest and heredoc_body:
            return not _is_pure_print_script(prog, rest, stdin_code=heredoc_body)
        pos_i = [t for t in rest if not t.startswith("-")]
        return bool(pos_i)

    # Category 5: Project-local executable scripts (`./verify.sh`, `scripts/test.sh`), NEVER system utilities (`/usr/bin/seq`)
    if raw_head.startswith(("./", "../")) or ("/" in raw_head and not raw_head.startswith(_SYSTEM_BIN_PREFIXES)):
        head_base = Path(raw_head).name
        if head_base in ("spec_check.py", "check_indexes.py", "wsgi.py", "asgi.py"):
            return False
        if head_base == "manage.py":
            return _is_django_manage_verify(rest)
        return True

    # Category 6: Unknown/ecosystem CLIs invoked with an explicit verification subcommand (`ng test`, `dbt test`, `astro check`, `nix flake check`, `ty check`)
    if (
        prog not in _NON_VERIFY_SHELL_UTILS
        and prog not in _GENERIC_NON_VERIFY_PROGS
        and not any(t in ("-n", "--dry-run", "--dry") for t in rest)
    ):
        pos_u = [p.lower() for p in _non_flag_args(rest)]
        if pos_u and not _is_non_verify_task_name(prog, pos_u[0]):
            if any(p.split(":")[-1] in _GENERIC_VERIFY_SUBCMDS for p in pos_u[:2]):
                return True

    return False


def _is_django_manage_verify(sub_rest: list[str]) -> bool:
    """True only for Django `manage.py` verification subcommands (`test`, `check`, `pytest`, or `makemigrations`/`migrate --check`)."""
    sub_pos = _pos_args_skipping(sub_rest, frozenset({"--settings", "--pythonpath", "-v", "--verbosity"}))
    if not sub_pos:
        return False
    cmd0 = sub_pos[0].lower()
    if cmd0 in ("test", "check", "pytest"):
        return True
    return cmd0 in ("makemigrations", "migrate") and "--check" in sub_rest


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
    p = Path(u[0]).name
    if p in ("go", "cargo"):
        args = _subcmd_positional_args(p, u[1:])
    else:
        args = []
        i = 1
        while i < len(u):
            t = u[i]
            if p in ("npm", "pnpm", "yarn", "bun") and t in _PKG_MGR_VALUE_FLAGS:
                i += 2
                continue
            if not t.startswith("-"):
                args.append(t)
            i += 1
    if p == "go" and args and args[0] in ("vet", "build", "generate"):
        return True
    if p == "cargo" and args and args[0] in ("check", "build", "clippy"):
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
            rendered = _format_printf_args(exp_args)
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


def _entry_writes(entry: dict[str, object]) -> bool:
    seg_c = str(entry.get("seg_clean") or "")
    if "archive" in seg_c and _archive_segment_kind(seg_c):
        return False
    writes = entry.get("writes")
    if isinstance(writes, list) and any(m != "archive" for m, _ in writes):
        return True
    toks = entry.get("tokens") if isinstance(entry.get("tokens"), list) else []
    if toks and Path(str(toks[0])).name == "git":
        sub = _git_subcommand_with_cwd([str(t) for t in toks], None)
        if sub and sub[0] in ("reset", "clean"):
            if sub[0] == "clean" or "--hard" in sub[1] or "--merge" in sub[1]:
                return True
    return False


def _seg_is_always_true(entry: dict[str, object]) -> bool:
    toks = _unwrap_transparent_runners([str(t) for t in (entry.get("tokens") or [])])
    seg = str(entry.get("seg") or "").strip()
    return bool((toks and Path(toks[0]).name in ("true", ":", "echo", "printf")) or re.fullmatch(r"!\s+false(?:\s.*)?", seg))


def _compute_unreachable_mask(entries: list[dict[str, object]]) -> list[bool]:
    """O(N) reachability model across subshell scope paths, dead `if false`/`while false` branches, unconditional `exit`, and `&&`/`||` chains."""
    mask: list[bool] = []
    terminated_scopes: set[int] = set()
    # Per-`if` state: `(scope_path, branch_dead, already_matched)` where `branch_dead` is True/False/None
    if_branch_dead: list[tuple[tuple[int, ...], bool | None, bool]] = []
    # Per-`while`/`until` loop dead state: `(scope_path, loop_dead)`
    loop_branch_dead: list[tuple[tuple[int, ...], bool]] = []
    and_chain_false = False
    or_chain_true = False
    prev_chain_always_true = False
    prev_is_always_false = False

    def _static_cond(cond_s: str, sep_a: str) -> bool | None:
        if sep_a not in (";", "\n"):
            return None  # compound condition like `if false || true`
        if re.fullmatch(r"false(?:\s.*)?|!\s+true(?:\s.*)?", cond_s):
            return True  # branch is dead
        if re.fullmatch(r"(?:true|:)(?:\s.*)?|!\s+false(?:\s.*)?", cond_s):
            return False  # branch is alive
        return None

    for i, entry in enumerate(entries):
        raw_sp = entry.get("scope_path")
        scope_path = raw_sp if isinstance(raw_sp, tuple) and raw_sp else (0,)
        while if_branch_dead and len(scope_path) < len(if_branch_dead[-1][0]):
            if_branch_dead.pop()
        while loop_branch_dead and len(scope_path) < len(loop_branch_dead[-1][0]):
            loop_branch_dead.pop()
        prev_sep = str(entries[i - 1].get("sep_after") or "") if i > 0 else ""
        branch_kw = str(entry.get("branch_kw") or "")
        seg_i = str(entry.get("seg") or "").strip()
        sep_after = str(entry.get("sep_after") or "")

        if branch_kw == "else" and if_branch_dead and if_branch_dead[-1][0] == scope_path:
            sp_top, top_dead, top_matched = if_branch_dead[-1]
            if top_matched:
                if_branch_dead[-1] = (sp_top, True, True)
            elif top_dead is not None:
                if_branch_dead[-1] = (sp_top, not top_dead, False)
        elif branch_kw == "elif" and if_branch_dead and if_branch_dead[-1][0] == scope_path:
            sp_top, top_dead, top_matched = if_branch_dead[-1]
            if top_matched:
                if_branch_dead[-1] = (sp_top, True, True)
            else:
                el_dead = _static_cond(seg_i, sep_after)
                if_branch_dead[-1] = (sp_top, el_dead, el_dead is False)

        unreachable = (
            any(sid in terminated_scopes for sid in scope_path)
            or any(d is True for _, d, _ in if_branch_dead)
            or any(d for _, d in loop_branch_dead)
        )
        if prev_sep == "&&" and and_chain_false:
            unreachable = True
        if prev_sep == "||" and or_chain_true:
            unreachable = True
        mask.append(unreachable)

        if re.match(r"^fi(?:\s|$|>)", seg_i):
            if if_branch_dead and if_branch_dead[-1][0] == scope_path:
                if_branch_dead.pop()
        elif re.match(r"^done(?:\s|$|>)", seg_i):
            if loop_branch_dead and loop_branch_dead[-1][0] == scope_path:
                loop_branch_dead.pop()

        toks_i = _unwrap_transparent_runners([str(t) for t in (entry.get("tokens") or [])])
        prog_i = Path(toks_i[0]).name if toks_i else ""
        is_always_true = _seg_is_always_true(entry)
        is_always_false = bool(prog_i == "false" or re.fullmatch(r"!\s+true(?:\s.*)?", seg_i))

        if re.match(r"^if\s+", seg_i):
            cond_s = re.sub(r"^if\s+", "", seg_i).strip()
            cd = _static_cond(cond_s, sep_after)
            if_branch_dead.append((scope_path, cd, cd is False))
        elif re.match(r"^(?:while|until)\s+", seg_i):
            is_until = seg_i.startswith("until")
            cond_l = re.sub(r"^(?:while|until)\s+", "", seg_i).strip()
            cd_l = _static_cond(cond_l, sep_after)
            dead_l = (cd_l is False) if is_until else (cd_l is True)
            loop_branch_dead.append((scope_path, dead_l))

        if (
            not unreachable
            and prog_i == "exit"
            and not entry.get("guarded")
            and sep_after in (";", "\n", "&&", "||")
            and (
                prev_sep not in ("&&", "||", "|")
                or (prev_sep == "&&" and prev_chain_always_true)
                or (prev_sep == "||" and prev_is_always_false)
            )
        ):
            terminated_scopes.add(scope_path[-1])

        if sep_after == "&&":
            and_chain_false = (and_chain_false and prev_sep == "&&") or (is_always_false and prev_sep != "||")
            prev_chain_always_true = is_always_true and (prev_chain_always_true if prev_sep == "&&" else prev_sep != "||")
            or_chain_true = False
            prev_is_always_false = False
        elif sep_after == "||":
            cur_always_true = is_always_true and (prev_chain_always_true if prev_sep == "&&" else prev_sep != "||")
            or_chain_true = (or_chain_true and prev_sep == "||") or cur_always_true
            prev_is_always_false = is_always_false and prev_sep not in ("&&", "||")
            and_chain_false = False
            prev_chain_always_true = False
        else:
            and_chain_false = False
            or_chain_true = False
            prev_chain_always_true = False
            prev_is_always_false = False
    return mask


def _parse_cmdsubst_assignment(seg_c: str) -> tuple[str, str] | None:
    """Parse `[if] [!] VAR=$(...)`, `VAR="$(...)"`, ``VAR=`...` ``, or ``VAR="`...`"`` into `(var_name, inner_cmd)`."""
    s = re.sub(r"^(?:(?:if|elif|then|else|do|!)\s+)+", "", seg_c)
    m_lhs = re.match(r"^(?:(?:export|local|declare(?:\s+-[A-Za-z]+)*|typeset|readonly)\s+)?([A-Za-z_][A-Za-z0-9_]*)=", s)
    if not m_lhs:
        return None
    vname = m_lhs.group(1)
    rhs = s[m_lhs.end() :].strip()
    if len(rhs) >= 2 and rhs[0] == '"' and rhs[-1] == '"':
        rhs = rhs[1:-1].strip()
    if rhs.startswith("$(") and _skip_cmd_subst(rhs, 0) == len(rhs) and rhs.endswith(")"):
        return vname, rhs[2:-1].strip()
    if rhs.startswith("`") and _skip_backtick_subst(rhs, 0) == len(rhs) and rhs.endswith("`"):
        return vname, rhs[1:-1].strip()
    return None


def _seg_reassigns_var(seg_clean: str, vname: str) -> bool:
    return bool(
        re.match(rf"^(?:(?:export|local|declare(?:\s+-[A-Za-z]+)*|typeset|readonly)\s+)?{re.escape(vname)}=", seg_clean)
        or re.match(rf"^unset(?:\s+-[fv])*\s+.*\b{re.escape(vname)}\b", seg_clean)
    )


def _captured_cmdsubst_verify_var(
    entry: dict[str, object], later: list[dict[str, object]], cwd_s: str, repo_s: str
) -> tuple[str, str] | None:
    """For `OUT=$(pytest -q 2>&1); echo "$OUT"` or `if ! OUT=$(...); then ...; fi; echo "$OUT"`, return `(var_name, inner_cmd)` if `$OUT` is echoed before reassignment."""
    parsed = _parse_cmdsubst_assignment(str(entry.get("seg_clean") or "").strip())
    if not parsed:
        return None
    vname, inner = parsed
    if not inner or not _shell_effect(inner, cwd_s, repo_s)[1]:
        return None
    echo_pat = re.compile(rf"(?:\${re.escape(vname)}(?![A-Za-z0-9_])|\$\{{{re.escape(vname)}\}})")
    for e in later:
        e_clean = str(e.get("seg_clean") or "").strip()
        if re.match(r"^\s*(?:(?:then|else)\s+)?(?:echo|printf)\b", e_clean) and echo_pat.search(e_clean):
            return vname, inner
        if _seg_reassigns_var(e_clean, vname):
            return None
    return None


def _captured_inner_is_unmasked_silent(inner: str, cwd_s: str, repo_s: str) -> bool:
    """True when `inner` from `OUT=$(inner)` ends in an unmasked silent verifier (e.g. `cd app && npx tsc --noEmit 2>&1`)."""
    cwd_p = Path(cwd_s) if cwd_s else None
    repo_p = Path(repo_s) if repo_s else None
    in_trace, in_hd = _analyze_cmd_trace(inner, cwd=cwd_p, repo_root=repo_p)
    in_after = [e for e in in_trace if str(e["seg"]).strip() or e.get("branch_kw")]
    if not in_after:
        return False
    if any(re.match(r"^\s*trap\b", str(e.get("seg_clean") or "")) and re.search(r"\b(?:exit|return)\s+0\b", str(e.get("seg_clean") or "")) for e in in_after):
        return False
    in_unreach = _compute_unreachable_mask(in_after)
    in_v = [
        i for i, e in enumerate(in_after)
        if not e.get("is_meta")
        and not in_unreach[i]
        and _is_verification_segment(
            str(e["seg"]), e.get("writes"),
            tokens=[str(t) for t in (e.get("tokens") or [])],
            heredoc_body=_seg_heredoc_body(str(e["seg"]), in_hd),
            cwd_s=cwd_s, repo_s=repo_s,
        )
    ]
    if not in_v:
        return False
    last_i = in_v[-1]
    if any(in_after[j].get("sep_after") == "||" for j in range(in_v[0], len(in_after))):
        return False
    if last_i != len(in_after) - 1 or in_after[last_i].get("sep_after") in ("|", "||", "&"):
        return False
    return _is_silent_verify_segment(str(in_after[last_i].get("seg_clean") or ""))


def _pipefail_enabled_before(trace: list[dict[str, object]]) -> bool:
    enabled = False
    for e in trace:
        toks = _unwrap_transparent_runners([str(t) for t in (e.get("tokens") or [])])
        if not toks or Path(toks[0]).name != "set":
            continue
        i = 1
        while i < len(toks):
            t = toks[i]
            if t == "-o" and i + 1 < len(toks) and toks[i + 1] == "pipefail":
                enabled = True
                i += 2
                continue
            if t == "+o" and i + 1 < len(toks) and toks[i + 1] == "pipefail":
                enabled = False
                i += 2
                continue
            if t.startswith("-") and not t.startswith("--") and "o" in t[1:] and i + 1 < len(toks) and toks[i + 1] == "pipefail":
                enabled = True
                i += 2
                continue
            i += 1
    return enabled


_NONZERO_EXIT_RE = re.compile(r"""^(?:exit|return)\s+["']?(\d+|\$\?|\$\{\?\})["']?$""")


def _or_rhs_masks_failure(after: list[dict[str, object]], idx: int) -> bool:
    """True when `||` at `after[idx]` can swallow failure; returns False ONLY for top-level (or terminal subshell) `|| exit <non-zero>` / `|| { ...; exit <non-zero>; }`."""
    if idx + 1 >= len(after):
        return True
    raw_sp = after[idx].get("scope_path")
    sp = raw_sp if isinstance(raw_sp, tuple) and raw_sp else (0,)
    base_cb = int(after[idx].get("cond_brace") or 0)
    # Find end of RHS: either a single `exit <non-zero>` or a conditional brace block `{ ...; exit <non-zero>; }` in the same scope
    rhs_end = -1
    first_clean = str(after[idx + 1].get("seg_clean") or "").strip()
    m_single = _NONZERO_EXIT_RE.fullmatch(first_clean)
    if m_single and m_single.group(1) != "0" and after[idx + 1].get("sep_after") not in ("||", "|"):
        rhs_end = idx + 1
    elif int(after[idx + 1].get("cond_brace") or 0) > base_cb and after[idx + 1].get("scope_path") == sp:
        k = idx + 1
        while k < len(after) and int(after[k].get("cond_brace") or 0) > base_cb and after[k].get("scope_path") == sp:
            k += 1
        last_k = k - 1
        has_early_zero = any(
            (m_e := _NONZERO_EXIT_RE.fullmatch(str(after[j].get("seg_clean") or "").strip())) is not None
            and m_e.group(1) == "0"
            for j in range(idx + 1, last_k)
        )
        prev_sep_ok = last_k == idx + 1 or after[last_k - 1].get("sep_after") in (";", "\n")
        last_clean = str(after[last_k].get("seg_clean") or "").strip()
        m_blk = _NONZERO_EXIT_RE.fullmatch(last_clean)
        # Multi-statement `{ echo failed; exit $?; }` clobbers `$?` to 0 -> require literal non-zero code when `last_k > idx + 1`
        code_ok = bool(m_blk and m_blk.group(1) != "0" and (last_k == idx + 1 or m_blk.group(1) not in ("$?", "${?}")))
        if not has_early_zero and prev_sep_ok and code_ok and after[last_k].get("sep_after") not in ("||", "|"):
            rhs_end = last_k
    if rhs_end < 0:
        return True
    # Inside a subshell `(cmd || exit 1); echo done`, `exit 1` only exits the subshell; it masks failure if ANY segment follows the subshell!
    if len(sp) > 1 and rhs_end < len(after) - 1:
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
            if args[0] == "-e":
                interp_esc = True
            elif args[0] == "-E":
                interp_esc = False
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
    last_w = -1
    for idx, entry in enumerate(trace):
        if _entry_writes(entry):
            last_w = idx
    after = [e for e in trace[last_w + 1 :] if str(e["seg"]).strip() or e.get("branch_kw")]
    if not after:
        return False

    has_trap_mask = any(
        re.match(r"^\s*trap\b", str(e.get("seg_clean") or ""))
        and re.search(r"\b(?:exit|return)\s+0\b", str(e.get("seg_clean") or ""))
        for e in trace
    )

    verif_indices: list[int] = []
    captured_inners: dict[int, tuple[str, str]] = {}
    inline_masked = False
    after_unreach = _compute_unreachable_mask(after)
    for i, entry in enumerate(after):
        if after_unreach[i]:
            continue
        cap_pair = _captured_cmdsubst_verify_var(entry, after[i + 1 :], cwd_s, repo_s)
        if cap_pair:
            verif_indices.append(i)
            captured_inners[i] = cap_pair
            continue
        if entry.get("is_meta"):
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

    # Reject negated (`! pytest`) or backgrounded (`pytest &`) commands that mask failure exit codes
    for i in verif_indices:
        s_raw = str(after[i]["seg"]).strip()
        unq_s = _strip_quoted(s_raw).strip()
        if after[i]["sep_after"] == "&" or re.match(r"^!\s+", s_raw) or re.search(r"(?<![>&])&\s*$", unq_s):
            return False

    # Recursively unwrap nested `bash -c` / `sh -c` / `eval` (including wrapped `uv run bash -c ...` / `poetry run sh -c ...`)
    for i in verif_indices:
        s_toks = _unwrap_transparent_runners([str(t) for t in (after[i].get("tokens") or [])])
        nested_scripts = _extract_nested_shell_scripts(s_toks)
        if nested_scripts:
            if not all(_verification_run_accepted(ns, out_s, has_out, _depth=_depth + 1, cwd_s=cwd_s, repo_s=repo_s) for ns in nested_scripts):
                return False

    has_or_mask = any(
        after[j]["sep_after"] == "||" and _or_rhs_masks_failure(after, j)
        for j in range(verif_indices[0], len(after))
    )
    any_masked = inline_masked or has_trap_mask or has_or_mask or any(
        after[i]["sep_after"] == "|"
        or (after[i]["sep_after"] in (";", "\n") and i + 1 < len(after))
        for i in verif_indices
    )
    if not any_masked:
        if has_out and norm_out and _UNMASKED_HARD_FAILURE_RE.search(norm_out):
            return False
        return True

    if norm_out and MASKED_TEST_FAILURE_RE.search(norm_out):
        return False
    if not has_out:
        return not (inline_masked or has_trap_mask or has_or_mask)

    # Earlier masked verification segment redirecting output to an unread file hides failures -> reject
    for i in verif_indices[:-1]:
        if after[i]["sep_after"] in (";", "\n", "||"):
            seg_i = str(after[i]["seg_clean"])
            redirs_i = [r for _, r in _extract_redir_matches(seg_i) if r]
            if redirs_i:
                later = after[i + 1 :]
                if not any(any(Path(r).name in str(e["seg_clean"]) for r in redirs_i if r != "/dev/null") for e in later):
                    return False

    # Every piped verifier MUST flow exclusively through transparent pipe consumers (`tee`, `cat`, non-zero `tail`, `xcbeautify`)
    for vi in verif_indices:
        if after[vi]["sep_after"] == "|" and not _pipe_consumers_are_transparent("|", after[vi + 1 :]):
            return False

    # Unmasked final verification command in a `;`/`\n` chain (`npm run lint; npm run build`)
    last_idx = len(after) - 1
    if (
        not inline_masked
        and not has_trap_mask
        and not has_or_mask
        and last_idx in verif_indices
        and after[last_idx]["sep_after"] not in ("|", "||")
        and (last_idx == 0 or after[last_idx - 1]["sep_after"] != "|")
    ):
        return True

    v_idx = verif_indices[-1]
    v_seg = str(after[v_idx]["seg_clean"])
    v_sep = str(after[v_idx]["sep_after"])
    trailing = after[v_idx + 1 :]

    # Piped verification MUST flow only into transparent consumers (`tee`, `cat`, non-zero `tail`)
    if not _pipe_consumers_are_transparent(v_sep, trailing):
        return False

    # Track exact exit-code provenance from the verifier (`$?` only immediately after verifier; `PIPESTATUS` / `pipefail` only immediately after its pipeline)
    has_pipefail = _pipefail_enabled_before(trace[: last_w + 1] + after[:v_idx])
    if v_sep == "|":
        post_pipe_idx = 0
        while post_pipe_idx < len(trailing) and trailing[post_pipe_idx].get("sep_after") == "|":
            post_pipe_idx += 1
        post_pipe_idx += 1  # first segment AFTER the last consumer in the pipeline
    else:
        post_pipe_idx = 0 if v_sep in (";", "\n") else -1

    rc_vars: set[str] = set()
    printed_rc_ok: bool | None = None
    printed_rc_failed = False
    for t_idx, entry in enumerate(trailing):
        t_clean = str(entry["seg_clean"]).strip()
        is_direct_post = (t_idx == post_pipe_idx and post_pipe_idx >= 0)
        m_rc_assign = re.fullmatch(
            r"(?:(?:export|local|declare(?:\s+-[A-Za-z]+)*|typeset|readonly)\s+)?([A-Za-z_][A-Za-z0-9_]*)=(\$\?|\$\{\?\}|\$\{PIPESTATUS\[0\]\}|\$\{pipestatus\[1\]\})",
            t_clean,
        )
        if m_rc_assign:
            v_lhs, v_rhs = m_rc_assign.group(1), m_rc_assign.group(2)
            is_pipestatus = "PIPESTATUS" in v_rhs or "pipestatus" in v_rhs
            if is_direct_post and ((v_sep != "|" and not is_pipestatus) or (v_sep == "|" and (is_pipestatus or has_pipefail))):
                rc_vars.add(v_lhs)
            else:
                rc_vars.discard(v_lhs)
            continue
        m_rc_copy = re.fullmatch(
            r"(?:(?:export|local|declare(?:\s+-[A-Za-z]+)*|typeset|readonly)\s+)?([A-Za-z_][A-Za-z0-9_]*)=\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?",
            t_clean,
        )
        if m_rc_copy:
            if m_rc_copy.group(2) in rc_vars:
                rc_vars.add(m_rc_copy.group(1))
            else:
                rc_vars.discard(m_rc_copy.group(1))
            continue
        for rv in list(rc_vars):
            if _seg_reassigns_var(t_clean, rv):
                rc_vars.discard(rv)
        if re.match(r"^\s*(?:echo|printf)\b", t_clean):
            allow_dir = is_direct_post and (v_sep != "|" or has_pipefail)
            allow_ps = is_direct_post and v_sep == "|"
            rc_pat, is_bare = _build_rc_echo_pattern(
                t_clean, rc_vars, allow_direct_rc=allow_dir, allow_pipestatus=allow_ps
            )
            if rc_pat is not None:
                other_trailing = [e_o for idx_o, e_o in enumerate(trailing) if idx_o != t_idx]
                eff_rc_out = _strip_echoed_literals(norm_out, other_trailing) if other_trailing else norm_out
                non_empty = [ln.strip() for ln in eff_rc_out.splitlines() if ln.strip()]
                if not non_empty:
                    printed_rc_ok = False
                    printed_rc_failed = True
                elif is_bare and t_idx == len(trailing) - 1:
                    m_rc = rc_pat.match(non_empty[-1])
                    ok_v = bool(m_rc and all(int(g) == 0 for g in m_rc.groups()))
                    printed_rc_ok = ok_v
                    if not ok_v:
                        printed_rc_failed = True
                elif is_bare and t_idx == post_pipe_idx and post_pipe_idx == 0:
                    m_rc = rc_pat.match(non_empty[0])
                    ok_v = bool(m_rc and all(int(g) == 0 for g in m_rc.groups()))
                    printed_rc_ok = ok_v
                    if not ok_v:
                        printed_rc_failed = True
                else:
                    rc_matches = [m_ln for ln in non_empty for m_ln in [rc_pat.match(ln)] if m_ln]
                    if rc_matches:
                        ok_v = all(int(g) == 0 for m_ln in rc_matches for g in m_ln.groups())
                        printed_rc_ok = ok_v
                        if not ok_v:
                            printed_rc_failed = True
                    elif t_idx == len(trailing) - 1:
                        printed_rc_ok = False
                        printed_rc_failed = True

    # Also fail if ANY earlier verifier in the same command printed a non-zero exit code (`tsc: 2` before `eslint: 0`)
    if not printed_rc_failed and len(verif_indices) >= 2:
        for vi_prev, vi_next in zip(verif_indices[:-1], verif_indices[1:]):
            seg_between = after[vi_prev + 1 : vi_next]
            for idx_b, ent_b in enumerate(seg_between):
                tc_b = str(ent_b["seg_clean"]).strip()
                if re.match(r"^\s*(?:echo|printf)\b", tc_b):
                    p_b, _ = _build_rc_echo_pattern(tc_b, set(), allow_direct_rc=(idx_b == 0), allow_pipestatus=(idx_b == 0))
                    if p_b is not None:
                        ms_b = [m_ln for ln in norm_out.splitlines() for m_ln in [p_b.match(ln.strip())] if m_ln]
                        if ms_b and any(int(g) != 0 for m_ln in ms_b for g in m_ln.groups()):
                            printed_rc_failed = True
                            break

    if printed_rc_failed:
        return False
    if rc_vars and trailing and not inline_masked and not has_trap_mask and not has_or_mask:
        last_t = str(trailing[-1]["seg_clean"]).strip()
        prev_last_sep = str(trailing[-2].get("sep_after") or "") if len(trailing) >= 2 else v_sep
        m_exit_rc = re.fullmatch(r"""exit\s+["']?\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?["']?""", last_t)
        trail_unreach = _compute_unreachable_mask(trailing)
        if (
            m_exit_rc
            and m_exit_rc.group(1) in rc_vars
            and prev_last_sep not in ("&&", "||", "|")
            and not trail_unreach[-1]
        ):
            return True
    if printed_rc_ok is not None:
        return printed_rc_ok

    cap_pair_v = captured_inners.get(v_idx)
    eff_out = _strip_echoed_literals(norm_out, trailing, allowed_vars={cap_pair_v[0]} if cap_pair_v else None)
    if eff_out.strip() and MASKED_TEST_PASS_RE.search(eff_out):
        if v_sep != "|" and _trailing_has_selective_filter(trailing, is_pipe=False):
            return False
        return True

    is_silent_v = (
        _captured_inner_is_unmasked_silent(cap_pair_v[1], cwd_s, repo_s)
        if cap_pair_v
        else _is_silent_verify_segment(v_seg)
    )
    if not inline_masked and not has_trap_mask and not has_or_mask and is_silent_v and v_sep != "||":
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
    write_idx = [i for i, entry in enumerate(trace) if _entry_writes(entry)]
    last_write = max(write_idx, default=-1)
    after = trace[last_write + 1 :] if last_write >= 0 else trace
    after_unreach = _compute_unreachable_mask(after)
    runs = any(
        not after_unreach[i_a]
        and (
            (
                not e.get("is_meta")
                and _is_verification_segment(
                    str(e["seg"]),
                    e.get("writes"),
                    tokens=[str(t) for t in (e.get("tokens") or [])],
                    heredoc_body=_seg_heredoc_body(str(e["seg"]), hd_by_idx),
                    cwd_s=cwd_s,
                    repo_s=repo_s,
                )
            )
            or bool(_captured_cmdsubst_verify_var(e, after[i_a + 1 :], cwd_s, repo_s))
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


def _eval_verification_state(
    entries: list[dict], final_text: str | None = None, cwd: str | Path | None = None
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
    last_commit_step = -1.0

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

    def _pure_head_revert_paths(cmd: str, t_cwd: Path | None, t_repo: Path | None) -> set[str] | None:
        trace_r, _ = _analyze_cmd_trace(cmd, cwd=t_cwd, repo_root=t_repo)
        reverted: set[str] = set()
        for ent in trace_r:
            toks_r = [str(t) for t in (ent.get("tokens") or [])]
            if not toks_r:
                if _entry_writes(ent):
                    return None
                continue
            r_paths, g_cwd = _extract_git_head_revert_paths_from_tokens(toks_r, ent.get("cwd") if isinstance(ent.get("cwd"), Path) else t_cwd)
            if r_paths:
                for rp_raw in r_paths:
                    reverted.add(_norm_turn_path(rp_raw, g_cwd or t_cwd, t_repo))
                continue
            if _entry_writes(ent):
                return None
        return reverted if reverted else None

    def record(name: str, args: object, call_id: str | None = None) -> None:
        nonlocal last_edit, last_run, opaque_edit_step, last_commit_step
        if name == "exec":
            for sub_name, sub_args in _extract_codex_exec_calls(args):
                record(sub_name, sub_args, call_id)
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
            if isinstance(verify_cmd, str) and verify_cmd.strip() and not failed:
                _, runs = _shell_effect(verify_cmd, cwd_s, repo_s)
                if runs:
                    last_run = step + 0.5
            return
        if _is_mcp_run_checks(name):
            cmds = parsed.get("commands") if isinstance(parsed, dict) else None
            if isinstance(cmds, str):
                try:
                    cmds = json.loads(cmds)
                except json.JSONDecodeError:
                    cmds = None
            if isinstance(cmds, list) and cmds:
                any_writes, any_runs = False, False
                for item in cmds:
                    cstr = item.get("command") if isinstance(item, dict) else (item if isinstance(item, str) else "")
                    ic_s, ir_s = _ctx_strs(item) if isinstance(item, dict) else (cwd_s, repo_s)
                    if cstr:
                        w, r = _shell_effect(cstr, ic_s, ir_s)
                        any_writes = any_writes or w
                        any_runs = any_runs or r
                if any_writes and not failed:
                    opaque_edit_step = float(step)
                    _recompute_last_edit()
                if any_runs and not failed:
                    last_run = step + 0.5 if any_writes else step
            elif not failed:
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
                if not failed:
                    last_run = step
                return
            writes, runs = _shell_effect(cmd, cwd_s, repo_s)
            if not failed and "commit" in cmd:
                tr_c, _ = _analyze_cmd_trace(cmd, cwd=t_cwd_p, repo_root=t_repo_p)
                if any(
                    (g_sub := _git_subcommand_with_cwd([str(t) for t in (ec.get("tokens") or [])])) is not None
                    and g_sub[0] == "commit"
                    for ec in tr_c
                ):
                    last_commit_step = float(step)
            if writes and (not failed or (bool(call_id and call_id in drift_ok_ids) and not hook_denied)):
                rev_ps = _pure_head_revert_paths(cmd, t_cwd_p, t_repo_p) if not failed else None
                if rev_ps and t_repo_p is not None:
                    cur_d = _git_dirty_files(t_repo_p)
                    # Only clear a file as reverted if it was edited AFTER the last commit in this turn (never a committed edit!)
                    if isinstance(cur_d, set) and all(rp not in cur_d for rp in rev_ps):
                        all_uncommitted = all(
                            rp not in edited_file_steps or edited_file_steps[rp] > last_commit_step
                            for rp in rev_ps
                        )
                        if all_uncommitted:
                            for rp in rev_ps:
                                edited_file_steps.pop(rp, None)
                            _recompute_last_edit()
                            writes = False
                if writes:
                    opaque_edit_step = float(step)
                    _recompute_last_edit()
            if runs and not failed:
                has_out = bool(call_id and call_id in call_outputs)
                out_s = call_outputs.get(call_id, "") if has_out else ""
                if not _verification_run_accepted(cmd, out_s, has_out, cwd_s=cwd_s, repo_s=repo_s):
                    return
                last_run = step + 0.5 if writes else step

    for kind, a, b, cid in _iter_turn_events(turn):
        step += 1
        if kind == "tool":
            record(str(a), b, cid)
        else:
            transcript_text = str(a)

    text = final_text if final_text is not None else transcript_text
    unverified = last_edit >= 0 and last_run < last_edit
    return unverified, unverified and claims_success(text), last_run >= 0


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


def _write_guard_session_receipt(repo_root: Path, session_id: str, data: dict) -> None:
    if not session_id:
        return
    _write_receipt(_receipt_dir(), _session_receipt_key(repo_root, session_id), data)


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
    if not rel or rel.startswith(("specs/", "openspec/", "changes/", ".harness/")):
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
) -> bool:
    if _emergency_active(repo_root, agent_created_emergencies) or not _is_managed_repo(repo_root):
        return False
    open_changes: list[Path] = []
    approved_changes: list[Path] = []
    for d in _discover_active_change_dirs(repo_root):
        prop = d / "proposal.md"
        if prop.is_file():
            if _proposal_has_open_decisions(prop):
                open_changes.append(d)
            else:
                approved_changes.append(d)
    if not open_changes:
        return False
    if edited_code_paths:
        rr = _safe_resolve(repo_root)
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
            open_declared = set().union(*(_change_declared_files(c) for c in open_changes))
            if not any(_file_plan_matches(p, open_declared) for p in norm_edited):
                for ch in approved_changes:
                    declared = _change_declared_files(ch)
                    if declared and all(_file_plan_matches(p, declared) for p in norm_edited):
                        return False
    return True


def _match_spec_tool_segment(seg: str) -> str | None:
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
    if script_name == "check_indexes.py":
        return "check_indexes"
    subcmd = next((a for a in rest if not a.startswith("-")), "")
    if subcmd in ("validate", "drift", "audit", "status", "overlap", "init"):
        return subcmd
    if subcmd == "merge" and "--write" in rest:
        return "merge_write"
    return None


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
    out: list[str] = []
    for p_raw in raw_paths:
        p_obj = Path(_expand_tilde(p_raw))
        out.append(str(g_cwd / p_obj) if (g_cwd is not None and not p_obj.is_absolute()) else p_raw)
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
) -> tuple[bool, set[str], bool]:
    rr = _safe_resolve(repo_root)
    ra = _safe_resolve(arch_ch) if arch_ch.exists() else arch_ch
    if rr is None or ra is None:
        return False, set(), False
    try:
        arch_rel = ra.relative_to(rr).as_posix() if arch_ch.exists() else arch_ch.relative_to(repo_root).as_posix()
    except ValueError:
        return False, set(), False
    m_ar = re.match(r"^((?:openspec/|specs/)?changes)/archive/([^/]+)$", arch_rel, re.I)
    if not m_ar or not arch_ch.is_dir():
        return False, set(), False
    ch_root, arch_name = m_ar.group(1), m_ar.group(2)
    if baseline_head and _git_ls_tree_ref(repo_root, baseline_head, arch_rel):
        return False, set(), False
    if reconciled_archives and arch_rel in reconciled_archives:
        cur_dig = _archive_dir_digest(arch_ch)
        if cur_dig and cur_dig == reconciled_archives.get(arch_rel):
            return True, _change_declared_files(arch_ch), False
        return False, set(), False
    prop = arch_ch / "proposal.md"
    if not prop.is_file() or _proposal_has_open_decisions(prop):
        return False, set(), False
    if _check_archived_change_completeness([arch_ch], repo_root):
        return False, set(), False

    stripped_slug = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", arch_name)
    cand_slugs = [stripped_slug] + ([arch_name] if arch_name != stripped_slug else [])

    if baseline_head:
        for slug in cand_slugs:
            orig_rel = f"{ch_root}/{slug}"
            if (repo_root / orig_rel).exists():
                continue
            if _git_show_ref(repo_root, baseline_head, f"{orig_rel}/proposal.md") is None:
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
                return True, declared, False
            meta_txt = _git_show_ref(repo_root, baseline_head, f"{orig_rel}/.openspec.yaml") or ""
            meta = _parse_yaml_simple_exact(meta_txt)
            if meta.get("legacy_unscoped") is True:
                return True, set(), True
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
            return True, set(), (base_reqs > max_lim or len(spec_files) > 4)

    for slug in cand_slugs:
        orig_rel = f"{ch_root}/{slug}"
        if (repo_root / orig_rel).exists():
            continue
        if (f"{orig_rel}/proposal.md" in baseline_dirty) or (from_turn_mv and not baseline_head):
            declared = _change_declared_files(arch_ch)
            if declared:
                return True, declared, False
            fp_mode = mod.file_plan_status(arch_ch, repo_root=repo_root) if (mod and hasattr(mod, "file_plan_status")) else "degraded_single_file"
            return True, set(), fp_mode == "disabled_legacy"

    if from_turn_mv:
        same_turn_set = same_turn_created_proposals or set()
        for slug in cand_slugs:
            orig_rel = f"{ch_root}/{slug}"
            if (repo_root / orig_rel).exists() or orig_rel in same_turn_set or slug in same_turn_set:
                continue
            has_delta = (arch_ch / "specs").is_dir() and any((arch_ch / "specs").rglob("spec.md"))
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
                return True, _change_declared_files(arch_ch), False
    return False, set(), False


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
    archived_approved_fp: set[str],
    archived_brownfield_ok: bool,
    archive_mv_dests: list[Path] | None,
    mod: object | None,
) -> str | None:
    approved_fp_union: set[str] = set()
    in_progress_fp_slugs: list[str] = []
    has_unbounded_legacy = False
    degraded_undeclared_slugs: list[str] = []
    open_dec_slugs: list[str] = []

    for ch in active_changes:
        prop = ch / "proposal.md"
        if not prop.is_file():
            continue
        if _proposal_has_open_decisions(prop):
            open_dec_slugs.append(ch.name)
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

    def _is_already_reconciled(rel: str) -> bool:
        h = _file_sha256(repo_root / rel)
        return bool(reconciled_prod.get(rel) and h == reconciled_prod.get(rel))

    if in_progress_fp_slugs:
        unlisted: list[str] = []
        for rel in sorted(newly_dirty):
            if _is_already_reconciled(rel):
                continue
            if not (_is_prod_source_path(rel, repo_root=repo_root) or _is_structural_boundary(rel)):
                continue
            if archived_approved_fp and _file_plan_matches(rel, archived_approved_fp):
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
            if archived_approved_fp and _file_plan_matches(rel, archived_approved_fp):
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
        max_unreconciled = 0 if (open_dec_slugs or (archive_mv_dests and archived_approved_fp and not archived_brownfield_ok)) else 1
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
    srec = _read_guard_session_receipt(repo_root, session_id)
    if not isinstance(srec, dict):
        return
    blocked_hashes = dict(srec.get("stop_blocked_hashes") or {}) if isinstance(srec.get("stop_blocked_hashes"), dict) else {}
    cur_oids = _git_working_tree_oids(repo_root, flagged_files, expected_oids=srec.get("baseline_wt_oids"))
    changed = False
    for rel in sorted(flagged_files):
        h = cur_oids.get(rel, "__DELETED__")
        if blocked_hashes.get(rel) != h:
            blocked_hashes[rel] = h
            changed = True
    cur_head = read_git_head_fast(repo_root)
    base_head = str(srec.get("baseline_head") or "").strip()
    if cur_head and cur_head != base_head and srec.get("stop_blocked_head") != cur_head:
        srec["stop_blocked_head"] = cur_head
        changed = True
    if changed:
        srec["stop_blocked_hashes"] = blocked_hashes
        _write_guard_session_receipt(repo_root, session_id, srec)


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
    state_sink: dict[str, object] | None = None,
) -> tuple[str | None, bool, dict[str, str]]:
    """Stop-time ground-truth git reconciliation against guard_check's session baseline."""
    srec = _read_guard_session_receipt(repo_root, session_id)
    if srec is None or not isinstance(srec.get("baseline_dirty"), list) or _emergency_active(repo_root, agent_emergencies):
        return None, False, {}
    if not turn_ran_any_tool and _absorb_inter_turn_human_edits(
        srec,
        repo_root,
        cur_turn_fp=cur_turn_fp,
        prev_turn_write_paths=set(srec.get("cur_turn_write_paths") or []),
        prev_turn_had_exec=bool(srec.get("cur_turn_had_exec") or srec.get("cur_turn_had_write_or_commit")),
    ):
        _write_guard_session_receipt(repo_root, session_id, srec)
    baseline = {str(x) for x in srec["baseline_dirty"] if isinstance(x, str)}
    baseline_head = str(srec.get("baseline_head") or "").strip()
    baseline_refs = srec.get("baseline_refs") if isinstance(srec.get("baseline_refs"), dict) else None
    baseline_ts = int(srec.get("baseline_ts") or 0)
    external_commit_shas = srec.get("external_commit_shas") if isinstance(srec.get("external_commit_shas"), list) else None
    captured_outs = {str(x) for x in (srec.get("captured_output_files") or []) if isinstance(x, str)}
    reconciled_living = srec.get("reconciled_living_hashes") if isinstance(srec.get("reconciled_living_hashes"), dict) else {}
    reconciled_prod = srec.get("reconciled_prod_hashes") if isinstance(srec.get("reconciled_prod_hashes"), dict) else {}
    reconciled_archives = srec.get("reconciled_archives") if isinstance(srec.get("reconciled_archives"), dict) else {}

    for prev_arch_rel, prev_dig in reconciled_archives.items():
        if not isinstance(prev_arch_rel, str) or not isinstance(prev_dig, str):
            continue
        prev_ad = repo_root / prev_arch_rel
        if not prev_ad.is_dir() or _archive_dir_digest(prev_ad) != prev_dig:
            return (
                f"Ground-truth git check blocked: `{prev_arch_rel}` under `changes/archive/` was modified or deleted "
                "after being archived in this session. Revert archive tampering.",
                False,
                {},
            )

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
    raw_newly_dirty = {
        r for r in ((cur_dirty - unchanged_base) | committed_since)
        if r not in captured_outs and not _is_reconcile_noise(r, repo_root=repo_root)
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
    if dirty_living and last_merge_write < 0:
        merged_living = srec.get("merged_living_hashes") if isinstance(srec.get("merged_living_hashes"), dict) else {}

        def _is_prior_merged_living(rel_liv: str) -> bool:
            cur_h = _file_sha256(repo_root / rel_liv) or "__DELETED__"
            if merged_living.get(rel_liv) == cur_h:
                return True
            if mod is not None and hasattr(mod, "_read_merge_receipt") and cur_h != "__DELETED__":
                liv_p = repo_root / rel_liv
                for ch_d in active_changes:
                    try:
                        mrec = mod._read_merge_receipt(ch_d, liv_p)
                    except Exception:
                        mrec = None
                    if not isinstance(mrec, dict):
                        continue
                    if mrec.get("merged_sha256") == cur_h:
                        return True
                    known_m = mrec.get("known_merged_shas")
                    if isinstance(known_m, list) and cur_h in known_m:
                        return True
            return False

        unmerged_dirty_living = [r for r in dirty_living if not _is_prior_merged_living(r)]
        if unmerged_dirty_living and active_changes:
            slugs = ", ".join(f"`changes/{c.name}/`" for c in active_changes)
            return _block(
                f"Ground-truth git check blocked: living spec(s) {', '.join(f'`{x}`' for x in unmerged_dirty_living)} "
                f"were modified directly while active change(s) ({slugs}) are in flight without `spec_check.py merge --write`."
            )
        if require_living_audit and (last_audit < 0 or (_has_spec_index(repo_root) and last_index_check < 0)):
            return _block(ARCHIVE_AUDIT_REASON if (dirty_living and not unmerged_dirty_living) else LIVING_SPEC_AUDIT_REASON)

    # Verify any newly created archive directories
    archived_approved_fp: set[str] = set()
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
            ad = repo_root / m_ar.group(1)
            rad = (_safe_resolve(ad) or ad) if ad.exists() else ad
            if rad not in seen_arch:
                seen_arch.add(rad)
                recently_archived.append((ad, False))
    rr_res = _safe_resolve(repo_root)
    for arch_ch, from_mv in recently_archived:
        v_ok, v_fp, v_bf = _verified_archived_change_info(
            repo_root, baseline_head, baseline, arch_ch, mod,
            from_turn_mv=from_mv,
            reconciled_archives=reconciled_archives,
            same_turn_created_proposals=same_turn_created_proposals,
        )
        if v_ok:
            archived_approved_fp.update(v_fp)
            archived_brownfield_ok = archived_brownfield_ok or v_bf
            ra = _safe_resolve(arch_ch)
            if ra is not None and rr_res is not None:
                try:
                    arch_rel_s = ra.relative_to(rr_res).as_posix()
                    dig = _archive_dir_digest(arch_ch)
                    if dig:
                        verified_archive_digests[arch_rel_s] = dig
                except ValueError:
                    pass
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

    fp_err = _check_reconciled_file_plan_and_tier0(
        repo_root, newly_dirty, active_changes, baseline_head,
        reconciled_prod, archived_approved_fp, archived_brownfield_ok, archive_mv_dests, mod,
    )
    if fp_err:
        return _block(fp_err)

    added_any = False
    for rel in sorted(newly_dirty):
        h = _file_sha256(repo_root / rel)
        if reconciled_prod.get(rel) and h == reconciled_prod.get(rel):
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


def _living_specs_already_reconciled(repo_root: Path | None, session_id: str) -> bool:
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
    if not isinstance(rec_liv, dict) or not rec_liv:
        return False
    baseline = {str(x) for x in (srec.get("baseline_dirty") or []) if isinstance(x, str)}
    for rel in cur_dirty - baseline:
        if LIVING_SPEC_PATH_RE.match(rel) and (_file_sha256(repo_root / rel) or "__DELETED__") != rec_liv.get(rel):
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
) -> None:
    srec = _read_guard_session_receipt(repo_root, session_id)
    if srec is None or not isinstance(srec.get("baseline_dirty"), list):
        if audited_living and _git_dirty_files(repo_root) is None:
            srec_ng = dict(srec) if isinstance(srec, dict) else {}
            srec_ng["reconciled_living_hashes"] = _living_spec_hashes_on_disk(repo_root)
            srec_ng["reconciled_living_nongit"] = True
            _write_guard_session_receipt(repo_root, session_id, srec_ng)
        return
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
                srec["reconciled_living_hashes"] = _living_spec_hashes_on_disk(repo_root)
                srec["reconciled_living_nongit"] = True
                _write_guard_session_receipt(repo_root, session_id, srec)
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
    rec_liv = dict(srec.get("reconciled_living_hashes") or {}) if isinstance(srec.get("reconciled_living_hashes"), dict) else {}
    mrg_liv = dict(srec.get("merged_living_hashes") or {}) if isinstance(srec.get("merged_living_hashes"), dict) else {}
    rec_prod = dict(srec.get("reconciled_prod_hashes") or {}) if isinstance(srec.get("reconciled_prod_hashes"), dict) else {}
    rec_arch = dict(srec.get("reconciled_archives") or {}) if isinstance(srec.get("reconciled_archives"), dict) else {}
    unver_prod = dict(srec.get("unverified_prod_hashes") or {}) if isinstance(srec.get("unverified_prod_hashes"), dict) else {}
    changed = False
    if persist_paths:
        _prime_git_ignored_cache(repo_root, persist_paths)
    for rel in persist_paths:
        h = _file_sha256(repo_root / rel)
        if LIVING_SPEC_PATH_RE.match(rel):
            liv_h = h or "__DELETED__"
            if merged_living and mrg_liv.get(rel) != liv_h:
                mrg_liv[rel] = liv_h
                changed = True
            if audited_living and rec_liv.get(rel) != liv_h:
                rec_liv[rel] = liv_h
                changed = True
        elif h and include_prod and (_is_prod_source_path(rel, repo_root=repo_root) or _is_high_signal_sync_path(rel)):
            if rec_prod.get(rel) != h:
                rec_prod[rel] = h
                changed = True
    if verified_archives:
        for arch_rel, dig in verified_archives.items():
            if arch_rel and dig and rec_arch.get(arch_rel) != dig:
                rec_arch[arch_rel] = dig
                changed = True
    if clear_unverified_prod and unver_prod:
        unver_prod = {}
        changed = True
    elif unverified_prod_files:
        for rel in sorted(unverified_prod_files):
            h = _file_sha256(repo_root / rel) or "__DELETED__"
            if unver_prod.get(rel) != h:
                unver_prod[rel] = h
                changed = True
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
        if (
            srec.get("last_stop_head") != stop_head
            or srec.get("last_stop_dirty_hashes") != stop_dirty
            or srec.get("stop_completed") is not True
            or srec.get("cur_turn_write_paths")
            or srec.get("cur_turn_had_exec")
            or srec.get("cur_turn_had_write_or_commit")
            or srec.get("stop_blocked_hashes")
            or srec.get("stop_blocked_head")
        ):
            srec["last_stop_head"] = stop_head
            srec["last_stop_dirty_hashes"] = stop_dirty
            srec["stop_completed"] = True
            srec["cur_turn_write_paths"] = []
            srec["cur_turn_had_exec"] = False
            srec["cur_turn_had_write_or_commit"] = False
            srec["stop_blocked_hashes"] = {}
            srec["stop_blocked_head"] = ""
            changed = True
    if changed:
        srec["reconciled_living_hashes"] = rec_liv
        srec["merged_living_hashes"] = mrg_liv
        srec["reconciled_prod_hashes"] = rec_prod
        srec["reconciled_archives"] = rec_arch
        srec["unverified_prod_hashes"] = unver_prod
        _write_guard_session_receipt(repo_root, session_id, srec)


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
                for m_op, tgt in extract_shell_write_targets(cmd, cwd=t_cwd, repo_root=base_repo):
                    if m_op != "archive":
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
) -> None:
    """Persist or clear `unverified_prod_hashes` without requiring a spec-managed baseline (works in unmanaged & warn-mode repos)."""
    if verif_root is None or not session_id:
        return
    srec = _read_guard_session_receipt(verif_root, session_id)
    srec = dict(srec) if isinstance(srec, dict) else {}
    unver = dict(srec.get("unverified_prod_hashes") or {}) if isinstance(srec.get("unverified_prod_hashes"), dict) else {}
    changed = False
    if clear:
        if unver:
            unver = {}
            changed = True
        if srec.get("cur_turn_write_paths") or srec.get("stop_completed") is not True:
            srec["cur_turn_write_paths"] = []
            srec["stop_completed"] = True
            changed = True
    elif unverified_files:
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
                base_dirty = {str(x) for x in (srec.get("baseline_dirty") or []) if isinstance(x, str)}
                unchanged = _unchanged_baseline_dirty(verif_root, srec, base_dirty, cur_dirty) if base_dirty else set()
                dirty_non_doc = {
                    r for r in (cur_dirty - unchanged)
                    if not (r.lower().endswith(DOC_SUFFIXES) or Path(r).name.lower() == ".openspec.yaml" or _is_reconcile_noise(r, repo_root=verif_root))
                }
                if dirty_non_doc:
                    resolved_files.update(dirty_non_doc)
                elif not resolved_files and turn_committed:
                    cur_head = read_git_head_fast(verif_root)
                    sentinel = f"head:{cur_head}" if cur_head else "1"
                    if unver.get("__TURN_EDITED__") != sentinel:
                        unver["__TURN_EDITED__"] = sentinel
                        changed = True
            elif not resolved_files:
                if unver.get("__TURN_EDITED__") != "1":
                    unver["__TURN_EDITED__"] = "1"
                    changed = True
        rr_ver = _safe_resolve(verif_root) or verif_root
        for rel in sorted(resolved_files):
            if isinstance(cur_dirty, set) and not turn_committed:
                p_chk = Path(rel) if Path(rel).is_absolute() else (verif_root / rel)
                rp_chk = _safe_resolve(p_chk) or p_chk
                try:
                    rel_chk = rp_chk.relative_to(rr_ver).as_posix()
                except ValueError:
                    rel_chk = rel
                if rel_chk not in cur_dirty:
                    if rel in unver:
                        del unver[rel]
                        changed = True
                    continue
            p = Path(rel) if Path(rel).is_absolute() else (verif_root / rel)
            h = _file_sha256(p) or "__DELETED__"
            if unver.get(rel) != h:
                unver[rel] = h
                changed = True
        if srec.get("cur_turn_write_paths") or srec.get("stop_completed") is not True:
            srec["cur_turn_write_paths"] = []
            srec["stop_completed"] = True
            changed = True
    if changed:
        srec["unverified_prod_hashes"] = unver
        _write_guard_session_receipt(verif_root, session_id, srec)


def _has_pending_unverified_edit(repo_root: Path | None, session_id: str) -> bool:
    """True when a prior neutral or Stop-retried turn left an unverified code edit still present on disk."""
    if repo_root is None or not session_id:
        return False
    srec = _read_guard_session_receipt(repo_root, session_id)
    if not isinstance(srec, dict):
        return False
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


def _extract_archive_mv_dest(seg: str, cur_cwd: Path | None) -> Path | None:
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
    if dst_p.name == "archive" and dst_p.is_dir():
        cand = dst_p / Path(pos[-2]).name
        if cand.is_dir():
            return cand
    return dst_p if dst_p.is_dir() else None


def _check_archived_change_completeness(arch_dirs: list[Path], repo_root: Path | None) -> str | None:
    mod = _load_spec_check()
    if mod is None:
        return None
    for ad in arch_dirs:
        if not ad.is_dir():
            continue
        eff_root = repo_root or _find_managed_root(ad)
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

    def _ensure_root(raw_p: str, active_cwd: Path | None) -> Path | None:
        nonlocal repo_root, repo_root_res
        if repo_root is not None:
            return repo_root
        p = Path(_expand_tilde(raw_p.strip("<>'\"")))
        if not p.is_absolute() and active_cwd is not None:
            p = active_cwd / p
        found = _find_managed_root(p)
        if found is not None:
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

            spec_kind = _match_spec_tool_segment(seg_clean)
            masked_exit = sep_after in ("|", "||")
            if allow_drift_only:
                if spec_kind == "drift" and _spec_output_satisfies("drift", out_txt, masked_exit):
                    st["last_spec_drift"] = max(st["last_spec_drift"], seg_step)
                prev_sep, prev_was_false = sep_after, False
                continue

            arch_kind = _archive_segment_kind(seg_clean)
            if arch_kind == "mv":
                st["last_archive_mv"] = max(st["last_archive_mv"], seg_step)
                dest_p = _extract_archive_mv_dest(seg_clean, cur_cwd)
                if dest_p is not None and dest_p not in st["archive_mv_dests"]:
                    st["archive_mv_dests"].append(dest_p)
                prev_sep, prev_was_false = sep_after, False
                continue
            if arch_kind == "mkdir":
                prev_sep, prev_was_false = sep_after, False
                continue
            if spec_kind is not None:
                if repo_root is None:
                    spec_toks = _shlex_tokens(seg_clean)
                    for idx_st, st_tok in enumerate(spec_toks):
                        if st_tok in ("--specs", "--root") and idx_st + 1 < len(spec_toks):
                            if _ensure_root(spec_toks[idx_st + 1], cur_cwd) is not None:
                                break
                        elif st_tok.startswith(("--specs=", "--root=")):
                            if _ensure_root(st_tok.split("=", 1)[1], cur_cwd) is not None:
                                break
                        elif idx_st >= 2 and not st_tok.startswith("-") and "/" in st_tok and Path(st_tok).name not in ("spec_check.py", "check_indexes.py"):
                            if _ensure_root(st_tok, cur_cwd) is not None:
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
                prev_sep, prev_was_false = sep_after, False
                continue

            reverted_raw = _extract_git_head_revert_paths_from_seg(seg_clean, cur_cwd)
            if reverted_raw:
                for rv in reverted_raw:
                    rr = _ensure_root(rv, cur_cwd)
                    r_rel = _cached_rel(rv, rr, cur_cwd)
                    if r_rel:
                        st["edited_prod_files"].discard(r_rel)
                        st["edited_signal_files"].discard(r_rel)
                        st["edited_code_paths"].discard(r_rel)
                prev_sep, prev_was_false = sep_after, False
                continue

            writes = [w for w in (entry.get("writes") or []) if isinstance(w, tuple) and w[0] != "archive"]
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
            state_sink=recon_state,
        )

    is_pure_merge_or_archive = (last_merge_write >= 0 or last_archive_mv >= 0) and not turn_had_sync_edits
    synced_this_turn = edited_delta_spec or is_pure_merge_or_archive or (last_spec_drift >= last_sync_edit and last_spec_drift >= 0)

    def _update_unsynced_watermark(*, exempt_reset: bool = False) -> None:
        if not (persist_on_allow and repo_root is not None and session_id):
            return
        srec_u = _read_guard_session_receipt(repo_root, session_id)
        if not isinstance(srec_u, dict):
            return
        if synced_this_turn or exempt_reset:
            if srec_u.get("unsynced_prod_files") or srec_u.get("unsynced_code_turns"):
                srec_u["unsynced_prod_files"] = []
                srec_u["unsynced_code_turns"] = 0
                _write_guard_session_receipt(repo_root, session_id, srec_u)
        elif edited_prod_files or edited_signal_files:
            prev_p = set(srec_u.get("unsynced_prod_files", []))
            prev_t = int(srec_u.get("unsynced_code_turns", 0))
            srec_u["unsynced_prod_files"] = sorted(prev_p | set(edited_prod_files))
            srec_u["unsynced_code_turns"] = prev_t + 1
            _write_guard_session_receipt(repo_root, session_id, srec_u)

    if retry_pass:
        if repo_root is not None and session_id and git_block is None and arch_err is None:
            _persist_reconciled_git_state(
                repo_root, session_id, audited_living=audited_living, merged_living=merged_living,
                include_prod=not unverified_edit, verified_archives=verified_archive_digests,
                unverified_prod_files=(edited_prod_files | edited_code_paths) if unverified_edit else None,
                clear_unverified_prod=ran_verify and not unverified_edit,
                reconciled_state=recon_state,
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
            cum_p_nc = prev_p_nc | set(edited_prod_files)
            cum_t_nc = prev_t_nc + 1
            hard_nc = bool(edited_signal_files and (edited_prod_files or cum_p_nc))
            exempt_nc = bool(SPEC_SYNC_EXEMPT_RE.search(text))
            if _has_active_spec_bearing_change(repo_root, agent_emergencies):
                if hard_nc or (cum_t_nc >= 3 and bool(cum_p_nc) and not exempt_nc):
                    return SPEC_SYNC_REASON
            if exempt_nc and not hard_nc:
                exempt_nc_reset = True
        if persist_on_allow and repo_root is not None and session_id:
            _persist_reconciled_git_state(
                repo_root, session_id, audited_living=audited_living, merged_living=merged_living,
                include_prod=not unverified_edit, verified_archives=verified_archive_digests,
                unverified_prod_files=(edited_prod_files | edited_code_paths) if unverified_edit else None,
                clear_unverified_prod=ran_verify and not unverified_edit,
                reconciled_state=recon_state,
            )
            _update_unsynced_watermark(exempt_reset=exempt_nc_reset)
        return None

    if git_block is not None:
        return git_block
    if verified_archive_digests and not persist_on_allow and repo_root is not None and session_id:
        _persist_reconciled_git_state(
            repo_root, session_id, audited_living=False, include_prod=False,
            verified_archives=verified_archive_digests, mark_stop_completed=False,
            reconciled_state=recon_state,
        )
    if added_dirty_prod and not turn_had_sync_edits and last_merge_write < 0 and last_archive_mv < 0:
        last_sync_edit = float(st["step"])
        synced_this_turn = edited_delta_spec or is_pure_merge_or_archive or (last_spec_drift >= last_sync_edit and last_spec_drift >= 0)

    if last_spec_edit >= 0 and last_spec_check < last_spec_edit:
        if not (last_archive_mv >= last_spec_edit or (last_merge_write >= last_spec_edit and last_audit >= last_merge_write)):
            return SPEC_VALIDATE_REASON

    if last_living_spec_edit >= 0:
        if last_audit < last_living_spec_edit or (_has_spec_index(repo_root) and last_index_check < last_living_spec_edit):
            return LIVING_SPEC_AUDIT_REASON

    if (last_code_edit >= 0 or added_dirty_prod) and repo_root is not None and _has_open_active_decisions(repo_root, agent_emergencies, edited_code_paths | edited_prod_files):
        return OPEN_DEC_REASON

    if last_merge_write >= 0:
        if last_audit < last_merge_write or (_has_spec_index(repo_root) and last_index_check < last_merge_write):
            return ARCHIVE_AUDIT_REASON
    elif last_archive_mv >= 0 and not _living_specs_already_reconciled(repo_root, session_id):
        if last_audit < 0 or (_has_spec_index(repo_root) and last_index_check < 0):
            return ARCHIVE_AUDIT_REASON

    # Cross-turn cumulative Vibe Spec sync gate
    srec_sync = _read_guard_session_receipt(repo_root, session_id) if (repo_root is not None and session_id) else None
    prev_unsynced_prod = set(srec_sync.get("unsynced_prod_files", [])) if isinstance(srec_sync, dict) else set()
    prev_unsynced_turns = int(srec_sync.get("unsynced_code_turns", 0)) if isinstance(srec_sync, dict) else 0
    if repo_root is not None and not synced_this_turn and (last_sync_edit >= 0 or edited_prod_files or edited_signal_files or prev_unsynced_prod):
        cum_prod = prev_unsynced_prod | set(edited_prod_files)
        cum_turns = prev_unsynced_turns + (1 if (edited_prod_files or edited_signal_files) else 0)
        hard_sync = bool(edited_signal_files and (edited_prod_files or cum_prod))
        multi_file_sync = len(cum_prod) >= 2 or (cum_turns >= 3 and bool(cum_prod))
        exempt_stated = bool(SPEC_SYNC_EXEMPT_RE.search(text))
        if _has_active_spec_bearing_change(repo_root, agent_emergencies):
            if hard_sync or (multi_file_sync and not exempt_stated):
                return SPEC_SYNC_REASON
        if persist_on_allow and isinstance(srec_sync, dict) and session_id:
            if exempt_stated and not hard_sync:
                srec_sync["unsynced_prod_files"] = []
                srec_sync["unsynced_code_turns"] = 0
            else:
                srec_sync["unsynced_prod_files"] = sorted(cum_prod)
                srec_sync["unsynced_code_turns"] = cum_turns
            _write_guard_session_receipt(repo_root, session_id, srec_sync)
    elif persist_on_allow and synced_this_turn and isinstance(srec_sync, dict) and session_id:
        if srec_sync.get("unsynced_prod_files") or srec_sync.get("unsynced_code_turns"):
            srec_sync["unsynced_prod_files"] = []
            srec_sync["unsynced_code_turns"] = 0
            _write_guard_session_receipt(repo_root, session_id, srec_sync)

    if persist_on_allow and repo_root is not None and session_id:
        _persist_reconciled_git_state(
            repo_root, session_id, audited_living=audited_living, merged_living=merged_living, include_prod=True,
            verified_archives=verified_archive_digests, clear_unverified_prod=True,
            reconciled_state=recon_state,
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
        unverified, sb, ran_verify = _eval_verification_state(entries, final, cwd=cwd)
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

        if is_retry:
            active_harness_block_reason(
                entries, final, cwd=cwd, session_id=sid, persist_on_allow=not unverified,
                unverified_edit=unverified, ran_verify=ran_verify, retry_pass=True, transcript_path=path,
            )
            if ran_verify and not unverified:
                _sync_unverified_edit_receipt(verif_root, sid, clear=True)
            elif unverified:
                c_flag: list[bool] = []
                ed_f = _collect_turn_edited_files(entries, cwd, commit_flag=c_flag)
                _sync_unverified_edit_receipt(verif_root, sid, unverified_files=ed_f or {"__TURN_EDITED__"}, turn_committed=bool(c_flag and c_flag[0]))
            if is_agy:
                print(json.dumps({"decision": "allow"}))
            return 0

        review_block = review_needs_refutation(entries, final)
        ah_reason = active_harness_block_reason(
            entries, final, cwd=cwd, session_id=sid, persist_on_allow=not sb and not review_block,
            unverified_edit=unverified, ran_verify=ran_verify, transcript_path=path,
        )
        if ah_reason and guard_mode == "warn":
            log_guard_warning("claim-check", ah_reason, mode="warn", hard=False)
            ah_reason = None
            if not sb and not review_block and cwd_root is not None and sid:
                _persist_reconciled_git_state(
                    cwd_root, sid, audited_living=False, include_prod=False, mark_stop_completed=True,
                )

        if unverified:
            c_flag2: list[bool] = []
            ed_f2 = _collect_turn_edited_files(entries, cwd, commit_flag=c_flag2)
            _sync_unverified_edit_receipt(verif_root, sid, unverified_files=ed_f2 or {"__TURN_EDITED__"}, turn_committed=bool(c_flag2 and c_flag2[0]))
        elif ran_verify and not sb and not ah_reason and not review_block:
            _sync_unverified_edit_receipt(verif_root, sid, clear=True)

        sb_reason = PENDING_UNVERIFIED_REASON if sb_from_pending else REASON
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
