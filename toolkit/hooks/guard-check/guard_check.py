#!/usr/bin/env python3
"""PreToolUse & SessionStart physical guard hook for Claude Code, Codex, and Antigravity (agy).

Split-mode architecture:
  - Rule 1 (ALWAYS enforced): best-effort static tripwire blocking destructive git commands
    (`git add -A/--all/-u/.`, `git commit -a`, force-push/delete/mirror on `main`/`master`,
    dirty whole-tree discards, `git stash clear/drop`), catastrophic deletes (`rm -rf /|~|.git`,
    unconstrained `find ~ -delete`, `dropdb`/`DROP DATABASE|SCHEMA|TABLE`, `docker compose down -v`),
    and direct/symlink writes to `.env*` or private keys (allowing fresh `.env` bootstrap from
    templates or non-existing in-repo `.env.backup`).
  - Rules 2 & 3 (Active Harness Tier 0 / Tier 1 in spec-managed repos):
    Controlled by `TOOLKIT_GUARD_MODE` / `version.json` (default: `enforce`; `warn` logs JSONL
    warnings without blocking). Enforces Tier 0 single-source-file & structural boundaries,
    same-turn proposal locks, `spec_check.py validate --require-signoff`, File Plan scope,
    living-spec protection (H1), immutable `changes/archive/`, and `[DRAIN-ONLY]` ratchets.

Fails open on malformed stdin or unexpected errors.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import posixpath
import re
import sys
import time
from pathlib import Path

_HOOK_DIR = Path(__file__).resolve().parent
for _mod_dir in (str(_HOOK_DIR), str(_HOOK_DIR.parent)):
    if _mod_dir not in sys.path:
        sys.path.insert(0, _mod_dir)
import _harness_common as _hc  # noqa: E402
from _harness_common import (  # noqa: E402
    CHECKED_DEC_RE,
    EDIT_TOOLS,
    EPHEMERAL_CLEANUP_DIRS,
    EXEC_TOOLS,
    LIVING_SPEC_PATH_RE,
    MAX_CONTENT_HASH_BYTES,
    PATCH_FILE_RE,
    REDIRECT_RE,
    RUN_TOOL_PREFIXES,
    SCRATCH_TARGET_RE,
    SHELL_PROGS,
    SUBAGENT_TOOLS,
    TRANSCRIPT_TAIL_BYTES,
    UNCHECKED_BOX_RE,
    UNCHECKED_DEC_RE,
    _canonicalize_on_disk,
    _change_declared_files,
    _check_same_turn_proposal_invariant,
    _collect_failed_call_ids,
    _collect_turn_tool_result_ids,
    _command_of,
    _discover_active_change_dirs,
    _expand_tilde,
    _file_plan_matches,
    _file_sha256,
    _filter_container_dir_updates,
    _find_git_worktree_root,
    _find_managed_root_for_path,
    _find_repo_root,
    _is_antigravity,
    _is_case_insensitive_fs,
    _is_claude_code,
    _is_ephemeral_or_ignored_path,
    _is_legacy_stock_openspec,
    _is_managed_repo_dir,
    _is_mcp_apply_edits,
    _is_mcp_run_checks,
    _is_production_source,
    _is_secret_path,
    _is_structural_boundary,
    _is_truthy_flag,
    _is_untracked_runtime_artifact,
    _is_user_prompt,
    _latest_user_turn_fingerprint,
    _load_spec_check,
    _norm_repo_rel,
    _parse_args,
    _parse_yaml_simple_exact as _parse_meta_text,
    _prime_git_ignored_cache,
    _proposal_unchecked_decisions,
    _read_git_common_dir_fast,
    _read_receipt,
    _receipt_dir,
    _resolve_agy_transcript,
    _resolve_codex_transcript,
    _safe_exists,
    _safe_is_dir,
    _safe_is_file,
    _safe_read_text,
    _safe_resolve,
    _snapshot_active_checked_proposals,
    _snapshot_active_proposals,
    _strip_markdown_fences,
    _tool_cwd,
    _update_receipt,
    _validate_active_change,
    _write_receipt,
    log_guard_warning,
    read_guard_mode,
)
from _harness_git import (  # noqa: E402
    _absorb_inter_turn_human_edits,
    _emergency_active,
    _git_all_refs,
    _git_common_dir_path,
    _git_current_branch,
    _git_dirty_files,
    _git_file_exists_in_head,
    _git_has_stash,
    _git_head_reflog_count,
    _git_head_sha,
    _git_in_progress_op,
    _git_index_oids,
    _git_stash_oids,
    _git_unmerged_files,
    _git_working_tree_oids,
    compute_core_digest,
    read_git_head_fast,
)
from _harness_shell import (  # noqa: E402
    _DOCKER_GLOBAL_VALUE_FLAGS,
    _expand_shell_vars_rich as _expand_shell_vars,
    _extract_codex_exec_calls,
    _expand_shell_glob,
    _expand_simple_braces,
    _extract_git_head_revert_paths_from_tokens,
    _normalize_git_pathspec,
    _normalize_tool_name,
    _unwrap_exec_runners,
    _unwrap_python_module_tool,
    _extract_nested_shell_scripts,
    _extract_quoted_bracket_vals,
    _extract_redir_matches,
    _find_exec_is_pure_rm_placeholder,
    _find_extract_exec_clauses,
    _find_roots_before_predicates,
    _find_secret_names,
    _find_targets_only_ephemeral,
    _git_subcommand,
    _git_subcommand_with_cwd,
    _has_glob_meta,
    _is_literal_bracket_route,
    _is_output_capture_redirect,
    _is_strictly_readonly_shell_cmd,
    _non_flag_args,
    _parse_heredocs,
    _render_simple_printf,
    _shlex_tokens,
    _split_segments,
    _split_segments_with_scopes,
    _strip_quoted_text,
    _strip_shell_wrappers as _strip_env_and_sudo,
    _strip_sql_literals_and_comments,
    _strip_subshell_parens,
    _unfold_literals,
    _unfold_small_literals,
    extract_shell_write_targets as _extract_shell_write_targets,
    inspect_node_rule1,
    inspect_python_rule1,
    iter_parsed_shell_segments,
)

PROTECTED_BRANCH_TARGETS = frozenset({"main", "master", "refs/heads/main", "refs/heads/master"})
CHANGE_PROPOSAL_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/proposal\.md$")
CHANGE_ANY_ARTIFACT_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)(?:/|$)")
ARCHIVE_ANY_PATH_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/archive(?:/|$)")
CHANGE_DIR_PREFIX_RE = re.compile(r"^((?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+))(?:/|$)")
CHANGE_NON_LOCKING_ARTIFACT_RE = re.compile(
    r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/(?:handoff\.md$|learnings\.md$|design\.md$|workers(?:/|$))"
)
CHANGE_META_RE = re.compile(r"(?:^|/)(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/\.openspec\.yaml$")
CHANGE_DELTA_SPEC_RE = re.compile(r"^(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/specs/(.+)/spec\.md$")
CHANGE_DELTA_SPECS_DIR_RE = re.compile(r"^(?:openspec/|specs/)?changes/(?!archive(?:/|$))([^/]+)/specs(?:/(.+))?$")
LIVING_SPEC_DIR_RE = re.compile(r"^(?:openspec/)?specs(?:/(?!changes(?:/|$)).+)?$")
EMERGENCY_FILE_RE = re.compile(r"(?:^|/)\.harness/emergency(?:/|$)")
REQ_HDR_RE = re.compile(r"^\s*###\s+Requirement\s*:", re.M)
SQL_DESTRUCTIVE_RE = re.compile(
    r"\b(?:DROP\s+(?:DATABASE|SCHEMA|TABLE)\b|TRUNCATE\s+(?:TABLE\b|(?:ONLY\s+)?[A-Za-z_\"`\[][A-Za-z0-9_.\"`\]]*))|dropDatabase\s*\(",
    re.I,
)
_SYSTEM_CRITICAL_ROOTS = frozenset({
    "/", "/etc", "/usr", "/bin", "/sbin", "/var", "/lib", "/lib64",
    "/System", "/Library", "/Users", "/home", "/root", "/boot", "/opt",
    "/private/etc", "/private/var",
})
_SQL_CLIENT_PROGS = frozenset({
    "psql", "mysql", "mariadb", "sqlite3", "duckdb", "mongosh", "mongo",
    "clickhouse-client", "clickhouse-local", "clickhouse", "cockroach",
})
_SQL_QUERY_VALUE_FLAGS = frozenset({"-c", "--command", "-e", "--execute", "-q", "--query", "--eval"})
_SQL_NON_QUERY_VALUE_FLAGS = frozenset({
    "-h", "--host", "-U", "--username", "-u", "--user", "-p", "--port", "-d", "--dbname",
    "-D", "--database", "-o", "--output", "-v", "--set", "--variable", "-P", "--pset",
    "--defaults-file", "--defaults-extra-file", "--ssl-mode", "--socket", "-S", "--format",
    "-t", "--table", "-L", "--log-file", "--url", "--certs-dir",
})
_CI_RE_CACHE: dict[re.Pattern[str], re.Pattern[str]] = {}


def _rx_search(pat: re.Pattern[str], text: str, ci: bool = False) -> re.Match[str] | None:
    if not ci:
        return pat.search(text)
    cpat = _CI_RE_CACHE.get(pat)
    if cpat is None:
        cpat = re.compile(pat.pattern, pat.flags | re.I)
        _CI_RE_CACHE[pat] = cpat
    return cpat.search(text)


def _rx_match(pat: re.Pattern[str], text: str, ci: bool = False) -> re.Match[str] | None:
    if not ci:
        return pat.match(text)
    cpat = _CI_RE_CACHE.get(pat)
    if cpat is None:
        cpat = re.compile(pat.pattern, pat.flags | re.I)
        _CI_RE_CACHE[pat] = cpat
    return cpat.match(text)


# ---- Host response & tool-payload extraction -----------------------------------------------

def _allow(is_agy: bool) -> dict:
    return {"decision": "allow"} if is_agy else {}


def _deny(is_agy: bool, reason: str, *, hard: bool = False, is_claude: bool = False) -> dict:
    """Enforce by default (and always when `hard=True`); log single-line JSONL in warn mode."""
    raw_mode = read_guard_mode(__file__)
    effective_mode = "warn" if (not hard and raw_mode == "warn") else "enforce"
    if effective_mode == "warn" or os.environ.get("TOOLKIT_GUARD_LOG", "").strip():
        log_guard_warning("guard-check", reason, mode=effective_mode, hard=hard)
    if effective_mode != "enforce":
        if not is_agy:
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "additionalContext": f"[guard_check warn] {reason}",
                }
            }
        return _allow(is_agy)
    if is_agy:
        return {"decision": "deny", "reason": reason}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _extract_shell_commands_with_cwd(name: str, args: object, base_cwd: Path | None = None) -> list[tuple[str, Path | None]]:
    if name == "exec":
        cmds: list[tuple[str, Path | None]] = []
        for sub_name, sub_args in _extract_codex_exec_calls(args):
            cmds.extend(_extract_shell_commands_with_cwd(sub_name, sub_args, base_cwd=base_cwd))
        return cmds
    parsed = _parse_args(args)
    eff_cwd = _tool_cwd(parsed, base_cwd)
    if name in EXEC_TOOLS:
        cmd = _command_of(parsed)
        return [(cmd, eff_cwd)] if cmd else []
    if _is_mcp_run_checks(name) and isinstance(parsed, dict):
        raw_cmds = parsed.get("commands")
        if isinstance(raw_cmds, str):
            try:
                raw_cmds = json.loads(raw_cmds)
            except json.JSONDecodeError:
                raw_cmds = []
        out_cmds: list[tuple[str, Path | None]] = []
        for item in raw_cmds or []:
            if isinstance(item, dict):
                cstr, c_cwd = item.get("command"), _tool_cwd(item, eff_cwd)
            elif isinstance(item, str):
                cstr, c_cwd = item, eff_cwd
            else:
                continue
            if isinstance(cstr, str) and cstr.strip():
                out_cmds.append((cstr, c_cwd))
        return out_cmds
    if _is_mcp_apply_edits(name) and isinstance(parsed, dict) and not _is_truthy_flag(parsed.get("dryRun")):
        vcmd = parsed.get("verify")
        if isinstance(vcmd, str) and vcmd.strip():
            return [(vcmd, eff_cwd)]
    return []


def _extract_shell_commands(name: str, args: object) -> list[str]:
    return [c for c, _ in _extract_shell_commands_with_cwd(name, args)]


def _patch_text_of(parsed: object) -> str:
    if isinstance(parsed, str):
        return parsed
    if isinstance(parsed, dict):
        v = parsed.get("input") or parsed.get("patch") or parsed.get("command") or parsed.get("cmd") or ""
        return v if isinstance(v, str) else ""
    return ""


def _extract_edit_targets(
    name: str,
    args: object,
    cwd: Path | None = None,
    repo_root: Path | None = None,
    *,
    parsed_segments_out: dict[tuple[str, str, str], list[dict[str, object]]] | None = None,
) -> list[tuple[str, str]]:
    if name == "exec":
        out: list[tuple[str, str]] = []
        for sub_name, sub_args in _extract_codex_exec_calls(args):
            out.extend(_extract_edit_targets(sub_name, sub_args, cwd=cwd, repo_root=repo_root, parsed_segments_out=parsed_segments_out))
        return out
    parsed = _parse_args(args)
    eff_cwd = _tool_cwd(parsed, cwd)
    def _scan_shell_targets(cmd_s: str, c_cwd: Path | None) -> list[tuple[str, str]]:
        if parsed_segments_out is not None:
            raw_segs: list[dict[str, object]] = []
            res = _extract_shell_write_targets(cmd_s, cwd=c_cwd, repo_root=repo_root, raw_segments_sink=raw_segs)
            parsed_segments_out[(cmd_s, str(c_cwd or repo_root or ""), str(repo_root or ""))] = raw_segs
            return res
        return _extract_shell_write_targets(cmd_s, cwd=c_cwd, repo_root=repo_root)
    if _is_mcp_apply_edits(name):
        if not isinstance(parsed, dict) or _is_truthy_flag(parsed.get("dryRun")):
            return []
        out = []
        raw_edits = parsed.get("edits")
        if isinstance(raw_edits, str):
            try:
                raw_edits = json.loads(raw_edits)
            except json.JSONDecodeError:
                raw_edits = []
        for item in raw_edits or []:
            if isinstance(item, dict) and isinstance(item.get("path"), str):
                mode = "create" if "create" in item and item.get("create") is not None else "update"
                raw_p = item["path"].strip()
                if eff_cwd is not None and not Path(_expand_tilde(raw_p)).is_absolute():
                    raw_p = str(eff_cwd / raw_p)
                out.append((mode, raw_p))
        vcmd = parsed.get("verify")
        if isinstance(vcmd, str) and vcmd.strip():
            out.extend(_scan_shell_targets(vcmd, eff_cwd))
        return out
    if _is_mcp_run_checks(name):
        out = []
        for cmd, cmd_cwd in _extract_shell_commands_with_cwd(name, parsed, base_cwd=cwd):
            out.extend(_scan_shell_targets(cmd, cmd_cwd))
        return out
    if name == "apply_patch":
        patch_text = _patch_text_of(parsed)
        return [
            (
                {"Add": "create", "Update": "update", "Delete": "delete", "Move": "create"}.get(op1 or op2, "update"),
                str(eff_cwd / path.strip()) if (eff_cwd is not None and not Path(_expand_tilde(path.strip())).is_absolute()) else path.strip(),
            )
            for op1, op2, path in PATCH_FILE_RE.findall(patch_text)
        ]
    if name in EDIT_TOOLS and isinstance(parsed, dict):
        if parsed.get("ArtifactMetadata"):
            return []
        mode = "create" if name in ("Write", "write_file", "write_to_file") else "update"
        return [
            (mode, parsed[k].strip())
            for k in ("file_path", "path", "Path", "TargetFile", "target_file", "notebook_path")
            if isinstance(parsed.get(k), str) and parsed[k].strip()
        ]
    if name in EXEC_TOOLS:
        cmd = _command_of(parsed)
        return _scan_shell_targets(cmd, eff_cwd) if cmd else []
    return []


# ---- In-memory edit simulation (DEC sign-off, .openspec.yaml, [DRAIN-ONLY] ratchet) --------

def _open_dec_ids(text: str) -> set[str]:
    return set(re.findall(r"\[DEC-[A-Z0-9-]+\]", "\n".join(ln for ln in text.splitlines() if UNCHECKED_DEC_RE.match(ln))))


def _checked_dec_ids(text: str) -> set[str]:
    return set(re.findall(r"\[DEC-[A-Z0-9-]+\]", "\n".join(ln for ln in text.splitlines() if CHECKED_DEC_RE.match(ln))))


def _apply_patch_to_text(
    patch_text: str, existing_text: str, target_rel: str, cwd: Path | None, repo_root: Path | None
) -> tuple[bool, str]:
    sections: list[tuple[str, str, list[str]]] = []
    cur_op, cur_rel, cur_lines, saw_move = "", "", [], False
    ci = _is_case_insensitive_fs(repo_root) if repo_root is not None else False
    for ln in patch_text.splitlines():
        m = PATCH_FILE_RE.match(ln)
        if m:
            op, raw_p = m.group(1) or m.group(2), m.group(3).strip()
            rel = _resolve_rel(raw_p, cwd, repo_root, case_insensitive=ci) if (cwd and repo_root) else _norm_repo_rel(raw_p)
            if op == "Move":
                if rel == target_rel or cur_rel == target_rel or (ci and rel and rel.casefold() == target_rel.casefold()):
                    saw_move = True
                continue
            if cur_op:
                sections.append((cur_op, cur_rel, cur_lines))
            cur_op, cur_rel, cur_lines = op, rel or "", []
            continue
        if ln.startswith("*** End Patch"):
            if cur_op:
                sections.append((cur_op, cur_rel, cur_lines))
                cur_op = ""
            continue
        if cur_op:
            cur_lines.append(ln)
    if cur_op:
        sections.append((cur_op, cur_rel, cur_lines))
    if saw_move:
        return False, ""
    matched = [s for s in sections if s[1] == target_rel or (ci and s[1].casefold() == target_rel.casefold())]
    if not matched:
        return False, ""
    cur = existing_text
    for op, _rel, lines in matched:
        if op == "Delete":
            cur = ""
        elif op == "Add":
            added = [ln[1:] for ln in lines if ln.startswith("+") and not ln.startswith("+++")]
            cur = "\n".join(added) + ("\n" if added else "")
        elif op == "Update":
            hunks, cur_hunk = [], []
            for ln in lines:
                if ln.startswith("@@"):
                    if cur_hunk:
                        hunks.append(cur_hunk)
                        cur_hunk = []
                elif ln.startswith(("+", "-", " ")):
                    cur_hunk.append(ln)
            if cur_hunk:
                hunks.append(cur_hunk)
            if not hunks:
                return False, ""
            for h in hunks:
                old_lines = [ln[1:] for ln in h if ln.startswith((" ", "-"))]
                new_lines = [ln[1:] for ln in h if ln.startswith((" ", "+"))]
                old_block, new_block = "\n".join(old_lines), "\n".join(new_lines)
                if not old_lines:
                    cur = cur + ("\n" if cur and not cur.endswith("\n") else "") + new_block + "\n"
                elif cur.count(old_block) == 1:
                    cur = cur.replace(old_block, new_block, 1)
                else:
                    return False, ""
    return True, cur


def _extract_static_heredoc_overwrite(
    cmd: str, target_rel: str, cwd: Path | None, repo_root: Path | None
) -> tuple[bool, str]:
    cleaned, heredocs = _parse_heredocs(cmd)
    if len(heredocs) != 1:
        return False, ""
    hd = heredocs[0]
    non_mkdir = [s for s in _split_segments(cleaned) if not re.match(r"^\s*(?:mkdir\b|true\b|:\s*$)", _strip_subshell_parens(s))]
    if len(non_mkdir) != 1:
        return False, ""
    seg = _strip_subshell_parens(re.sub(r"<<HEREDOC_\d+", " ", non_mkdir[0]))
    toks = _strip_env_and_sudo(_shlex_tokens(REDIRECT_RE.sub(" ", seg)))
    if not toks or Path(toks[0]).name != "cat" or ">>" in _strip_quoted_text(seg):
        return False, ""
    redirs = [t for _, t in _extract_redir_matches(seg, regex=REDIRECT_RE) if t]
    if len(redirs) != 1:
        return False, ""
    ci = _is_case_insensitive_fs(repo_root) if repo_root is not None else False
    rel = _resolve_rel(redirs[0], cwd, repo_root, case_insensitive=ci) if (cwd and repo_root) else _norm_repo_rel(redirs[0])
    if rel != target_rel and not (ci and rel and rel.casefold() == target_rel.casefold()):
        return False, ""
    body = hd["body"]
    if not hd["quote"] and ("$(" in body or "`" in body):
        return False, ""
    return True, body


def _replace_with_optional_window(
    cur: str, t_s: str, r_s: str, rep_all: bool, start_line: object = None, end_line: object = None
) -> tuple[bool, str]:
    if not t_s:
        return False, ""
    if start_line is not None or end_line is not None:
        lines = cur.splitlines(keepends=True)
        try:
            lo = max(0, int(start_line) - 1) if start_line is not None else 0
            hi = min(len(lines), int(end_line)) if end_line is not None else len(lines)
        except (TypeError, ValueError):
            return False, ""
        if lo > hi:
            return False, ""
        prefix, window, suffix = "".join(lines[:lo]), "".join(lines[lo:hi]), "".join(lines[hi:])
        cnt = window.count(t_s)
        if cnt == 0:
            return (True, cur.replace(t_s, r_s, 1)) if cur.count(t_s) == 1 else (False, "")
        if not rep_all and cnt > 1:
            return False, ""
        return True, prefix + (window.replace(t_s, r_s) if rep_all else window.replace(t_s, r_s, 1)) + suffix
    cnt = cur.count(t_s)
    if cnt == 0 or (not rep_all and cnt > 1):
        return False, ""
    return True, cur.replace(t_s, r_s) if rep_all else cur.replace(t_s, r_s, 1)


def _simulate_file_edit(
    name: str,
    args: object,
    existing_text: str,
    target_rel: str,
    cwd: Path | None = None,
    repo_root: Path | None = None,
    allow_static_heredoc: bool = False,
) -> tuple[bool, str]:
    ci = _is_case_insensitive_fs(repo_root) if repo_root is not None else False
    if name == "exec":
        cur, touched = existing_text, False
        for sn, sa in _extract_codex_exec_calls(args):
            sub_targets = _extract_edit_targets(sn, sa, cwd=cwd, repo_root=repo_root)
            if not any(
                (r := (_resolve_rel(rt, cwd, repo_root, case_insensitive=ci) if (cwd and repo_root) else _norm_repo_rel(rt))) == target_rel
                or (ci and r and r.casefold() == target_rel.casefold())
                for _, rt in sub_targets
            ):
                continue
            ok, cur = _simulate_file_edit(sn, sa, cur, target_rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=allow_static_heredoc)
            if not ok:
                return False, ""
            touched = True
        return (True, cur) if touched else (False, "")
    parsed = _parse_args(args)
    eff_cwd = _tool_cwd(parsed, cwd)
    if name in ("Write", "write_file", "write_to_file") and isinstance(parsed, dict):
        content = parsed.get("content") if "content" in parsed else (parsed.get("Content") if "Content" in parsed else parsed.get("CodeContent"))
        if not isinstance(content, str):
            return False, ""
        return True, (existing_text + content) if _is_truthy_flag(parsed.get("Append")) else content
    if name in ("Edit", "MultiEdit", "edit_file", "replace_file_content", "multi_replace_file_content") and isinstance(parsed, dict):
        cur = existing_text
        default_rep_all = name == "edit_file"
        specs: list[tuple[str, str, bool, object, object]] = []
        raw_edits = parsed.get("Edits") or parsed.get("edits") or parsed.get("ReplacementChunks")
        items = raw_edits if (isinstance(raw_edits, list) and raw_edits) else [parsed]
        for ed in items:
            if not isinstance(ed, dict):
                continue
            t_s = ed.get("Target") if "Target" in ed else (ed.get("old_string") if "old_string" in ed else ed.get("TargetContent"))
            r_s = ed.get("Replacement") if "Replacement" in ed else (ed.get("new_string") if "new_string" in ed else ed.get("ReplacementContent"))
            if not isinstance(t_s, str) or not isinstance(r_s, str):
                return False, ""
            rep_all = default_rep_all or _is_truthy_flag(ed.get("replace_all") or ed.get("replaceAll") or ed.get("AllowMultiple"))
            specs.append((t_s, r_s, rep_all, ed.get("StartLine", ed.get("startLine")), ed.get("EndLine", ed.get("endLine"))))
        for t_s, r_s, rep_all, sl, el in specs:
            ok, cur = _replace_with_optional_window(cur, t_s, r_s, rep_all, sl, el)
            if not ok:
                return False, ""
        return True, cur
    if _is_mcp_apply_edits(name) and isinstance(parsed, dict):
        vcmd = parsed.get("verify")
        if isinstance(vcmd, str) and vcmd.strip():
            for _, rt in _extract_shell_write_targets(vcmd, cwd=eff_cwd, repo_root=repo_root):
                r = _resolve_rel(rt, eff_cwd, repo_root, case_insensitive=ci) if (eff_cwd and repo_root) else _norm_repo_rel(rt)
                if r == target_rel or (ci and r and r.casefold() == target_rel.casefold()):
                    return False, ""
        raw_edits = parsed.get("edits")
        if isinstance(raw_edits, str):
            try:
                raw_edits = json.loads(raw_edits)
            except json.JSONDecodeError:
                return False, ""
        cur, touched = existing_text, False
        for ed in raw_edits or []:
            if not isinstance(ed, dict) or not isinstance(ed.get("path"), str):
                continue
            rel = _resolve_rel(ed["path"], eff_cwd, repo_root, case_insensitive=ci) if (eff_cwd and repo_root) else _norm_repo_rel(ed["path"])
            if rel != target_rel and not (ci and rel and rel.casefold() == target_rel.casefold()):
                continue
            touched = True
            if "create" in ed and ed.get("create") is not None:
                if not isinstance(ed["create"], str):
                    return False, ""
                cur = ed["create"]
            else:
                hunks = ed.get("hunks")
                if not isinstance(hunks, list) or not hunks:
                    return False, ""
                for h in hunks:
                    if not isinstance(h, dict) or not isinstance(h.get("target"), str) or not isinstance(h.get("replacement"), str):
                        return False, ""
                    ok, cur = _replace_with_optional_window(cur, h["target"], h["replacement"], _is_truthy_flag(h.get("replaceAll")), h.get("startLine"), h.get("endLine"))
                    if not ok:
                        return False, ""
        return (True, cur) if touched else (False, "")
    if name == "apply_patch":
        return _apply_patch_to_text(_patch_text_of(parsed), existing_text, target_rel, eff_cwd, repo_root)
    if allow_static_heredoc and name in EXEC_TOOLS:
        cmd = _command_of(parsed)
        if cmd:
            return _extract_static_heredoc_overwrite(cmd, target_rel, eff_cwd, repo_root)
    return False, ""


def _adds_unchecked_dec(
    name: str, args: object, existing_text: str = "", target_rel: str = "", cwd: Path | None = None, repo_root: Path | None = None
) -> bool:
    if name == "exec":
        return any(_adds_unchecked_dec(sn, sa, existing_text, target_rel, cwd, repo_root) for sn, sa in _extract_codex_exec_calls(args))
    if target_rel:
        ok, after_text = _simulate_file_edit(name, args, existing_text, target_rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=True)
        if ok:
            return bool(_open_dec_ids(after_text) - _open_dec_ids(existing_text))
    parsed = _parse_args(args)
    if name in ("Write", "write_file", "write_to_file") and isinstance(parsed, dict):
        content = parsed.get("content") or parsed.get("Content") or parsed.get("CodeContent") or ""
        return isinstance(content, str) and bool(UNCHECKED_DEC_RE.search(content))
    if name in ("Edit", "MultiEdit", "edit_file", "replace_file_content", "multi_replace_file_content") and isinstance(parsed, dict):
        items = (parsed.get("Edits") or parsed.get("edits") or parsed.get("ReplacementChunks") or []) or [parsed]
        return any(
            UNCHECKED_DEC_RE.search(str(ed.get("Replacement") or ed.get("new_string") or ed.get("ReplacementContent") or ""))
            and not UNCHECKED_DEC_RE.search(str(ed.get("Target") or ed.get("old_string") or ed.get("TargetContent") or ""))
            for ed in items if isinstance(ed, dict)
        )
    if _is_mcp_apply_edits(name) and isinstance(parsed, dict):
        for ed in (parsed.get("edits") if isinstance(parsed.get("edits"), list) else []):
            if not isinstance(ed, dict):
                continue
            if isinstance(ed.get("create"), str) and UNCHECKED_DEC_RE.search(ed["create"]):
                return True
            if any(isinstance(h, dict) and UNCHECKED_DEC_RE.search(str(h.get("replacement") or "")) and not UNCHECKED_DEC_RE.search(str(h.get("target") or "")) for h in ed.get("hunks") or []):
                return True
    if name == "apply_patch":
        added = "\n".join(ln[1:] for ln in _patch_text_of(parsed).splitlines() if ln.startswith("+") and not ln.startswith("+++"))
        return bool(UNCHECKED_DEC_RE.search(added))
    if name in EXEC_TOOLS:
        return bool(UNCHECKED_DEC_RE.search(_command_of(parsed) or ""))
    return False


def _checks_off_or_deletes_dec(
    name: str, args: object, existing_text: str, existed_on_disk: bool = True, target_rel: str = "", cwd: Path | None = None, repo_root: Path | None = None
) -> bool:
    if name == "exec":
        return any(_checks_off_or_deletes_dec(sn, sa, existing_text, existed_on_disk, target_rel, cwd, repo_root) for sn, sa in _extract_codex_exec_calls(args))
    old_open = _open_dec_ids(existing_text) if existed_on_disk else set()
    old_checked = _checked_dec_ids(existing_text) if existed_on_disk else set()
    ok, after_text = _simulate_file_edit(name, args, existing_text if existed_on_disk else "", target_rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=True)
    if ok:
        if not existed_on_disk:
            return bool(CHECKED_DEC_RE.search(after_text))
        return bool(old_open - _open_dec_ids(after_text)) or bool(_checked_dec_ids(after_text) - old_checked)
    return bool(old_open or not existed_on_disk)


def _sets_parked_phase(name: str, args: object) -> bool:
    pat = re.compile(r"phase\s*:\s*['\"]?(?:parked|draft)['\"]?", re.I)
    if name == "exec":
        return any(_sets_parked_phase(sn, sa) for sn, sa in _extract_codex_exec_calls(args))
    parsed = _parse_args(args)
    if isinstance(parsed, str):
        return bool(pat.search(parsed))
    return isinstance(parsed, dict) and bool(pat.search(json.dumps(parsed)))


def _protected_meta_key_anomalies(text: str) -> str | None:
    counts: dict[str, int] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key = line.partition(":")[0].strip()
        low = key.lower()
        if low in ("legacy_unscoped", "max_deltas", "created"):
            if key != low:
                return f"non-lowercase protected key `{key}`"
            counts[low] = counts.get(low, 0) + 1
            if counts[low] > 1:
                return f"duplicate protected key `{low}`"
    return None


def _meta_tamper_violation(
    name: str, args: object, existing_text: str, target_rel: str, cwd: Path | None = None, repo_root: Path | None = None
) -> str | None:
    ok, after_text = _simulate_file_edit(name, args, existing_text, target_rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=False)
    if not ok:
        return (
            f"Blocked: cannot modify `{target_rel}` via shell or unanalyzable/ambiguous patch/edit; "
            "use a structured edit tool (`Edit`/`Write`) to update `phase:` or `skip_specs:` without touching "
            "`legacy_unscoped`, `max_deltas`, or an existing `created:` date."
        )
    anomaly = _protected_meta_key_anomalies(after_text)
    if anomaly:
        return f"Blocked: invalid protected metadata in `{target_rel}` ({anomaly}); only a human may manage protected keys."
    before = _parse_meta_text(existing_text)
    after = _parse_meta_text(after_text)
    if after.get("legacy_unscoped") != before.get("legacy_unscoped"):
        return f"Blocked: agents cannot add or modify `legacy_unscoped` in `{target_rel}`; only a human may grant grandfathering."
    if after.get("max_deltas") != before.get("max_deltas"):
        return f"Blocked: agents cannot add or modify `max_deltas` in `{target_rel}`; only a human may set capacity overrides."
    if before.get("created") not in (None, "") and after.get("created") != before.get("created"):
        return f"Blocked: agents cannot modify or remove an existing `created:` date in `{target_rel}`."
    return None


def _count_req_headers(text: str) -> int:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "strip_fences") and hasattr(mod, "REQ_RE"):
        return sum(1 for ln in mod.strip_fences(text.splitlines()) if mod.REQ_RE.match(ln))
    return len(REQ_HDR_RE.findall(_strip_markdown_fences(text)))


def _extract_req_ids(text: str) -> set[str]:
    mod = _load_spec_check()
    lines = mod.strip_fences(text.splitlines()) if (mod is not None and hasattr(mod, "strip_fences")) else _strip_markdown_fences(text).splitlines()
    ids: set[str] = set()
    for ln in lines:
        if REQ_HDR_RE.match(ln):
            ids.update(re.findall(r"\[REQ-[A-Z0-9-]+\]", ln))
    return ids


def _ratchet_adds_requirement(
    name: str, args: object, existing_text: str, target_rel: str, cwd: Path | None = None, repo_root: Path | None = None,
    baseline_req_ids: set[str] | None = None,
) -> tuple[bool, str]:
    ok, after_text = _simulate_file_edit(name, args, existing_text, target_rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=True)
    if not ok:
        return True, "cannot modify a `[DRAIN-ONLY]` delta spec via opaque shell command or move-patch; use structured `Edit`/`Write`"
    before_n, after_n = _count_req_headers(existing_text), _count_req_headers(after_text)
    if after_n > before_n:
        return True, f"cannot add new `### Requirement:` ({before_n} -> {after_n}) to `{target_rel}`"
    ref_ids = baseline_req_ids if baseline_req_ids else _extract_req_ids(existing_text)
    if ref_ids:
        new_ids = sorted(_extract_req_ids(after_text) - ref_ids)
        if new_ids:
            return True, f"cannot introduce new requirement ID(s) {', '.join(new_ids[:5])} into `{target_rel}` under `[DRAIN-ONLY]`"
    return False, ""


# ---- Path resolution, transcript & spec helpers --------------------------------------------

def _resolve_rel(path_str: str, cwd: Path, repo_root: Path, *, case_insensitive: bool | None = None) -> str | None:
    if path_str == "<inline-script-write>":
        return path_str
    p = Path(_expand_tilde(path_str))
    if not p.is_absolute():
        p = cwd / p
    rr = _safe_resolve(repo_root)
    if rr is None:
        return None
    rp = _safe_resolve(p)
    if rp is None:
        lex_s, rr_s = posixpath.normpath(str(p).replace("\\", "/")), posixpath.normpath(str(rr).replace("\\", "/"))
        if lex_s == rr_s or lex_s.startswith(rr_s.rstrip("/") + "/"):
            return "<inline-script-write>"
        cwd_r = _safe_resolve(cwd)
        if cwd_r is not None:
            try:
                cwd_r.relative_to(rr)
                return "<inline-script-write>"
            except ValueError:
                pass
        return None
    try:
        norm_rel = _norm_repo_rel(rp.relative_to(rr).as_posix())
        ci = _is_case_insensitive_fs(rr) if case_insensitive is None else case_insensitive
        return _canonicalize_on_disk(norm_rel, rr, ci)
    except ValueError:
        return None


def _iter_transcript_tool_calls(
    entries: list[dict],
    only_current_turn: bool,
    before_current_turn: bool = False,
    skip_failed: bool = False,
    exclude_call_id: str = "",
) -> list[tuple[str, object]]:
    failed_ids = _collect_failed_call_ids(entries) if skip_failed else set()
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    indexed = list(enumerate(entries[: start + 1])) if (before_current_turn and start >= 0) else (
        [] if before_current_turn else (list(enumerate(entries))[start + 1 :] if only_current_turn else list(enumerate(entries)))
    )
    calls: list[tuple[str, object]] = []
    for row_idx, e in indexed:
        etype = e.get("type")
        if etype == "assistant":
            msg = e.get("message")
            for c in (msg.get("content", []) if isinstance(msg, dict) else []) or []:
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    cid = str(c.get("id") or "")
                    if exclude_call_id and cid == exclude_call_id:
                        continue
                    if not (skip_failed and cid and cid in failed_ids):
                        calls.append((str(c.get("name", "")), c.get("input")))
        elif etype == "PLANNER_RESPONSE":
            for tc_idx, tc in enumerate(e.get("tool_calls") or []):
                if isinstance(tc, dict):
                    cid = str(tc.get("id") or tc.get("call_id") or f"agy:{row_idx}:{tc_idx}")
                    if exclude_call_id and cid == exclude_call_id:
                        continue
                    if not (skip_failed and cid and cid in failed_ids):
                        calls.append((str(tc.get("name", "")), tc.get("args")))
        elif etype == "response_item":
            p = e.get("payload", {})
            if isinstance(p, dict) and p.get("type") in ("function_call", "custom_tool_call"):
                cid = str(p.get("call_id") or p.get("id") or "")
                if exclude_call_id and cid == exclude_call_id:
                    continue
                if not (skip_failed and cid and cid in failed_ids):
                    calls.append((str(p.get("name", "")), p.get("arguments", p.get("input"))))
    return calls


def _load_transcript(path_str: object, max_bytes: int = TRANSCRIPT_TAIL_BYTES) -> list[dict]:
    if not isinstance(path_str, str) or not path_str.strip():
        return []
    p = Path(path_str)
    return _hc._load_transcript_entries(p) if p.is_file() else []


def _change_capacity_status(change: Path, baseline_ref: str | None = "HEAD") -> dict[str, object]:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "change_capacity_status"):
        try:
            return dict(mod.change_capacity_status(change, baseline_ref=baseline_ref))
        except TypeError:
            return dict(mod.change_capacity_status(change))
        except Exception:
            pass
    return {}


def _is_grandfathered_change(change: Path, repo_root: Path, meta_written_by_agent: bool = False) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_grandfathered_change"):
        return bool(mod.is_grandfathered_change(change, repo_root, meta_written_by_agent=meta_written_by_agent))
    if meta_written_by_agent:
        return False
    meta = change / ".openspec.yaml"
    return meta.is_file() and _parse_meta_text(_safe_read_text(meta)).get("legacy_unscoped") is True


def _change_has_unchecked_tasks(change: Path) -> bool:
    files = [change / "tasks.md"] if (change / "tasks.md").is_file() else []
    td = change / "ai-hero" / "tickets"
    if td.is_dir():
        files.extend(sorted(td.glob("*.md")))
    for f in files:
        if any(UNCHECKED_BOX_RE.match(ln) for ln in _strip_markdown_fences(_safe_read_text(f)).splitlines()):
            return True
    return False


def _active_changes(repo_root: Path, include_parked_slugs: set[str] | None = None) -> tuple[bool, list[Path]]:
    if not _is_managed_repo_dir(repo_root):
        return False, []
    return True, _discover_active_change_dirs(repo_root, include_parked_slugs=include_parked_slugs)


# ---- Rule 1: Normalized Global Guardrails (unified prog + args + stdin + cwd model) --------

def _short_opt_has_flag(tok: str, flag_char: str, value_opts: str = "") -> bool:
    if not (tok.startswith("-") and not tok.startswith("--") and len(tok) > 1):
        return False
    for ch in tok[1:]:
        if ch == flag_char:
            return True
        if ch in value_opts:
            return False
    return False


def _commit_positional_args(args: list[str]) -> list[str]:
    out, skip_next, after_dd = [], False, False
    for t in args:
        if skip_next:
            skip_next = False
            continue
        if not after_dd and t == "--":
            after_dd = True
            continue
        if not after_dd and t in ("-m", "-F", "-C", "-c", "-u", "-S", "-t", "--message", "--file", "--author", "--date", "--fixup", "--squash"):
            skip_next = True
            continue
        if not after_dd and t.startswith("-"):
            continue
        out.append(t)
    return out


def _is_all_flag(tok: str) -> bool:
    return tok == "--all" or (tok.startswith("--al") and "--all".startswith(tok))


def _read_local_text_file(raw_p: str, base_cwd: Path, *, max_bytes: int = 2_097_152) -> str:
    p = Path(_expand_tilde(raw_p))
    if not p.is_absolute():
        p = base_cwd / p
    try:
        if not _safe_is_file(p):
            return ""
        sz = p.stat().st_size
        if sz <= max_bytes:
            return p.read_text(encoding="utf-8", errors="replace")
        half = max_bytes // 2
        with p.open("rb") as fh:
            head = fh.read(half)
            fh.seek(max(half, sz - half))
            tail = fh.read(half)
        return head.decode("utf-8", errors="replace") + "\n" + tail.decode("utf-8", errors="replace")
    except OSError:
        return ""


def _path_covers_repo_root(raw_p: str, base_cwd: Path, repo_root: Path) -> bool:
    if raw_p in (".", "./", ":/", ":", "*"):
        return True
    p = Path(_expand_tilde(raw_p))
    if not p.is_absolute():
        p = base_cwd / p
    rp, rr = _safe_resolve(p), _safe_resolve(repo_root)
    if rp is None or rr is None:
        return False
    if rp == rr:
        return True
    try:
        rr.relative_to(rp)
        return True
    except ValueError:
        return False


def _check_git_push_tokens(exp_tokens: list[str], cur_cwd: Path, repo_root: Path) -> str | None:
    sub = _git_subcommand_with_cwd(exp_tokens, cur_cwd)
    if not sub or sub[0] != "push":
        return None
    rest = sub[1]
    git_root = _find_repo_root(sub[2]) if sub[2] is not None else repo_root
    if any(t == "--mirror" for t in rest):
        return "Blocked: force-pushing, deleting, or mirroring main/master requires explicit human confirmation."
    is_force_flag = any(
        t in ("--force", "--force-with-lease")
        or t.startswith("--force-with-lease=")
        or (t.startswith("--force-w") and "--force-with-lease".startswith(t.split("=", 1)[0]))
        or _short_opt_has_flag(t, "f")
        for t in rest
    )
    is_delete_flag = any(t == "--delete" or _short_opt_has_flag(t, "d") for t in rest)
    if (is_force_flag or is_delete_flag) and any(t in ("--all", "--branches") for t in rest):
        return "Blocked: force-pushing, deleting, or mirroring main/master requires explicit human confirmation."
    pos, skip_next = [], False
    for t in rest:
        if skip_next:
            skip_next = False
            continue
        if t in ("-o", "--push-option", "--receive-pack", "--exec", "--repo"):
            skip_next = True
            continue
        if not t.startswith("-"):
            pos.append(t)
    refspecs = pos[1:] if len(pos) >= 2 else []
    if not refspecs:
        if is_force_flag and _git_current_branch(git_root) in ("main", "master"):
            return "Blocked: force-pushing, deleting, or mirroring main/master requires explicit human confirmation."
        return None
    for spec in refspecs:
        if spec == ":" and is_force_flag:
            return "Blocked: force-pushing, deleting, or mirroring main/master requires explicit human confirmation."
        dest = spec.lstrip("+").split(":", 1)[-1]
        if not (is_force_flag or spec.startswith("+") or is_delete_flag or spec.startswith(":")):
            continue
        if (
            dest in PROTECTED_BRANCH_TARGETS
            or (dest in ("HEAD", "@") and _git_current_branch(git_root) in ("main", "master"))
            or ("*" in dest and any(fnmatch.fnmatch(pb, dest) for pb in PROTECTED_BRANCH_TARGETS))
        ):
            return "Blocked: force-pushing, deleting, or mirroring main/master requires explicit human confirmation."
    return None


def _check_docker_rule1(prog: str, rest: list[str]) -> str | None:
    dk_pos, i_dk = [], 0
    while i_dk < len(rest):
        t = rest[i_dk]
        if t in _DOCKER_GLOBAL_VALUE_FLAGS:
            i_dk += 2
            continue
        if not t.startswith("-"):
            dk_pos.append(t)
        i_dk += 1
    is_compose = prog.endswith("-compose") or (bool(dk_pos) and dk_pos[0] == "compose")
    if is_compose and "down" in dk_pos:
        after_down = rest[rest.index("down") + 1 :]
        if any(
            t in ("-v", "--volumes")
            or (t.startswith("--volumes=") and t.split("=", 1)[1].lower() not in ("false", "0", "no"))
            or (t.startswith("-") and not t.startswith("--") and "v" in t[1:])
            for t in after_down
        ):
            return "Blocked: `docker compose down -v` destroys database/service volumes; ask the user for explicit confirmation first."
    if len(dk_pos) >= 2 and dk_pos[0] == "volume" and dk_pos[1] in ("rm", "prune"):
        return f"Blocked: `{prog} volume {dk_pos[1]}` permanently deletes volumes; ask the user for explicit confirmation first."
    if len(dk_pos) >= 2 and dk_pos[0] == "system" and dk_pos[1] == "prune" and any(
        t == "--volumes" or (t.startswith("--volumes=") and t.split("=", 1)[1].lower() not in ("false", "0", "no"))
        for t in rest
    ):
        return f"Blocked: `{prog} system prune --volumes` permanently deletes volumes; ask the user for explicit confirmation first."
    return None


def _check_git_rule1(exp_tokens: list[str], cur_cwd: Path, repo_root: Path, has_dirty_fn: object) -> str | None:
    push_err = _check_git_push_tokens(exp_tokens, cur_cwd, repo_root)
    if push_err:
        return push_err
    sub = _git_subcommand_with_cwd(exp_tokens, cur_cwd)
    if not sub:
        return None
    sub_name, sub_args, git_cwd = sub
    eff_git_cwd = git_cwd or cur_cwd
    git_root = _find_repo_root(git_cwd) if git_cwd is not None else repo_root

    def _eff_dirty() -> bool:
        if git_cwd is not None and _safe_resolve(git_root) != _safe_resolve(repo_root):
            return bool(_git_dirty_files(git_root))
        return bool(has_dirty_fn())

    if sub_name in ("add", "stage"):
        pos_add = _non_flag_args(sub_args)
        is_force_add = any(t == "--force" or _short_opt_has_flag(t, "f") for t in sub_args)
        if is_force_add and any(_is_secret_path(p) for p in pos_add):
            return "Blocked: force-staging secret/key file(s) (`git add -f .env`/keys) is forbidden."
        is_all_flag = any(_is_all_flag(t) or _short_opt_has_flag(t, "A") for t in sub_args)
        is_u_flag = any(t == "--update" or _short_opt_has_flag(t, "u") for t in sub_args)
        covers_root = any(_path_covers_repo_root(p, eff_git_cwd, git_root) for p in pos_add)
        if is_all_flag or covers_root or (is_u_flag and not pos_add):
            return "Blocked: bulk `git add`/`stage` (`-A`, `--all`, `-u`, `--update`, `.`, `..`, `:/`, `*`) is forbidden; stage explicit files for this task only."
    if sub_name == "commit":
        if any(_is_all_flag(t) or _short_opt_has_flag(t, "a", value_opts="mFCcuSt") for t in sub_args) or any(
            p in (".", "./", ":/", "*") for p in _commit_positional_args(sub_args)
        ):
            return "Blocked: bulk `git commit -a/--all/.` is forbidden; stage explicit files for this task only."
    if sub_name == "reset" and "--hard" in sub_args and _eff_dirty():
        return "Blocked: `git reset --hard` would destroy uncommitted work; ask the user for explicit confirmation first."
    if sub_name == "clean":
        is_dry = any(t in ("-n", "--dry-run") or _short_opt_has_flag(t, "n") for t in sub_args)
        is_force = any(t == "--force" or _short_opt_has_flag(t, "f") for t in sub_args)
        deletes_ignored = any(_short_opt_has_flag(t, "X") or _short_opt_has_flag(t, "x") for t in sub_args)
        pos_clean = _non_flag_args(sub_args)
        safe_ephemeral_clean = (
            not deletes_ignored
            and bool(pos_clean)
            and all(_is_ephemeral_or_ignored_path(eff_git_cwd / p, git_root, is_delete=True) for p in pos_clean)
        )
        if is_force and not is_dry and not safe_ephemeral_clean and (_eff_dirty() or deletes_ignored):
            return "Blocked: `git clean -f` (especially `-X`/`-x`) would permanently delete untracked/ignored files (such as `.env`); ask the user for explicit confirmation first."
    if sub_name == "checkout" and not any(t in ("-b", "-B", "--orphan") for t in sub_args):
        is_force_co = any(t == "--force" or _short_opt_has_flag(t, "f") for t in sub_args)
        pos_co = sub_args[sub_args.index("--") + 1 :] if "--" in sub_args else _non_flag_args(sub_args)
        if (
            is_force_co
            or any(p in (".", "./", ":/", "*", ":(top)", ":(top)*", ":(top).") or _path_covers_repo_root(p, eff_git_cwd, git_root) for p in pos_co)
        ) and _eff_dirty():
            return "Blocked: `git checkout .`/`-f` would discard uncommitted changes across the tree; revert explicit file path(s) only."
    if sub_name == "switch":
        is_force_sw = any(t in ("--force", "--discard-changes") or _short_opt_has_flag(t, "f") for t in sub_args)
        if is_force_sw and _eff_dirty():
            return "Blocked: `git switch -f`/`--discard-changes` would discard uncommitted changes; ask the user for explicit confirmation first."
    if sub_name == "restore":
        staged_only = any(t in ("--staged", "-S") for t in sub_args) and not any(t in ("--worktree", "-W") for t in sub_args)
        pos_rs = sub_args[sub_args.index("--") + 1 :] if "--" in sub_args else _non_flag_args(sub_args)
        if not staged_only and any(
            p in (".", "./", ":/", "*", ":(top)", ":(top)*", ":(top).") or _path_covers_repo_root(p, eff_git_cwd, git_root)
            for p in pos_rs
        ) and _eff_dirty():
            return "Blocked: `git restore .`/`*` would discard uncommitted changes across the tree; restore explicit file path(s) only."
    if sub_name == "stash":
        pos_st = _non_flag_args(sub_args)
        if pos_st and pos_st[0] in ("clear", "drop") and _git_has_stash(git_root):
            return f"Blocked: `git stash {pos_st[0]}` permanently drops stashed work; ask the user for explicit confirmation first."
    return None


def _registered_linked_worktrees(sess_common: Path | None) -> set[Path]:
    """Return resolved paths of live linked worktrees registered under `<git_common_dir>/worktrees/*/gitdir`."""
    out: set[Path] = set()
    if sess_common is None:
        return out
    wt_meta_dir = sess_common / "worktrees"
    if not _safe_is_dir(wt_meta_dir):
        return out
    try:
        for ent in os.scandir(wt_meta_dir):
            gd_txt = _safe_read_text(Path(ent.path) / "gitdir").strip()
            if not gd_txt:
                continue
            gd_p = Path(gd_txt)
            if not gd_p.is_absolute():
                gd_p = Path(ent.path) / gd_p
            lwt = _safe_resolve(gd_p.parent)
            if lwt is not None and _safe_is_dir(lwt):
                out.add(lwt)
    except OSError:
        pass
    return out


def _extract_git_worktree_remove_paths(
    rest: list[str], seg_cwd: Path, seg_vars: dict[str, str], *, allowed_worktrees: set[Path] | None = None
) -> list[Path]:
    """Return resolved registered linked worktree paths targeted by non-forced `git ... worktree remove <path>`."""
    g_cwd = seg_cwd
    gi = 0
    while gi < len(rest):
        gt = rest[gi]
        if gt == "-C" and gi + 1 < len(rest):
            g_p = Path(_expand_tilde(rest[gi + 1]))
            g_cwd = g_p if g_p.is_absolute() else (g_cwd / g_p)
            gi += 2
            continue
        if gt in ("-c", "--git-dir", "--work-tree") and gi + 1 < len(rest):
            gi += 2
            continue
        if gt.startswith("-"):
            gi += 1
            continue
        break
    out: list[Path] = []
    if gi + 1 < len(rest) and rest[gi] == "worktree" and rest[gi + 1] == "remove":
        rem_args = rest[gi + 2 :]
        if any(t == "--force" or (t.startswith("-") and not t.startswith("--") and "f" in t[1:]) for t in rem_args):
            return out
        for wt_arg in _non_flag_args(rem_args):
            for cand_wt in _expand_shell_vars(wt_arg, seg_vars):
                wt_p = Path(_expand_tilde(cand_wt))
                if not wt_p.is_absolute():
                    wt_p = g_cwd / wt_p
                r_wt_p = _safe_resolve(wt_p)
                if r_wt_p is not None and (allowed_worktrees is None or r_wt_p in allowed_worktrees):
                    out.append(r_wt_p)
    return out


def _path_within_any(path: Path | None, roots: set[Path]) -> bool:
    if path is None or not roots:
        return False
    rp = _safe_resolve(path)
    if rp is None:
        return False
    for r in roots:
        try:
            rp.relative_to(r)
            return True
        except ValueError:
            pass
    return False


def _check_global_cmd(
    cmd: str,
    repo_root: Path,
    cwd: Path | None = None,
    *,
    _depth: int = 0,
    _inherited_stdin: str | None = None,
    _folded_map: dict[str, str] | None = None,
    parsed_segments: list[dict[str, object]] | None = None,
) -> str | None:
    """Rule 1 static safety tripwire over shared `iter_parsed_shell_segments` (pair with OS sandboxes for adversarial isolation)."""
    if _depth > 3 or not cmd or not cmd.strip():
        return None

    dirty_cache: list[bool] = []
    home_res = _safe_resolve(Path.home())
    repo_res = _safe_resolve(repo_root)

    def _has_dirty() -> bool:
        if not dirty_cache:
            dirty_cache.append(bool(_git_dirty_files(repo_root)))
        return dirty_cache[0]

    def _is_catastrophic_dir_target(
        raw_t: str, seg_cwd: Path, seg_vars: dict[str, str], *, removed_wts: set[Path] | None = None
    ) -> bool:
        for cand in _expand_shell_vars(raw_t, seg_vars):
            exp_t = _expand_tilde(cand)
            if exp_t in ("*", "**", "./*", "./**"):
                base_t = "."
            elif re.match(r"^/+(?:\*+|\.)?$", exp_t):
                base_t = "/"
            else:
                base_t = re.sub(r"/(?:\*+|\.)?$", "", exp_t) or "/"
            if base_t in _SYSTEM_CRITICAL_ROOTS or ".git" in Path(base_t).parts:
                return True
            p_t = Path(base_t)
            if not p_t.is_absolute():
                p_t = seg_cwd / p_t
            rp_t = _safe_resolve(p_t)
            if rp_t is None:
                continue
            if str(rp_t) in _SYSTEM_CRITICAL_ROOTS or ".git" in rp_t.parts:
                return True
            if home_res is not None:
                try:
                    home_res.relative_to(rp_t)
                    return True
                except ValueError:
                    pass
            if repo_res is not None and _safe_exists(repo_res / ".git"):
                try:
                    repo_res.relative_to(rp_t)
                    return True
                except ValueError:
                    pass
            sess_wt = _find_git_worktree_root(cwd) or _find_git_worktree_root(repo_root)
            sess_common = _read_git_common_dir_fast(sess_wt) if sess_wt is not None else None
            prot_wts: list[Path] = [sess_wt] if sess_wt is not None else []
            seg_wt = _find_git_worktree_root(seg_cwd)
            if seg_wt is not None and seg_wt not in prot_wts:
                is_scratch_seg = bool(SCRATCH_TARGET_RE.match(str(seg_wt)) or str(seg_wt).startswith("/private/var/folders/"))
                if not is_scratch_seg or (sess_common is not None and _read_git_common_dir_fast(seg_wt) == sess_common):
                    prot_wts.append(seg_wt)
            for wt_res in prot_wts:
                try:
                    wt_res.relative_to(rp_t)
                    return True
                except ValueError:
                    pass
            if sess_common is not None:
                if rp_t not in (removed_wts or ()) and _safe_exists(rp_t / ".git") and _read_git_common_dir_fast(rp_t) == sess_common:
                    return True
                main_wt = _safe_resolve(sess_common.parent)
                if main_wt is not None:
                    try:
                        main_wt.relative_to(rp_t)
                        return True
                    except ValueError:
                        pass
                for lwt in _registered_linked_worktrees(sess_common):
                    if lwt not in (removed_wts or ()):
                        try:
                            lwt.relative_to(rp_t)
                            return True
                        except ValueError:
                            pass
        return False

    def _inspect_inline_rule1(lang: str, code: str, seg_cwd: Path, seg_vars: dict[str, str]) -> str | None:
        secrets, dels, sub_cmds = inspect_python_rule1(code) if lang == "Python" else inspect_node_rule1(code)
        for sub_c in sub_cmds:
            err = _check_global_cmd(sub_c, repo_root, cwd=seg_cwd, _depth=_depth + 1)
            if err:
                return err
        for del_t in dels:
            if _is_catastrophic_dir_target(del_t, seg_cwd, seg_vars):
                return f"Blocked: catastrophic recursive delete `{del_t}` in {lang} script requires explicit human confirmation."
            if _is_secret_path(del_t):
                return f"Blocked: deleting secret/key file `{del_t}` in {lang} script is forbidden."
        for sec_t in secrets:
            return f"Blocked: modifying secret/key file `{sec_t}` in {lang} script is forbidden."
        return None

    prev_pipe_text: str | None = None
    prev_find_roots: list[str] = []
    prev_find_secrets: list[str] = []
    prev_sep = ""
    removed_wts: set[Path] = set()
    cmd_sess_wt = _find_git_worktree_root(cwd) or _find_git_worktree_root(repo_root)
    cmd_reg_wts = _registered_linked_worktrees(_read_git_common_dir_fast(cmd_sess_wt) if cmd_sess_wt is not None else None)
    seg_iter = parsed_segments if parsed_segments is not None else iter_parsed_shell_segments(
        cmd, cwd=cwd or repo_root, repo_root=repo_root, folded_map=_folded_map
    )
    for info in seg_iter:
        sep_after = str(info.get("sep_after") or "")
        if prev_sep != "&&":
            removed_wts.clear()
        if info.get("empty"):
            prev_pipe_text, prev_find_roots, prev_find_secrets, prev_sep = None, [], [], sep_after
            continue
        seg_cwd = info["cwd"] if isinstance(info.get("cwd"), Path) else (cwd or repo_root)
        seg_vars: dict[str, str] = dict(info["env_vars"])  # type: ignore[arg-type]
        fmap: dict[str, str] = info["folded_map"]  # type: ignore[assignment]

        for sub_cmd in info["cmd_substs"]:  # type: ignore[attr-defined]
            err = _check_global_cmd(str(sub_cmd), repo_root, cwd=seg_cwd, _depth=_depth + 1, _folded_map=fmap)
            if err:
                return err

        if info.get("is_assign_only") or info.get("is_cd_op"):
            prev_pipe_text, prev_find_roots, prev_find_secrets, prev_sep = None, [], [], sep_after
            continue

        exp_tokens = list(info["tokens"])  # type: ignore[arg-type]
        prog = str(info["prog"])
        rest = list(info["rest"])  # type: ignore[arg-type]
        seg_hd_ids = list(info["hd_ids"])  # type: ignore[arg-type]
        hd_by_idx: dict[str, dict[str, str]] = info["hd_by_idx"]  # type: ignore[assignment]
        hs_texts = list(info["hs_texts"])  # type: ignore[arg-type]
        input_redirs = list(info["input_redirs"])  # type: ignore[arg-type]

        # Direct `find <catastrophic|secret> | xargs rm` check (`_strip_shell_wrappers` unwraps `xargs` to `rm`)
        if prev_sep == "|" and (prev_find_roots or prev_find_secrets) and prog in ("rm", "unlink"):
            for sn in prev_find_secrets:
                return f"Blocked: deleting secret/key target `{sn}` via `find | xargs rm` is forbidden."
            for fr in prev_find_roots:
                if _is_catastrophic_dir_target(fr, seg_cwd, seg_vars, removed_wts=removed_wts):
                    return f"Blocked: catastrophic `find {fr} | xargs rm` requires explicit human confirmation."

        in_file_texts = [_read_local_text_file(_expand_shell_vars(in_raw, seg_vars)[0], seg_cwd) for in_raw in input_redirs if in_raw]
        stdin_texts: list[str] = list(hs_texts) + in_file_texts
        if prev_sep == "|" and prev_pipe_text:
            stdin_texts.append(prev_pipe_text)
        if _inherited_stdin:
            stdin_texts.append(_inherited_stdin)
        for hd_id in seg_hd_ids:
            if hd_id in hd_by_idx:
                stdin_texts.append(hd_by_idx[hd_id]["body"])
        joined_stdin = "\n".join(t for t in stdin_texts if t) or None

        if joined_stdin:
            if prog in SHELL_PROGS:
                err = _check_global_cmd(joined_stdin, repo_root, cwd=seg_cwd, _depth=_depth + 1)
                if err:
                    return err
            elif prog.startswith("python"):
                err = _inspect_inline_rule1("Python", joined_stdin, seg_cwd, seg_vars)
                if err:
                    return err
            elif prog == "node":
                err = _inspect_inline_rule1("Node", joined_stdin, seg_cwd, seg_vars)
                if err:
                    return err

        if prog.startswith("python"):
            for idx_c, tok in enumerate(rest):
                if (tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:])) and idx_c + 1 < len(rest):
                    err = _inspect_inline_rule1("Python", _unfold_literals(rest[idx_c + 1], fmap), seg_cwd, seg_vars)
                    if err:
                        return err
                    break
        elif prog == "node":
            for idx_e, tok in enumerate(rest):
                if tok in ("-e", "--eval", "-p", "--print") and idx_e + 1 < len(rest):
                    err = _inspect_inline_rule1("Node", _unfold_literals(rest[idx_e + 1], fmap), seg_cwd, seg_vars)
                    if err:
                        return err
                    break

        for nested in _extract_nested_shell_scripts(exp_tokens, folded_map=fmap):
            err = _check_global_cmd(nested, repo_root, cwd=seg_cwd, _depth=_depth + 1, _inherited_stdin=joined_stdin, _folded_map=fmap)
            if err:
                return err

        if prog == "git" and sep_after == "&&" and not info.get("is_negated") and not str(info.get("seg") or "").lstrip(" \t({").startswith("!"):
            removed_wts.update(_extract_git_worktree_remove_paths(rest, seg_cwd, seg_vars, allowed_worktrees=cmd_reg_wts))

        if prog == "rm":
            is_rec_rm = any(
                t == "--recursive" or (t.startswith("-") and not t.startswith("--") and ("r" in t[1:] or "R" in t[1:]))
                for t in rest
            )
            if is_rec_rm:
                for raw_t in _non_flag_args(rest):
                    if _is_catastrophic_dir_target(raw_t, seg_cwd, seg_vars, removed_wts=removed_wts):
                        return f"Blocked: catastrophic recursive delete `{raw_t}` requires explicit human confirmation."
        if prog == "shred":
            for raw_t in _non_flag_args(rest):
                if _is_secret_path(raw_t) or _is_catastrophic_dir_target(raw_t, seg_cwd, seg_vars, removed_wts=removed_wts):
                    return f"Blocked: `shred` on protected target `{raw_t}` is forbidden."
        if prog == "find":
            has_find_del = "-delete" in rest or any(_find_exec_is_pure_rm_placeholder(cl) for cl in _find_extract_exec_clauses(rest))
            if has_find_del and not _find_targets_only_ephemeral(rest):
                for sec_n in _find_secret_names(rest):
                    return f"Blocked: `find` deleting secret/key target `{sec_n}` is forbidden."
                for fr in _find_roots_before_predicates(rest):
                    if _is_catastrophic_dir_target(fr, seg_cwd, seg_vars, removed_wts=removed_wts):
                        return f"Blocked: catastrophic `find {fr} -delete` requires explicit human confirmation."

        if prog == "dropdb" or (prog == "mysqladmin" and "drop" in _non_flag_args(rest)):
            return f"Blocked: `{prog}` permanently destroys a database; ask the user for explicit confirmation first."
        if prog in _SQL_CLIENT_PROGS and (prog != "clickhouse" or any(t in ("client", "local") for t in rest)):
            sql_rest = rest[next(idx_c for idx_c, tc in enumerate(rest) if tc in ("client", "local")) + 1 :] if prog == "clickhouse" else rest
            sql_parts: list[str] = []
            i_sq = 0
            while i_sq < len(sql_rest):
                tok = sql_rest[i_sq]
                if tok in _SQL_QUERY_VALUE_FLAGS and i_sq + 1 < len(sql_rest):
                    sql_parts.append(_unfold_literals(sql_rest[i_sq + 1], fmap))
                    i_sq += 2
                elif tok in ("-f", "--file") and i_sq + 1 < len(sql_rest):
                    sql_parts.append(_read_local_text_file(_unfold_small_literals(sql_rest[i_sq + 1], fmap), seg_cwd))
                    i_sq += 2
                elif tok.startswith("-f") and len(tok) > 2 and not tok.startswith("--"):
                    sql_parts.append(_read_local_text_file(_unfold_small_literals(tok[2:], fmap), seg_cwd))
                    i_sq += 1
                elif tok.startswith("--file=") and len(tok) > 7:
                    sql_parts.append(_read_local_text_file(_unfold_small_literals(tok.split("=", 1)[1], fmap), seg_cwd))
                    i_sq += 1
                elif tok in _SQL_NON_QUERY_VALUE_FLAGS and i_sq + 1 < len(sql_rest):
                    i_sq += 2
                elif tok.startswith("--") and "=" in tok and not any(ch.isspace() for ch in tok.partition("=")[0]):
                    opt_k, _, opt_v = tok.partition("=")
                    if opt_k in _SQL_QUERY_VALUE_FLAGS:
                        sql_parts.append(_unfold_literals(opt_v, fmap))
                    i_sq += 1
                elif tok.startswith(("-c", "-e", "-q")) and len(tok) > 2 and not tok.startswith("--"):
                    sql_parts.append(_unfold_literals(tok[2:], fmap))
                    i_sq += 1
                elif tok.startswith("-") and not any(ch.isspace() for ch in tok):
                    i_sq += 1
                else:
                    sql_parts.append(_unfold_literals(tok, fmap))
                    i_sq += 1
            if joined_stdin:
                sql_parts.append(joined_stdin)
            raw_sql = "\n".join(sql_parts)
            if prog == "sqlite3":
                for m_rd in re.finditer(r"(?m)(?:^|\s)\.read\s+(['\"]?)([^\s'\";]+)\1", raw_sql):
                    sql_parts.append(_read_local_text_file(m_rd.group(2), seg_cwd))
                raw_sql = "\n".join(sql_parts)
            is_bs_sql = prog in ("mysql", "mariadb", "clickhouse-client", "clickhouse-local", "clickhouse")
            stripped_sql = _strip_sql_literals_and_comments(raw_sql, backslash_escapes=is_bs_sql)
            is_mem_sqlite = prog in ("sqlite3", "duckdb") and ":memory:" in _non_flag_args(sql_rest)[:1] and not re.search(r"\bATTACH\b", stripped_sql, re.I)
            if not is_mem_sqlite and SQL_DESTRUCTIVE_RE.search(stripped_sql):
                return f"Blocked: destructive database statement in `{prog}` requires explicit human confirmation."

        if prog in ("docker", "docker-compose", "podman", "podman-compose"):
            dk_err = _check_docker_rule1(prog, rest)
            if dk_err:
                return dk_err

        git_err = _check_git_rule1(exp_tokens, seg_cwd, repo_root, _has_dirty)
        if git_err:
            return git_err

        prev_pipe_text, prev_find_roots, prev_find_secrets = None, [], []
        if sep_after == "|":
            if prog == "echo":
                prev_pipe_text = _unfold_literals(" ".join(a for a in rest if a not in ("-n", "-e", "-E")).replace("\\n", "\n"), fmap)
            elif prog == "printf" and rest:
                rend = _render_simple_printf(rest)
                prev_pipe_text = _unfold_literals(rend if rend is not None else " ".join(rest), fmap)
            elif prog == "cat":
                cat_files = _non_flag_args(rest)
                chunks = [t for t in stdin_texts if t] if not cat_files else [_read_local_text_file(fn, seg_cwd) for fn in cat_files if fn != "-"]
                prev_pipe_text = "\n".join(c for c in chunks if c) or None
            elif prog == "find" and not _find_targets_only_ephemeral(rest):
                prev_find_roots = _find_roots_before_predicates(rest)
                prev_find_secrets = _find_secret_names(rest)
        prev_sep = sep_after
    return None


def _check_global_guardrails(
    tool_name: str,
    tool_input: object,
    repo_root: Path,
    cwd: Path | None = None,
    *,
    precomputed_targets: list[tuple[str, str]] | None = None,
    parsed_segments_map: dict[tuple[str, str, str], list[dict[str, object]]] | None = None,
) -> str | None:
    for cmd, cmd_cwd in _extract_shell_commands_with_cwd(tool_name, tool_input, base_cwd=cwd):
        pre_segs = (
            parsed_segments_map.get((cmd, str(cmd_cwd or repo_root or ""), str(repo_root or "")))
            if parsed_segments_map is not None else None
        )
        err = _check_global_cmd(cmd, repo_root, cwd=cmd_cwd, parsed_segments=pre_segs)
        if err:
            return err
    targets_to_check = (
        precomputed_targets
        if precomputed_targets is not None
        else _extract_edit_targets(tool_name, tool_input, cwd=cwd, repo_root=repo_root)
    )
    for mode, target in targets_to_check:
        if mode == "delete" and Path(target).name.lower() in (".env.backup", ".env.bak"):
            continue
        if _is_secret_path(target):
            return f"Blocked: modifying secret/key file `{target}` directly is forbidden."
        if target != "<inline-script-write>":
            p = Path(_expand_tilde(target))
            if not p.is_absolute() and cwd is not None:
                p = cwd / p
            rp = _safe_resolve(p)
            if rp is not None and _is_secret_path(str(rp)):
                if not (mode == "delete" and rp.name.lower() in (".env.backup", ".env.bak")):
                    return f"Blocked: target `{target}` resolves to secret/key file `{rp.name}`, which is forbidden."
    return None


# ---- Active Harness Rules 2 & 3 (decomposed: state -> metadata -> Tier 0 -> Rule 3) --------

def _is_git_commit_call(name: str, args: object) -> bool:
    for cmd in _extract_shell_commands(name, args):
        marked, _ = _parse_heredocs(cmd)
        for raw_seg in _split_segments(marked):
            sub = _git_subcommand(_strip_env_and_sudo(_shlex_tokens(_strip_subshell_parens(raw_seg))))
            if sub and sub[0] == "commit":
                return True
    return False


def _is_git_stash_call(name: str, args: object) -> bool:
    for cmd in _extract_shell_commands(name, args):
        marked, _ = _parse_heredocs(cmd)
        for raw_seg in _split_segments(marked):
            sub = _git_subcommand(_strip_env_and_sudo(_shlex_tokens(_strip_subshell_parens(raw_seg))))
            if sub and sub[0] == "stash":
                return True
    return False


def _extract_git_head_revert_paths(
    name: str, args: object, cwd: Path | None = None, repo_root: Path | None = None
) -> tuple[bool, set[str]]:
    cmds = _extract_shell_commands_with_cwd(name, args, base_cwd=cwd)
    if not cmds:
        return False, set()
    reverted: set[str] = set()
    only_reverts = True
    ci = _is_case_insensitive_fs(repo_root) if repo_root is not None else False
    for cmd, cmd_cwd in cmds:
        marked, _ = _parse_heredocs(cmd)
        cur_cwd = cmd_cwd or cwd
        for raw_seg in _split_segments(marked):
            seg = _strip_subshell_parens(raw_seg)
            if not seg:
                continue
            tokens = _strip_env_and_sudo(_shlex_tokens(seg))
            if not tokens:
                continue
            if Path(tokens[0]).name == "cd":
                pos_cd = _non_flag_args(tokens[1:])
                if pos_cd and "$" not in pos_cd[0]:
                    p_d = Path(_expand_tilde(pos_cd[0]))
                    cur_cwd = p_d if p_d.is_absolute() else ((cur_cwd / p_d) if cur_cwd else p_d)
                continue
            rev_paths, g_cwd = _extract_git_head_revert_paths_from_tokens(tokens, cur_cwd)
            if rev_paths:
                seg_qv = _extract_quoted_bracket_vals(seg)
                eff_rcwd = g_cwd or cur_cwd or Path.cwd()
                for raw_p in rev_paths:
                    if not raw_p or "$" in raw_p:
                        continue
                    for bp in _expand_simple_braces(raw_p):
                        norm_p, norm_cwd = _normalize_git_pathspec(bp, eff_rcwd, repo_root)
                        eff_p_cwd = norm_cwd or eff_rcwd
                        if _has_glob_meta(norm_p) and not _is_literal_bracket_route(norm_p, quoted=(raw_p in seg_qv)):
                            matches = _expand_shell_glob(norm_p, eff_p_cwd)
                            if matches:
                                for mp in matches:
                                    r = _resolve_rel(mp, eff_p_cwd, repo_root, case_insensitive=ci) if repo_root else _norm_repo_rel(mp)
                                    if r and r != "<inline-script-write>":
                                        reverted.add(r)
                            continue
                        r = _resolve_rel(norm_p, eff_p_cwd, repo_root, case_insensitive=ci) if repo_root else _norm_repo_rel(norm_p)
                        if r and r != "<inline-script-write>":
                            reverted.add(r)
                continue
            if _extract_shell_write_targets(seg, cwd=cur_cwd, repo_root=repo_root):
                only_reverts = False
    return (only_reverts and bool(reverted)), reverted


def _find_change_dir_by_slug(repo_root: Path, slug: str) -> Path | None:
    for base in (repo_root / "openspec" / "changes", repo_root / "specs" / "changes", repo_root / "changes"):
        cand = base / slug
        if _safe_is_dir(cand):
            return cand
    return None


def _resolve_change_dir_from_rel(repo_root: Path, rel: str, ci: bool = False) -> tuple[Path | None, str]:
    m = _rx_match(CHANGE_DIR_PREFIX_RE, rel, ci)
    if m:
        return repo_root / m.group(1), m.group(1)
    m_any = _rx_search(CHANGE_ANY_ARTIFACT_RE, rel, ci)
    if m_any:
        return _find_change_dir_by_slug(repo_root, m_any.group(1)), m_any.group(1)
    return None, ""


def _is_denied_result(res: dict, is_agy: bool) -> bool:
    if is_agy:
        return res.get("decision") == "deny"
    hso = res.get("hookSpecificOutput")
    return isinstance(hso, dict) and hso.get("permissionDecision") == "deny"


def _append_turn_snap(
    repo_root: Path,
    srec: dict,
    sig: str,
    tool_call_id: str = "",
    *,
    wt_oids_override: dict[str, str] | None = None,
    extra: dict[str, object] | None = None,
) -> bool:
    """Append a real ground-truth `(HEAD, dirty_wt_oids)` snapshot, compacting interior duplicate frames past 256."""
    if _find_git_worktree_root(repo_root) is None:
        return False
    if "turn_start_head" not in srec or srec.get("stop_completed") is True:
        return False
    snaps = list(srec.get("turn_exec_snaps") or []) if isinstance(srec.get("turn_exec_snaps"), list) else []
    head = read_git_head_fast(repo_root)
    if wt_oids_override is not None:
        wt_oids = wt_oids_override
    else:
        d_now = _git_dirty_files(repo_root)
        if d_now is None:
            return False
        prev_hint = (
            snaps[-1].get("wt_oids")
            if snaps and isinstance(snaps[-1], dict) and isinstance(snaps[-1].get("wt_oids"), dict)
            else (
                srec.get("turn_start_wt_oids")
                if isinstance(srec.get("turn_start_wt_oids"), dict)
                else (srec.get("baseline_wt_oids") if isinstance(srec.get("baseline_wt_oids"), dict) else None)
            )
        )
        wt_oids = _git_working_tree_oids(repo_root, d_now, expected_oids=prev_hint)
    entry: dict[str, object] = {"sig": sig, "tid": tool_call_id, "head": head, "wt_oids": wt_oids}
    if extra:
        entry.update(extra)
    snaps.append(entry)
    while len(snaps) > 256:
        drop_idx = next(
            (
                k for k in range(len(snaps) - 2, 0, -1)
                if snaps[k].get("head") == snaps[k - 1].get("head") == snaps[k + 1].get("head")
                and snaps[k].get("wt_oids") == snaps[k - 1].get("wt_oids") == snaps[k + 1].get("wt_oids")
            ),
            None,
        )
        if drop_idx is not None:
            snaps.pop(drop_idx)
            srec["turn_exec_snaps_compacted"] = True
        else:
            snaps.pop(0)
            srec["turn_exec_snaps_trimmed"] = True
    srec["turn_exec_snaps"] = snaps
    return True


def _record_apply_edits_verif_snapshot(
    repo_root: Path,
    srec: dict,
    tool_name: str,
    tool_input: object,
    targets: list[tuple[str, str]],
    eff_cwd: Path,
    *,
    tool_call_id: str = "",
) -> bool:
    """Record a first-class post-edits snapshot for `mcp_*_apply_edits(..., verify=...)` by projecting simulated blob OIDs."""
    if _find_git_worktree_root(repo_root) is None:
        return False
    if "turn_start_head" not in srec or srec.get("stop_completed") is True:
        return False
    d_now = _git_dirty_files(repo_root)
    if d_now is None:
        return False
    snaps = srec.get("turn_exec_snaps") if isinstance(srec.get("turn_exec_snaps"), list) else []
    prev_hint = (
        snaps[-1].get("wt_oids")
        if snaps and isinstance(snaps[-1], dict) and isinstance(snaps[-1].get("wt_oids"), dict)
        else (srec.get("turn_start_wt_oids") if isinstance(srec.get("turn_start_wt_oids"), dict) else None)
    )
    proj_wt = dict(_git_working_tree_oids(repo_root, d_now, expected_oids=prev_hint))
    ci_m = _is_case_insensitive_fs(repo_root)
    sim_ok = True
    seen_rels: set[str] = set()
    for _, raw_t in targets:
        rel_t = _resolve_rel(raw_t, eff_cwd, repo_root, case_insensitive=ci_m)
        if not rel_t or rel_t in seen_rels:
            continue
        seen_rels.add(rel_t)
        abs_p = repo_root / rel_t
        try:
            if abs_p.is_file():
                with abs_p.open("r", encoding="utf-8", errors="surrogateescape", newline="") as fh:
                    cur_txt = fh.read()
            else:
                cur_txt = ""
        except OSError:
            sim_ok = False
            break
        ok_s, after_txt = _simulate_file_edit(tool_name, tool_input, cur_txt, rel_t, cwd=eff_cwd, repo_root=repo_root)
        if not ok_s:
            sim_ok = False
            break
        raw_b = after_txt.encode("utf-8", errors="surrogateescape")
        if len(raw_b) > MAX_CONTENT_HASH_BYTES:
            sim_ok = False
            break
        proj_wt[rel_t] = hashlib.sha1(f"blob {len(raw_b)}\x00".encode("ascii") + raw_b).hexdigest()
    if sim_ok:
        return _append_turn_snap(repo_root, srec, "__apply_edits_verif__", tool_call_id, wt_oids_override=proj_wt)
    return _append_turn_snap(repo_root, srec, "__apply_edits_verif__", tool_call_id, extra={"chained": True})


def _promote_prior_tier0_reservations(repo_root: Path, srec: dict, dirty: set[str] | None) -> bool:
    """Promote prior-turn Tier-0 reservations that genuinely mutated disk into `touched_source_files` and drop unchanged/reverted ones."""
    changed = False
    orig_shas = srec.get("tier0_orig_shas") if isinstance(srec.get("tier0_orig_shas"), dict) else {}
    confirmed = [
        r for r in (srec.get("touched_source_files") or [])
        if isinstance(r, str)
        and (dirty is None or r in dirty)
        and not (r in orig_shas and (_file_sha256(repo_root / r) or "__ABSENT__") == orig_shas[r])
    ]
    confirmed_set = set(confirmed)
    raw_resv = srec.get("cur_turn_tier0_reservations")
    if isinstance(raw_resv, list):
        for item in raw_resv:
            if not isinstance(item, dict):
                continue
            r_path = str(item.get("path") or "")
            r_pre = str(item.get("pre_sha") or "")
            if not r_path or (dirty is not None and r_path not in dirty):
                continue
            cur_sha = _file_sha256(repo_root / r_path) or "__ABSENT__"
            if (r_pre and cur_sha == r_pre) or (r_path in orig_shas and cur_sha == orig_shas[r_path]):
                continue
            confirmed_set.add(r_path)
    new_touched = sorted(confirmed_set)
    if srec.get("touched_source_files") != new_touched:
        srec["touched_source_files"] = new_touched
        changed = True
    if srec.get("cur_turn_tier0_reservations"):
        srec["cur_turn_tier0_reservations"] = []
        changed = True
    if srec.get("tier0_orig_shas"):
        srec["tier0_orig_shas"] = {}
        changed = True
    return changed


def _record_exec_pre_snapshot(
    repo_root: Path,
    srec: dict,
    cmds: list[str],
    *,
    tool_call_id: str = "",
) -> bool:
    """Record ground-truth `(HEAD, dirty_wt_oids)` right BEFORE an allowed non-readonly exec command runs (Invariant B)."""
    non_ro = [c for c in cmds if c and not _is_strictly_readonly_shell_cmd(c)]
    if not non_ro:
        return False
    sig = hashlib.sha256("\n".join(non_ro).encode("utf-8", errors="replace")).hexdigest()[:12]
    return _append_turn_snap(repo_root, srec, sig, tool_call_id)


def _add_receipt_items(gdir: Path, key: str, field: str, items: set[str]) -> None:
    """Atomically union `items` into `rec[field]` under `fcntl.flock`."""
    if not key or not items:
        return
    clean = {x for x in items if x}
    if not clean:
        return

    def _mut(rec: dict) -> bool:
        cur = set(rec.get(field, []))
        merged = sorted(cur | clean)
        if merged == rec.get(field):
            return False
        rec[field] = merged
        return True

    _update_receipt(gdir, key, _mut)


def _persist_proposal_taint(gdir: Path, sess_key: str, srec: dict, tainted_map: dict[str, list[str]]) -> None:
    if not sess_key:
        return
    prev = srec.get("tainted_proposal_decs") if isinstance(srec.get("tainted_proposal_decs"), dict) else {}
    if tainted_map != prev:
        srec["tainted_proposal_decs"] = tainted_map
        def _mut(rec: dict) -> bool:
            if rec.get("tainted_proposal_decs") == tainted_map:
                return False
            rec["tainted_proposal_decs"] = tainted_map
            return True
        _update_receipt(gdir, sess_key, _mut)


def _sync_session_receipt(
    gdir: Path, repo_root: Path, session_id: str, cur_turn_fp: str, *, turn_transcript_fp: str = ""
) -> tuple[str, dict]:
    """Initialize baseline snapshots once and absorb verified inter-turn human edits for `(repo_root, session_id)`."""
    if not session_id:
        return "", {}
    sess_key = f"sess:{repo_root}:{session_id}"
    has_git = _find_git_worktree_root(repo_root) is not None

    def _mutate(srec: dict) -> bool:
        s_changed = False
        init_wt_oids: dict[str, str] | None = None
        if "baseline_dirty" not in srec:
            d0 = _git_dirty_files(repo_root)
            if d0 is not None:
                srec["baseline_dirty"] = sorted(d0)
                init_wt_oids = _git_working_tree_oids(repo_root, d0)
                srec["baseline_wt_oids"] = init_wt_oids
                srec["baseline_index_oids"] = _git_index_oids(repo_root, d0)
                s_changed = True
            elif has_git:
                log_guard_warning("guard-check", "Warning: `git status` timed out during baseline snapshot; Stop git reconciliation may be incomplete.", mode="warn", hard=False)
        if "baseline_head" not in srec:
            h0 = _git_head_sha(repo_root)
            if h0:
                srec["baseline_head"] = h0
                s_changed = True
        if "baseline_refs" not in srec:
            r0 = _git_all_refs(repo_root)
            if r0:
                srec["baseline_refs"] = r0
                s_changed = True
        if "baseline_stash_oids" not in srec:
            st_oids = _git_stash_oids(repo_root)
            if st_oids:
                srec["baseline_stash_oids"] = st_oids
                s_changed = True
        if "baseline_ts" not in srec:
            srec["baseline_ts"] = int(time.time())
            s_changed = True
        was_stop_completed = bool(srec.get("stop_completed"))
        prev_fp = str(srec.get("last_turn_fp") or "")
        eff_wakeup_fp = turn_transcript_fp or cur_turn_fp
        last_stop_fp = str(srec.get("last_stop_turn_fp") or srec.get("turn_wakeup_ref_turn_fp") or "")
        same_turn_wakeup = bool(
            was_stop_completed
            and eff_wakeup_fp
            and last_stop_fp
            and eff_wakeup_fp == last_stop_fp
            and not (cur_turn_fp and prev_fp and cur_turn_fp != prev_fp and cur_turn_fp != last_stop_fp)
        )
        if not same_turn_wakeup and _absorb_inter_turn_human_edits(
            srec,
            repo_root,
            cur_turn_fp=cur_turn_fp,
            prev_turn_write_paths=set(srec.get("cur_turn_write_paths") or []),
            prev_turn_had_exec=bool(srec.get("cur_turn_had_exec") or srec.get("cur_turn_had_write_or_commit")),
            precomputed_wt_oids=init_wt_oids,
        ):
            s_changed = True
        if same_turn_wakeup:
            srec["stop_completed"] = False
            srec["cur_turn_had_exec"] = True
            srec["turn_exec_snaps"] = []
            srec["turn_exec_snaps_trimmed"] = False
            srec["turn_exec_snaps_compacted"] = False
            if cur_turn_fp:
                srec["last_turn_fp"] = cur_turn_fp
            wref_h = str(srec.get("turn_wakeup_ref_head") or srec.get("last_stop_head") or "")
            wref_wt = (
                srec.get("turn_wakeup_ref_wt_oids")
                if srec.get("turn_wakeup_ref_head")
                else srec.get("last_stop_dirty_hashes")
            )
            if wref_h:
                srec["turn_start_head"] = wref_h
                srec["turn_start_wt_oids"] = dict(wref_wt) if isinstance(wref_wt, dict) else {}
            s_changed = True
        is_new_turn = (was_stop_completed and not same_turn_wakeup) or (bool(cur_turn_fp) and cur_turn_fp != prev_fp)
        if is_new_turn:
            for k_w in ("turn_wakeup_ref_head", "turn_wakeup_ref_wt_oids", "turn_wakeup_ref_turn_fp", "turn_wakeup_ref_clean", "turn_wakeup_dirty_fp"):
                if k_w in srec:
                    srec.pop(k_w, None)
                    s_changed = True
            if _promote_prior_tier0_reservations(repo_root, srec, _git_dirty_files(repo_root) if has_git else None):
                s_changed = True
        if cur_turn_fp and cur_turn_fp != prev_fp:
            srec["cur_turn_write_paths"] = []
            srec["cur_turn_had_exec"] = False
            srec["cur_turn_had_write_or_commit"] = False
            s_changed = True
        if turn_transcript_fp and (is_new_turn or srec.get("turn_transcript_fp") != turn_transcript_fp):
            srec["turn_transcript_fp"] = turn_transcript_fp
            s_changed = True
        # Invariant A: turn-start disk snapshot of active proposals (open + checked [DEC-NN] IDs)
        turn_can_mutate_proposals = bool(srec.get("cur_turn_had_exec")) or any(
            str(p).endswith("/proposal.md") or str(p) == "proposal.md" for p in (srec.get("cur_turn_write_paths") or [])
        )
        cur_props_snap = _snapshot_active_proposals(repo_root)
        if is_new_turn or "turn_start_proposals" not in srec or "turn_start_checked_decs" not in srec or not turn_can_mutate_proposals:
            srec["turn_start_proposals"] = cur_props_snap
            srec["turn_start_checked_decs"] = _snapshot_active_checked_proposals(repo_root)
            srec["turn_added_decs"] = {}
            s_changed = True
        # Invariant B: turn-start Git snapshot & per-exec pre-snapshot timeline
        turn_had_any_mutation = bool(srec.get("cur_turn_had_exec")) or bool(srec.get("cur_turn_write_paths"))
        if is_new_turn:
            srec["turn_exec_snaps"] = []
            srec["turn_exec_snaps_trimmed"] = False
            srec["turn_exec_snaps_compacted"] = False
            if has_git:
                srec["turn_start_reflog_len"] = _git_head_reflog_count(repo_root)
            s_changed = True
        if is_new_turn or "turn_start_head" not in srec or not turn_had_any_mutation:
            h_turn = read_git_head_fast(repo_root)
            srec["turn_start_head"] = h_turn
            if has_git and "turn_start_reflog_len" not in srec:
                srec["turn_start_reflog_len"] = _git_head_reflog_count(repo_root)
            if init_wt_oids is not None:
                srec["turn_start_wt_oids"] = init_wt_oids
            elif has_git:
                d_turn = _git_dirty_files(repo_root)
                if d_turn is not None:
                    srec["turn_start_wt_oids"] = _git_working_tree_oids(
                        repo_root, d_turn, expected_oids=srec.get("baseline_wt_oids") if isinstance(srec.get("baseline_wt_oids"), dict) else None
                    )
            s_changed = True
        return s_changed

    return sess_key, _update_receipt(gdir, sess_key, _mutate)


def _sync_unmanaged_turn_git_snapshot(
    gdir: Path, repo_root: Path, session_id: str, cur_turn_fp: str, *, turn_transcript_fp: str = ""
) -> None:
    """Snapshot turn-start Git OIDs once per turn in unmanaged Git repos for Stop Invariant B."""
    if not session_id or _find_git_worktree_root(repo_root) is None:
        return
    sess_key = f"sess:{repo_root}:{session_id}"

    def _mutate(srec: dict) -> bool:
        was_stop = bool(srec.get("stop_completed"))
        prev_fp = str(srec.get("turn_verif_fp") or "")
        eff_wakeup_fp = turn_transcript_fp or cur_turn_fp
        last_stop_fp = str(srec.get("last_stop_turn_fp") or srec.get("turn_wakeup_ref_turn_fp") or "")
        same_turn_wakeup = bool(
            was_stop
            and eff_wakeup_fp
            and last_stop_fp
            and eff_wakeup_fp == last_stop_fp
            and not (cur_turn_fp and prev_fp and cur_turn_fp != prev_fp and cur_turn_fp != last_stop_fp)
        )
        if same_turn_wakeup:
            srec["stop_completed"] = False
            srec["cur_turn_had_exec"] = True
            srec["turn_exec_snaps"] = []
            srec["turn_exec_snaps_trimmed"] = False
            srec["turn_exec_snaps_compacted"] = False
            if cur_turn_fp:
                srec["turn_verif_fp"] = cur_turn_fp
            if turn_transcript_fp:
                srec["turn_transcript_fp"] = turn_transcript_fp
            wref_h = str(srec.get("turn_wakeup_ref_head") or srec.get("last_stop_head") or "")
            wref_wt = (
                srec.get("turn_wakeup_ref_wt_oids")
                if srec.get("turn_wakeup_ref_head")
                else srec.get("last_stop_dirty_hashes")
            )
            if wref_h:
                srec["turn_start_head"] = wref_h
                srec["turn_start_wt_oids"] = dict(wref_wt) if isinstance(wref_wt, dict) else {}
            return True
        is_new_turn = was_stop or (bool(cur_turn_fp) and cur_turn_fp != prev_fp) or ("turn_start_head" not in srec)
        if not is_new_turn:
            if turn_transcript_fp and srec.get("turn_transcript_fp") != turn_transcript_fp:
                srec["turn_transcript_fp"] = turn_transcript_fp
                return True
            return False
        for k_w in ("turn_wakeup_ref_head", "turn_wakeup_ref_wt_oids", "turn_wakeup_ref_turn_fp", "turn_wakeup_ref_clean", "turn_wakeup_dirty_fp"):
            srec.pop(k_w, None)
        srec["turn_verif_fp"] = cur_turn_fp
        if turn_transcript_fp:
            srec["turn_transcript_fp"] = turn_transcript_fp
        srec["stop_completed"] = False
        srec["cur_turn_write_paths"] = []
        srec["cur_turn_had_exec"] = False
        srec["turn_exec_snaps"] = []
        srec["turn_exec_snaps_trimmed"] = False
        srec["turn_exec_snaps_compacted"] = False
        if "baseline_refs" not in srec:
            r0 = _git_all_refs(repo_root)
            if r0:
                srec["baseline_refs"] = r0
        if "baseline_ts" not in srec:
            srec["baseline_ts"] = int(time.time())
        h_turn = read_git_head_fast(repo_root)
        srec["turn_start_head"] = h_turn
        srec["turn_start_reflog_len"] = _git_head_reflog_count(repo_root)
        d_turn = _git_dirty_files(repo_root)
        if d_turn is not None:
            srec["turn_start_wt_oids"] = _git_working_tree_oids(repo_root, d_turn)
        return True

    _update_receipt(gdir, sess_key, _mutate)


def _record_allowed_turn_action(
    gdir: Path,
    repo_root: Path,
    session_id: str,
    tool_name: str,
    tool_input: object,
    targets: list[tuple[str, str]],
    eff_cwd: Path,
    *,
    tool_call_id: str = "",
) -> None:
    """Persist pre-exec Git snapshots, write paths, exec flags, and capture outputs ONLY after tool execution is allowed."""
    if not session_id:
        return
    sess_key = f"sess:{repo_root}:{session_id}"
    is_exec_call = tool_name in EXEC_TOOLS or _is_mcp_run_checks(tool_name) or tool_name == "exec"
    exec_cmds = _extract_shell_commands(tool_name, tool_input) if is_exec_call else []
    is_structured_edit = tool_name in EDIT_TOOLS or _is_mcp_apply_edits(tool_name)
    parsed_ti = _parse_args(tool_input)
    tn_low = tool_name.lower()
    is_apply_edits_verif = bool(
        _is_mcp_apply_edits(tool_name)
        and isinstance(parsed_ti, dict)
        and not _is_truthy_flag(parsed_ti.get("dryRun"))
        and isinstance(parsed_ti.get("verify"), str)
        and parsed_ti.get("verify").strip()
    )
    is_browser_verif = bool(
        tn_low.startswith(RUN_TOOL_PREFIXES)
        or "claude_browser__" in tn_low
        or (_is_mcp_run_checks(tool_name) and not exec_cmds)
    )
    ci_m = _is_case_insensitive_fs(repo_root)
    cap_rels = _extract_capture_output_rels(tool_name, tool_input, eff_cwd, repo_root)

    def _mutate(srec: dict) -> bool:
        s_changed = False
        if exec_cmds:
            if _record_exec_pre_snapshot(repo_root, srec, exec_cmds, tool_call_id=tool_call_id):
                s_changed = True
        elif is_apply_edits_verif:
            if _record_apply_edits_verif_snapshot(
                repo_root, srec, tool_name, tool_input, targets, eff_cwd, tool_call_id=tool_call_id
            ):
                s_changed = True
        elif is_browser_verif:
            if _append_turn_snap(repo_root, srec, "__browser_verif__", tool_call_id):
                s_changed = True
        elif is_structured_edit and srec.get("turn_exec_snaps"):
            # Post-chained-exec structured edit (incl. subagent Edit after `codemod && pytest`)
            if _append_turn_snap(repo_root, srec, "__structured_edit__"):
                s_changed = True
        elif tool_name in SUBAGENT_TOOLS:
            # Pre-subagent snapshot + mutation lock so child-session edits cannot overwrite turn baseline or hide behind prior verifier provenance
            if _append_turn_snap(repo_root, srec, "__subagent__", tool_call_id):
                s_changed = True
            if not srec.get("cur_turn_had_exec"):
                srec["cur_turn_had_exec"] = True
                s_changed = True
        if "last_turn_head" not in srec or srec.get("stop_completed") is True:
            h_now = read_git_head_fast(repo_root)
            if h_now and srec.get("last_turn_head") != h_now:
                srec["last_turn_head"] = h_now
                s_changed = True
        if targets:
            turn_w = set(srec.get("cur_turn_write_paths") or [])
            arch_props = set(srec.get("guard_archived_proposals") or [])
            for t_mode, raw_t in targets:
                rel_t = _resolve_rel(raw_t, eff_cwd, repo_root, case_insensitive=ci_m)
                if rel_t:
                    turn_w.add(rel_t)
                    if t_mode == "archive":
                        ch_d_a, ck_a = _resolve_change_dir_from_rel(repo_root, rel_t, ci_m)
                        if ch_d_a and _safe_is_file(ch_d_a / "proposal.md"):
                            p_sha = _file_sha256(ch_d_a / "proposal.md")
                            if p_sha:
                                for tag_a in {x for x in (rel_t.rstrip("/"), ck_a, ch_d_a.name) if x}:
                                    arch_props.add(f"{tag_a}:{p_sha}")
                                mod_sc = _load_spec_check()
                                if mod_sc is not None and hasattr(mod_sc, "record_archive_receipt"):
                                    file_hashes_a: dict[str, str] = {}
                                    decl_a = _change_declared_files(ch_d_a)
                                    if decl_a:
                                        cand_rels: set[str] = set()
                                        for pat_a in decl_a:
                                            if not _has_glob_meta(pat_a):
                                                cand_rels.add(pat_a)
                                        cur_dirty_a = _git_dirty_files(repo_root)
                                        if cur_dirty_a:
                                            for df_a in cur_dirty_a:
                                                if _file_plan_matches(df_a, decl_a, case_insensitive=ci_m):
                                                    cand_rels.add(df_a)
                                        for cr_a in sorted(cand_rels)[:200]:
                                            p_cr = repo_root / cr_a
                                            file_hashes_a[cr_a] = (_file_sha256(p_cr) or "__DELETED__") if p_cr.exists() else "__DELETED__"
                                    try:
                                        mod_sc.record_archive_receipt(
                                            ch_d_a, p_sha, file_hashes_a, head_sha=read_git_head_fast(repo_root)
                                        )
                                    except Exception:
                                        pass
            if sorted(turn_w) != (srec.get("cur_turn_write_paths") or []):
                srec["cur_turn_write_paths"] = sorted(turn_w)
                s_changed = True
            if sorted(arch_props) != (srec.get("guard_archived_proposals") or []):
                srec["guard_archived_proposals"] = sorted(arch_props)
                s_changed = True
            if srec.get("stop_completed") is True:
                srec["stop_completed"] = False
                s_changed = True
            # Carbon P2-2: if an allowed structured edit restores tainted DEC items to `- [ ]`, clear them immediately
            tainted_cur = srec.get("tainted_proposal_decs")
            if is_structured_edit and isinstance(tainted_cur, dict) and tainted_cur:
                tainted_new = dict(tainted_cur)
                t_changed = False
                for _, raw_t in targets:
                    rel_t = _resolve_rel(raw_t, eff_cwd, repo_root, case_insensitive=ci_m)
                    if not rel_t or rel_t not in tainted_new or not isinstance(tainted_new[rel_t], list):
                        continue
                    cur_txt = _safe_read_text(repo_root / rel_t) if _safe_is_file(repo_root / rel_t) else ""
                    ok_sim, after_txt = _simulate_file_edit(tool_name, tool_input, cur_txt, rel_t, cwd=eff_cwd, repo_root=repo_root)
                    if not ok_sim:
                        continue
                    open_after = {d.strip("[]").upper() for d in _open_dec_ids(after_txt)}
                    chk_after = {d.strip("[]").upper() for d in _checked_dec_ids(after_txt)}
                    rem: list[str] = []
                    for item in tainted_new[rel_t]:
                        s_item = str(item)
                        key = s_item[8:] if s_item.startswith("missing:") else s_item
                        if key in open_after and key not in chk_after:
                            t_changed = True
                            continue
                        rem.append(s_item)
                    if rem:
                        tainted_new[rel_t] = rem
                    else:
                        del tainted_new[rel_t]
                if t_changed:
                    srec["tainted_proposal_decs"] = tainted_new
                    s_changed = True
        if exec_cmds:
            if any(not _is_strictly_readonly_shell_cmd(c) for c in exec_cmds):
                if not srec.get("cur_turn_had_exec"):
                    srec["cur_turn_had_exec"] = True
                    s_changed = True
        if cap_rels:
            merged_cap = sorted(set(srec.get("captured_output_files", [])) | set(cap_rels))
            if merged_cap != srec.get("captured_output_files"):
                srec["captured_output_files"] = merged_cap
                s_changed = True
        if _is_managed_repo_dir(repo_root) and isinstance(srec.get("turn_start_proposals"), dict):
            start_props = srec["turn_start_proposals"]
            added_decs = dict(srec.get("turn_added_decs") or {}) if isinstance(srec.get("turn_added_decs"), dict) else {}
            for p_rel, open_ids in _snapshot_active_proposals(repo_root).items():
                if not open_ids:
                    continue
                known = set(start_props.get(p_rel) or []) | set(added_decs.get(p_rel) or [])
                extra = [d for d in open_ids if d not in known]
                if extra:
                    added_decs[p_rel] = sorted(set(added_decs.get(p_rel) or []) | set(extra))
                    srec["turn_added_decs"] = added_decs
                    s_changed = True
        return s_changed

    _update_receipt(gdir, sess_key, _mutate)


def _collect_turn_change_state(
    entries: list[dict], cwd: Path, repo_root: Path, ci: bool, gdir: Path, turn_key: str, sess_key: str, *, exclude_call_id: str = ""
) -> tuple[set[str], set[str], set[str]]:
    """Return `(same_turn_created, same_turn_parked, same_turn_meta_written)` from receipts + current-turn transcript."""
    same_turn_created: set[str] = set(_read_receipt(gdir, turn_key).get("created_proposals", []))
    preexisting_slugs: set[str] = set(_read_receipt(gdir, turn_key).get("preexisting_proposals", []))
    preexisting_slugs.update(_read_receipt(gdir, sess_key).get("preexisting_proposals", []))
    same_turn_parked: set[str] = set(_read_receipt(gdir, turn_key).get("parked_changes", []))
    same_turn_meta_written: set[str] = set(_read_receipt(gdir, turn_key).get("meta_written", []))
    if not entries:
        return same_turn_created, same_turn_parked, same_turn_meta_written
    prior_changes: set[str] = set()
    for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=False, before_current_turn=True):
        for _, raw_p in _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root):
            r = _resolve_rel(raw_p, cwd, repo_root, case_insensitive=ci)
            if not r:
                continue
            _, ck = _resolve_change_dir_from_rel(repo_root, r, ci)
            m_any = _rx_search(CHANGE_ANY_ARTIFACT_RE, r, ci)
            if ck:
                prior_changes.add(ck)
            if m_any:
                prior_changes.add(m_any.group(1))
    for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=True, skip_failed=True, exclude_call_id=exclude_call_id):
        for mode, raw_p in _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root):
            r = _resolve_rel(raw_p, cwd, repo_root, case_insensitive=ci)
            if not r:
                continue
            m_any = _rx_search(CHANGE_ANY_ARTIFACT_RE, r, ci)
            if not m_any:
                continue
            slug = m_any.group(1)
            ch_dir, ck = _resolve_change_dir_from_rel(repo_root, r, ci)
            if _rx_search(CHANGE_META_RE, r, ci):
                if _sets_parked_phase(t_name, t_args):
                    same_turn_parked.update(x for x in (slug, ck) if x)
                if t_name in EXEC_TOOLS or _is_mcp_run_checks(t_name):
                    same_turn_meta_written.update(x for x in (slug, ck) if x)
            if _rx_search(CHANGE_NON_LOCKING_ARTIFACT_RE, r, ci):
                if ch_dir and _safe_is_file(ch_dir / "proposal.md") and slug not in same_turn_created and ck not in same_turn_created:
                    continue
            if _rx_search(CHANGE_PROPOSAL_RE, r, ci) and _adds_unchecked_dec(t_name, t_args):
                same_turn_created.update(x for x in (slug, ck) if x)
            elif mode == "create" or (t_name in EXEC_TOOLS and mode != "delete"):
                if not (slug in prior_changes or ck in prior_changes or slug in preexisting_slugs or ck in preexisting_slugs or _git_file_exists_in_head(repo_root, r)):
                    same_turn_created.update(x for x in (slug, ck) if x)
    return same_turn_created, same_turn_parked, same_turn_meta_written


def _check_change_metadata_and_ratchet(
    *,
    targets: list[tuple[str, str]],
    repo_root: Path,
    cwd: Path,
    ci: bool,
    tool_name: str,
    tool_input: object,
    gdir: Path,
    turn_key: str,
    sess_key: str,
    sess_base_head: str,
    same_turn_created: set[str],
    same_turn_parked: set[str],
    same_turn_meta_written: set[str],
    has_valid_emergency: object,
) -> str | None:
    """Validate and record current call's change-package metadata, archive immutability, DEC locks, and [DRAIN-ONLY] ratchet."""
    for mode, raw_target in targets:
        rel = _resolve_rel(raw_target, cwd, repo_root, case_insensitive=ci)
        if not rel or rel == "<inline-script-write>":
            continue
        if _rx_search(EMERGENCY_FILE_RE, rel, ci):
            for rk in (k for k in (turn_key, sess_key) if k):
                _add_receipt_items(gdir, rk, "created_emergencies", {rel})
            continue
        if mode != "archive" and _rx_search(ARCHIVE_ANY_PATH_RE, rel, ci):
            return (
                f"Blocked: `{rel}` is inside `changes/archive/`, which is immutable history; "
                "cannot create, edit, or delete archived change artifacts directly."
            )
        m_meta = _rx_search(CHANGE_META_RE, rel, ci)
        if m_meta:
            slug = m_meta.group(1)
            ch_dir, ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            existing_meta = _safe_read_text(repo_root / rel) if _safe_is_file(repo_root / rel) else ""
            if mode == "delete":
                before_meta = _parse_meta_text(existing_meta)
                if before_meta.get("legacy_unscoped") is not None or before_meta.get("max_deltas") is not None or before_meta.get("created") not in (None, ""):
                    return f"Blocked: cannot delete `{rel}` while it holds protected metadata (`legacy_unscoped`/`max_deltas`/`created`)."
            else:
                meta_err = _meta_tamper_violation(tool_name, tool_input, existing_meta, rel, cwd=cwd, repo_root=repo_root)
                if meta_err:
                    same_turn_meta_written.update(x for x in (slug, ck) if x)
                    _add_receipt_items(gdir, turn_key, "meta_written", {slug, ck})
                    return meta_err
            if _sets_parked_phase(tool_name, tool_input):
                if ch_dir and _proposal_unchecked_decisions(ch_dir / "proposal.md"):
                    _add_receipt_items(gdir, turn_key, "parked_changes", {slug, ck})
                    return f"Blocked: cannot self-park `changes/{slug}/` while `proposal.md` still has unchecked `[DEC-NN]` items."
                if ch_dir and _safe_is_dir(ch_dir) and _change_has_unchecked_tasks(ch_dir) and not has_valid_emergency():
                    _add_receipt_items(gdir, turn_key, "parked_changes", {slug, ck})
                    return (
                        f"Blocked: cannot self-park in-progress `changes/{slug}/` while tasks remain unfinished; "
                        "only a human may set `phase: parked`."
                    )

        m_delta = _rx_search(CHANGE_DELTA_SPEC_RE, rel, ci)
        m_delta_dir = _rx_search(CHANGE_DELTA_SPECS_DIR_RE, rel, ci) if not m_delta else None
        if (m_delta or m_delta_dir) and mode != "delete":
            slug = (m_delta or m_delta_dir).group(1)
            ch_dir, _ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            if ch_dir and not has_valid_emergency():
                cap_st = _change_capacity_status(ch_dir, baseline_ref=sess_base_head) if _safe_is_dir(ch_dir) else {}
                abs_delta = repo_root / rel
                if cap_st.get("ratchet_locked"):
                    if m_delta_dir or not _safe_is_file(abs_delta):
                        return (
                            f"Blocked ([DRAIN-ONLY] ratchet): `changes/{slug}/` exceeds scope/age limits; "
                            f"cannot create/copy `{rel}`. Split new capabilities into a separate `changes/<new-slug>/`."
                        )
                    blocked_r, detail_r = _ratchet_adds_requirement(
                        tool_name, tool_input, _safe_read_text(abs_delta), rel, cwd=cwd, repo_root=repo_root,
                        baseline_req_ids=set(cap_st.get("base_req_ids") or []) or None,
                    )
                    if blocked_r:
                        return (
                            f"Blocked ([DRAIN-ONLY] ratchet): `changes/{slug}/` exceeds scope/age limits; {detail_r}. "
                            "Only fixes to existing wording/scenarios, code completion, `tasks.md` updates, and `merge --write` are allowed."
                        )
                elif m_delta and not cap_st.get("legacy_unscoped") and not cap_st.get("hist_over"):
                    existing_delta = _safe_read_text(abs_delta) if _safe_is_file(abs_delta) else ""
                    ok_sim, after_txt = _simulate_file_edit(tool_name, tool_input, existing_delta, rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=True)
                    if ok_sim:
                        max_lim = int(cap_st.get("max_deltas_limit") or 24)
                        proj_total = int(cap_st.get("reqs") or 0) - _count_req_headers(existing_delta) + _count_req_headers(after_txt)
                        if proj_total > max_lim:
                            return f"Blocked (scope limit): writing `{rel}` would push `changes/{slug}/` to {proj_total} requirements (hard limit {max_lim}). Split into smaller focused changes."
                        cur_caps = int(cap_st.get("caps") or 0)
                        if not _safe_is_file(abs_delta) and (cur_caps + 1) > 4:
                            return f"Blocked (scope limit): creating `{rel}` would push `changes/{slug}/` to {cur_caps + 1} capabilities (hard limit 4). Split into focused capability changes."

        m_any = _rx_search(CHANGE_ANY_ARTIFACT_RE, rel, ci)
        if m_any and mode in ("delete", "archive"):
            slug = m_any.group(1)
            ch_dir, _ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            if ch_dir and _safe_is_dir(ch_dir) and _proposal_unchecked_decisions(ch_dir / "proposal.md"):
                return f"Blocked: cannot delete/archive `changes/{slug}/` while `proposal.md` has unchecked `[DEC-NN]` items."
        if mode == "archive":
            ch_dir, _ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            if ch_dir and _safe_is_dir(ch_dir):
                for md_f in sorted(ch_dir.glob("*.md")):
                    if re.search(r"\bESCALATE\b", _strip_markdown_fences(_safe_read_text(md_f))):
                        return f"Blocked: cannot archive `changes/{ch_dir.name}/` while `{md_f.name}` still contains `ESCALATE`."
            continue

        m_prop = _rx_search(CHANGE_PROPOSAL_RE, rel, ci)
        if m_prop:
            slug = m_prop.group(1)
            _ch_dir, ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            abs_prop = repo_root / rel
            existed_on_disk = _safe_is_file(abs_prop)
            existing_text = _safe_read_text(abs_prop) if existed_on_disk else ""
            creating_new = (mode != "delete" and not existed_on_disk) or (mode == "create" and tool_name == "apply_patch")
            if creating_new or _adds_unchecked_dec(tool_name, tool_input, existing_text, rel, cwd=cwd, repo_root=repo_root):
                same_turn_created.update(x for x in (slug, ck) if x)
                _add_receipt_items(gdir, turn_key, "created_proposals", {slug, ck})
            elif existed_on_disk:
                for rk in (k for k in (turn_key, sess_key) if k):
                    _add_receipt_items(gdir, rk, "preexisting_proposals", {slug, ck})
            if _checks_off_or_deletes_dec(tool_name, tool_input, existing_text, existed_on_disk=existed_on_disk, target_rel=rel, cwd=cwd, repo_root=repo_root):
                if not existed_on_disk or slug in same_turn_created or ck in same_turn_created:
                    return (
                        f"Blocked: cannot pre-check, check off, or remove `[DEC-NN]` in `{rel}` in the same turn it was created. "
                        "Halt and let the human review and reply in the next turn first."
                    )
        elif m_any and mode != "delete":
            slug = m_any.group(1)
            ch_dir, ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            proposal_already_exists = bool(ch_dir and _safe_is_file(ch_dir / "proposal.md") and slug not in same_turn_created and ck not in same_turn_created)
            if not _safe_exists(repo_root / rel) and not (proposal_already_exists and _rx_search(CHANGE_NON_LOCKING_ARTIFACT_RE, rel, ci)):
                same_turn_created.update(x for x in (slug, ck) if x)
                _add_receipt_items(gdir, turn_key, "created_proposals", {slug, ck})
    return None


