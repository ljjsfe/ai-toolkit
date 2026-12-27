#!/usr/bin/env python3
"""Layer 2 minimal Stop verification & in-process spec-completion hook (Claude Code, Codex, Antigravity).

Turn-scoped deterministic enforcement (~520 lines, Python 3.9+ stdlib only):
  - Positive-evidence verification gate: blocks completion/success claims when code was edited
    without a passing verifier in this turn (pure docs/markdown/skill/rule edits NEVER blocked!),
    when code changed after the last passing verifier (transcript order OR Git working-tree check),
    or when a prior turn's unverified code edits are still dirty on disk.
  - Review refutation gate: blocks unrefuted P0/P1 code-review claims when no subagent ran.
  - In-process instant Spec-Completion gate (managed repos only; `--guard-mode warn` downgrades):
      * Turn-Start `[DEC-NN]` anti-self-sign-off invariant
      * Direct in-process `spec_check.audit_living()` + `check_indexes.index_problems()` (~5ms,
        ZERO audit/index/archive receipt files, ZERO RO-`.git` issues, ZERO Turn-2 deadlocks!)
      * Unretired living-spec deletion check (`--retire` required)
      * Pre-archive completeness check (`proposal` DEC + `tasks.md` boxes + `change_deltas_merged`)
  - Blocks at most once per stop (`stop_hook_active` / `continuationActive` allows cleanly).
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

_THIS_DIR = Path(__file__).resolve().parent
for _cand in (_THIS_DIR, _THIS_DIR.parent):
    if (_cand / "_harness_common.py").is_file():
        if str(_cand) not in sys.path:
            sys.path.insert(0, str(_cand))
        break

from _harness_common import (  # noqa: E402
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
    is_truthy,
    is_user_prompt,
    is_verifiable_code_path,
    iter_turn_events,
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
    session_state_key,
    tool_cwd,
    update_state,
)
from _harness_git import (  # noqa: E402
    emergency_active,
    git_code_state,
    git_dirty_paths,
    git_head_diff_code_paths,
)
from _harness_shell import (  # noqa: E402
    extract_shell_write_targets,
    shlex_tokens,
    split_shell_segments,
    unwrap_command_tokens,
)

# ---- Completion-claim & review-refutation lexical gates ------------------------------------

_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.S)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_QUOTED_STR_RE = re.compile(r'"[^"\n]{1,300}"')
_SENT_SPLIT_RE = re.compile(r"(?<=[.!?。！？])\s+|\n+")
_CLAUSE_SPLIT_RE = re.compile(r"(?:[,;，；]|(?:\s+(?:and|but|however|yet|while|whereas|except|though|although)\s+))", re.I)

_UNVERIFIED_DISCLAIMER_RE = re.compile(
    r"\b(?:unverified|untested|not\s+(?:yet\s+)?(?:verified|tested|run)|"
    r"(?:haven't|have\s+not|didn't|did\s+not)\s+(?:run|execute|verify|test)|"
    r"without\s+running\s+(?:the\s+)?tests?)\b|"
    r"(?:尚未|还未|还没|未)(?:运行|跑|执行|完成)?(?:测试|验证|单测|检查)",
    re.I,
)
_ADVISORY_OR_COND_RE = re.compile(
    r"^\s*(?:if|when|once|unless|assuming|should|please|you\s+(?:can|should|may|might)|"
    r"next\s*,|to\s+verify|run\s+|try\s+|let\s+me\s+know|would\s+you|如果|假如|一旦|请|你可以|接下来)",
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
_VERIFICATION_CLAIM_RE = re.compile(
    r"\b(?:(?:all\s+)?(?:unit\s+|integration\s+|e2e\s+)?tests?\s+(?:are\s+)?(?:pass(?:ed|ing)?|green|clean)|"
    r"test\s+suite\s+(?:pass(?:ed|es|ing)?|is\s+green)|"
    r"(?:build|lint|typecheck|mypy|ruff|tsc|ci|checks?)\s+(?:pass(?:ed|es|ing)?|succeed(?:ed|s)?|is\s+clean|are\s+green)|"
    r"verified\s+(?:that|locally|passing|clean|end[- ]to[- ]end)|"
    r"ready\s+to\s+(?:merge|ship|deploy|land|commit))\b|"
    r"(?:测试|单测|校验|构建|检查)(?:已|全部|均)?(?:通过|绿灯|成功)|已验证通过",
    re.I,
)
_GENERAL_CLAIM_RE = re.compile(
    r"\b(?:(?:i(?:'ve|\s+have)\s+)?(?:fixed|resolved|completed|finished|implemented|shipped|deployed)\b|"
    r"\b(?:it(?:'s|\s+is)\s+)?(?:all\s+done|fixed\s+now|working\s+now|bug\s+is\s+fixed))\b|"
    r"(?:已(?:经)?(?:修复|解决|完成|搞定|实现|上线|部署)|全部完成|修好了)",
    re.I,
)
_REVIEW_REPORT_RE = re.compile(r"(?:^|\n)\s*(?:#{1,4}\s*)?(?:code\s+review|review\s+findings|audit\s+findings|findings)\b", re.I)
_SEVERE_FINDING_RE = re.compile(r"\b(?:P0|P1|critical|blocker)\b", re.I)


def _strip_non_prose(text: str) -> str:
    s = _FENCE_RE.sub(" ", text)
    s = _INLINE_CODE_RE.sub(" ", s)
    s = _QUOTED_STR_RE.sub(" ", s)
    return s


def _has_claim(text: str, pattern: re.Pattern[str]) -> bool:
    if not text or not text.strip():
        return False
    if _UNVERIFIED_DISCLAIMER_RE.search(text):
        return False
    cleaned = _strip_non_prose(text)
    for sent in _SENT_SPLIT_RE.split(cleaned):
        s = sent.strip()
        if not s or s.endswith(("?", "？")) or s.startswith("#"):
            continue
        if _ADVISORY_OR_COND_RE.match(s):
            continue
        clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(s) if c.strip()]
        for idx, cl in enumerate(clauses):
            if not pattern.search(cl):
                continue
            if _ADVISORY_OR_COND_RE.match(cl) or _NEGATED_CLAIM_RE.search(cl):
                continue
            # If a later clause in the same sentence reports a failure ("tests pass, except lint failed"), don't count as success!
            if any(_CONTRAST_FAIL_RE.search(later) for later in clauses[idx + 1 :]):
                continue
            return True
    return False


def claims_verification(text: str) -> bool:
    """True for explicit verification/test/readiness assertions."""
    return _has_claim(text, _VERIFICATION_CLAIM_RE)


def claims_success(text: str) -> bool:
    """True for explicit completion, fix, or verification claims."""
    return claims_verification(text) or _has_claim(text, _GENERAL_CLAIM_RE)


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
        and bool(_SEVERE_FINDING_RE.search(txt))
        and "self-checked" not in txt.lower()
    )


# ---- Positive-evidence verifier classifier -------------------------------------------------

_DIRECT_VERIFIERS = frozenset({
    "pytest", "py.test", "unittest", "jest", "vitest", "mocha", "ava", "tap", "playwright",
    "cypress", "maestro", "rspec", "phpunit", "mypy", "pyright", "basedpyright", "tsc",
    "eslint", "biome", "oxlint", "ruff", "flake8", "pylint", "bandit", "shellcheck",
    "hadolint", "tflint", "golangci-lint", "staticcheck", "gotestsum", "nextest",
    "ctest", "xcodebuild", "swift", "dotnet", "mix", "elixir", "zig", "cabal", "stack",
})
_PKG_VERIFY_SUBCMDS = frozenset({
    "test", "tests", "lint", "typecheck", "types", "check", "build", "compile",
    "e2e", "verify", "ci", "vet", "clippy", "analyze", "audit",
})
_NON_VERIFY_FLAGS = frozenset({
    "--version", "-V", "--help", "-h", "--dry-run", "-n", "--collect-only", "--list",
    "--list-tests", "--show-config", "--exit-zero", "--clearCache",
})
_MASKED_TAIL_RE = re.compile(r"(?:\|\|\s*true\b|;\s*true\b|;\s*exit\s+0\b|\|\s*(?:grep|egrep|rg|head|awk|sed)\b)", re.I)
_PRINT_ONLY_PY_RE = re.compile(r"^\s*(?:print|pass|exit\(0\)|sys\.exit\(0\))\b")
_NON_VERIFY_SCRIPT_NAMES = frozenset({"spec_check.py", "check_indexes.py", "wsgi.py", "asgi.py"})


def _is_verification_segment(seg: str) -> bool:
    toks = unwrap_command_tokens(shlex_tokens(seg))
    if not toks:
        return False
    raw_head = toks[0]
    prog = Path(raw_head).name
    rest = toks[1:]
    if any(f in _NON_VERIFY_FLAGS for f in rest):
        return False
    if prog == "ruff" and rest and rest[0] == "format" and "--check" not in rest and "--diff" not in rest:
        return False
    if prog in _DIRECT_VERIFIERS:
        return True
    if prog in ("go", "cargo", "flutter", "dart"):
        pos = [a for a in rest if not a.startswith("-")]
        if pos and pos[0] in ("test", "vet", "build", "check", "clippy", "analyze"):
            return True
        if prog == "cargo" and pos and pos[0] == "fmt" and "--check" in rest:
            return True
        return False
    if prog in ("npm", "pnpm", "yarn", "bun", "make", "just", "task", "mvn", "gradle", "gradlew"):
        pos = [a.lower() for a in rest if not a.startswith("-")]
        if pos and pos[0] == "run" and len(pos) >= 2:
            pos = pos[1:]
        if pos:
            lead = pos[0].split(":")
            if any(k in lead[0] or k in lead[-1] for k in _PKG_VERIFY_SUBCMDS):
                return True
        return False
    if prog.startswith("python"):
        if "-m" in rest:
            idx = rest.index("-m")
            if idx + 1 < len(rest):
                mod_name = rest[idx + 1].split(".")[0]
                return mod_name not in ("http", "json", "venv", "pip", "ensurepip", "timeit")
        if "-c" in rest:
            idx = rest.index("-c")
            code = rest[idx + 1] if idx + 1 < len(rest) else ""
            return bool(code.strip()) and not _PRINT_ONLY_PY_RE.match(code)
        pos = [a for a in rest if not a.startswith("-")]
        return bool(pos) and Path(pos[0]).name not in _NON_VERIFY_SCRIPT_NAMES
    if prog in ("node", "ruby", "perl", "php"):
        if prog == "node" and ("--test" in rest or any(a.startswith("--test-") for a in rest)):
            return True
        pos = [a for a in rest if not a.startswith("-")]
        return bool(pos) and Path(pos[0]).name not in _NON_VERIFY_SCRIPT_NAMES
    # Project-local executable scripts (`./verify.sh`, `scripts/check.py`, `scripts/test.sh`)
    if (raw_head.startswith(("./", "../")) or "/" in raw_head) and not raw_head.startswith(("/bin/", "/usr/bin/", "/sbin/")):
        return Path(raw_head).name not in _NON_VERIFY_SCRIPT_NAMES
    return False


def _is_verification_cmd(cmd: str) -> bool:
    if not cmd or _MASKED_TAIL_RE.search(cmd):
        return False
    segs = split_shell_segments(cmd)
    if not segs:
        return False
    # Reject commands whose final segment is unconditional `exit 0` or `true` masking a prior check
    last_toks = unwrap_command_tokens(shlex_tokens(segs[-1][0]))
    if len(segs) >= 2 and last_toks and last_toks[0] in ("true", "exit"):
        return False
    has_set_e = any(re.match(r"^\s*set\s+-[a-zA-Z]*e", s) for s, _ in segs)
    for idx_s, (seg, sep) in enumerate(segs):
        if not _is_verification_segment(seg):
            continue
        # Reject `;` or `||` immediately after a verifier (unless `set -e` is active or it is the last segment), which masks exit code!
        if idx_s < len(segs) - 1 and sep in (";", "\n", "||") and not (has_set_e and sep in (";", "\n")):
            continue
        return True
    return False


def _extract_tool_code_edits(name: str, args: object, cwd: Path, repo_root: Path) -> set[str]:
    """Return verifiable code paths edited by a tool call (docs/specs/markdown return empty set!)."""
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

    out: set[str] = set()
    for rp in raw_paths:
        rel = resolve_rel(rp, eff, repo_root) or rp.replace("\\", "/")
        if is_verifiable_code_path(rel):
            out.add(rel)
    return out


# ---- Turn scan (verification + spec events) ------------------------------------------------

def _scan_turn(entries: list[dict], cwd: Path, repo_root: Path) -> dict[str, object]:
    start = max((i for i, e in enumerate(entries) if is_user_prompt(e)), default=-1)
    turn_events = list(iter_turn_events(entries[start + 1 :]))

    failed_ids: set[str] = set()
    for kind, _txt, is_fail, cid in turn_events:
        if kind == "result" and cid and is_fail:
            failed_ids.add(cid)

    edited_code: set[str] = set()
    last_code_edit_idx = -1
    last_passing_verif_idx = -1
    last_passing_verif_cid = ""
    ran_merge_write = False
    ran_merge_retire = False
    ran_git_revert = False
    edited_living_paths: set[str] = set()
    archive_mv_dests: list[Path] = []
    last_text = ""

    for idx, (kind, a, b, cid) in enumerate(turn_events):
        if kind == "text":
            last_text = str(a)
            continue
        if kind != "tool":
            continue
        tname = str(a)
        targs = b
        failed = bool(cid and cid in failed_ids)

        # 1. Track verifiable code edits (docs/specs/markdown skipped!)
        code_hits = _extract_tool_code_edits(tname, targs, cwd, repo_root)
        if code_hits and not failed:
            edited_code.update(code_hits)
            last_code_edit_idx = idx

        # 2. Track living-spec edits, `merge --write`, `--retire`, and archive `mv`
        parsed = parse_args(targs)
        eff = tool_cwd(parsed, cwd)
        if tname in EDIT_TOOLS or is_mcp_apply_edits(tname):
            raw_ps: list[str] = []
            if tname == "apply_patch":
                pt = parsed if isinstance(parsed, str) else (parsed.get("input") or "" if isinstance(parsed, dict) else "")
                if isinstance(pt, str):
                    raw_ps = [m[2].strip() for m in PATCH_FILE_RE.findall(pt)]
            elif is_mcp_apply_edits(tname) and isinstance(parsed, dict):
                ed = parsed.get("edits")
                if isinstance(ed, list):
                    raw_ps = [e["path"] for e in ed if isinstance(e, dict) and isinstance(e.get("path"), str)]
            elif isinstance(parsed, dict):
                for k in ("file_path", "path", "Path", "TargetFile", "target_file", "AbsolutePath"):
                    if isinstance(parsed.get(k), str):
                        raw_ps = [parsed[k]]
                        break
            for rp in raw_ps:
                rel = resolve_rel(rp, eff, repo_root)
                if rel and LIVING_SPEC_PATH_RE.match(rel):
                    edited_living_paths.add(rel)

        # 3. Track passing verification commands & spec CLI calls
        if failed:
            continue
        if tname in SUBAGENT_TOOLS or tname.lower().startswith(RUN_TOOL_PREFIXES) or "claude_browser__" in tname.lower():
            last_passing_verif_idx = idx
            last_passing_verif_cid = cid or ""
        elif is_mcp_apply_edits(tname) and isinstance(parsed, dict) and isinstance(parsed.get("verify"), str) and parsed["verify"].strip():
            if _is_verification_cmd(parsed["verify"]):
                last_passing_verif_idx = idx
                last_passing_verif_cid = cid or ""
        elif is_mcp_run_checks(tname) and isinstance(parsed, dict):
            cmds_l = parsed.get("commands")
            if isinstance(cmds_l, list) and any(isinstance(c, dict) and _is_verification_cmd(str(c.get("command") or "")) for c in cmds_l):
                last_passing_verif_idx = idx
                last_passing_verif_cid = cid or ""
        elif tname in EXEC_TOOLS:
            cmd = command_of(parsed) or ""
            if "spec_check.py" in cmd and "merge" in cmd and "--write" in cmd:
                ran_merge_write = True
                if "--retire" in cmd:
                    ran_merge_retire = True
            if re.search(r"\bgit\b.*\brevert\b", cmd):
                ran_git_revert = True
            for mode, tgt_p in extract_shell_write_targets(cmd, eff):
                if mode == "archive_dest":
                    archive_mv_dests.append(Path(expand_tilde(tgt_p)))
                elif mode in ("write", "delete"):
                    rel_s = resolve_rel(tgt_p, eff, repo_root)
                    if rel_s and LIVING_SPEC_PATH_RE.match(rel_s):
                        edited_living_paths.add(rel_s)
            if _is_verification_cmd(cmd):
                last_passing_verif_idx = idx
                last_passing_verif_cid = cid or ""

    return {
        "edited_code": edited_code,
        "last_code_edit_idx": last_code_edit_idx,
        "last_passing_verif_idx": last_passing_verif_idx,
        "last_passing_verif_cid": last_passing_verif_cid,
        "ran_merge_write": ran_merge_write,
        "ran_merge_retire": ran_merge_retire,
        "ran_git_revert": ran_git_revert,
        "edited_living_paths": edited_living_paths,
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
    if not edited_code:
        # Pure Q&A or doc-only turn: only block if explicitly claiming verification ran when nothing ran
        return claims_verification(txt) and last_verif < 0
    return last_verif < 0 or last_edit > last_verif


# ---- Post-verify Git disk check ------------------------------------------------------------

def _post_verify_changed_code(verif_root: Path, srec: dict, verif_cid: str) -> set[str]:
    """Compare current Git code state against the snapshot captured right before the last passing verifier."""
    if find_git_worktree_root(verif_root) is None:
        return set()
    snaps = srec.get("pre_exec_snaps") if isinstance(srec.get("pre_exec_snaps"), dict) else {}
    snap = snaps.get(verif_cid) if (verif_cid and verif_cid in snaps) else srec.get("last_pre_exec_git")
    if not isinstance(snap, dict):
        return set()
    pre_head = str(snap.get("head") or "")
    pre_dirty = snap.get("dirty") if isinstance(snap.get("dirty"), dict) else {}
    cur_head, cur_dirty = git_code_state(verif_root)
    changed: set[str] = set()
    # Any code file whose working-tree hash changed since the verifier ran
    for rel in set(cur_dirty) | set(pre_dirty):
        cur_h = cur_dirty.get(rel)
        pre_h = pre_dirty.get(rel)
        if cur_h == pre_h:
            continue
        # If the verified file was simply committed unchanged (`cur_h is None` and disk bytes still equal `pre_h`), it's clean!
        if cur_h is None and pre_h and file_sha256(verif_root / rel) == pre_h:
            continue
        changed.add(rel)
    # Any code file committed AFTER the verifier ran whose disk bytes differ from the verified state
    if pre_head and cur_head and cur_head != pre_head:
        for rel in git_head_diff_code_paths(verif_root, pre_head, cur_head):
            pre_h = pre_dirty.get(rel)
            if pre_h and file_sha256(verif_root / rel) == pre_h:
                continue
            changed.add(rel)
    return changed


# ---- In-process instant Spec-Completion Gate (~5ms, ZERO receipt files!) -------------------

def _spec_completion_block_reason(
    managed_root: Path,
    st: dict[str, object],
    srec: dict,
    *,
    claiming: bool,
) -> str | None:
    agent_ems = set(srec.get("agent_emergencies") or ())
    if emergency_active(managed_root, agent_ems):
        return None

    # 1. Turn-Start `[DEC-NN]` anti-self-sign-off invariant
    dec_err = check_turn_dec_invariant(managed_root, srec.get("turn_dec_snap") or {})
    if dec_err:
        return dec_err

    mod_sc = load_spec_check()
    mod_ci = load_check_indexes()
    ran_merge_write = bool(st["ran_merge_write"])
    ran_merge_retire = bool(st["ran_merge_retire"])
    ran_git_revert = bool(st["ran_git_revert"])
    edited_living: set[str] = set(st["edited_living_paths"])  # type: ignore[arg-type]
    archive_dests: list[Path] = list(st["archive_mv_dests"])  # type: ignore[arg-type]

    dirty_living: set[str] = set()
    dirty_all = git_dirty_paths(managed_root)
    if dirty_all:
        dirty_living = {r for r in dirty_all if LIVING_SPEC_PATH_RE.match(r)}
    touched_living = edited_living | dirty_living

    # 2. Unretired deletion check (always enforced on deleted living specs in working tree; exempts `git revert` & `--retire`)
    wt_root = find_git_worktree_root(managed_root)
    revert_in_progress = bool(ran_git_revert or (wt_root is not None and safe_is_file(wt_root / ".git" / "REVERT_HEAD")))
    sess_retired = set(srec.get("retired_living_specs") or ())
    newly_retired: set[str] = set()
    for rel in sorted(touched_living):
        p = managed_root / rel
        if not safe_is_file(p):
            if ran_merge_retire:
                newly_retired.add(rel)
                continue
            if revert_in_progress or rel in sess_retired:
                continue
            if mod_sc is not None and hasattr(mod_sc, "is_verified_retired_living_spec"):
                try:
                    if mod_sc.is_verified_retired_living_spec(p):
                        continue
                except Exception:
                    pass
            return (
                f"Living spec `{rel}` was deleted without `spec_check.py merge --retire <cap> --write`. "
                "Restore it or retire the capability via an approved change."
            )
    if newly_retired and srec is not None:
        srec["_newly_retired"] = sorted(newly_retired)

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
            if unmerged:
                return (
                    f"Archived change `{arch_dir.name}` has unmerged delta capability(ies): {', '.join(unmerged)}. "
                    "Run `spec_check.py merge --write` before archiving."
                )
    return None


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
        managed_root = find_managed_root(cwd)
        verif_root = managed_root or find_repo_root(cwd)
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
        else:
            is_retry = bool(payload.get("stop_hook_active"))
            raw_tp = payload.get("transcript_path")
            if (not isinstance(raw_tp, str) or not raw_tp.strip()) and payload.get("session_id"):
                raw_tp = resolve_codex_transcript(str(payload.get("session_id")))
            final = payload.get("last_assistant_message")
            sid = str(payload.get("session_id") or "")

        tp_path = Path(raw_tp) if isinstance(raw_tp, str) and raw_tp.strip() else Path("")
        if not str(tp_path) or not safe_is_file(tp_path):
            if is_agy:
                print(json.dumps({"decision": "allow"}))
            return 0

        entries = load_transcript_entries(tp_path)
        st = _scan_turn(entries, cwd, verif_root)
        txt = final if isinstance(final, str) else str(st["last_text"])
        claiming = claims_success(txt)
        edited_code: set[str] = st["edited_code"]  # type: ignore[assignment]
        last_edit = int(st["last_code_edit_idx"])
        last_verif = int(st["last_passing_verif_idx"])
        verif_cid = str(st["last_passing_verif_cid"])

        skey = session_state_key(verif_root, sid) if sid else ""
        srec = read_state(skey) if skey else {}
        post_verif_changed = _post_verify_changed_code(verif_root, srec, verif_cid) if last_verif >= 0 else set()
        ran_passing_verif = last_verif >= 0 and not post_verif_changed and last_edit <= last_verif
        turn_unverified = bool(edited_code) and not ran_passing_verif

        # Check pending unverified edits carried over from an earlier neutral turn
        pending_still_dirty: set[str] = set()
        prev_pending = srec.get("pending_unverified_files") if isinstance(srec.get("pending_unverified_files"), dict) else {}
        if prev_pending and not ran_passing_verif:
            _, cur_dirty_code = git_code_state(verif_root)
            pending_still_dirty = {r for r in prev_pending if r in cur_dirty_code}

        # Sync pending unverified files cleanly on disk
        if skey:
            if ran_passing_verif:
                if prev_pending:
                    update_state(skey, lambda d: (d.update({"pending_unverified_files": {}}) or True))
            elif turn_unverified:
                _, cur_dirty_code = git_code_state(verif_root)
                new_pend = {r: cur_dirty_code.get(r, file_sha256(verif_root / r) or "__EDITED__") for r in edited_code}
                update_state(skey, lambda d, np=new_pend: (d.update({"pending_unverified_files": {**(d.get("pending_unverified_files") or {}), **np}}) or True))

        if is_retry:
            if is_agy:
                print(json.dumps({"decision": "allow"}))
            return 0

        # 1. Verification gate
        verif_reason: str | None = None
        if claiming:
            if post_verif_changed:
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
            elif pending_still_dirty and claims_verification(txt):
                sample = ", ".join(sorted(pending_still_dirty)[:5])
                verif_reason = (
                    f"Earlier unverified code edits ({sample}) are still modified on disk without a passing verification run. "
                    "Run tests now and report the result, or state explicitly that they are unverified."
                )
            elif not edited_code and claims_verification(txt) and last_verif < 0:
                verif_reason = (
                    "You claimed tests/checks passed without running a verification command in this turn. "
                    "Run the verification command and report what ran, or state explicitly that it is unverified."
                )

        # 2. Review refutation gate
        review_reason = (
            "Your review reports P0/P1 findings without an independent refutation pass. "
            "Dispatch a fresh subagent to try to disprove each P0/P1 (or state `self-checked` after re-reading every cited file)."
            if review_needs_refutation(entries, txt)
            else None
        )

        # 3. Spec-completion gate (managed repos only; respects `--guard-mode warn`)
        spec_reason: str | None = None
        if managed_root is not None:
            mskey = session_state_key(managed_root, sid) if sid else ""
            msrec = read_state(mskey) if mskey else srec
            spec_reason = _spec_completion_block_reason(managed_root, st, msrec, claiming=claiming)
            if mskey and msrec.get("_newly_retired"):
                n_ret = list(msrec["_newly_retired"])
                update_state(mskey, lambda d, nr=n_ret: (d.update({"retired_living_specs": sorted(set(d.get("retired_living_specs") or ()) | set(nr))}) or True))
            if spec_reason and guard_mode == "warn":
                log_guard_warning("claim-check", spec_reason, mode="warn", hard=False)
                spec_reason = None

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
