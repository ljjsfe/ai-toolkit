#!/usr/bin/env python3
"""Layer 2 minimal Stop verification & in-process spec-completion hook (Claude Code, Codex, Antigravity).

Turn-scoped deterministic enforcement (Python 3.9+ stdlib only):
  - Positive-evidence verification gate: blocks completion/success claims when code was edited
    without a passing verifier in this turn (pure docs/markdown/skill/rule edits NEVER blocked!),
    when code changed after the last passing verifier (transcript order OR Git working-tree check),
    or when a prior turn's unverified code edits are still dirty on disk.
  - Review refutation gate: blocks unrefuted P0/P1 code-review claims when no subagent ran.
  - In-process instant Spec-Completion gate (managed repos only; `--guard-mode warn` downgrades):
      * Turn-Start `[DEC-NN]` anti-self-sign-off invariant
      * Direct in-process `spec_check.audit_living()` + `check_indexes.index_problems()` (~5ms,
        zero `.git/` audit/index/archive receipt files)
      * Unretired living-spec deletion check (`--retire` required)
      * Pre-archive completeness check (`proposal` DEC + `tasks.md` boxes + `change_deltas_merged`)
  - Blocks at most once per stop (`stop_hook_active` / `continuationActive` allows cleanly).
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
import sys
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
for _cand in (_THIS_DIR, _THIS_DIR.parent):
    if (_cand / "_harness_common.py").is_file():
        if str(_cand) not in sys.path:
            sys.path.insert(0, str(_cand))
        break

from _harness_common import (  # noqa: E402
    DENIED_OUTPUT_RE,
    EDIT_TOOLS,
    EXEC_TOOLS,
    LIVING_SPEC_PATH_RE,
    PATCH_FILE_RE,
    RUN_TOOL_PREFIXES,
    SUBAGENT_TOOLS,
    UNCHECKED_TASK_RE,
    check_turn_dec_invariant,
    command_of,
    expand_tilde,
    file_sha256,
    find_git_worktree_root,
    find_managed_root,
    find_repo_root,
    is_antigravity,
    is_mcp_apply_edits,
    is_mcp_run_checks,
    is_scratch_temp_path,
    is_truthy,
    is_user_prompt,
    is_verifiable_code_path,
    iter_turn_events,
    latest_user_turn_fingerprint,
    load_check_indexes,
    load_spec_check,
    load_transcript_entries,
    log_guard_warning,
    parse_args,
    proposal_has_open_decisions,
    read_guard_mode,
    read_state,
    resolve_agy_transcript,
    resolve_codex_transcript,
    resolve_rel,
    safe_is_dir,
    safe_is_file,
    safe_read_text,
    safe_resolve,
    session_state_key,
    tool_cwd,
    update_state,
)
from _harness_git import (  # noqa: E402
    emergency_active,
    git_code_state,
    git_dirty_paths,
    git_file_exists_in_head,
    git_head_diff_code_paths,
    git_path_touched_since,
    proposal_approved_by_prior_git_commit,
    read_git_head_fast,
    resolve_git_dir,
)
from _harness_shell import (  # noqa: E402
    extract_shell_write_targets,
    is_pure_git_commit_or_switch_cmd,
    is_readonly_shell_cmd,
    shlex_tokens,
    split_shell_segments,
    unwrap_command_tokens,
    unwrap_subshell,
)

# ---- Completion-claim & review-refutation lexical gates ------------------------------------

_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.S)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_QUOTED_STR_RE = re.compile(r'"[^"\n]{1,300}"')
_MD_EMPH_RE = re.compile(r"\*\*|__")
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?。！？])\s+|\n+")
_CLAUSE_SPLIT_RE = re.compile(r"(?:[,;，；]|\s+[—–]\s+|(?:\s+(?:and|but|however|yet|while|whereas|except|though|although)\s+))", re.I)

_UNVERIFIED_DISCLAIMER_RE = re.compile(
    r"\b(?:unverified|untested|not\s+(?:yet\s+)?(?:verified|tested|run)|"
    r"(?:haven't|have\s+not|didn't|did\s+not)\s+(?:run|execute|verify|test)|"
    r"without\s+running\s+(?:the\s+)?tests?)\b|"
    r"(?:尚未|还未|还没|未)(?:运行|跑|执行|完成)?(?:测试|验证|单测|检查)",
    re.I,
)
_ADVISORY_OR_COND_RE = re.compile(
    r"^\s*(?:if|when|whenever|once|unless|until|assuming|provided|should|please|"
    r"you\s+(?:can|should|may|might)|next\s*,|to\s+verify|run\s+|try\s+|let\s+me\s+know|would\s+you|"
    r"make\s+sure|ensure\s+that|verify\s+that|check\s+that|"
    r"如果|假如|一旦|请|你可以|接下来|确保)",
    re.I,
)
_SUBORDINATE_COND_RE = re.compile(
    r"\b(?:only\s+(?:if|when|once|after)|once|when|whenever|unless|until|if|after|before|"
    r"make\s+sure(?:\s+that)?|ensure(?:\s+that)?|assuming(?:\s+that)?|provided(?:\s+that)?|"
    r"verify\s+that|check\s+that|wait\s+(?:until|for)|whether|requires?\s+that|expects?\s+that)\b",
    re.I,
)
_BENIGN_FAIL_PHRASE_RE = re.compile(
    r"\b(?:0|zero|no)\s+(?:[a-z0-9_-]+\s+){0,2}(?:failed|failures?|errors?|issues?|warnings?|regressions?|bugs?|problems?)\b",
    re.I,
)
_BENIGN_ADJ_NOUN_RE = re.compile(
    r"\b(the|this|that|these|those|a|an|any|all|both|remaining)\s+"
    r"(?:(?:previously|formerly|earlier|originally|once)\s+)?"
    r"(?:[1-9]\d*\s+)?(?:failing|broken|flaky|buggy|crashing)\s+([a-z0-9_-]+)\b",
    re.I,
)
_FIXED_FAIL_OBJ_RE = re.compile(
    r"(\b(?:fixed|resolved|repaired|addressed|eliminated)\s+(?:the\s+|these\s+|those\s+|all\s+|both\s+)?)"
    r"(?:[1-9]\d*\s+(?:[a-z0-9_-]+\s+){0,2}(?:failing|broken|flaky)\s+([a-z0-9_-]+)\b|"
    r"(?:the\s+|a\s+|this\s+|that\s+)?(?:[a-z0-9_-]+\s+){0,2}(?:where|that|which|when)\s+[^.;!\n]{1,60}?\bfailed(?:\s+with\s+[^.;!,\n]{1,40})?)",
    re.I,
)
_PAST_FRAMING_RE = re.compile(
    r"^\s*(?:previously|before|earlier|originally|initially|formerly|at\s+first|until\s+now)\b|"
    r"\b(?:was|were|had\s+been)\s+(?:still\s+)?(?:failing|broken|red|crashing|errored|erroring)\b|"
    r"\bused\s+to\s+fail\b",
    re.I,
)
_NEGATED_CLAIM_RE = re.compile(
    r"\b(?:not|never|no|didn't|did\s+not|doesn't|does\s+not|haven't|have\s+not|"
    r"hasn't|has\s+not|can't|cannot|won't|wouldn't|fail(?:s|ed|ing)?|still\s+failing|broken)\b|"
    r"(?:未|没|没有|尚未|还没|并不|无法|失败|报错)",
    re.I,
)
_CONTRAST_FAIL_RE = re.compile(
    r"\b(?:fail(?:s|ed|ing|ure)?|broken|error(?:s)?|still\s+red|except|regress(?:ed|ion))\b|"
    r"(?:失败|报错|挂了|未通过|仍有问题)",
    re.I,
)
_PRESENT_ONGOING_FAILURE_RE = re.compile(
    r"\bstill\s+(?:fail(?:s|ing)?|broken|red|crash(?:es|ing)?|error(?:s|ing)?|blocked|debugging|investigating|working\s+on|troubleshooting|"
    r"(?:doesn't|does\s+not|don't|do\s+not|won't|can't|cannot|isn't|is\s+not|aren't|are\s+not)\s+(?:work(?:ing)?|pass(?:ing)?|compile|build|run)|"
    r"(?:have\s+|has\s+)?[1-9]\d*\s+(?:[a-z0-9_-]+\s+){0,2}(?:tests?\s+)?(?:failing|failed|errors?|failures?))\b|"
    r"\b(?:tests?|test_[a-z0-9_]+|[a-z0-9_]+_test|suite|specs?|checks?|cases?|build|lint(?:er|ing)?|typecheck|mypy|ruff|tsc|pytest|jest|vitest|ci|run|pipeline|verification)\s+"
    r"(?:(?:is|are|remains?)\s+(?:still\s+|currently\s+|now\s+)?(?:failing|broken|red|crashing|erroring|blocked|not\s+passing)|"
    r"(?:still\s+)?(?:fails?|do(?:es)?\s+not\s+pass|don't\s+pass|doesn't\s+pass|cannot\s+pass|can't\s+pass|won't\s+pass|haven't\s+passed|hasn't\s+passed)|"
    r"(?:reports?|finds?|hits?|exits?(?:\s+with)?)\s+(?:[1-9]\d*\s+|a\s+|an\s+)?(?:[a-z0-9_-]*(?:errors?|exceptions?|failures?)|non[- ]zero|(?:(?:exit\s+)?(?:code|status)\s+)?[1-9]))\b|"
    r"\b(?:still\s+)?(?:seeing|getting|hitting|have|has|found|remain(?:s|ing)?|left)\s+(?:(?:[1-9]\d*|a|an|some|multiple|several)\s+)?"
    r"(?:[a-z0-9_-]+\s+){0,2}(?:test\s+)?(?:[a-z0-9_-]*(?:errors?|exceptions?|failures?)|failing\s+tests?)\b|"
    r"\b(?:still\s+)?(?:throws?|threw|raises?|raised|produces?|produced|triggers?|triggered)\s+(?:a\s+|an\s+)?[a-z0-9_-]*(?:errors?|exceptions?|failures?)\b|"
    r"\b(?:currently\s+)?blocked\s+(?:by|on)\b|"
    r"\b(?:cannot|can't|couldn't|could\s+not|unable\s+to|failed\s+to)\s+(?:get\s+(?:[a-z0-9_-]+\s+){1,3}to\s+)?(?:pass|compile|build|run|work)\b|"
    r"\bthere\s+(?:is|are)\s+(?:still\s+)?[1-9]\d*\s+(?:[a-z0-9_-]+\s+){0,2}(?:failing|failed)\s+(?:tests?|checks?|specs?|cases?)\b|"
    r"\b(?:errors?|failures?)\s+(?:remain|persist)\b|"
    r"(?:^|\n)\s*(?:[-*•]\s*)?(?:is\s+|are\s+)?(?:still\s+)?(?:failing|broken|not\s+(?:passing|working|fixed))\b|"
    r"(?:仍有|还有|目前|现在)\s*\d*\s*(?:个|条)?(?:测试|单测|用例|构建|检查|报错|错误)?(?:仍然|依然|还是)?(?:失败|报错|挂了|未通过|不通过|出错)",
    re.I,
)
_FAILURE_RESULT_RE = re.compile(
    r"\b(?:tests?|test_[a-z0-9_]+|[a-z0-9_]+_test|suite|specs?|checks?|cases?|build|lint(?:er|ing)?|typecheck|mypy|ruff|tsc|pytest|jest|vitest|ci|run|pipeline|compilation|verification)\s+"
    r"(?:failed|broke|crashed|errored|timed\s+out|did\s+not\s+pass|didn't\s+pass|"
    r"(?:reported|found|hit|raised|threw|returned|exited(?:\s+with)?)\s+(?:[1-9]\d*\s+|a\s+|an\s+)?(?:[a-z0-9_-]*(?:errors?|exceptions?|failures?)|non[- ]zero|(?:(?:exit\s+)?(?:code|status)\s+)?[1-9]))\b|"
    r"\bwith\s+[1-9]\d*\s+(?:[a-z0-9_-]+\s+){0,2}(?:tests?\s+(?:still\s+)?failing|failures?|errors?|failing\s+tests?)\b|"
    r"(?:^|[,;:\n(—–-])\s*[1-9]\d*\s+(?:[a-z0-9_-]+\s+)?(?:tests?\s+)?(?:still\s+)?(?:failed|failing|errors?|failures?)\b|"
    r"(?:^|[\s,;:])(?:failures?|errors?)\s*:\s*[1-9]\d*\b|"
    r"(?:^|\n)\s*(?:[-*•]\s*)?(?:failed|crashed|errored|exited(?:\s+with)?\s+(?:(?:exit\s+)?(?:code|status)\s+)?[1-9]|returned\s+non[- ]zero)\b|"
    r"(?:测试|单测|用例|构建|检查)(?:仍然|依然|还是)?(?:失败|报错|挂了|未通过|不通过|出错)",
    re.I,
)
_TEST_RUN_CLAIM_RE = re.compile(
    r"\b(?:(?:all\s+)?(?:unit\s+|integration\s+|e2e\s+)?tests?\s+(?:are\s+|have\s+|all\s+|now\s+){0,2}(?:pass(?:ed|es|ing)?|green|clean)|"
    r"tests?\s*:\s*\d+\s+passed|"
    r"everything\s+pass(?:es|ed)|"
    r"test\s+suite\s+(?:is\s+|has\s+|now\s+){0,2}(?:pass(?:ed|es|ing)?|green)|"
    r"(?:build|lint|typecheck|mypy|ruff|tsc|ci|checks?)\s+(?:is\s+|are\s+|has\s+|have\s+|all\s+|now\s+){0,2}(?:pass(?:ed|es|ing)?|succeed(?:ed|s)?|clean|green)|"
    r"verified\s+(?:that|locally|passing|clean|end[- ]to[- ]end))\b|"
    r"(?:测试|单测|校验|构建|检查)(?:已|全部|均)?(?:通过|绿灯|成功)|已验证通过",
    re.I,
)
_READINESS_CLAIM_RE = re.compile(r"\bready\s+to\s+(?:merge|ship|deploy|land|commit)\b", re.I)
_VERIFICATION_CLAIM_RE = re.compile(
    f"(?:{_TEST_RUN_CLAIM_RE.pattern})|(?:{_READINESS_CLAIM_RE.pattern})",
    re.I,
)
_GENERAL_CLAIM_RE = re.compile(
    r"^\s*(?:done|all\s+set)\s*[.!]?\s*$|"
    r"\b(?:(?:i(?:'ve|\s+have)\s+)?(?:fixed|resolved|completed|finished|implemented|shipped|deployed)\b|"
    r"\b(?:(?:is|are|was|were|has\s+been|have\s+been)\s+(?:now\s+)?(?:fixed|resolved|all\s+done|working\s+now)|all\s+done|fixed\s+now|working\s+now)\b|"
    r"\b(?:the\s+)?(?:implementation|feature|fix|refactor|migration|change|task|work|setup|integration|update|patch|build)\s+(?:is\s+)?(?:done|complete(?:d)?)\b|"
    r"\b(?:ready\s+for\s+review|good\s+to\s+go|all\s+good)\b|"
    r"\b(?:everything|it|that|this)\s+works\s+(?:now|again|properly|correctly|as\s+expected)\b|"
    r"\b[a-z0-9_]+\s+now\s+works\b|\bworks\s+now\b)|"
    r"(?:已(?:经)?(?:修复|解决|完成|搞定|实现|上线|部署)|全部完成|修好了)",
    re.I,
)
_REVIEW_REPORT_RE = re.compile(r"(?:^|\n)\s*(?:#{1,4}\s*)?(?:code\s+review|review\s+findings|audit\s+findings|findings)\b", re.I)
_SEVERE_FINDING_RE = re.compile(r"\b(?:P0|P1|critical|blocker)\b", re.I)
_NEGATED_SEVERITY_RE = re.compile(
    r"\b(?:no|zero|0|without|none\s+of)\s+(?:[a-z0-9/_-]+\s+){0,3}"
    r"(?:P[0-3]|critical|blocker)(?:\s*(?:,\s*(?:or|and)\b|,|/|\bor\b|\band\b)\s*(?:P[0-3]|critical|blocker))*\b|"
    r"\b(?:P0|P1|critical|blocker)\s*[:=]\s*(?:0|none)\b",
    re.I,
)


def _strip_non_prose(text: str) -> str:
    s = _FENCE_RE.sub(" ", text)
    s = _INLINE_CODE_RE.sub(" ", s)
    s = _QUOTED_STR_RE.sub(" ", s)
    s = _MD_EMPH_RE.sub("", s)
    return s


def _strip_benign_fail_phrases(text: str) -> str:
    s = _FIXED_FAIL_OBJ_RE.sub(lambda m: f"{m.group(1)}{m.group(2) or 'item'}", text)
    s = _BENIGN_ADJ_NOUN_RE.sub(r"\1 \2", s)
    return _BENIGN_FAIL_PHRASE_RE.sub(" ", s)


def _classify_failure_sent(norm_sent: str) -> tuple[bool, bool]:
    """Return `(is_failure_report, is_present_ongoing)` for a normalized sentence (excluding past-framed history)."""
    if _PAST_FRAMING_RE.search(norm_sent):
        return False, False
    ongoing = bool(_PRESENT_ONGOING_FAILURE_RE.search(norm_sent))
    if ongoing:
        return True, True
    if _FAILURE_RESULT_RE.search(norm_sent):
        return True, False
    return False, False


def _has_claim(text: str, pattern: re.Pattern[str]) -> bool:
    if not text or not text.strip():
        return False
    if _UNVERIFIED_DISCLAIMER_RE.search(text):
        return False
    cleaned = _strip_non_prose(text)
    sents = [s.strip() for s in _SENT_SPLIT_RE.split(cleaned) if s.strip()]
    norm_sents = [_strip_benign_fail_phrases(s) for s in sents]
    sent_fail_info = [_classify_failure_sent(ns) for ns in norm_sents]
    last_fail_sent = max((si for si, (is_f, _) in enumerate(sent_fail_info) if is_f), default=-1)
    has_present_ongoing = any(ongoing for _, ongoing in sent_fail_info)
    for si, s in enumerate(sents):
        if s.endswith(("?", "？")) or s.startswith("#"):
            continue
        if _ADVISORY_OR_COND_RE.match(s):
            continue
        # A LATER sentence reporting current failure cancels earlier edit/fix claims
        if si < last_fail_sent:
            continue
        # An earlier present-tense ongoing failure ("2 tests are still failing. I fixed auth.py.") cancels later general-edit claims, NEVER explicit test-pass claims
        if has_present_ongoing and si > last_fail_sent and pattern is _GENERAL_CLAIM_RE:
            continue
        clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(s) if c.strip()]
        # Precompute last contrast-fail clause index in O(N) (guarantees linear time on 1,000-comma input!)
        norm_clauses = [_strip_benign_fail_phrases(cl) for cl in clauses]
        last_fail_idx = max((i for i, ncl in enumerate(norm_clauses) if _CONTRAST_FAIL_RE.search(ncl)), default=-1)
        is_f_sent, is_ongoing_sent = sent_fail_info[si]
        for idx, cl in enumerate(clauses):
            ncl = norm_clauses[idx]
            m = pattern.search(ncl)
            if not m:
                continue
            prefix = ncl[: m.start()]
            if _ADVISORY_OR_COND_RE.match(cl) or _SUBORDINATE_COND_RE.search(prefix):
                continue
            # Only count negation before/inside the claim verb (so "Fixed the bug where login failed." still catches "Fixed"!)
            if _NEGATED_CLAIM_RE.search(ncl[: m.end()]):
                continue
            # If a later clause in the same sentence reports a failure ("tests pass, except lint failed"), don't count as success!
            if last_fail_idx > idx:
                continue
            if is_f_sent:
                tail = ncl[m.end() :]
                if _FAILURE_RESULT_RE.search(tail) or _PRESENT_ONGOING_FAILURE_RE.search(tail):
                    continue
                if is_ongoing_sent and pattern is _GENERAL_CLAIM_RE:
                    continue
            return True
    return False


def _claims_test_run(text: str) -> bool:
    """True for explicit claims that tests/checks/build ran and passed (excludes pure `ready to merge`)."""
    return _has_claim(text, _TEST_RUN_CLAIM_RE)


def claims_verification(text: str) -> bool:
    """True for explicit verification/test/readiness assertions."""
    return _has_claim(text, _VERIFICATION_CLAIM_RE)


def claims_success(text: str) -> bool:
    """True for explicit completion, fix, or verification claims."""
    return claims_verification(text) or _has_claim(text, _GENERAL_CLAIM_RE)


def _has_positive_severe_finding(text: str) -> bool:
    for ln in text.splitlines():
        if not _SEVERE_FINDING_RE.search(ln):
            continue
        stripped = _NEGATED_SEVERITY_RE.sub(" ", ln)
        if _SEVERE_FINDING_RE.search(stripped):
            return True
    return False


def review_needs_refutation(entries: list[dict], final_text: str | None = None) -> bool:
    """True when the assistant reports P0/P1 code-review findings without subagent or explicit self-check refutation."""
    start = max((i for i, e in enumerate(entries) if is_user_prompt(e)), default=-1)
    has_asst = False
    dispatched = False
    last_txt = ""
    for kind, a, _, _ in iter_turn_events(entries[start + 1 :]):
        has_asst = True
        if kind == "tool" and a in SUBAGENT_TOOLS:
            dispatched = True
        elif kind == "text":
            last_txt = str(a)
    txt = final_text if final_text is not None else last_txt
    return (
        has_asst
        and not dispatched
        and bool(_REVIEW_REPORT_RE.search(txt))
        and _has_positive_severe_finding(txt)
        and "self-checked" not in txt.lower()
    )


# ---- Positive-evidence verifier classifier -------------------------------------------------

_DIRECT_VERIFIERS = frozenset({
    "pytest", "py.test", "unittest", "jest", "vitest", "mocha", "ava", "tap",
    "cypress", "maestro", "rspec", "phpunit", "mypy", "pyright", "basedpyright", "tsc",
    "vue-tsc", "svelte-check",
    "eslint", "biome", "oxlint", "flake8", "pylint", "bandit", "shellcheck",
    "hadolint", "tflint", "golangci-lint", "staticcheck", "gotestsum", "nextest",
    "ctest", "xcodebuild", "tox", "nox",
})
_PKG_VERIFY_SUBCMDS = frozenset({
    "test", "tests", "spec", "lint", "typecheck", "types", "check", "build", "compile",
    "e2e", "verify", "vet", "clippy", "analyze",
})
_SCRIPT_NON_VERIFY_SUFFIXES = frozenset({
    "clean", "install", "uninstall", "reset", "setup", "init", "purge", "remove", "prepare", "generate", "updates",
})
_MAKE_EXTRA_VERIFY = frozenset({"ci"})
_JVM_EXTRA_VERIFY = frozenset({"install", "package"})
_DELEGABLE_CLI_TOOLS = frozenset({
    "playwright", "turbo", "nx", "lerna", "next", "vite", "astro", "nuxt", "webpack",
    "esbuild", "rollup", "tsup", "ruff", "deno", "black", "isort", "prettier", "pre-commit",
})
_PKG_NON_VERIFY_LEADS = frozenset({
    "install", "i", "ci", "add", "remove", "rm", "uninstall", "init", "create", "publish",
    "pack", "login", "logout", "whoami", "config", "info", "view", "show", "ls", "list",
    "outdated", "update", "upgrade", "why", "explain", "search", "cache", "store", "link",
    "unlink", "version", "help", "dlx",
})
_PKG_VALUE_FLAGS = frozenset({
    "--filter", "-F", "--prefix", "-C", "--dir", "--directory", "-f", "--file",
    "-p", "--package", "--manifest-path", "-w", "--workspace", "--project", "-P",
    "--cwd", "--config", "-c", "--profile",
})
_DOCKER_VALUE_FLAGS = frozenset({
    "-e", "--env", "--env-file", "-u", "--user", "-w", "--workdir", "-v", "--volume",
    "-p", "--publish", "--name", "--network", "--entrypoint", "-f", "--file",
    "--project-name", "--project-directory", "--profile",
})
_UNIVERSAL_NON_VERIFY_FLAGS = frozenset({
    "--version", "--help", "-h", "--dry-run", "--collect-only", "--co", "--list",
    "--list-tests", "--listTests", "--fixtures", "--show-config", "--showConfig",
    "--exit-zero", "--clearCache", "--init",
})
_DRYRUN_N_PROGS = frozenset({"make", "just", "ninja", "npm", "pnpm", "yarn"})
_PRINT_ONLY_PY_RE = re.compile(r"^\s*(?:print|pass|exit\(0\)|sys\.exit\(0\))\b")
_NON_VERIFY_SCRIPT_NAMES = frozenset({"spec_check.py", "check_indexes.py", "wsgi.py", "asgi.py"})


def _extract_pos_skip_flags(rest: list[str], value_flags: frozenset[str]) -> list[str]:
    pos: list[str] = []
    i = 0
    n = len(rest)
    while i < n:
        a = rest[i]
        if a == "--":
            pos.extend(rest[i + 1 :])
            break
        if a in value_flags and i + 1 < n:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        pos.append(a)
        i += 1
    return pos


def _is_spec_check_verify_cmd(cmd: str) -> bool:
    """True when a shell command runs `spec_check.py audit/validate/drift` or `check_indexes.py`."""
    for seg, _ in split_shell_segments(cmd):
        toks = unwrap_command_tokens(shlex_tokens(seg))
        if not toks:
            continue
        joined = " ".join(toks)
        if "spec_check.py" in joined and any(sub in toks for sub in ("audit", "validate", "drift")):
            return True
        if "check_indexes.py" in joined:
            return True
    return False


def _token_matches_verify_word(arg: str, allowed: frozenset[str]) -> bool:
    parts = [p for seg in arg.lower().split(":") for p in seg.split("-") if p]
    if not parts:
        return False
    if len(parts) > 1 and any(p in _SCRIPT_NON_VERIFY_SUFFIXES for p in parts):
        return False
    return parts[0] in allowed or any(p in allowed for p in parts)


def _is_verification_segment(seg: str) -> bool:
    raw_sh_toks = shlex_tokens(seg)
    toks = unwrap_command_tokens(raw_sh_toks)
    if not toks:
        return False
    raw_head = toks[0]
    prog = Path(raw_head).name
    rest = toks[1:]
    if any(f in _UNIVERSAL_NON_VERIFY_FLAGS for f in rest):
        return False
    if prog in _DRYRUN_N_PROGS and "-n" in rest:
        return False
    if "-V" in rest and not any(not a.startswith("-") for a in rest):
        return False
    if prog == "vitest":
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        if pos and pos[0] in ("list", "init"):
            return False
    if prog in ("tox", "nox") and any(a in ("-l", "--listenvs", "--list-all") for a in rest):
        return False
    if prog in _DIRECT_VERIFIERS:
        return True
    if prog in ("black", "isort", "prettier"):
        return "--check" in rest or "--diff" in rest
    if prog == "pre-commit":
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        return bool(pos) and pos[0] == "run"
    if prog == "ruff":
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        if not pos:
            return False
        if pos[0] == "check":
            return True
        return pos[0] == "format" and ("--check" in rest or "--diff" in rest)
    if prog == "playwright":
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        return bool(pos) and pos[0] == "test"
    if prog in ("next", "vite", "astro", "nuxt", "webpack", "esbuild", "rollup", "tsup"):
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        return bool(pos) and pos[0] in ("build", "typecheck", "lint", "check")
    if prog in ("bazel", "buck", "buck2"):
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        return bool(pos) and pos[0] in ("test", "build")
    if prog == "nx":
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        if not pos:
            return False
        if pos[0] in ("test", "lint", "build", "typecheck", "e2e", "check"):
            return True
        if pos[0] in ("affected", "run", "run-many"):
            return any(_token_matches_verify_word(a, _PKG_VERIFY_SUBCMDS) for a in pos[1:]) or any(
                a.startswith(("--target=", "-t=")) and _token_matches_verify_word(a.split("=", 1)[1], _PKG_VERIFY_SUBCMDS)
                for a in rest
            )
        return False
    if prog == "lerna":
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        return len(pos) >= 2 and pos[0] == "run" and _token_matches_verify_word(pos[1], _PKG_VERIFY_SUBCMDS)
    if prog == "hatch":
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        return bool(pos) and pos[0] in ("test", "build")
    if prog == "rails":
        pos = [a.lower() for a in _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)]
        return bool(pos) and (pos[0] in ("test", "spec", "t") or pos[0].startswith("test:"))
    if prog in ("rake", "composer", "sbt", "lein", "ant"):
        pos = [a.lower() for a in _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)]
        if not pos or pos[0] in _PKG_NON_VERIFY_LEADS:
            return False
        return any(_token_matches_verify_word(a, _PKG_VERIFY_SUBCMDS) for a in pos)
    if prog in ("dotnet", "swift", "zig", "cabal", "stack"):
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        if not pos:
            return False
        if pos[0] in ("test", "build", "check"):
            return True
        return prog == "dotnet" and pos[0] == "format" and "--verify-no-changes" in rest
    if prog == "mix":
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        if not pos:
            return False
        if pos[0] in ("test", "compile", "credo", "dialyzer"):
            return True
        return pos[0] == "format" and "--check-formatted" in rest
    if prog in ("terraform", "tofu"):
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        if not pos:
            return False
        if pos[0] in ("validate", "test", "plan"):
            return True
        return pos[0] == "fmt" and ("-check" in rest or "--check" in rest)
    if prog == "turbo":
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        if pos and pos[0] == "run":
            pos = pos[1:]
        return any(_token_matches_verify_word(a, _PKG_VERIFY_SUBCMDS) for a in pos)
    if prog in ("go", "cargo", "flutter", "dart", "deno"):
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        if not pos:
            return False
        if pos[0] in ("test", "vet", "build", "check", "clippy", "analyze", "nextest", "lint"):
            return True
        if prog in ("cargo", "deno") and pos[0] == "fmt" and "--check" in rest:
            return True
        return False
    if prog in ("npm", "pnpm", "yarn", "bun", "make", "just", "task", "mvn", "gradle", "gradlew"):
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        if not pos:
            return False
        low_pos = [a.lower() for a in pos]
        if low_pos[0] == "run" and len(pos) >= 2:
            pos = pos[1:]
            low_pos = low_pos[1:]
        # Delegate `pnpm tsc --noEmit`, `yarn jest`, `pnpm nx test api`, `pnpm next build`, `pnpm prettier --check`
        if prog in ("pnpm", "yarn", "bun") and (
            low_pos[0] in _DIRECT_VERIFIERS or low_pos[0] in _DELEGABLE_CLI_TOOLS
        ):
            idx_t = rest.index(pos[0]) if pos[0] in rest else 0
            return _is_verification_segment(" ".join(shlex.quote(a) for a in rest[idx_t:]))
        is_jvm = prog in ("mvn", "gradle", "gradlew")
        is_make = prog in ("make", "just", "task")
        if not is_jvm and not is_make and low_pos[0] in _PKG_NON_VERIFY_LEADS:
            return False
        allowed = _PKG_VERIFY_SUBCMDS | (_JVM_EXTRA_VERIFY if is_jvm else frozenset()) | (_MAKE_EXTRA_VERIFY if is_make else frozenset())
        return any(_token_matches_verify_word(arg, allowed) for arg in low_pos)
    if prog == "coverage":
        pos = _extract_pos_skip_flags(rest, _PKG_VALUE_FLAGS)
        if pos and pos[0] == "run" and "run" in rest:
            idx = rest.index("run")
            inner_args = rest[idx + 1 :]
            if inner_args:
                return _is_verification_segment("python3 " + " ".join(shlex.quote(a) for a in inner_args))
        return False
    if prog in ("docker", "docker-compose"):
        low = [a.lower() for a in rest]
        sub_idx = low.index("exec") if "exec" in low else (low.index("run") if "run" in low else -1)
        if sub_idx >= 0:
            rem = rest[sub_idx + 1 :]
            j = 0
            while j < len(rem):
                if rem[j] in _DOCKER_VALUE_FLAGS and j + 1 < len(rem):
                    j += 2
                    continue
                if rem[j].startswith("-"):
                    j += 1
                    continue
                # Skip container/service name, inspect inner command
                j += 1
                break
            if j < len(rem):
                return _is_verification_cmd(" ".join(shlex.quote(a) for a in rem[j:]))
        return False
    if prog in ("bash", "sh", "zsh"):
        if "-n" in rest or any(a.startswith("-") and not a.startswith("--") and "n" in a[1:] for a in rest):
            return False
        c_idx = next((idx for idx in range(len(rest) - 1) if rest[idx] == "-c" or (rest[idx].startswith("-") and not rest[idx].startswith("--") and "c" in rest[idx][1:])), None)
        if c_idx is not None:
            return _is_verification_cmd(rest[c_idx + 1])
        pos = [a for a in rest if not a.startswith("-")]
        return bool(pos) and Path(pos[0]).name not in _NON_VERIFY_SCRIPT_NAMES
    if prog.startswith("python"):
        if "-m" in rest:
            idx = rest.index("-m")
            if idx + 1 < len(rest):
                mod_name = rest[idx + 1].split(".")[0]
                if mod_name in ("http", "json", "venv", "pip", "ensurepip", "timeit"):
                    return False
                # Delegate `python -m <tool>` (black, isort, playwright, ruff, pytest, pre_commit, etc.) to that tool's own rule!
                cli_alias = mod_name.replace("_", "-")
                if cli_alias in _DIRECT_VERIFIERS or cli_alias in _DELEGABLE_CLI_TOOLS or cli_alias == "coverage":
                    return _is_verification_segment(" ".join(shlex.quote(a) for a in [cli_alias, *rest[idx + 2 :]]))
                return True
        if "-c" in rest:
            idx = rest.index("-c")
            code = rest[idx + 1] if idx + 1 < len(rest) else ""
            return bool(code.strip()) and not _PRINT_ONLY_PY_RE.match(code)
        pos = [a for a in rest if not a.startswith("-")]
        if not pos or Path(pos[0]).name in _NON_VERIFY_SCRIPT_NAMES:
            return False
        if Path(pos[0]).name == "manage.py":
            return len(pos) >= 2 and pos[1].lower() in ("test", "check")
        return True
    if prog in ("node", "ruby", "perl", "php"):
        if prog == "node" and ("--test" in rest or any(a.startswith("--test-") for a in rest)):
            return True
        pos = [a for a in rest if not a.startswith("-")]
        return bool(pos) and Path(pos[0]).name not in _NON_VERIFY_SCRIPT_NAMES
    # Project-local executable scripts (`./verify.sh`, `scripts/check.py`, `scripts/test.sh`)
    if (raw_head.startswith(("./", "../")) or "/" in raw_head) and not raw_head.startswith(("/bin/", "/usr/bin/", "/sbin/")):
        return Path(raw_head).name not in _NON_VERIFY_SCRIPT_NAMES
    # Named task scripts via `pdm run test`, `pixi run test`, `hatch run lint`
    if len(raw_sh_toks) >= 3 and Path(raw_sh_toks[0]).name in ("pdm", "pixi", "hatch") and raw_sh_toks[1] == "run":
        rpos = _extract_pos_skip_flags(raw_sh_toks[2:], _PKG_VALUE_FLAGS)
        if rpos and rpos[0].lower() not in _DIRECT_VERIFIERS and rpos[0].lower() not in _DELEGABLE_CLI_TOOLS:
            return _token_matches_verify_word(rpos[0], _PKG_VERIFY_SUBCMDS)
    return False


def _is_nonzero_fail_exit(seg: str) -> bool:
    toks = unwrap_command_tokens(shlex_tokens(seg))
    return len(toks) >= 2 and toks[0] in ("exit", "return") and toks[1].isdigit() and int(toks[1]) != 0


def _analyze_verification_cmd(cmd: str, cwd: Path | None = None, repo_root: Path | None = None) -> tuple[bool, bool]:
    """Return `(is_valid_verifier, had_pre_mutator)` with per-pipeline masking and segment-order checks."""
    if not cmd or not cmd.strip():
        return False, False
    segs = split_shell_segments(cmd)
    if not segs:
        return False, False
    # Reject commands whose final segment is unconditional `exit 0` or `true` masking a prior check
    last_toks = unwrap_command_tokens(shlex_tokens(segs[-1][0]))
    has_set_e = any(re.match(r"^\s*set\s+(?:-[a-zA-Z]*e|-o\s+errexit)\b", s) for s, _ in segs)
    has_pipefail = any(
        re.search(r"^\s*set\s+(?:-[a-zA-Z]*o\s+pipefail|-[a-zA-Z]*e[a-zA-Z]*o\s+pipefail)\b", s)
        or re.search(r"^\s*set\s+.*\bpipefail\b", s)
        for s, _ in segs
    )
    if len(segs) >= 2 and last_toks and (last_toks[0] == "true" or (last_toks[0] == "exit" and (len(last_toks) < 2 or last_toks[1] == "0"))) and not has_set_e:
        return False, False

    last_valid_idx = -1
    last_valid_pre_mut = False

    for idx_s, (seg, sep) in enumerate(segs):
        sub_inner, _sub_tail = unwrap_subshell(seg)
        if sub_inner is not None:
            sub_ok, sub_pre = _analyze_verification_cmd(sub_inner, cwd, repo_root)
            if not sub_ok:
                continue
        else:
            sub_pre = False
            if not _is_verification_segment(seg):
                continue

        # Reject ANY un-`pipefail`'d pipe after a verifier (e.g. `| tail`, `| tee`, `| head`, `| grep`)
        if sep == "|" and not has_pipefail:
            continue
        # Reject background execution (`pytest &`)
        if sep == "&":
            continue
        # Reject `||` immediately after a verifier UNLESS it explicitly propagates failure (`|| exit 1`)
        if sep == "||" and not (idx_s + 1 < len(segs) and _is_nonzero_fail_exit(segs[idx_s + 1][0])):
            continue
        # Reject `;` or `\n` immediately after a verifier unless `set -e` is active or it is the last segment
        if idx_s < len(segs) - 1 and sep in (";", "\n") and not has_set_e:
            continue
        # Reject if the same `&&`/pipe chain terminates in `|| true` / `|| :`
        masked_down = False
        if sep in ("&&", "|"):
            for j in range(idx_s + 1, len(segs)):
                _s_j, sep_j = segs[j]
                if sep_j == "||" and not (j + 1 < len(segs) and _is_nonzero_fail_exit(segs[j + 1][0])):
                    masked_down = True
                    break
                if j < len(segs) - 1 and sep_j in (";", "\n") and not has_set_e:
                    masked_down = True
                    break
                if sep_j not in ("&&", "|"):
                    break
        if masked_down:
            continue

        seg_toks = shlex_tokens(seg)
        self_autofix = any(t in ("--fix", "--fix-unsafe", "--write") for t in seg_toks)
        last_valid_idx = idx_s
        last_valid_pre_mut = sub_pre or self_autofix

    if last_valid_idx < 0:
        return False, False

    # Reject if a later segment in the SAME command writes verifiable code AFTER the last verifier (`pytest && echo x > a.py`)
    if cwd is not None and repo_root is not None:
        for tail_seg, _ in segs[last_valid_idx + 1 :]:
            for mode, tgt_p in extract_shell_write_targets(tail_seg, cwd):
                if mode in ("archive", "archive_dest"):
                    continue
                rel_t = resolve_rel(tgt_p, cwd, repo_root)
                if rel_t and is_verifiable_code_path(rel_t):
                    return False, False

    had_pre_mut = last_valid_pre_mut or any(
        (not re.match(r"^\s*set\s+[-+]", s)) and (not is_readonly_shell_cmd(s))
        for s, _ in segs[:last_valid_idx]
    )
    return True, had_pre_mut


def _is_verification_cmd(cmd: str) -> bool:
    ok, _ = _analyze_verification_cmd(cmd)
    return ok


def _extract_tool_paths(name: str, args: object, cwd: Path) -> tuple[list[str], Path]:
    """Return `(raw_edited_paths, eff_cwd)` for any file-mutating tool call."""
    parsed = parse_args(args)
    eff = tool_cwd(parsed, cwd)
    raw_paths: list[str] = []

    if name == "apply_patch":
        pt = parsed if isinstance(parsed, str) else (
            parsed.get("input") or parsed.get("patch") or "" if isinstance(parsed, dict) else ""
        )
        if isinstance(pt, str):
            raw_paths.extend(m[2].strip() for m in PATCH_FILE_RE.findall(pt) if m[2].strip())
    elif is_mcp_apply_edits(name) and isinstance(parsed, dict):
        if not is_truthy(parsed.get("dryRun")):
            edits = parsed.get("edits")
            if isinstance(edits, str):
                try:
                    edits = json.loads(edits)
                except json.JSONDecodeError:
                    edits = []
            if isinstance(edits, list):
                raw_paths.extend(e["path"] for e in edits if isinstance(e, dict) and isinstance(e.get("path"), str))
    elif name in EDIT_TOOLS and isinstance(parsed, dict):
        if not parsed.get("ArtifactMetadata"):
            for k in ("file_path", "path", "Path", "TargetFile", "target_file", "notebook_path", "AbsolutePath"):
                v = parsed.get(k)
                if isinstance(v, str) and v.strip():
                    raw_paths.append(v.strip())
                    break
    elif name in EXEC_TOOLS:
        cmd = command_of(parsed)
        if cmd:
            for mode, p in extract_shell_write_targets(cmd, eff):
                if mode not in ("archive", "archive_dest"):
                    raw_paths.append(p)
    return raw_paths, eff


def _extract_tool_code_edits(name: str, args: object, cwd: Path, repo_root: Path) -> tuple[set[str], bool]:
    """Return `(verifiable_code_paths, touched_any_non_code)` (scratch `/tmp` files outside `repo_root` ignored)."""
    raw_paths, eff = _extract_tool_paths(name, args, cwd)
    out: set[str] = set()
    touched_non_code = False
    for rp in raw_paths:
        rel_in_repo = resolve_rel(rp, eff, repo_root)
        if rel_in_repo is None and is_scratch_temp_path(rp, eff):
            continue
        rel = rel_in_repo or rp.replace("\\", "/")
        if is_verifiable_code_path(rel):
            out.add(rel)
        else:
            touched_non_code = True
    return out, touched_non_code


# ---- Turn scan (verification + spec events) ------------------------------------------------

def _scan_turn(entries: list[dict], cwd: Path, repo_root: Path) -> dict[str, object]:
    start = max((i for i, e in enumerate(entries) if is_user_prompt(e)), default=-1)
    turn_events = list(iter_turn_events(entries[start + 1 :]))

    failed_ids: set[str] = set()
    denied_ids: set[str] = set()
    for kind, txt, is_fail, cid in turn_events:
        if kind == "result" and cid and is_fail:
            failed_ids.add(cid)
            if DENIED_OUTPUT_RE.search(str(txt or "")):
                denied_ids.add(cid)

    had_tool_calls = False
    edited_code: set[str] = set()
    edited_non_code = False
    last_code_edit_idx = -1
    last_passing_verif_idx = -1
    last_failing_verif_idx = -1
    last_passing_verif_cid = ""
    last_passing_verif_cmd_hash = ""
    last_verif_had_pre_mutator = False
    last_verif_was_shell = False
    post_verif_tools: list[tuple[str, str, str]] = []  # (cid, cmd_hash, raw_cmd)
    ran_spec_check = False
    ran_merge_write = False
    ran_merge_retire = False
    ran_git_revert = False
    edited_living_abs: set[Path] = set()
    touched_paths: set[Path] = set()
    archive_mv_dests: list[Path] = []
    last_text = ""

    for idx, (kind, a, b, cid) in enumerate(turn_events):
        if kind == "text":
            last_text = str(a)
            continue
        if kind != "tool":
            continue
        had_tool_calls = True
        tname = str(a)
        targs = b
        failed = bool(cid and cid in failed_ids)
        denied = bool(cid and cid in denied_ids)
        # Skip denied tool calls and failed structured edit tools (they never mutated disk!)
        if denied or (failed and (tname in EDIT_TOOLS or is_mcp_apply_edits(tname))):
            continue

        parsed = parse_args(targs)
        eff = tool_cwd(parsed, cwd)
        touched_paths.add(eff)

        # 1. Track verifiable code edits (EVEN on failed shell commands like `sed -i ... a.py && <failing test>`!)
        raw_ps, _ = _extract_tool_paths(tname, targs, cwd)
        for rp in raw_ps:
            p_abs = Path(expand_tilde(rp))
            p_abs = p_abs if p_abs.is_absolute() else (eff / p_abs)
            touched_paths.add(p_abs)
            if not failed and (tname in EDIT_TOOLS or is_mcp_apply_edits(tname)):
                edited_living_abs.add(p_abs)

        code_hits, non_code_hit = _extract_tool_code_edits(tname, targs, cwd, repo_root)
        if non_code_hit:
            edited_non_code = True
        if code_hits:
            edited_code.update(code_hits)
            last_code_edit_idx = idx

        # Failed verifier invalidates earlier passing verifiers (e.g. unit passed, integration failed!)
        if failed:
            if tname in EXEC_TOOLS:
                f_cmd = command_of(parsed) or ""
                if _is_verification_cmd(f_cmd):
                    last_failing_verif_idx = idx
            elif is_mcp_run_checks(tname):
                last_failing_verif_idx = idx
            continue

        # 2. Track passing verification commands, post-verify tools & spec CLI calls
        passed_verif_here = False
        if tname in SUBAGENT_TOOLS or tname.lower().startswith(RUN_TOOL_PREFIXES) or "claude_browser__" in tname.lower():
            passed_verif_here = True
            last_passing_verif_idx = idx
            last_passing_verif_cid = cid or ""
            last_passing_verif_cmd_hash = ""
            last_verif_had_pre_mutator = True  # Non-shell verifier: never compare against a pre-exec shell snapshot
            last_verif_was_shell = False
        elif is_mcp_apply_edits(tname) and isinstance(parsed, dict) and isinstance(parsed.get("verify"), str) and parsed["verify"].strip():
            ok_v, _ = _analyze_verification_cmd(parsed["verify"], eff, repo_root)
            if ok_v:
                passed_verif_here = True
                last_passing_verif_idx = idx
                last_passing_verif_cid = cid or ""
                last_passing_verif_cmd_hash = ""
                last_verif_had_pre_mutator = True  # Atomic edit happens before inline verify
                last_verif_was_shell = False
        elif is_mcp_run_checks(tname) and isinstance(parsed, dict):
            cmds_l = parsed.get("commands")
            if isinstance(cmds_l, list):
                cmd_strs = [str(c.get("command") or "") for c in cmds_l if isinstance(c, dict)]
                if any(_analyze_verification_cmd(cs, eff, repo_root)[0] for cs in cmd_strs):
                    passed_verif_here = True
                    last_passing_verif_idx = idx
                    last_passing_verif_cid = cid or ""
                    last_passing_verif_cmd_hash = hashlib.sha256("\n".join(c for c in cmd_strs if c).encode("utf-8")).hexdigest()[:12]
                    last_verif_had_pre_mutator = any(_analyze_verification_cmd(cs, eff, repo_root)[1] for cs in cmd_strs)
                    last_verif_was_shell = True
        elif tname in EXEC_TOOLS:
            cmd = command_of(parsed) or ""
            if _is_spec_check_verify_cmd(cmd):
                ran_spec_check = True
            if "spec_check.py" in cmd and "merge" in cmd and "--write" in cmd:
                ran_merge_write = True
                if "--retire" in cmd:
                    ran_merge_retire = True
            if re.search(r"\bgit\b.*\brevert\b", cmd):
                ran_git_revert = True
            for mode, tgt_p in extract_shell_write_targets(cmd, eff):
                p_abs = Path(expand_tilde(tgt_p))
                p_abs = p_abs if p_abs.is_absolute() else (eff / p_abs)
                touched_paths.add(p_abs)
                if mode == "archive_dest":
                    archive_mv_dests.append(p_abs)
                elif mode in ("write", "delete"):
                    edited_living_abs.add(p_abs)
            ok_v, pre_mut = _analyze_verification_cmd(cmd, eff, repo_root)
            if ok_v:
                passed_verif_here = True
                last_passing_verif_idx = idx
                last_passing_verif_cid = cid or ""
                last_passing_verif_cmd_hash = hashlib.sha256(cmd.encode("utf-8")).hexdigest()[:12]
                last_verif_had_pre_mutator = pre_mut
                last_verif_was_shell = True

        if passed_verif_here:
            post_verif_tools = []
        elif last_passing_verif_idx >= 0 and tname in EXEC_TOOLS:
            raw_cmd = command_of(parsed) or ""
            if raw_cmd and not is_readonly_shell_cmd(raw_cmd):
                ch = hashlib.sha256(raw_cmd.encode("utf-8")).hexdigest()[:12]
                post_verif_tools.append((cid or "", ch, raw_cmd))

    return {
        "had_tool_calls": had_tool_calls,
        "edited_code": edited_code,
        "edited_non_code": edited_non_code,
        "last_code_edit_idx": last_code_edit_idx,
        "last_passing_verif_idx": last_passing_verif_idx,
        "last_failing_verif_idx": last_failing_verif_idx,
        "last_passing_verif_cid": last_passing_verif_cid,
        "last_passing_verif_cmd_hash": last_passing_verif_cmd_hash,
        "last_verif_had_pre_mutator": last_verif_had_pre_mutator,
        "last_verif_was_shell": last_verif_was_shell,
        "post_verif_tools": post_verif_tools,
        "ran_spec_check": ran_spec_check,
        "ran_merge_write": ran_merge_write,
        "ran_merge_retire": ran_merge_retire,
        "ran_git_revert": ran_git_revert,
        "edited_living_abs": edited_living_abs,
        "touched_paths": touched_paths,
        "archive_mv_dests": archive_mv_dests,
        "last_text": last_text,
    }


# ---- Public API `should_block()` -----------------------------------------------------------

def should_block(entries: list[dict], final_text: str | None = None, cwd: str | Path | None = None) -> bool:
    """True when the assistant claims completion/verification without a passing verifier after the last code edit."""
    cwd_p = Path(cwd) if cwd else Path.cwd()
    repo_root = find_repo_root(cwd_p)
    st = _scan_turn(entries, cwd_p, repo_root)
    txt = final_text if final_text is not None else str(st["last_text"])
    if not claims_success(txt):
        return False
    edited_code: set[str] = st["edited_code"]  # type: ignore[assignment]
    last_edit = int(st["last_code_edit_idx"])
    last_verif = int(st["last_passing_verif_idx"])
    last_fail_v = int(st["last_failing_verif_idx"])
    if last_fail_v > last_verif:
        return True
    if not edited_code:
        # Pure Q&A or doc-only turn: only block if explicitly claiming tests/checks ran when none ran
        return _claims_test_run(txt) and last_verif < 0 and not bool(st["ran_spec_check"])
    return last_verif < 0 or last_edit > last_verif


# ---- Post-verify Git disk check ------------------------------------------------------------

def _file_matches_verified_hash(verif_root: Path, rel: str, pre_h: str | None) -> bool:
    if not pre_h:
        return False
    p = verif_root / rel
    if pre_h == "__DELETED__":
        return not safe_is_file(p)
    return safe_is_file(p) and file_sha256(p) == pre_h


def _state_diff_since_snapshot(
    verif_root: Path,
    snap: dict,
    *,
    allow_branch_switch_diff: bool = False,
) -> set[str]:
    pre_head = str(snap.get("head") or "")
    pre_dirty = snap.get("dirty") if isinstance(snap.get("dirty"), dict) else {}
    cur_head, cur_dirty = git_code_state(verif_root)
    changed: set[str] = set()
    for rel in set(cur_dirty) | set(pre_dirty):
        cur_h = cur_dirty.get(rel)
        pre_h = pre_dirty.get(rel)
        if cur_h == pre_h:
            continue
        # Cleanly committed file (or cleanly committed deletion!) matching verified bytes/absence
        if cur_h is None and _file_matches_verified_hash(verif_root, rel, pre_h):
            continue
        # After a pure branch switch with clean working tree, pre-switch dirty files that were committed before switching are clean
        if allow_branch_switch_diff and cur_h is None:
            continue
        changed.add(rel)
    if pre_head and cur_head and cur_head != pre_head and not allow_branch_switch_diff:
        for rel in git_head_diff_code_paths(verif_root, pre_head, cur_head):
            if _file_matches_verified_hash(verif_root, rel, pre_dirty.get(rel)):
                continue
            changed.add(rel)
    return changed


def _lookup_snap(snaps: dict, cid: str, cmd_hash: str) -> dict | None:
    if cid and isinstance(snaps.get(cid), dict):
        return snaps[cid]
    if cmd_hash and isinstance(snaps.get(f"cmd:{cmd_hash}"), dict):
        return snaps[f"cmd:{cmd_hash}"]
    return None


def _post_verify_changed_code(verif_root: Path, srec: dict, st: dict[str, object]) -> set[str]:
    """Compare current Git code state against the exact post-verifier (or pure pre-verifier) snapshot."""
    if find_git_worktree_root(verif_root) is None:
        return set()
    snaps = srec.get("pre_exec_snaps") if isinstance(srec.get("pre_exec_snaps"), dict) else {}
    if not snaps:
        return set()

    post_tools: list[tuple[str, str, str]] = st["post_verif_tools"]  # type: ignore[assignment]
    verif_cid = str(st["last_passing_verif_cid"])
    verif_hash = str(st["last_passing_verif_cmd_hash"])
    had_pre_mut = bool(st["last_verif_had_pre_mutator"])
    was_shell = bool(st["last_verif_was_shell"])

    all_safe_post = True
    has_switch_post = False
    for _pcid, _pch, pcmd in post_tools:
        ok_p, sw_p = is_pure_git_commit_or_switch_cmd(pcmd)
        if not ok_p:
            all_safe_post = False
        if sw_p:
            has_switch_post = True

    # 1. Prefer the snapshot captured right before the FIRST post-verifier tool (= exact state AFTER verifier finished!)
    snap: dict | None = None
    if post_tools:
        first_cid, first_hash, _ = post_tools[0]
        snap = _lookup_snap(snaps, first_cid, first_hash)

    # 2. If no post-verifier snapshot exists, ONLY use the verifier's own pre-exec snapshot when it had NO pre-mutator!
    #    (Never fall back to an arbitrary earlier shell command's snapshot!)
    if snap is None and was_shell and not had_pre_mut:
        snap = _lookup_snap(snaps, verif_cid, verif_hash)

    if snap is None:
        return set()
    return _state_diff_since_snapshot(
        verif_root,
        snap,
        allow_branch_switch_diff=bool(all_safe_post and has_switch_post),
    )


# ---- In-process instant Spec-Completion Gate (~5ms, zero .git audit/index receipts) --------

def _spec_completion_block_reason(
    managed_root: Path,
    st: dict[str, object],
    srec: dict,
    *,
    claiming: bool,
    cur_turn_fp: str,
) -> str | None:
    agent_ems = set(srec.get("agent_emergencies") or ())
    if emergency_active(managed_root, agent_ems):
        return None

    # 1. Turn-Start `[DEC-NN]` anti-self-sign-off invariant (only when tools ran in THIS turn and snapshot matches!)
    snap_turn_fp = str(srec.get("turn_fp") or "")
    turn_dec_snap = srec.get("turn_dec_snap")
    if (
        bool(st.get("had_tool_calls"))
        and isinstance(turn_dec_snap, dict)
        and (not cur_turn_fp or not snap_turn_fp or snap_turn_fp == cur_turn_fp)
    ):
        committed_props = set(srec.get("turn_committed_proposals") or ())
        dec_err = check_turn_dec_invariant(
            managed_root,
            turn_dec_snap,
            approved_from_git=lambda rel_p, decs: proposal_approved_by_prior_git_commit(
                managed_root, rel_p, decs, turn_committed_proposals=committed_props
            ),
        )
        if dec_err:
            return dec_err

    mod_sc = load_spec_check()
    mod_ci = load_check_indexes()
    ran_merge_write = bool(st["ran_merge_write"])
    ran_merge_retire = bool(st["ran_merge_retire"])
    ran_git_revert = bool(st["ran_git_revert"])
    edited_living_abs: set[Path] = st["edited_living_abs"]  # type: ignore[assignment]
    edited_living: set[str] = set()
    for p_abs in edited_living_abs:
        rel_l = resolve_rel(str(p_abs), managed_root, managed_root)
        if rel_l and LIVING_SPEC_PATH_RE.match(rel_l):
            edited_living.add(rel_l)

    archive_dests: list[Path] = []
    for ad in st["archive_mv_dests"]:  # type: ignore[attr-defined]
        if resolve_rel(str(ad), managed_root, managed_root) is not None:
            archive_dests.append(ad)

    dirty_living: set[str] = set()
    dirty_all = git_dirty_paths(managed_root)
    if dirty_all:
        dirty_living = {r for r in dirty_all if LIVING_SPEC_PATH_RE.match(r)}
    touched_living = edited_living | dirty_living

    # 2. Unretired deletion check (evict re-added specs from session retired list so `retire -> re-add -> rm` blocks!)
    wt_root = find_git_worktree_root(managed_root)
    gdir = resolve_git_dir(wt_root) if wt_root is not None else None
    cur_head_mr = read_git_head_fast(managed_root)
    revert_in_progress = bool(ran_git_revert or (gdir is not None and safe_is_file(gdir / "REVERT_HEAD")))
    orig_retired = set(srec.get("retired_living_specs") or ())
    ret_heads = srec.get("retired_living_heads") if isinstance(srec.get("retired_living_heads"), dict) else {}
    sess_retired: set[str] = set()
    readded_in_head: set[str] = set()
    for r in orig_retired:
        if safe_is_file(managed_root / r):
            continue
        # Only evict if a commit AFTER `--retire` actually touched `r` AND restored it into HEAD!
        prev_h = str(ret_heads.get(r) or "")
        if (
            prev_h
            and cur_head_mr
            and cur_head_mr != prev_h
            and git_path_touched_since(managed_root, prev_h, r)
            and git_file_exists_in_head(managed_root, r)
        ):
            readded_in_head.add(r)
            continue
        sess_retired.add(r)
    if ran_merge_write and not ran_merge_retire:
        sess_retired -= touched_living
    if sess_retired != orig_retired:
        srec["_pruned_retired"] = sorted(sess_retired)

    newly_retired: set[str] = set()
    for rel in sorted(touched_living):
        p = managed_root / rel
        if not safe_is_file(p):
            if ran_merge_retire:
                newly_retired.add(rel)
                continue
            if revert_in_progress or rel in sess_retired:
                continue
            if rel not in readded_in_head and mod_sc is not None and hasattr(mod_sc, "is_verified_retired_living_spec"):
                try:
                    if mod_sc.is_verified_retired_living_spec(p):
                        continue
                except Exception:
                    pass
            return (
                f"Living spec `{rel}` was deleted without `spec_check.py merge --retire <cap> --write`. "
                "Restore it or retire the capability via an approved change."
            )
    if newly_retired:
        srec["_newly_retired"] = sorted(newly_retired)
        srec["_newly_retired_head"] = cur_head_mr

    # 3. In-process `audit_living` & `check_indexes` (runs on merge turns or completion claims touching living specs)
    if touched_living and (claiming or ran_merge_write):
        if mod_sc is not None and hasattr(mod_sc, "audit_living"):
            for rel in sorted(touched_living):
                p = managed_root / rel
                if not safe_is_file(p):
                    continue
                try:
                    errs = mod_sc.audit_living(p)
                except Exception:
                    errs = []
                if errs:
                    return f"Living spec `{rel}` failed `spec_check.py audit`: {errs[0]}. Fix it before claiming completion."
        if mod_ci is not None and hasattr(mod_ci, "index_problems"):
            has_idx = safe_is_file(managed_root / "specs" / "index.md") or safe_is_file(managed_root / "openspec" / "specs" / "index.md")
            if has_idx:
                try:
                    probs = mod_ci.index_problems(managed_root, only_dirs={"specs", "openspec/specs"})
                except Exception:
                    probs = []
                if probs:
                    return f"Spec index is out of sync ({probs[0]}). Run `check_indexes.py --root . --sync` before claiming completion."

    # 4. Pre-archive completeness for changes archived THIS turn
    all_retired_rel = sess_retired | newly_retired
    for arch_dir in archive_dests:
        if not safe_is_dir(arch_dir):
            continue
        prop = arch_dir / "proposal.md"
        if not safe_is_file(prop) or proposal_has_open_decisions(prop):
            return f"Archived change `{arch_dir.name}` has missing `proposal.md` or unchecked `[DEC-NN]` items."
        tasks = arch_dir / "tasks.md"
        if safe_is_file(tasks) and UNCHECKED_TASK_RE.search(safe_read_text(tasks)):
            return f"Archived change `{arch_dir.name}` still has unchecked `- [ ]` tasks in `tasks.md`."
        if mod_sc is not None and hasattr(mod_sc, "change_deltas_merged"):
            try:
                unmerged = mod_sc.change_deltas_merged(arch_dir, repo_root=managed_root)
            except Exception:
                unmerged = []
            unmerged = [
                cap for cap in unmerged
                if f"specs/{cap}/spec.md" not in all_retired_rel
                and f"openspec/specs/{cap}/spec.md" not in all_retired_rel
            ]
            if unmerged:
                return (
                    f"Archived change `{arch_dir.name}` has unmerged delta capability(ies): {', '.join(unmerged)}. "
                    "Run `spec_check.py merge --write` before archiving."
                )
    return None


def _discover_managed_roots(cwd: Path, verif_root: Path, touched_paths: set[Path]) -> list[Path]:
    """Discover all spec-managed roots touched in this turn (supports monorepos opened at `<top>`)."""
    seen: set[Path] = set()
    out: list[Path] = []

    def _add(cand: Path | None) -> None:
        if cand is None:
            return
        rc = safe_resolve(cand) or cand
        if rc not in seen:
            seen.add(rc)
            out.append(cand)

    _add(find_managed_root(cwd))
    for tp in sorted(touched_paths, key=str):
        _add(find_managed_root(tp))
    dirty_all = git_dirty_paths(verif_root)
    if dirty_all:
        for rel in sorted(dirty_all):
            _add(find_managed_root(verif_root / rel))
    return out


# ---- Main Stop entrypoint ------------------------------------------------------------------

def main() -> int:
    is_agy = False
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        is_agy = is_antigravity(payload)
        cwd_raw = payload.get("cwd") or (payload.get("workspacePaths") or [None])[0]
        cwd = Path(str(cwd_raw)) if cwd_raw else Path.cwd()
        guard_mode = read_guard_mode(__file__)
        verif_root = find_repo_root(cwd)
        block_decision = "continue" if is_agy else "block"

        if is_agy:
            term_reason = payload.get("terminationReason")
            exec_num = payload.get("executionNum", 0)
            is_retry = bool(payload.get("continuationActive") is True or (isinstance(exec_num, int) and exec_num > 0))
            if term_reason and term_reason != "NO_TOOL_CALL" and not is_retry:
                print(json.dumps({"decision": "allow"}))
                return 0
            raw_tp = resolve_agy_transcript(payload)
            final = None
            sid = str(payload.get("conversationId") or "")
            turn_id = ""
        else:
            is_retry = bool(payload.get("stop_hook_active"))
            raw_tp = payload.get("transcript_path")
            if (not isinstance(raw_tp, str) or not raw_tp.strip()) and payload.get("session_id"):
                raw_tp = resolve_codex_transcript(str(payload.get("session_id")))
            final = payload.get("last_assistant_message")
            sid = str(payload.get("session_id") or "")
            turn_id = str(payload.get("turn_id") or "")

        tp_path = Path(raw_tp) if isinstance(raw_tp, str) and raw_tp.strip() else Path("")
        if not str(tp_path) or not safe_is_file(tp_path):
            if is_agy:
                print(json.dumps({"decision": "allow"}))
            return 0

        entries = load_transcript_entries(tp_path)
        cur_turn_fp = latest_user_turn_fingerprint(
            entries,
            fallback=str(payload.get("lastUserInput") or "") if is_agy else turn_id,
        ) or turn_id
        st = _scan_turn(entries, cwd, verif_root)
        txt = final if isinstance(final, str) else str(st["last_text"])
        claiming = claims_success(txt)
        edited_code: set[str] = st["edited_code"]  # type: ignore[assignment]
        edited_non_code = bool(st["edited_non_code"])
        last_edit = int(st["last_code_edit_idx"])
        last_verif = int(st["last_passing_verif_idx"])
        last_fail_verif = int(st["last_failing_verif_idx"])
        ran_spec_check = bool(st["ran_spec_check"])

        skey = session_state_key(verif_root, sid) if sid else ""
        srec = read_state(skey) if skey else {}
        post_verif_changed = _post_verify_changed_code(verif_root, srec, st) if last_verif >= 0 else set()
        later_verif_failed = last_fail_verif > last_verif
        ran_passing_verif = last_verif >= 0 and not later_verif_failed and not post_verif_changed and last_edit <= last_verif
        turn_unverified = bool(edited_code) and not ran_passing_verif

        # Check whether a prior turn's passing verification STILL covers current disk code (recap turns!)
        prev_verified_still_valid = False
        prev_verif_snap = srec.get("last_verified_state")
        if not ran_passing_verif and not later_verif_failed and not edited_code and isinstance(prev_verif_snap, dict):
            if find_git_worktree_root(verif_root) is not None:
                prev_verified_still_valid = not _state_diff_since_snapshot(verif_root, prev_verif_snap)
            else:
                prev_verified_still_valid = True

        # Check pending unverified edits carried over from an earlier neutral turn
        pending_still_dirty: set[str] = set()
        prev_pending = srec.get("pending_unverified_files") if isinstance(srec.get("pending_unverified_files"), dict) else {}
        if prev_pending and not ran_passing_verif:
            _, cur_dirty_code = git_code_state(verif_root)
            pending_still_dirty = {r for r in prev_pending if r in cur_dirty_code}

        # Persist pending unverified files & last verified code state cleanly on disk
        if skey:
            if ran_passing_verif:
                cur_h, cur_d = git_code_state(verif_root)
                update_state(
                    skey,
                    lambda d, h=cur_h, cd=cur_d: (
                        d.update({"pending_unverified_files": {}, "last_verified_state": {"head": h, "dirty": cd}}) or True
                    ),
                )
            elif turn_unverified:
                _, cur_dirty_code = git_code_state(verif_root)
                new_pend = {r: cur_dirty_code.get(r, file_sha256(verif_root / r) or "__EDITED__") for r in edited_code}
                update_state(
                    skey,
                    lambda d, np=new_pend: (
                        d.update({
                            "pending_unverified_files": {**(d.get("pending_unverified_files") or {}), **np},
                            "last_verified_state": None,
                        }) or True
                    ),
                )

        if is_retry:
            if is_agy:
                print(json.dumps({"decision": "allow"}))
            return 0

        # 1. Verification gate
        verif_reason: str | None = None
        if claiming:
            if later_verif_failed:
                verif_reason = (
                    "A verification command failed later in this turn, so claiming all tests/checks pass is inaccurate. "
                    "Fix the failure and re-run verification, or report the failure explicitly."
                )
            elif post_verif_changed:
                sample = ", ".join(sorted(post_verif_changed)[:5])
                verif_reason = (
                    f"Code changed after verification ({sample}), so your completion claim is stale. "
                    "Re-run verification on the current state and report the command and result, or state explicitly that it is unverified."
                )
            elif turn_unverified:
                sample = ", ".join(sorted(edited_code)[:5])
                verif_reason = (
                    f"You edited code ({sample}) and claimed completion/passing without a passing verification command after the last edit. "
                    "Run the test/check command and report what ran and the result, or state explicitly that it is unverified."
                )
            elif pending_still_dirty:
                sample = ", ".join(sorted(pending_still_dirty)[:5])
                verif_reason = (
                    f"Earlier unverified code edits ({sample}) are still modified on disk without a passing verification run. "
                    "Run tests now and report the result, or state explicitly that they are unverified."
                )
            elif not edited_code and _claims_test_run(txt) and last_verif < 0 and not prev_verified_still_valid and not ran_spec_check:
                verif_reason = (
                    "You claimed tests/checks passed without running a verification command in this turn. "
                    "Run the verification command and report what ran, or state explicitly that it is unverified."
                )
            elif not edited_code and not edited_non_code and claims_verification(txt) and last_verif < 0 and not prev_verified_still_valid and not ran_spec_check:
                verif_reason = (
                    "You claimed verification/readiness without running a verification command in this turn. "
                    "Run the verification command and report what ran, or state explicitly that it is unverified."
                )

        # 2. Review refutation gate
        review_reason = (
            "Your review reports P0/P1 findings without an independent refutation pass. "
            "Dispatch a fresh subagent to try to disprove each P0/P1 (or state `self-checked` after re-reading every cited file)."
            if review_needs_refutation(entries, txt)
            else None
        )

        # 3. Spec-completion gate across ALL touched/dirty managed roots (supports monorepos opened at `<top>`)
        spec_reason: str | None = None
        managed_roots = _discover_managed_roots(cwd, verif_root, st["touched_paths"])  # type: ignore[arg-type]
        for mr in managed_roots:
            mskey = session_state_key(mr, sid) if sid else ""
            msrec = read_state(mskey) if mskey else srec
            mr_reason = _spec_completion_block_reason(mr, st, msrec, claiming=claiming, cur_turn_fp=cur_turn_fp)
            if mskey and ("_pruned_retired" in msrec or "_newly_retired" in msrec):
                base_ret = set(msrec.get("_pruned_retired") if "_pruned_retired" in msrec else (msrec.get("retired_living_specs") or ()))
                new_ret = set(msrec.get("_newly_retired") or ())
                final_ret = sorted(base_ret | new_ret)
                n_head = str(msrec.get("_newly_retired_head") or "")
                def _upd_ret(d: dict, fr: list[str] = final_ret, nr: set[str] = new_ret, nh: str = n_head) -> bool:
                    d["retired_living_specs"] = fr
                    rheads = dict(d.get("retired_living_heads") or {})
                    rheads = {k: v for k, v in rheads.items() if k in fr}
                    for r in nr:
                        rheads[r] = nh
                    d["retired_living_heads"] = rheads
                    return True
                update_state(mskey, _upd_ret)
            if mr_reason:
                if guard_mode == "warn":
                    log_guard_warning("claim-check", mr_reason, mode="warn", hard=False)
                else:
                    spec_reason = mr_reason
                    break

        reason = verif_reason or review_reason or spec_reason
        if reason:
            print(json.dumps({"decision": block_decision, "reason": reason}))
            return 0
        if is_agy:
            print(json.dumps({"decision": "allow"}))
        return 0
    except Exception:
        if is_agy:
            print(json.dumps({"decision": "allow"}))
        return 0


if __name__ == "__main__":
    sys.exit(main())