def _run_tier0_gate(
    *,
    repo_root: Path,
    cwd: Path,
    ci: bool,
    entries: list[dict],
    targets: list[tuple[str, str]],
    prod_targets_tier0: list[str],
    captured_outs: set[str],
    gdir: Path,
    turn_key: str,
    sess_key: str,
    is_agy: bool,
    is_claude: bool,
    tool_call_id: str = "",
    approved_fileplan_slugs: list[str] | None = None,
    approved_declared_union: set[str] | None = None,
    undeclared_slugs: list[str] | None = None,
) -> dict:
    if not prod_targets_tier0:
        return _allow(is_agy)
    for rel in prod_targets_tier0:
        if _is_structural_boundary(rel):
            if approved_fileplan_slugs:
                slugs_str = ", ".join(f"`changes/{s}/`" for s in approved_fileplan_slugs)
                return _deny(
                    is_agy,
                    f"Blocked (Tier 0 boundary): `{rel}` is a structural/irreversible boundary file not listed "
                    f"in the File Plan of approved {slugs_str}. If in scope, add `- [Modify] {rel}` (or `[Create]`) "
                    "to its `design.md`/`tasks.md` and inform the user of the scope update.",
                    is_claude=is_claude,
                )
            return _deny(
                is_agy,
                f"Blocked (Tier 0 boundary): `{rel}` is a structural/irreversible boundary file "
                "(migrations/SQL/schema/Terraform/Dockerfile/CI). Create a `changes/<slug>/` package for human sign-off first.",
                is_claude=is_claude,
            )

    dirty = _git_dirty_files(repo_root)
    cur_head = read_git_head_fast(repo_root)
    completed_tids, failed_tids = _collect_turn_tool_result_ids(entries)
    turn_edits: set[str] = set()
    had_commit_or_stash = False
    if entries:
        for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=True, skip_failed=True, exclude_call_id=tool_call_id):
            if _is_git_commit_call(t_name, t_args) or _is_git_stash_call(t_name, t_args):
                had_commit_or_stash = True
                turn_edits = {f for f in turn_edits if dirty is not None and f in dirty}
                continue
            is_rev, rev_paths = _extract_git_head_revert_paths(t_name, t_args, cwd=cwd, repo_root=repo_root)
            if rev_paths:
                turn_edits = {
                    e for e in turn_edits
                    if not any(e == rv or rv == "." or e.startswith(rv.rstrip("/") + "/") for rv in rev_paths)
                }
            if is_rev:
                continue
            is_ed_tr = t_name in EDIT_TOOLS or _is_mcp_apply_edits(t_name)
            for _, raw_p in _filter_container_dir_updates(
                _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root), cwd, case_insensitive=ci
            ):
                r = _resolve_rel(raw_p, cwd, repo_root, case_insensitive=ci)
                if (
                    r
                    and r not in captured_outs
                    and _is_production_source(r, allow_companion_configs=True, repo_root=repo_root, allow_untracked_runtime_artifacts=not is_ed_tr)
                ):
                    turn_edits.add(r)

    t0_state: dict[str, object] = {"projected": set(turn_edits) | set(prod_targets_tier0), "allow_cap_del": False, "is_single_mv": False}
    cur_sha_cache: dict[str, str] = {}

    def _cur_sha(rel_p: str) -> str:
        if rel_p not in cur_sha_cache:
            cur_sha_cache[rel_p] = _file_sha256(repo_root / rel_p) or "__ABSENT__"
        return cur_sha_cache[rel_p]

    def _check_and_record_t0(srec_t0: dict) -> bool:
        changed = False
        t0_captured = set(srec_t0.get("captured_output_files", [])) | captured_outs
        if dirty is not None and "baseline_dirty" not in srec_t0:
            srec_t0["baseline_dirty"] = sorted(dirty - turn_edits)
            changed = True
        if targets and all(m == "delete" for m, _ in targets) and all(p in t0_captured for p in prod_targets_tier0):
            t0_state["allow_cap_del"] = True
            return changed
        orig_shas = dict(srec_t0.get("tier0_orig_shas") or {}) if isinstance(srec_t0.get("tier0_orig_shas"), dict) else {}
        confirmed_touched: set[str] = set()
        for r in srec_t0.get("touched_source_files", []):
            if (
                isinstance(r, str)
                and r not in t0_captured
                and (dirty is None or r in dirty)
                and _is_production_source(r, allow_companion_configs=True, repo_root=repo_root)
                and not (r in orig_shas and _cur_sha(r) == orig_shas[r])
            ):
                confirmed_touched.add(r)
        raw_resv = srec_t0.get("cur_turn_tier0_reservations")
        active_resv: list[dict[str, str]] = []
        active_resv_paths: set[str] = set()
        if isinstance(raw_resv, list):
            for item in raw_resv:
                if not isinstance(item, dict):
                    continue
                r_tid = str(item.get("tid") or "")
                r_path = str(item.get("path") or "")
                r_pre = str(item.get("pre_sha") or "")
                r_head = str(item.get("head") or "")
                if not r_path or r_path in t0_captured:
                    continue
                # 1. Failed / rejected call -> release immediately (works on pre-existing dirty files & non-Git repos)
                if r_tid and r_tid in failed_tids:
                    continue
                # 2. Committed since reservation (even without transcript) -> release when clean on disk
                if r_head and cur_head and r_head != cur_head and dirty is not None and r_path not in dirty:
                    continue
                # 3. Completed call (Claude / Codex / AGY TOOL_RESULT): promote ONLY if disk genuinely mutated
                if r_tid and r_tid in completed_tids:
                    if dirty is not None and r_path not in dirty:
                        continue
                    cur_s = _cur_sha(r_path)
                    if (r_pre and cur_s == r_pre) or (r_path in orig_shas and cur_s == orig_shas[r_path]):
                        continue
                    confirmed_touched.add(r_path)
                    continue
                # 4. ID-less PreToolUse payload: release if clean after any completed/failed/commit/stash, or promote if mutated
                if not r_tid:
                    if dirty is not None and r_path not in dirty and (bool(completed_tids) or bool(failed_tids) or had_commit_or_stash):
                        continue
                    cur_s = _cur_sha(r_path)
                    if bool(failed_tids) and r_pre and cur_s == r_pre:
                        continue
                    if r_pre and cur_s != r_pre and (dirty is None or r_path in dirty):
                        if not (r_path in orig_shas and cur_s == orig_shas[r_path]):
                            confirmed_touched.add(r_path)
                        continue
                active_resv.append({"tid": r_tid, "path": r_path, "pre_sha": r_pre, "head": r_head})
                active_resv_paths.add(r_path)
            if active_resv != raw_resv:
                srec_t0["cur_turn_tier0_reservations"] = active_resv
                changed = True
        # Drop transcript `turn_edits` entries whose file was restored via Edit/Write back to its pre-turn SHA
        eff_turn_edits = {
            r for r in turn_edits
            if r in active_resv_paths or not (r in orig_shas and _cur_sha(r) == orig_shas[r])
        }
        touched_now = eff_turn_edits | confirmed_touched | active_resv_paths
        projected_now = touched_now | set(prod_targets_tier0)
        is_single_mv = (
            len(targets) == 2 and targets[0][0] == "delete" and targets[1][0] == "update"
            and len(set(prod_targets_tier0)) == 2 and not (touched_now - set(prod_targets_tier0))
        )
        t0_state["projected"] = projected_now
        t0_state["is_single_mv"] = is_single_mv
        new_confirmed = sorted(confirmed_touched)
        if srec_t0.get("touched_source_files") != new_confirmed:
            srec_t0["touched_source_files"] = new_confirmed
            changed = True
        if len(projected_now) <= 1 or is_single_mv:
            seen_r = {(it["tid"], it["path"]) for it in active_resv}
            for p_t in prod_targets_tier0:
                pre_s = _cur_sha(p_t)
                if p_t not in orig_shas:
                    orig_shas[p_t] = pre_s
                if (tool_call_id, p_t) not in seen_r:
                    active_resv.append({"tid": tool_call_id, "path": p_t, "pre_sha": pre_s, "head": cur_head})
                    seen_r.add((tool_call_id, p_t))
            if srec_t0.get("cur_turn_tier0_reservations") != active_resv:
                srec_t0["cur_turn_tier0_reservations"] = active_resv
                changed = True
            if srec_t0.get("tier0_orig_shas") != orig_shas:
                srec_t0["tier0_orig_shas"] = orig_shas
                changed = True
        return changed

    t0_rk = sess_key or turn_key
    if t0_rk:
        _update_receipt(gdir, t0_rk, _check_and_record_t0)
    else:
        _check_and_record_t0({})

    if t0_state["allow_cap_del"]:
        return _allow(is_agy)

    projected = t0_state["projected"]
    is_single_mv_rename = bool(t0_state["is_single_mv"])
    if len(projected) > 1 and not is_single_mv_rename:
        files_list = ", ".join(sorted(projected))
        if approved_fileplan_slugs:
            slugs_str = ", ".join(f"`changes/{s}/`" for s in approved_fileplan_slugs)
            declared_u = approved_declared_union or set()
            unlisted = ", ".join(sorted({p for p in prod_targets_tier0 if not _file_plan_matches(p, declared_u, case_insensitive=ci)} or set(prod_targets_tier0)))
            return _deny(
                is_agy,
                f"Blocked (outside approved File Plan): {unlisted} is not listed in the File Plan of approved {slugs_str}. "
                "If in scope, add `- [Modify] <path>` to its `design.md` or `tasks.md` and inform the user of the scope update.",
                is_claude=is_claude,
            )
        if undeclared_slugs:
            slugs_str = ", ".join(f"`changes/{s}/`" for s in undeclared_slugs)
            return _deny(
                is_agy,
                f"Blocked (missing File Plan): active {slugs_str} declares no `## File Plan`, so edits are bounded to a single "
                f"non-structural production file ({len(projected)} files touched: {files_list}). "
                "Add a `## File Plan` section (`- [Modify] <path>` or a depth >= 2 narrow glob) to its `design.md` or `tasks.md`.",
                is_claude=is_claude,
            )
        return _deny(
            is_agy,
            f"Blocked (Tier 0 single-file boundary): no approved `changes/<slug>/` covers this edit, and this change touches "
            f"{len(projected)} production source files ({files_list}). Create a `changes/<slug>/` package with proposal.md and tasks.md "
            "(you may omit delta specs with `skip_specs: true` for pure refactors) and obtain human sign-off before multi-file edits.",
            is_claude=is_claude,
        )

    return _allow(is_agy)


def _evaluate_for_root(
    *,
    repo_root: Path,
    targets: list[tuple[str, str]],
    payload: dict,
    tool_name: str,
    tool_input: object,
    cwd: Path,
    transcript_path: object,
    session_id: str,
    turn_id: str,
    is_agy: bool,
    is_claude: bool,
    gdir: Path,
    tool_call_id: str = "",
) -> dict:
    ci = _is_case_insensitive_fs(repo_root)
    managed, _ = _active_changes(repo_root)
    touches_meta = any(
        (rel := _resolve_rel(raw_t, cwd, repo_root, case_insensitive=ci))
        and (
            rel == "<inline-script-write>"
            or _rx_search(CHANGE_ANY_ARTIFACT_RE, rel, ci)
            or _rx_search(EMERGENCY_FILE_RE, rel, ci)
            or _rx_search(LIVING_SPEC_PATH_RE, rel, ci)
            or _rx_match(LIVING_SPEC_DIR_RE, rel, ci)
        )
        for _, raw_t in targets
    )
    if not managed and not touches_meta:
        return _allow(is_agy)

    entries = _load_transcript(transcript_path)
    tp_path = Path(transcript_path) if isinstance(transcript_path, str) and transcript_path.strip() else None
    if session_id and not turn_id:
        fp = _latest_user_turn_fingerprint(
            entries, fallback=str(payload.get("lastUserInput") or "") if is_agy else "", raw_path=tp_path
        )
        if fp:
            turn_id = hashlib.sha256(fp.encode("utf-8")).hexdigest()[:12]
        elif entries or (tp_path is not None and _safe_is_file(tp_path) and tp_path.stat().st_size > 0):
            # Single turn/line >4MB pushed its user prompt out of the tail window -> keep the active turn fingerprint
            turn_id = str(_read_receipt(gdir, f"sess:{repo_root}:{session_id}").get("last_turn_fp") or "")
    turn_key = f"turn:{repo_root}:{session_id}:{turn_id}" if (session_id and turn_id) else ""
    sess_key, srec_init = _sync_session_receipt(gdir, repo_root, session_id, turn_id) if session_id else ("", {})
    sess_base_head = str(srec_init.get("baseline_head") or "") or "HEAD" if sess_key else "HEAD"

    same_turn_created, same_turn_parked, same_turn_meta_written = _collect_turn_change_state(
        entries, cwd, repo_root, ci, gdir, turn_key, sess_key, exclude_call_id=tool_call_id
    )
    _emergency_checked: list[bool] = []

    def _has_valid_emergency() -> bool:
        if _emergency_checked:
            return _emergency_checked[0]
        if not _safe_is_dir(repo_root / ".harness" / "emergency"):
            _emergency_checked.append(False)
            return False
        agent_emergencies: set[str] = set()
        for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=False, skip_failed=True):
            for _, raw_p in _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root):
                r = _resolve_rel(raw_p, cwd, repo_root, case_insensitive=ci)
                if r and _rx_search(EMERGENCY_FILE_RE, r, ci):
                    agent_emergencies.add(r)
        for rk in (k for k in (turn_key, sess_key) if k):
            agent_emergencies.update(_read_receipt(gdir, rk).get("created_emergencies", []))
        res = _emergency_active(repo_root, agent_emergencies)
        _emergency_checked.append(res)
        return res

    if sess_key and srec_init and not _has_valid_emergency():
        t_map_root: dict[str, list[str]] = {}
        prop_inv_err, disk_created_props = _check_same_turn_proposal_invariant(repo_root, srec_init, tainted_out=t_map_root)
        _persist_proposal_taint(gdir, sess_key, srec_init, t_map_root)
        if prop_inv_err:
            only_proposal_targets = bool(targets) and all(
                (r := _resolve_rel(rt, cwd, repo_root, case_insensitive=ci)) and _rx_search(CHANGE_PROPOSAL_RE, r, ci)
                for _, rt in targets
            )
            if not only_proposal_targets:
                return _deny(is_agy, prop_inv_err, is_claude=is_claude)
        if disk_created_props:
            same_turn_created.update(disk_created_props)

    meta_deny = _check_change_metadata_and_ratchet(
        targets=targets, repo_root=repo_root, cwd=cwd, ci=ci, tool_name=tool_name, tool_input=tool_input,
        gdir=gdir, turn_key=turn_key, sess_key=sess_key, sess_base_head=sess_base_head,
        same_turn_created=same_turn_created, same_turn_parked=same_turn_parked,
        same_turn_meta_written=same_turn_meta_written, has_valid_emergency=_has_valid_emergency,
    )
    if meta_deny:
        return _deny(is_agy, meta_deny, is_claude=is_claude)

    managed, active = _active_changes(repo_root, include_parked_slugs=same_turn_parked)
    targets = [(m, t) for m, t in targets if t != "<inline-script-write>"]
    if not targets:
        return _allow(is_agy)

    is_only_revert, cur_reverted = _extract_git_head_revert_paths(tool_name, tool_input, cwd=cwd, repo_root=repo_root)

    # H1: Block direct edits/deletes/copies to living specs while active changes exist (allow pure `git restore` back to HEAD!)
    if managed and active and not _has_valid_emergency():
        for mode, raw_target in targets:
            rel = _resolve_rel(raw_target, cwd, repo_root, case_insensitive=ci)
            if not rel:
                continue
            if is_only_revert and rel in cur_reverted and _git_file_exists_in_head(repo_root, rel):
                continue
            low_rel = rel.lower()
            is_index_md = low_rel in ("specs/index.md", "openspec/specs/index.md")
            is_living_dir = bool(
                not is_index_md and _rx_match(LIVING_SPEC_DIR_RE, rel, ci)
                and (mode == "delete" or tool_name in EXEC_TOOLS or _is_mcp_run_checks(tool_name))
            )
            if (mode == "delete" and rel == ".") or _rx_search(LIVING_SPEC_PATH_RE, rel, ci) or is_living_dir:
                slugs_str = ", ".join(f"`changes/{ch.name}/`" for ch in active)
                return _deny(
                    is_agy,
                    f"Blocked: cannot directly modify living spec `{rel}` while active change(s) ({slugs_str}) are in flight. "
                    "Update the delta under `changes/<slug>/specs/` and run `spec_check.py merge --write`.",
                    is_claude=is_claude,
                )

    captured_outs = set((_read_receipt(gdir, sess_key) if sess_key else {}).get("captured_output_files", []))
    is_structured_edit_ev = tool_name in EDIT_TOOLS or _is_mcp_apply_edits(tool_name)
    _fmt_exts_map: dict[str, tuple[str, ...]] = {
        "ruff": (".py", ".pyi", ".ipynb"),
        "black": (".py", ".pyi", ".ipynb"),
        "isort": (".py", ".pyi", ".ipynb"),
        "uv": (".py", ".pyi", ".ipynb"),
        "hatch": (".py", ".pyi", ".ipynb"),
        "gofmt": (".go",),
        "rubocop": (".rb", ".rake", ".gemspec"),
        "eslint": (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".vue", ".svelte"),
        "biome": (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts", ".json", ".jsonc", ".css"),
    }
    dir_update_rels = {
        r for m_d, rt_d in targets
        if m_d == "update"
        and (r := _resolve_rel(rt_d, cwd, repo_root, case_insensitive=ci))
        and _safe_is_dir(repo_root if r == "." else (repo_root / r))
    }
    dir_fmt_exts: dict[str, set[str] | None] = {}
    if dir_update_rels and (tool_name in EXEC_TOOLS or _is_mcp_run_checks(tool_name)):
        for cmd_s, cmd_c in _extract_shell_commands_with_cwd(tool_name, tool_input, base_cwd=cwd):
            seg_trace: list[dict[str, object]] = []
            _extract_shell_write_targets(cmd_s, cwd=cmd_c, repo_root=repo_root, segment_sink=seg_trace)
            for s_ent in seg_trace:
                s_writes = s_ent.get("writes")
                if not isinstance(s_writes, list) or not s_writes:
                    continue
                s_cwd = s_ent["cwd"] if isinstance(s_ent.get("cwd"), Path) else cmd_c
                u_toks = _unwrap_exec_runners([str(t) for t in (s_ent.get("tokens") or [])])
                py_m = _unwrap_python_module_tool(u_toks)
                if py_m != u_toks and py_m and py_m[0] in ("ruff", "black", "isort"):
                    u_toks = py_m
                u_prog = _normalize_tool_name(u_toks[0]) if u_toks else ""
                f_exts = _fmt_exts_map.get(u_prog)
                for wm, wt in s_writes:
                    if wm != "update":
                        continue
                    w_rel = _resolve_rel(str(wt), s_cwd or cwd, repo_root, case_insensitive=ci)
                    if w_rel not in dir_update_rels:
                        continue
                    if f_exts is None:
                        dir_fmt_exts[w_rel] = None
                    elif w_rel not in dir_fmt_exts:
                        dir_fmt_exts[w_rel] = set(f_exts)
                    elif dir_fmt_exts[w_rel] is not None:
                        dir_fmt_exts[w_rel].update(f_exts)
    def _ch_key(ch: Path) -> str:
        rr, cr = _safe_resolve(repo_root), _safe_resolve(ch)
        if rr is not None and cr is not None:
            try:
                return cr.relative_to(rr).as_posix()
            except ValueError:
                pass
        return ch.name

    validated_cache: dict[Path, list[str]] = {}
    declared_skip_hint: set[str] = set()
    locked_unapproved_hint: set[str] = set()
    if active and (dir_update_rels or any(m_d == "delete" for m_d, _ in targets)):
        for ch_h in active:
            if ch_h.name in same_turn_created or _ch_key(ch_h) in same_turn_created:
                locked_unapproved_hint.update(_change_declared_files(ch_h))
                continue
            if _is_legacy_stock_openspec(ch_h, repo_root):
                declared_skip_hint.update(_change_declared_files(ch_h))
            else:
                errs_h = _validate_active_change(ch_h, baseline_ref=sess_base_head)
                validated_cache[ch_h] = errs_h
                if not errs_h:
                    declared_skip_hint.update(_change_declared_files(ch_h))
                else:
                    locked_unapproved_hint.update(_change_declared_files(ch_h))
    prod_targets_tier0: list[str] = []
    prod_targets_strict: list[str] = []
    def _sample_dir_prod_files(
        dir_p: Path,
        *,
        allow_untracked_runtime_artifacts: bool,
        limit: int = 3,
        max_walk: int = 5000,
        allowed_exts: tuple[str, ...] | None = None,
        skip_declared: set[str] | None = None,
        locked_unapproved: set[str] | None = None,
    ) -> tuple[list[str], list[str]]:
        s_t0: list[str] = []
        s_st: list[str] = []
        decl_t0: list[str] = []
        decl_st: list[str] = []
        rr_s = _safe_resolve(repo_root) or repo_root
        dir_r = _safe_resolve(dir_p) or dir_p
        batch: list[str] = []
        walked = 0

        def _flush_batch() -> bool:
            if not batch:
                return False
            if len(batch) >= 4:
                _prime_git_ignored_cache(repo_root, batch)
            for rel_c in batch:
                if not _is_production_source(rel_c, allow_companion_configs=False, repo_root=repo_root, allow_untracked_runtime_artifacts=allow_untracked_runtime_artifacts):
                    continue
                is_t0 = _is_production_source(rel_c, allow_companion_configs=True, repo_root=None)
                if (
                    skip_declared
                    and _file_plan_matches(rel_c, skip_declared, case_insensitive=ci)
                    and not (locked_unapproved and _file_plan_matches(rel_c, locked_unapproved, case_insensitive=ci))
                ):
                    if not decl_st:
                        decl_st.append(rel_c)
                    if is_t0 and not decl_t0:
                        decl_t0.append(rel_c)
                    continue
                if len(s_st) < limit:
                    s_st.append(rel_c)
                if len(s_t0) < limit and is_t0:
                    s_t0.append(rel_c)
                if len(s_t0) >= limit and len(s_st) >= limit:
                    batch.clear()
                    return True
            batch.clear()
            return False

        try:
            for root_s, dirs, fnames in os.walk(dir_r):
                dirs[:] = sorted(d for d in dirs if d != ".git" and d not in EPHEMERAL_CLEANUP_DIRS)
                root_p = Path(root_s)
                for fn in sorted(fnames):
                    walked += 1
                    if allowed_exts is not None and not fn.lower().endswith(allowed_exts):
                        if walked >= max_walk:
                            _flush_batch()
                            return (s_t0 or decl_t0), (s_st or decl_st)
                        continue
                    try:
                        rel_f = _norm_repo_rel((root_p / fn).relative_to(rr_s).as_posix())
                    except ValueError:
                        continue
                    if not rel_f or rel_f in captured_outs:
                        continue
                    if _is_production_source(rel_f, allow_companion_configs=False, repo_root=None):
                        if allow_untracked_runtime_artifacts and _is_untracked_runtime_artifact(rel_f, repo_root):
                            if walked >= max_walk:
                                _flush_batch()
                                return (s_t0 or decl_t0), (s_st or decl_st)
                            continue
                        batch.append(rel_f)
                        if len(batch) >= 400 and _flush_batch():
                            return (s_t0 or decl_t0), (s_st or decl_st)
                    if walked >= max_walk:
                        _flush_batch()
                        return (s_t0 or decl_t0), (s_st or decl_st)
        except OSError:
            pass
        _flush_batch()
        return (s_t0 or decl_t0), (s_st or decl_st)

    for t_mode, raw_target in targets:
        rel = _resolve_rel(raw_target, cwd, repo_root, case_insensitive=ci)
        if not rel or (t_mode == "delete" and rel in captured_outs):
            continue
        p_t = repo_root if rel == "." else (repo_root / rel)
        if t_mode in ("delete", "update") and _safe_is_dir(p_t):
            has_child_t = t_mode == "delete" and any(
                (r_c := _resolve_rel(rt_c, cwd, repo_root, case_insensitive=ci))
                and r_c != rel
                and (rel == "." or r_c.startswith(rel.rstrip("/") + "/"))
                for m_c, rt_c in targets
                if m_c == t_mode
            )
            if not has_child_t:
                a_exts = tuple(sorted(dir_fmt_exts[rel])) if (t_mode == "update" and rel in dir_fmt_exts and dir_fmt_exts[rel] is not None) else None
                s_t0, s_st = _sample_dir_prod_files(
                    p_t,
                    allow_untracked_runtime_artifacts=not is_structured_edit_ev,
                    allowed_exts=a_exts,
                    skip_declared=declared_skip_hint or None,
                    locked_unapproved=locked_unapproved_hint or None,
                )
                prod_targets_tier0.extend(s_t0)
                prod_targets_strict.extend(s_st)
                continue
        if _is_production_source(rel, allow_companion_configs=True, repo_root=repo_root, allow_untracked_runtime_artifacts=not is_structured_edit_ev):
            prod_targets_tier0.append(rel)
        if _is_production_source(rel, allow_companion_configs=False, repo_root=repo_root, allow_untracked_runtime_artifacts=not is_structured_edit_ev):
            prod_targets_strict.append(rel)
    if not prod_targets_strict or not managed or _has_valid_emergency():
        return _allow(is_agy)

    # Allow resolving conflicted (unmerged) files during active git merge/rebase/cherry-pick/revert/squash
    if _git_in_progress_op(repo_root) in ("merge", "rebase", "cherry-pick", "revert", "squash"):
        unmerged = _git_unmerged_files(repo_root)
        if unmerged and prod_targets_tier0 and all(r in unmerged for r in prod_targets_tier0):
            return _allow(is_agy)

    # Allow pure reverts of dirty non-structural files or directories back to HEAD
    if is_only_revert and cur_reverted:
        cur_dirty = _git_dirty_files(repo_root)
        if cur_dirty is not None:
            expanded_rev: set[str] = set()
            has_dir_rev = False
            all_valid_rev = True
            for r in cur_reverted:
                if r in cur_dirty:
                    expanded_rev.add(r)
                    continue
                prefix_r = "" if r == "." else (r.rstrip("/") + "/")
                dir_dirty = {f for f in cur_dirty if r == "." or f.startswith(prefix_r)}
                p_rev = repo_root if r == "." else (repo_root / r)
                if dir_dirty or _safe_is_dir(p_rev):
                    has_dir_rev = True
                    expanded_rev.update(dir_dirty)
                elif _git_file_exists_in_head(repo_root, r):
                    continue
                else:
                    all_valid_rev = False
                    break
            if all_valid_rev and (expanded_rev or has_dir_rev) and not any(_is_structural_boundary(f) for f in (expanded_rev | cur_reverted)):
                def _is_rev_match(p_val: str) -> bool:
                    return p_val in expanded_rev or any(
                        p_val == rv or rv == "." or p_val.startswith(rv.rstrip("/") + "/") for rv in cur_reverted
                    )
                for rk in (k for k in (turn_key, sess_key) if k):
                    def _drop_reverted(rec: dict) -> bool:
                        ch_r = False
                        if "touched_source_files" in rec:
                            updated = sorted(x for x in set(rec["touched_source_files"]) if not _is_rev_match(x))
                            if updated != rec["touched_source_files"]:
                                rec["touched_source_files"] = updated
                                ch_r = True
                        if isinstance(rec.get("cur_turn_tier0_reservations"), list):
                            kept = [
                                it for it in rec["cur_turn_tier0_reservations"]
                                if not (isinstance(it, dict) and isinstance(it.get("path"), str) and _is_rev_match(it["path"]))
                            ]
                            if kept != rec["cur_turn_tier0_reservations"]:
                                rec["cur_turn_tier0_reservations"] = kept
                                ch_r = True
                        return ch_r
                    _update_receipt(gdir, rk, _drop_reverted)
                return _allow(is_agy)

    tier0_kwargs = dict(
        repo_root=repo_root, cwd=cwd, ci=ci, entries=entries, targets=targets, prod_targets_tier0=prod_targets_tier0,
        captured_outs=captured_outs, gdir=gdir, turn_key=turn_key, sess_key=sess_key, is_agy=is_agy, is_claude=is_claude,
        tool_call_id=tool_call_id,
    )
    if not active:
        return _run_tier0_gate(**tier0_kwargs)

    legacy_stock = [ch for ch in active if ch.name not in same_turn_created and _ch_key(ch) not in same_turn_created and _is_legacy_stock_openspec(ch, repo_root)]
    gated = [ch for ch in active if ch not in legacy_stock]
    if not gated:
        check_leg = set(prod_targets_tier0) or set(prod_targets_strict)
        for ch in legacy_stock:
            d_leg = _change_declared_files(ch)
            if (d_leg and all(_file_plan_matches(p, d_leg, case_insensitive=ci) for p in check_leg)) or (not d_leg and _change_has_unchecked_tasks(ch)):
                return _allow(is_agy)
        return _run_tier0_gate(**tier0_kwargs)

    prod_set = set(prod_targets_strict)
    blocking_errors: list[tuple[Path, str]] = []
    valid_declared: list[tuple[Path, set[str]]] = []
    grandfathered_undeclared: list[Path] = []
    valid_undeclared: list[Path] = []
    for ch in gated:
        ck = _ch_key(ch)
        if ch.name in same_turn_created or ck in same_turn_created:
            blocking_errors.append((ch, f"Blocked: `changes/{ch.name}/` was created or given new open decisions in this same turn. Halt and present the proposal/decisions for explicit human sign-off before editing product code."))
            continue
        errs = validated_cache[ch] if ch in validated_cache else _validate_active_change(ch, baseline_ref=sess_base_head)
        if errs:
            blocking_errors.append((ch, f"Blocked: active `changes/{ch.name}/` is not approved/valid ({errs[0]})."))
        else:
            declared = _change_declared_files(ch)
            if declared:
                valid_declared.append((ch, declared))
            elif _is_grandfathered_change(ch, repo_root, meta_written_by_agent=(ch.name in same_turn_meta_written or ck in same_turn_meta_written)) or bool(_change_capacity_status(ch, baseline_ref=sess_base_head).get("hist_over")):
                grandfathered_undeclared.append(ch)
            else:
                valid_undeclared.append(ch)

    for ch, msg in blocking_errors:
        declared = _change_declared_files(ch)
        if ch.name in same_turn_created or _ch_key(ch) in same_turn_created or (declared and any(_file_plan_matches(p, declared, case_insensitive=ci) for p in prod_set)):
            return _deny(is_agy, msg, is_claude=is_claude)

    check_set = set(prod_targets_tier0) or prod_set
    approved_union: set[str] = set().union(*(d for _, d in valid_declared), *(_change_declared_files(c) for c in legacy_stock)) if (valid_declared or legacy_stock) else set()
    if approved_union and all(_file_plan_matches(p, approved_union, case_insensitive=ci) for p in check_set):
        return _allow(is_agy)

    for rel in prod_targets_tier0:
        if _is_structural_boundary(rel):
            return _deny(
                is_agy,
                f"Blocked (structural boundary): `{rel}` must be explicitly declared (exact path, no wildcards) "
                f"in an approved change's File Plan (e.g. `- [Create] {rel}` or `- [Modify] {rel}` in `design.md`/`tasks.md`) before editing.",
                is_claude=is_claude,
            )

    active_declared = [(ch, d) for ch, d in valid_declared if _change_has_unchecked_tasks(ch)]
    if active_declared and prod_targets_tier0:
        slugs_str = ", ".join(f"`changes/{ch.name}/`" for ch, _ in active_declared)
        unlisted = ", ".join(sorted({p for p in prod_targets_tier0 if not any(_file_plan_matches(p, d, case_insensitive=ci) for _, d in active_declared)} or set(prod_targets_tier0)))
        return _deny(
            is_agy,
            f"Blocked (outside approved File Plan): {unlisted} is not listed in the File Plan of in-progress {slugs_str}. "
            "If in scope, add `- [Modify] <path>` (or a depth >= 2 narrow glob) to its `design.md` or `tasks.md` and inform the user of the scope update.",
            is_claude=is_claude,
        )

    for ch in grandfathered_undeclared + [c for c in legacy_stock if not _change_declared_files(c)]:
        if _change_has_unchecked_tasks(ch):
            if sess_key:
                should_warn: list[bool] = []
                def _mark_fp_warned(srec_fp: dict, _name: str = ch.name) -> bool:
                    warned = set(srec_fp.get("fp_warned", []))
                    if _name in warned:
                        return False
                    warned.add(_name)
                    srec_fp["fp_warned"] = sorted(warned)
                    should_warn.append(True)
                    return True
                _update_receipt(gdir, sess_key, _mark_fp_warned)
                if should_warn:
                    print(f"[guard_check notice] changes/{ch.name}/ has no ## File Plan (historical/drain-only; structural boundaries remain guarded)", file=sys.stderr)
            return _allow(is_agy)

    if blocking_errors:
        return _deny(is_agy, blocking_errors[0][1], is_claude=is_claude)

    return _run_tier0_gate(
        **tier0_kwargs,
        approved_fileplan_slugs=[ch.name for ch, _ in valid_declared] or None,
        approved_declared_union=set().union(*(d for _, d in valid_declared)) if valid_declared else set(),
        undeclared_slugs=[ch.name for ch in valid_undeclared if _change_has_unchecked_tasks(ch)] or None,
    )


# ---- SessionStart version-lag + HUD & entrypoint -------------------------------------------

def _check_version_lag(gdir: Path, session_id: str) -> str | None:
    vf_env = os.environ.get("TOOLKIT_VERSION_FILE", "").strip()
    vpath = Path(vf_env) if vf_env else Path(__file__).resolve().with_name("version.json")
    if not vpath.is_file():
        return None
    dedup_key = f"ver:{vpath}:{session_id or 'default'}"
    if _read_receipt(gdir, dedup_key).get("shown"):
        return None
    try:
        meta = json.loads(vpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(meta, dict):
        return None
    src_raw = str(meta.get("source_repo") or "").strip()
    src_dir = Path(src_raw) if src_raw else Path("")
    if not src_raw or not src_dir.is_dir():
        return None
    inst_sha, inst_digest = str(meta.get("head_sha") or "").strip(), str(meta.get("core_digest") or "").strip()
    cur_sha, cur_digest = read_git_head_fast(src_dir), compute_core_digest(src_dir)
    behind_sha = bool(inst_sha and cur_sha and inst_sha != cur_sha)
    behind_digest = bool(inst_digest and cur_digest and inst_digest != cur_digest)
    if not (behind_sha or behind_digest):
        return None
    _write_receipt(gdir, dedup_key, {"shown": True})
    dirty_note = " + local edits" if (behind_digest and not behind_sha) else (" + edits" if (behind_digest and behind_sha) else "")
    return (
        f"[ai-toolkit] Installed copy ({inst_sha[:7] or 'unknown'}) is behind source repo ({cur_sha[:7] or 'unknown'}{dirty_note}). "
        f"Run `{src_dir}/install.sh all --apply` (or `update.sh --no-external --yes`) to sync hooks & skills."
    )


def _extract_capture_output_rels(tool_name: str, tool_input: object, cwd: Path, repo_root: Path) -> list[str]:
    if tool_name not in EXEC_TOOLS and not _is_mcp_run_checks(tool_name):
        return []
    out_rels: list[str] = []
    ci = _is_case_insensitive_fs(repo_root)
    for cmd, cmd_cwd in _extract_shell_commands_with_cwd(tool_name, tool_input, base_cwd=cwd):
        if ">" not in cmd:
            continue
        marked, _ = _parse_heredocs(cmd)
        for seg, _, _, _ in _split_segments_with_scopes(marked):
            if ">" not in seg:
                continue
            r_matches = _extract_redir_matches(seg, regex=REDIRECT_RE)
            seg_no_redir = seg
            redirs = [t for _, t in r_matches if t]
            for m, _ in reversed(r_matches):
                seg_no_redir = seg_no_redir[: m.start()] + " " + seg_no_redir[m.end() :]
            tokens = _strip_env_and_sudo(_shlex_tokens(seg_no_redir))
            for tgt in redirs:
                if _is_output_capture_redirect(seg, tokens, tgt):
                    rel = _resolve_rel(tgt, cmd_cwd or cwd, repo_root, case_insensitive=ci)
                    if rel and rel != "<inline-script-write>":
                        out_rels.append(rel)
    return out_rels


def _check_commit_capacity_guard(tool_name: str, tool_input: object, repo_root: Path, baseline_head: str | None) -> str | None:
    if not _is_git_commit_call(tool_name, tool_input):
        return None
    managed, active = _active_changes(repo_root)
    if not managed or not active:
        return None
    for ch in active:
        cap_st = _change_capacity_status(ch, baseline_ref=baseline_head or "HEAD")
        if cap_st.get("ratchet_exceeded_reasons"):
            return f"Blocked: cannot commit `changes/{ch.name}/` with [DRAIN-ONLY] ratchet violation ({cap_st['ratchet_exceeded_reasons'][0]}). Revert additions or split into a new change."
        if not cap_st.get("legacy_unscoped") and not cap_st.get("hist_over"):
            if cap_st.get("over_reqs_hard"):
                return f"Blocked: cannot commit new `changes/{ch.name}/` with {cap_st.get('reqs')} requirements (hard limit {cap_st.get('max_deltas_limit')}). Split before committing."
            if cap_st.get("over_caps_hard"):
                return f"Blocked: cannot commit new `changes/{ch.name}/` with {cap_st.get('caps')} capabilities (hard limit 4). Split before committing."
    return None


def _session_start_hud(gdir: Path, session_id: str, cwd_raw: object) -> str | None:
    if not cwd_raw:
        return None
    if session_id and _read_receipt(gdir, f"hud:{session_id}").get("shown"):
        return None
    managed = _find_managed_root_for_path(Path(str(cwd_raw)))
    if managed is None:
        return None
    mod = _load_spec_check()
    if mod is None or not hasattr(mod, "repo_status"):
        return None
    try:
        st = mod.repo_status(managed, include_worktrees=False)
    except Exception:
        return None
    active_list = st.get("active_changes") if isinstance(st, dict) else None
    if not active_list:
        return None
    items: list[str] = []
    for ch in active_list[:3]:
        if not isinstance(ch, dict):
            continue
        seg = f"{ch.get('slug')} ({ch.get('tasks_done', 0)}/{ch.get('tasks_total', 0)} tasks"
        if ch.get("open_decisions"):
            seg += f", {ch['open_decisions']} open DEC"
        if ch.get("has_handoff") and ch.get("handoff_path"):
            seg += f", handoff: {ch['handoff_path']}"
        items.append(seg + ")")
    if not items:
        return None
    if session_id:
        _write_receipt(gdir, f"hud:{session_id}", {"shown": True})
    extra = f" (+{len(active_list) - 3} more)" if len(active_list) > 3 else ""
    return f"[ai-toolkit] Active change(s): {'; '.join(items)}{extra}"


def evaluate(payload: dict) -> dict:
    is_agy = _is_antigravity(payload)
    is_claude = _is_claude_code(payload)
    gdir = _receipt_dir()

    ev_name = str(payload.get("hookEventName") or payload.get("hook_event_name") or "")
    if ev_name == "SessionStart":
        sid = str(payload.get("conversationId") or payload.get("session_id") or "")
        cwd_ss = payload.get("cwd") or (payload.get("workspacePaths") or [None])[0]
        parts = [m for m in (_check_version_lag(gdir, sid), _session_start_hud(gdir, sid, cwd_ss)) if m]
        if not parts:
            return {}
        msg = "\n".join(parts)
        if is_agy:
            return {"injectSteps": [{"type": "systemMessage", "content": msg, "metadata": {"user_markdown": msg}}]}
        print(msg, file=sys.stderr)
        return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": msg}}

    if is_agy:
        tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        tool_name, tool_input = str(tc.get("name") or ""), tc.get("args")
        cwd_raw = payload.get("cwd") or (payload.get("workspacePaths") or [None])[0]
        transcript_path = _resolve_agy_transcript(payload)
        session_id, turn_id = str(payload.get("conversationId") or ""), ""
        tool_call_id = str(tc.get("id") or tc.get("call_id") or payload.get("tool_call_id") or "")
    else:
        tool_name, tool_input = str(payload.get("tool_name") or ""), payload.get("tool_input")
        cwd_raw, transcript_path = payload.get("cwd"), payload.get("transcript_path")
        session_id, turn_id = str(payload.get("session_id") or ""), str(payload.get("turn_id") or "")
        tool_call_id = str(payload.get("tool_use_id") or payload.get("call_id") or "")
        if (not isinstance(transcript_path, str) or not transcript_path.strip()) and session_id:
            transcript_path = _resolve_codex_transcript(session_id)

    cwd = Path(str(cwd_raw)) if cwd_raw else Path.cwd()
    eff_cwd = _tool_cwd(_parse_args(tool_input), cwd) or cwd
    cwd_repo_root = _find_repo_root(eff_cwd)
    payload_repo_root = _find_repo_root(cwd)
    early_segs: dict[tuple[str, str, str], list[dict[str, object]]] = {}
    early_targets = _extract_edit_targets(
        tool_name, tool_input, cwd=cwd, repo_root=cwd_repo_root, parsed_segments_out=early_segs
    )

    # Always evaluate Rule 1 global safety BEFORE git baseline snapshots so large working trees can never timeout Rule 1
    global_err = _check_global_guardrails(
        tool_name, tool_input, cwd_repo_root, cwd=cwd, precomputed_targets=early_targets, parsed_segments_map=early_segs
    )
    if global_err:
        return _deny(is_agy, global_err, hard=True, is_claude=is_claude)

    cwd_managed = _find_managed_root_for_path(eff_cwd)
    early_base_head: str | None = None
    tp_path_ev = Path(transcript_path) if isinstance(transcript_path, str) and transcript_path.strip() else None
    resolved_turn_fp = turn_id
    turn_transcript_fp = ""

    def _compute_transcript_fp() -> str:
        ev_entries = _load_transcript(transcript_path)
        raw_fp = _latest_user_turn_fingerprint(
            ev_entries,
            fallback=str(payload.get("lastUserInput") or "") if is_agy else "",
            raw_path=tp_path_ev,
        )
        return hashlib.sha256(raw_fp.encode("utf-8")).hexdigest()[:12] if raw_fp else ""

    is_exec_ev = tool_name in EXEC_TOOLS or _is_mcp_run_checks(tool_name) or tool_name == "exec"
    tn_low_ev = tool_name.lower()
    parsed_ev = _parse_args(tool_input)
    is_non_exec_verif_ev = bool(
        tn_low_ev.startswith(RUN_TOOL_PREFIXES)
        or "claude_browser__" in tn_low_ev
        or (_is_mcp_apply_edits(tool_name) and isinstance(parsed_ev, dict) and isinstance(parsed_ev.get("verify"), str) and parsed_ev.get("verify").strip())
    )
    is_mutating_or_exec_ev = bool(early_targets) or is_non_exec_verif_ev or tool_name in SUBAGENT_TOOLS or (
        is_exec_ev and any(not _is_strictly_readonly_shell_cmd(c) for c in _extract_shell_commands(tool_name, tool_input))
    )

    if cwd_managed is not None and session_id:
        if tp_path_ev is not None or is_agy:
            turn_transcript_fp = _compute_transcript_fp()
        if not resolved_turn_fp:
            if turn_transcript_fp:
                resolved_turn_fp = turn_transcript_fp
            elif tp_path_ev is not None and _safe_is_file(tp_path_ev) and tp_path_ev.stat().st_size > 0:
                resolved_turn_fp = str(_read_receipt(gdir, f"sess:{cwd_managed}:{session_id}").get("last_turn_fp") or "")
        early_sess_key, early_srec = _sync_session_receipt(
            gdir, cwd_managed, session_id, resolved_turn_fp, turn_transcript_fp=turn_transcript_fp
        )
        early_base_head = str(early_srec.get("baseline_head") or "") or None
        t_map_early: dict[str, list[str]] = {}
        prop_inv_err_early, _ = _check_same_turn_proposal_invariant(cwd_managed, early_srec, tainted_out=t_map_early)
        _persist_proposal_taint(gdir, early_sess_key, early_srec, t_map_early)
        if prop_inv_err_early and not _emergency_active(cwd_managed, set(early_srec.get("created_emergencies") or [])):
            ci_ev = _is_case_insensitive_fs(cwd_managed)
            is_ro_exec = (tool_name in EXEC_TOOLS or _is_mcp_run_checks(tool_name)) and all(
                _is_strictly_readonly_shell_cmd(c) for c in _extract_shell_commands(tool_name, tool_input)
            )
            is_readonly_tool = (not early_targets and tool_name not in EXEC_TOOLS and not _is_mcp_run_checks(tool_name)) or is_ro_exec
            only_prop_restore = bool(early_targets) and all(
                (r := _resolve_rel(rt, eff_cwd, cwd_managed, case_insensitive=ci_ev)) and _rx_search(CHANGE_PROPOSAL_RE, r, ci_ev)
                for _, rt in early_targets
            )
            if not is_readonly_tool and not only_prop_restore:
                return _deny(is_agy, prop_inv_err_early, is_claude=is_claude)
    elif cwd_managed is None and session_id and cwd_repo_root is not None:
        if is_mutating_or_exec_ev:
            if tp_path_ev is not None or is_agy:
                turn_transcript_fp = _compute_transcript_fp()
            if not resolved_turn_fp:
                resolved_turn_fp = turn_transcript_fp
            _sync_unmanaged_turn_git_snapshot(
                gdir, cwd_repo_root, session_id, resolved_turn_fp, turn_transcript_fp=turn_transcript_fp
            )

    # Monorepo root parity: when tool explicitly passes `cwd`/`workdir` into a sub-package, also sync `payload["cwd"]`'s root
    if (
        session_id
        and payload_repo_root is not None
        and payload_repo_root != cwd_managed
        and payload_repo_root != cwd_repo_root
        and is_mutating_or_exec_ev
    ):
        if not turn_transcript_fp and (tp_path_ev is not None or is_agy):
            turn_transcript_fp = _compute_transcript_fp()
        if not resolved_turn_fp:
            resolved_turn_fp = turn_transcript_fp
        if _is_managed_repo_dir(payload_repo_root):
            _sync_session_receipt(
                gdir, payload_repo_root, session_id, resolved_turn_fp, turn_transcript_fp=turn_transcript_fp
            )
        elif _find_git_worktree_root(payload_repo_root) is not None:
            _sync_unmanaged_turn_git_snapshot(
                gdir, payload_repo_root, session_id, resolved_turn_fp, turn_transcript_fp=turn_transcript_fp
            )

    def _allow_with_notice(extra_roots: list[Path] | None = None) -> dict:
        if session_id:
            rec_roots: list[Path] = []
            if cwd_managed is not None:
                rec_roots.append(cwd_managed)
            for rr in (extra_roots or []):
                if rr not in rec_roots and _is_managed_repo_dir(rr):
                    rec_roots.append(rr)
            tn_low_a = tool_name.lower()
            is_trackable_call = bool(
                early_targets
                or tool_name in EXEC_TOOLS
                or tool_name in SUBAGENT_TOOLS
                or _is_mcp_run_checks(tool_name)
                or _is_mcp_apply_edits(tool_name)
                or tool_name == "exec"
                or tn_low_a.startswith(RUN_TOOL_PREFIXES)
                or "claude_browser__" in tn_low_a
            )
            if is_trackable_call:
                for cand_rr in (cwd_repo_root, payload_repo_root):
                    if cand_rr is not None and cand_rr not in rec_roots:
                        rec_roots.append(cand_rr)
            for rr in rec_roots:
                _record_allowed_turn_action(
                    gdir, rr, session_id, tool_name, tool_input, early_targets, eff_cwd,
                    tool_call_id=tool_call_id,
                )
        if not is_agy:
            lag_msg = _check_version_lag(gdir, session_id)
            if lag_msg:
                print(lag_msg, file=sys.stderr)
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": lag_msg}}
        return _allow(is_agy)

    if cwd_managed is not None:
        commit_cap_err = _check_commit_capacity_guard(tool_name, tool_input, cwd_managed, early_base_head)
        if commit_cap_err:
            res_cap = _deny(is_agy, commit_cap_err, is_claude=is_claude)
            if not _is_denied_result(res_cap, is_agy):
                _record_allowed_turn_action(gdir, cwd_managed, session_id, tool_name, tool_input, early_targets, eff_cwd)
            return res_cap

    targets = early_targets
    if not targets:
        return _allow_with_notice()

    def _is_external_scratch_root_delete(t_root: Path, g_targets: list[tuple[str, str]]) -> bool:
        rt = _safe_resolve(t_root)
        if rt is None:
            return False
        if not (SCRATCH_TARGET_RE.match(str(t_root)) or SCRATCH_TARGET_RE.match(str(rt)) or str(rt).startswith("/private/var/folders/")):
            return False
        t_gdir = _git_common_dir_path(rt)
        for ar in (cwd_managed, cwd_repo_root, payload_repo_root):
            if ar is None:
                continue
            ra = _safe_resolve(ar)
            if ra is None:
                continue
            if rt == ra:
                return False
            try:
                rt.relative_to(ra)
                return False
            except ValueError:
                pass
            try:
                ra.relative_to(rt)
                return False
            except ValueError:
                pass
            if t_gdir is not None and t_gdir == _git_common_dir_path(ra):
                return False
        for m_d, raw_d in g_targets:
            if m_d != "delete" or raw_d == "<inline-script-write>":
                continue
            pd = Path(_expand_tilde(raw_d))
            if not pd.is_absolute():
                pd = eff_cwd / pd
            if _safe_resolve(pd) == rt:
                return True
        return False

    def _discover_nested_managed_roots(dir_p: Path, max_depth: int = 3, max_roots: int = 16) -> list[Path]:
        found: list[Path] = []
        base_r = _safe_resolve(dir_p)
        if base_r is None or not _safe_is_dir(base_r):
            return found
        base_depth = len(base_r.parts)
        try:
            for root_s, dirs, _fnames in os.walk(base_r):
                cur_p = Path(root_s)
                if cur_p != base_r and _is_managed_repo_dir(cur_p):
                    found.append(cur_p)
                    dirs[:] = []
                    if len(found) >= max_roots:
                        break
                    continue
                if len(cur_p.parts) - base_depth >= max_depth:
                    dirs[:] = []
                    continue
                dirs[:] = sorted(d for d in dirs if d != ".git" and d not in EPHEMERAL_CLEANUP_DIRS)
        except OSError:
            pass
        return found

    ev_sess_wt = _find_git_worktree_root(cwd) or _find_git_worktree_root(cwd_repo_root)
    ev_reg_wts = _registered_linked_worktrees(_read_git_common_dir_fast(ev_sess_wt) if ev_sess_wt is not None else None)
    removed_wts_ev: set[Path] = set()
    unguarded_del_paths: set[Path] = set()
    for seg_list in early_segs.values():
        cur_rem: set[Path] = set()
        p_sep = ""
        for s_info in seg_list:
            sep_a = str(s_info.get("sep_after") or "")
            if p_sep != "&&":
                cur_rem.clear()
            if s_info.get("empty"):
                p_sep = sep_a
                continue
            s_prog = str(s_info.get("prog") or "")
            s_cwd = s_info["cwd"] if isinstance(s_info.get("cwd"), Path) else eff_cwd
            s_vars: dict[str, str] = dict(s_info["env_vars"])  # type: ignore[arg-type]
            if s_prog == "git" and sep_a == "&&" and not s_info.get("is_negated") and not str(s_info.get("seg") or "").lstrip(" \t({").startswith("!"):
                cur_rem.update(
                    _extract_git_worktree_remove_paths(list(s_info["rest"]), s_cwd, s_vars, allowed_worktrees=ev_reg_wts)  # type: ignore[arg-type]
                )
            elif s_prog in ("rm", "rmdir", "shred", "unlink", "find"):
                if cur_rem:
                    removed_wts_ev.update(cur_rem)
                else:
                    del_args = (
                        _find_roots_before_predicates(list(s_info["rest"]))  # type: ignore[arg-type]
                        if s_prog == "find"
                        else _non_flag_args(list(s_info["rest"]))  # type: ignore[arg-type]
                    )
                    for raw_dt in del_args:
                        dp = Path(_expand_tilde(raw_dt))
                        if not dp.is_absolute():
                            dp = s_cwd / dp
                        unguarded_del_paths.add(_safe_resolve(dp) or dp)
            p_sep = sep_a
    if unguarded_del_paths and removed_wts_ev:
        removed_wts_ev = {
            w for w in removed_wts_ev
            if not any(_path_within_any(u, {w}) or _path_within_any(w, {u}) for u in unguarded_del_paths)
        }

    root_groups: dict[Path, list[tuple[str, str]]] = {}
    fallback_root = cwd_managed if cwd_managed is not None else cwd_repo_root
    for mode, raw_t in targets:
        target_root: Path | None = None
        if raw_t != "<inline-script-write>":
            p = Path(_expand_tilde(raw_t))
            if not p.is_absolute():
                p = eff_cwd / p
            if mode == "delete" and _path_within_any(p, removed_wts_ev):
                continue
            target_root = _find_managed_root_for_path(p)
            if target_root is None and mode == "delete" and _safe_is_dir(p):
                if not _is_external_scratch_root_delete(p, [(mode, raw_t)]):
                    nested_roots = [nr for nr in _discover_nested_managed_roots(p) if not _path_within_any(nr, removed_wts_ev)]
                    if nested_roots:
                        for nr in nested_roots:
                            root_groups.setdefault(nr, []).append((mode, str(nr)))
                        continue
                    if removed_wts_ev and _discover_nested_managed_roots(p):
                        continue
        root_groups.setdefault(target_root if target_root is not None else fallback_root, []).append((mode, raw_t))

    kept_roots: list[Path] = []
    for target_root, group_targets in root_groups.items():
        if _is_external_scratch_root_delete(target_root, group_targets):
            continue
        kept_roots.append(target_root)
        res = _evaluate_for_root(
            repo_root=target_root, targets=group_targets, payload=payload, tool_name=tool_name, tool_input=tool_input,
            cwd=eff_cwd, transcript_path=transcript_path, session_id=session_id, turn_id=resolved_turn_fp or turn_id,
            is_agy=is_agy, is_claude=is_claude, gdir=gdir, tool_call_id=tool_call_id,
        )
        if res != _allow(is_agy):
            if not _is_denied_result(res, is_agy) and session_id and _is_managed_repo_dir(target_root):
                _record_allowed_turn_action(gdir, target_root, session_id, tool_name, tool_input, group_targets, eff_cwd)
            return res
    return _allow_with_notice(kept_roots)


def main() -> int:
    is_agy = False
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        is_agy = _is_antigravity(payload)
        print(json.dumps(evaluate(payload)))
    except Exception:
        if is_agy:
            print(json.dumps({"decision": "allow"}))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
