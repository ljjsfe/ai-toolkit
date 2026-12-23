#!/usr/bin/env python3
"""PreToolUse physical guard hook for Claude Code, Codex, and Antigravity (agy).

Split-mode architecture:
  - Rule 1 (ALWAYS enforced): blocks `git add -A/--all`, `git commit -a/--all`,
    force-push to `main`/`master` (including `HEAD` on main/master and `+refspec`),
    and direct writes/deletes to `.env*` (except safe templates) or private keys.
  - Rules 2 & 3 (Active Harness Tier 0 / Tier 1 in spec-managed repos):
    Controlled by `TOOLKIT_GUARD_MODE` (default: `enforce`; set `TOOLKIT_GUARD_MODE=warn`
    for observation-only warnings logged to stderr and `TOOLKIT_GUARD_LOG`).
      * Tier 0 counting uses `git status --porcelain` minus session baseline dirty files
        (plus current-turn uncommitted edits), avoiding full-transcript replay and
        handling Codex Code Mode (`exec`), partial commits, and `/tmp` scripts cleanly.
      * Tier 1 enforces deterministic same-turn proposal/change creation locks,
        `spec_check.py validate --require-signoff`, and File Plan scope without
        brittle natural-language sentiment regexes.

Fails open on malformed stdin or unexpected errors.
"""
from __future__ import annotations

from datetime import datetime, timezone
import ast
import hashlib
import json
import os
import posixpath
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

_HOOK_DIR = Path(__file__).resolve().parent
for _mod_dir in (str(_HOOK_DIR), str(_HOOK_DIR.parent)):
    if _mod_dir not in sys.path:
        sys.path.insert(0, _mod_dir)
import _harness_common as _hc  # noqa: E402
from _harness_common import (  # noqa: E402
    BACKUP_SUFFIXES,
    CAPTURE_ONLY_PROGS,
    CAPTURE_SUFFIXES,
    CAPTURE_TXT_BASENAME_RE,
    CHECKED_DEC_RE,
    COMPANION_CONFIG_BASENAMES,
    CONFIG_TXT_BASENAMES,
    CONTENT_WRITERS_RE,
    DOC_SUFFIXES,
    EDIT_TOOLS,
    EMERGENCY_MAX_TTL_SECONDS,
    EPHEMERAL_ARTIFACT_BASENAME_RE,
    EPHEMERAL_CLEANUP_DIRS,
    EPHEMERAL_GLOB_SUFFIXES,
    EXEC_TOOLS,
    FAILED_OUTPUT_RE,
    FILE_OP_PREFIX_RE,
    FILE_OP_SUFFIX_RE,
    HEREDOC_INTERPRETER_RE,
    HOOK_DENY_OUTPUT_RE,
    INJECTED_BLOCK_RE,
    INJECTED_PREFIXES,
    INPUT_REDIRECT_RE,
    INTERPRETER_PROGS_RE,
    LIVING_SPEC_PATH_RE,
    MCP_APPLY_EDITS_RE,
    MCP_RUN_CHECKS_RE,
    NON_PROD_PREFIXES,
    PATCH_FILE_RE,
    RECEIPT_TTL_SECONDS,
    REDIRECT_RE,
    ROOT_BUILD_ARTIFACT_DIRS,
    SAFE_ENV_BASENAME_RE,
    SCRATCH_TARGET_RE,
    SECRET_BASENAME_RE,
    SHELL_PROGS,
    STRUCTURAL_BOUNDARY_RE,
    TEST_DIR_SEG_RE,
    TEST_FILE_RE,
    TRANSCRIPT_TAIL_BYTES,
    UNCHECKED_BOX_RE,
    UNCHECKED_DEC_RE,
    _DOCKER_GLOBAL_VALUE_FLAGS,
    _EXTENSIONLESS_FILES,
    _HEREDOC_OPENER_RE,
    _canonicalize_on_disk,
    _change_declared_files,
    _change_phase,
    _clean_file_plan_path,
    _collect_failed_call_ids,
    _collect_js_vars,
    _command_of,
    _consume_var_assignments,
    _discover_active_change_dirs,
    _effective_capture_prog,
    _emergency_active,
    _entry_is_failed,
    _eval_js_str_expr,
    _eval_py_path_expr,
    _eval_py_path_exprs,
    _expand_braces,
    _expand_shell_glob,
    _expand_shell_vars_rich as _expand_shell_vars,
    _expand_tilde,
    _extract_balanced_arg,
    _extract_balanced_call_arg,
    _extract_cmd_substitutions,
    _extract_codex_exec_calls,
    _extract_codex_user_text,
    _extract_git_head_revert_paths_from_tokens,
    _extract_js_string_field,
    _extract_nested_shell_scripts,
    _file_plan_matches,
    _find_managed_root_for_path,
    _find_repo_root,
    _find_roots_before_predicates,
    _find_targets_only_ephemeral,
    _git_current_branch,
    _git_dirty_files,
    _git_file_exists_in_head,
    _git_has_stash,
    _git_head_sha,
    _git_in_progress_op,
    _git_stash_oids,
    _git_subcommand,
    _git_subcommand_with_cwd,
    _git_toplevel_prefix,
    _git_unmerged_files,
    _has_glob_meta,
    _has_root_proposal,
    _is_antigravity,
    _is_case_insensitive_fs,
    _is_claude_code,
    _is_ephemeral_or_ignored_path,
    _is_managed_repo_dir,
    _is_mcp_apply_edits,
    _is_mcp_run_checks,
    _is_output_capture_redirect,
    _is_production_source,
    _is_py_write_mode,
    _is_safe_env_template,
    _is_secret_path,
    _is_structural_boundary,
    _is_truthy_flag,
    _is_user_prompt,
    _load_spec_check,
    _non_flag_args,
    _norm_repo_rel,
    _not_scratch_target as _not_scratch,
    _parse_args,
    _parse_heredocs,
    _parse_iso_timestamp,
    _proposal_unchecked_decisions,
    _read_receipt,
    _receipt_dir,
    _receipt_path,
    _resolve_agy_transcript,
    _resolve_codex_transcript,
    _safe_exists,
    _safe_is_dir,
    _safe_is_file,
    _safe_read_text,
    _safe_resolve,
    _shlex_tokens,
    _split_segments,
    _split_segments_with_scopes,
    _strip_markdown_fences,
    _strip_quoted_text,
    _strip_quotes,
    _strip_shell_wrappers as _strip_env_and_sudo,
    _strip_subshell_parens,
    _targets_from_patch_file,
    _tool_cwd,
    _unwrap_json_scalar,
    _walk_dir_files,
    _write_receipt,
    extract_python_ast_info,
    guard_warn_log_path,
    read_guard_mode,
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


FORBIDDEN_META_KEY_LINE_RE = re.compile(r"^\s*(?:legacy_unscoped|max_deltas)\s*:", re.I)
FORBIDDEN_META_SHELL_RE = re.compile(r"\b(?:legacy_unscoped|max_deltas)\b", re.I)
REQ_HDR_RE = re.compile(r"^\s*###\s+Requirement\s*:", re.M)

# Non-Python inline-script fallback (Python always uses exact stdlib `ast.parse` via `_harness_common`)
SCRIPT_WRITE_RE = re.compile(
    r"""\b(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|rmSync|renameSync|copyFileSync|cpSync)\s*\(|"""
    r"""\bfs\.(?:write|rm|unlink|rename|copyFile|cp)\s*\(|\bchild_process\b|\b(?:execSync|spawnSync|execFileSync)\s*\("""
)
SCRIPT_LITERAL_WRITE_PATTERNS = (
    re.compile(r"""\b(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|rmSync)\s*\(\s*['"]([^'"]+)['"]"""),
    re.compile(r"""\bfs\.(?:writeFileSync|writeFile|rmSync|rm|unlinkSync|unlink)\s*\(\s*['"]([^'"]+)['"]"""),
)
SCRIPT_TWO_ARG_DEST_PATTERNS = (
    re.compile(r"""\bfs\.(?:renameSync|rename|copyFileSync|copyFile|cpSync|cp)\s*\(\s*['"]([^'"]+)['"]\s*,\s*['"]([^'"]+)['"]"""),
)
DYNAMIC_SCRIPT_WRITE_RE = re.compile(
    r"""\b(?:writeFileSync|writeFile|appendFileSync|appendFile|unlinkSync|rmSync|fs\.(?:rm|unlink))\s*\(\s*(?!['"])|"""
    r"""\bfs\.(?:renameSync|rename|copyFileSync|copyFile|cpSync|cp)\s*\([^)]*,\s*(?!['"])"""
)


# ---- shell & inline-script target helpers (shared parsers live in _harness_common) ---------

def _is_interpreter_inline_segment(tokens: list[str]) -> bool:
    """True only when the command invokes an interpreter (python/node/perl/ruby/php) with -c/-e/-E/-r/-."""
    if not tokens:
        return False
    prog = Path(tokens[0]).name
    if not INTERPRETER_PROGS_RE.match(prog):
        return False
    for tok in tokens[1:]:
        if tok in ("-c", "-e", "-E", "-r", "-"):
            return True
        if tok.startswith("-") and not tok.startswith("--") and any(ch in tok[1:] for ch in ("c", "e", "E")):
            return True
    return False


def _extract_python_ast_targets(
    code: str, cwd: Path | None = None, repo_root: Path | None = None
) -> list[tuple[str, str]] | None:
    res = extract_python_ast_info(
        code, cwd=cwd, repo_root=repo_root,
        shell_extractor=lambda c, scwd: _extract_shell_write_targets(c, cwd=scwd, repo_root=repo_root, _depth=1),
    )
    return res[0] if res is not None else None


def _extract_inline_script_targets(
    text: str, cwd: Path | None = None, repo_root: Path | None = None, is_python: bool = False
) -> list[tuple[str, str]]:
    """Extract write targets from an interpreter inline script or heredoc body (exact AST for Python, compact JS fallback)."""
    if is_python:
        ast_res = _extract_python_ast_targets(text, cwd=cwd, repo_root=repo_root)
        if ast_res is not None:
            return ast_res
    if not SCRIPT_WRITE_RE.search(text):
        return []
    out: list[tuple[str, str]] = []
    matched_spans: list[tuple[int, int]] = []
    for pat in SCRIPT_TWO_ARG_DEST_PATTERNS:
        for m in pat.finditer(text):
            matched_spans.append(m.span())
            src_p, dst_p = m.group(1), m.group(2)
            if dst_p:
                d_exp = _expand_tilde(dst_p)
                abs_d = Path(d_exp) if Path(d_exp).is_absolute() else ((cwd / d_exp) if cwd is not None else Path(d_exp))
                if src_p and (d_exp.endswith("/") or _safe_is_dir(abs_d)):
                    abs_d = abs_d / Path(src_p).name
                if _not_scratch(str(abs_d), cwd=cwd, repo_root=repo_root):
                    out.append(("update", str(abs_d) if cwd is not None else d_exp))
    for pat in SCRIPT_LITERAL_WRITE_PATTERNS:
        for m in pat.finditer(text):
            matched_spans.append(m.span())
            raw_p = m.group(1)
            if raw_p:
                p_exp = _expand_tilde(raw_p)
                abs_p = Path(p_exp) if Path(p_exp).is_absolute() else ((cwd / p_exp) if cwd is not None else Path(p_exp))
                if _not_scratch(str(abs_p), cwd=cwd, repo_root=repo_root):
                    out.append(("update", str(abs_p) if cwd is not None else p_exp))
    for mw in SCRIPT_WRITE_RE.finditer(text):
        if not any(s <= mw.start() < e or mw.start() <= s < mw.end() for s, e in matched_spans):
            out.append(("update", "<inline-script-write>"))
            break
    if DYNAMIC_SCRIPT_WRITE_RE.search(text) and not any(t == "<inline-script-write>" for _, t in out):
        out.append(("update", "<inline-script-write>"))
    return out


def _is_literal_bracket_route(raw_p: str, base_cwd: Path | None) -> bool:
    """Zero-regex disk-truth check: True when a `[...]` path exists literally (or inside a literal `[...]` dir) with 0 glob matches."""
    if "*" in raw_p or "?" in raw_p or "[" not in raw_p:
        return False
    p = Path(_expand_tilde(raw_p))
    if not p.is_absolute() and base_cwd is not None:
        p = base_cwd / p
    if _safe_exists(p):
        return True
    if _safe_is_dir(p.parent) and "[" in p.parent.as_posix() and not _expand_shell_glob(raw_p, base_cwd):
        return True
    return False


def _extract_shell_write_targets(
    cmd: str,
    cwd: Path | None = None,
    repo_root: Path | None = None,
    _depth: int = 0,
    _scratch_scripts: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Extract (mode, resolved_target) pairs from shell redirects, file commands, wrappers, scripts, and CWD shifts."""
    if _depth > 3:
        return []
    out: list[tuple[str, str]] = []
    cleaned_cmd, heredocs = _parse_heredocs(cmd)
    hd_by_idx = {hd["idx"]: hd for hd in heredocs}
    scratch_scripts: dict[str, str] = dict(_scratch_scripts) if _scratch_scripts else {}
    created_scratch_paths: set[str] = set()

    cur_cwd: Path | None = cwd
    cwd_unknown = False
    dir_stack: list[tuple[Path | None, bool]] = []
    shell_vars: dict[str, str] = {}
    loop_vars: dict[str, list[str]] = {}
    scope_stack: list[tuple[Path | None, bool, list[tuple[Path | None, bool]], dict[str, str], dict[str, list[str]]]] = []

    def _resolve_with_cwd(raw_p: str, base_cwd: Path | None) -> Path:
        p = Path(_expand_tilde(raw_p))
        if p.is_absolute() or base_cwd is None:
            return p
        return base_cwd / p

    def _emit(
        mode: str,
        raw_t: str,
        base_cwd: Path | None,
        *,
        recurse_delete: bool = False,
        allow_secret_outside: bool = False,
    ) -> None:
        for cand in _expand_shell_vars(raw_t, shell_vars, loop_vars):
            if not cand:
                continue
            if cand == "__DYNAMIC__" or "$(" in cand or "`" in cand or ("$" in cand and not SCRATCH_TARGET_RE.match(cand)):
                out.append((mode, "<inline-script-write>"))
                continue
            cand_exp = _expand_tilde(cand)
            if cwd_unknown and not Path(cand_exp).is_absolute() and not SCRATCH_TARGET_RE.match(cand_exp):
                out.append((mode, "<inline-script-write>"))
                continue
            brace_items = _expand_braces(cand_exp)
            if brace_items is None:
                out.append((mode, "<inline-script-write>"))
                continue
            for b_item in brace_items:
                if _has_glob_meta(b_item) and not _is_literal_bracket_route(b_item, base_cwd):
                    if SCRATCH_TARGET_RE.match(b_item):
                        continue
                    matches = _expand_shell_glob(b_item, base_cwd)
                    if not matches:
                        # P1-4: `rm -f *.log` (unmatched glob on capture/temp suffix outside harness dirs) is not a bypass
                        low_b = b_item.lower().replace("\\", "/")
                        if (
                            mode == "delete"
                            and low_b.endswith(EPHEMERAL_GLOB_SUFFIXES)
                            and not any(s in f"/{low_b}" for s in ("/specs/", "/openspec/", "/changes/", "/.harness/", "/.env"))
                        ):
                            continue
                        out.append((mode, "<inline-script-write>"))
                        continue
                    for mp in matches:
                        _emit_concrete(mode, mp, base_cwd, recurse_delete=recurse_delete, allow_secret_outside=allow_secret_outside)
                else:
                    _emit_concrete(mode, b_item, base_cwd, recurse_delete=recurse_delete, allow_secret_outside=allow_secret_outside)
                    # Defense-in-depth (Opus P1-2 / Carbon P0-1): if a literal bracket path ALSO matches other files as a glob, emit them too
                    if _has_glob_meta(b_item):
                        lit_abs = str(_resolve_with_cwd(b_item, base_cwd))
                        for mp in _expand_shell_glob(b_item, base_cwd):
                            if str(_resolve_with_cwd(mp, base_cwd)) != lit_abs:
                                _emit_concrete(mode, mp, base_cwd, recurse_delete=recurse_delete, allow_secret_outside=allow_secret_outside)

    def _emit_concrete(
        mode: str,
        path_s: str,
        base_cwd: Path | None,
        *,
        recurse_delete: bool = False,
        allow_secret_outside: bool = False,
    ) -> None:
        abs_p = _resolve_with_cwd(path_s, base_cwd)
        abs_s = str(abs_p)
        keep = _not_scratch(abs_s, cwd=base_cwd, repo_root=repo_root)
        if not keep and not (allow_secret_outside and _is_secret_path(abs_s)):
            return
        # Opus P0-1: Never skip deleting a secret path (`.env`, `*.pem`) just because it is in `.gitignore`!
        if mode == "delete" and not _is_secret_path(abs_s) and _is_ephemeral_or_ignored_path(abs_p, repo_root):
            return
        out.append((mode, abs_s if base_cwd is not None or Path(path_s).is_absolute() else path_s))
        if recurse_delete and _safe_is_dir(abs_p):
            children = _walk_dir_files(abs_p)
            if children is None:
                out.append((mode, "<inline-script-write>"))
            else:
                for ch in children:
                    out.append((mode, str(ch)))

    def _is_standard_archive_mv(prog_name: str, expanded_srcs: list[str], dest_abs: Path, base_cwd: Path | None) -> bool:
        """True when `mv`/`git mv` moves a single active change package intact into `<changes_root>/archive/...`."""
        if prog_name != "mv" or len(expanded_srcs) != 1:
            return False
        src_abs = _resolve_with_cwd(expanded_srcs[0], base_cwd)
        rr = repo_root if repo_root is not None else _find_managed_root_for_path(src_abs)
        if rr is None:
            return False
        ci_loc = _is_case_insensitive_fs(rr)
        src_rel = _resolve_rel(str(src_abs), base_cwd or rr, rr, case_insensitive=ci_loc)
        dst_rel = _resolve_rel(str(dest_abs), base_cwd or rr, rr, case_insensitive=ci_loc)
        if not src_rel or not dst_rel:
            return False
        m_src = re.match(r"^((?:openspec/|specs/)?changes)/(?!archive(?:/|$))([^/]+)$", src_rel, re.I if ci_loc else 0)
        if not m_src:
            return False
        ch_root = m_src.group(1)
        return bool(re.match(rf"^{re.escape(ch_root)}/archive(?:/[^/]+)?$", dst_rel, re.I if ci_loc else 0))

    def _emit_copy_or_move(
        prog_name: str,
        srcs: list[str],
        dest_raw: str,
        base_cwd: Path | None,
        *,
        is_recursive: bool = False,
        is_symlink: bool = False,
    ) -> None:
        dest_cands = _expand_shell_vars(dest_raw, shell_vars, loop_vars)
        if len(dest_cands) != 1:
            out.append(("update", "<inline-script-write>"))
            return
        dest_s = dest_cands[0]
        if dest_s == "__DYNAMIC__" or "$(" in dest_s or "`" in dest_s or ("$" in dest_s and not SCRATCH_TARGET_RE.match(dest_s)):
            out.append(("update", "<inline-script-write>"))
            return
        if cwd_unknown and not Path(_expand_tilde(dest_s)).is_absolute() and not SCRATCH_TARGET_RE.match(dest_s):
            out.append(("update", "<inline-script-write>"))
            return
        dest_exp = _expand_tilde(dest_s)
        # Opus P0-1: Expand shell globs in destination path (`cp README.md .[e]nv`, `mv README.md .en[v]`, `cp README.md .en?`, `install ... .en[v]`)
        if _has_glob_meta(dest_exp) and not _is_literal_bracket_route(dest_exp, base_cwd):
            d_matches = _expand_shell_glob(dest_exp, base_cwd)
            if d_matches is None:
                out.append(("update", "<inline-script-write>"))
                return
            if d_matches:
                for dm in d_matches:
                    _emit_concrete("update", dm, base_cwd, allow_secret_outside=True)
                dest_exp = d_matches[-1]
            else:
                out.append(("update", "<inline-script-write>"))
        dest_abs = _resolve_with_cwd(dest_exp, base_cwd)
        dest_is_dir_hint = dest_exp.endswith("/") or dest_exp in (".", "..") or len(srcs) > 1 or _safe_is_dir(dest_abs)

        # Expand globs/braces in srcs
        expanded_srcs: list[str] = []
        for s_raw in srcs:
            for s_v in _expand_shell_vars(s_raw, shell_vars, loop_vars):
                b_list = _expand_braces(_expand_tilde(s_v))
                if b_list is None:
                    out.append(("update", "<inline-script-write>"))
                    return
                for bi in b_list:
                    if _has_glob_meta(bi):
                        ms = _expand_shell_glob(bi, base_cwd)
                        if ms:
                            expanded_srcs.extend(ms)
                        else:
                            expanded_srcs.append(bi)
                    else:
                        expanded_srcs.append(bi)

        # User-approved OPC onboarding rule: allow `cp .env.example .env[.local]` ONLY when target does NOT exist yet!
        if (
            prog_name == "cp"
            and not is_recursive
            and not is_symlink
            and not dest_is_dir_hint
            and len(expanded_srcs) == 1
            and _is_safe_env_template(expanded_srcs[0])
            and Path(dest_abs).name.lower() in (".env", ".env.local")
            and not _safe_exists(dest_abs)
            and not _resolve_with_cwd(expanded_srcs[0], base_cwd).is_symlink()
        ):
            return

        if _is_standard_archive_mv(prog_name, expanded_srcs, dest_abs, base_cwd):
            # Standard archive move (`mv changes/<slug> changes/archive/YYYY-MM-DD-<slug>`):
            # emit mode='archive' so open [DEC-NN] is still blocked, while intact `.openspec.yaml` metadata moves cleanly!
            src_abs = _resolve_with_cwd(expanded_srcs[0], base_cwd)
            out.append(("archive", str(src_abs)))
            return

        if prog_name == "mv":
            for src in expanded_srcs:
                _emit("delete", src, base_cwd, recurse_delete=True)

        if is_symlink:
            for src in expanded_srcs:
                link_path = (dest_abs / Path(src).name) if dest_is_dir_hint else dest_abs
                link_parent = link_path.parent
                sym_target = Path(_expand_tilde(src))
                resolved_target = sym_target if sym_target.is_absolute() else (link_parent / sym_target)
                if _is_secret_path(str(resolved_target)):
                    out.append(("update", str(resolved_target)))
            _emit("update", dest_exp, base_cwd)
            return

        if dest_is_dir_hint:
            if _not_scratch(str(dest_abs), cwd=base_cwd, repo_root=repo_root):
                out.append(("update", str(dest_abs)))
            for src in expanded_srcs:
                src_abs = _resolve_with_cwd(src, base_cwd)
                if _safe_is_dir(src_abs) and (is_recursive or prog_name in ("mv", "rsync")):
                    base_dst = dest_abs if (src in (".", "./") or src.endswith(("/.", "/"))) else (dest_abs / src_abs.name if _safe_is_dir(dest_abs) else dest_abs)
                    children = _walk_dir_files(src_abs)
                    if children is None:
                        out.append(("update", "<inline-script-write>"))
                    else:
                        for ch in children:
                            rel_ch = ch.relative_to(src_abs)
                            _emit_concrete("update", str(base_dst / rel_ch), base_cwd)
                elif is_recursive and not _safe_is_file(src_abs):
                    if _not_scratch(str(dest_abs), cwd=base_cwd, repo_root=repo_root):
                        out.append(("update", "<inline-script-write>"))
                else:
                    src_name = Path(src).name
                    if src_name and src_name not in (".", ".."):
                        _emit_concrete("update", str(dest_abs / src_name), base_cwd, allow_secret_outside=True)
        else:
            if len(expanded_srcs) == 1:
                src = expanded_srcs[0]
                src_abs = _resolve_with_cwd(src, base_cwd)
                if _safe_is_dir(src_abs) and (is_recursive or prog_name in ("mv", "rsync")):
                    children = _walk_dir_files(src_abs)
                    if children is None:
                        out.append(("update", "<inline-script-write>"))
                    else:
                        for ch in children:
                            rel_ch = ch.relative_to(src_abs)
                            _emit_concrete("update", str(dest_abs / rel_ch), base_cwd, allow_secret_outside=True)
                    _emit_concrete("update", str(dest_abs), base_cwd, allow_secret_outside=True)
                    return
                if is_recursive and not _safe_is_file(src_abs):
                    _emit_concrete("update", str(dest_abs), base_cwd, allow_secret_outside=True)
                    if _not_scratch(str(dest_abs), cwd=base_cwd, repo_root=repo_root):
                        out.append(("update", "<inline-script-write>"))
                    return
            _emit_concrete("update", str(dest_abs), base_cwd, allow_secret_outside=True)

    for seg, enters, exits, _sep in _split_segments_with_scopes(cleaned_cmd):
        for _ in range(enters):
            scope_stack.append((cur_cwd, cwd_unknown, list(dir_stack), dict(shell_vars), dict(loop_vars)))
        has_env_cwd = False
        saved_env_cwd: Path | None = None
        try:
            if not seg:
                continue

            # Track `for var in items...`
            m_for = re.match(r"^\s*for\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\s+(.+)$", seg)
            if m_for:
                vname = m_for.group(1)
                raw_items = _shlex_tokens(m_for.group(2))
                exp_items: list[str] = []
                for it in raw_items:
                    for iv in _expand_shell_vars(it, shell_vars, loop_vars):
                        bl = _expand_braces(_expand_tilde(iv))
                        if bl is None:
                            exp_items.append("<inline-script-write>")
                        else:
                            for bi in bl:
                                if _has_glob_meta(bi):
                                    ms = _expand_shell_glob(bi, cur_cwd)
                                    exp_items.extend(ms if ms else [bi])
                                else:
                                    exp_items.append(bi)
                loop_vars[vname] = exp_items
                continue

            # Track PURE variable assignment segments ONLY (never swallow env-prefixed commands like `LC_ALL=C sed ...` — Opus P0-1!)
            if not REDIRECT_RE.search(_strip_quoted_text(seg)):
                assign_toks = _shlex_tokens(re.sub(r"<<HEREDOC_\d+", " ", seg))
                idx_a = 0
                is_builtin_assign = False
                if assign_toks and assign_toks[0] in ("export", "local", "declare", "readonly", "typeset"):
                    is_builtin_assign = True
                    idx_a = 1
                    while idx_a < len(assign_toks) and assign_toks[idx_a].startswith("-"):
                        idx_a += 1
                rem_a = assign_toks[idx_a:]
                if rem_a and all(
                    re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", t) or (is_builtin_assign and re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", t))
                    for t in rem_a
                ):
                    for tok_a in rem_a:
                        if "=" not in tok_a:
                            continue
                        vname, _, rhs_val = tok_a.partition("=")
                        if re.match(r"^(?:\$\(\s*mktemp(?:\s+[^)]*)?\)|`\s*mktemp(?:\s+[^`]*)`)$", rhs_val.strip()):
                            shell_vars[vname] = "/tmp/__mktemp__"
                        elif "$(" not in rhs_val and "`" not in rhs_val:
                            exp_v = _expand_shell_vars(rhs_val, shell_vars, loop_vars)[0]
                            if "$" not in exp_v or SCRATCH_TARGET_RE.match(exp_v):
                                shell_vars[vname] = _expand_tilde(exp_v)
                            else:
                                shell_vars[vname] = "__DYNAMIC__"
                        else:
                            shell_vars[vname] = "__DYNAMIC__"
                            for sub_cmd in _extract_cmd_substitutions(rhs_val):
                                out.extend(_extract_shell_write_targets(sub_cmd, cwd=cur_cwd, repo_root=repo_root, _depth=_depth + 1, _scratch_scripts=scratch_scripts))
                    continue

            # Extract heredoc placeholders attached to this segment
            seg_hd_ids = re.findall(r"<<HEREDOC_(\d+)", seg)
            seg_clean_hd = re.sub(r"<<HEREDOC_\d+", " ", seg)

            # Recursively inspect unquoted `$(...)` command substitutions inside this segment
            for sub_cmd in _extract_cmd_substitutions(seg_clean_hd):
                out.extend(_extract_shell_write_targets(sub_cmd, cwd=cur_cwd, repo_root=repo_root, _depth=_depth + 1, _scratch_scripts=scratch_scripts))

            unquoted = _strip_quoted_text(seg_clean_hd)
            # Strip unquoted redirections to identify command tokens first
            seg_no_redir = seg_clean_hd
            redir_matches: list[tuple[re.Match[str], str]] = []
            for m in REDIRECT_RE.finditer(seg_clean_hd):
                if m.start() < len(unquoted) and unquoted[m.start()] == " ":
                    continue
                target = m.group(1) or m.group(2) or m.group(3) or ""
                redir_matches.append((m, target))
            for m, _ in reversed(redir_matches):
                seg_no_redir = seg_no_redir[: m.start()] + " " + seg_no_redir[m.end() :]

            input_redirs: list[str] = []
            uq2 = _strip_quoted_text(seg_no_redir)
            in_matches: list[re.Match[str]] = []
            for m_in in INPUT_REDIRECT_RE.finditer(seg_no_redir):
                if m_in.start() < len(uq2) and uq2[m_in.start()] == " ":
                    continue
                in_t = m_in.group(1) or m_in.group(2) or m_in.group(3) or ""
                if in_t:
                    input_redirs.append(in_t)
                    in_matches.append(m_in)
            for m_in in reversed(in_matches):
                seg_no_redir = seg_no_redir[: m_in.start()] + " " + seg_no_redir[m_in.end() :]

            # Handle `env [-i] -C <dir> <cmd>` / `env --chdir=<dir> <cmd>` working directory override for this segment only
            raw_seg_toks = _shlex_tokens(seg_no_redir)
            saved_env_cwd: Path | None = None
            has_env_cwd = False
            for idx_ev, rt in enumerate(raw_seg_toks):
                if Path(rt).name == "env":
                    j_ev = idx_ev + 1
                    while j_ev < len(raw_seg_toks) and raw_seg_toks[j_ev].startswith("-"):
                        opt_ev = raw_seg_toks[j_ev]
                        if opt_ev == "-C" and j_ev + 1 < len(raw_seg_toks):
                            saved_env_cwd = cur_cwd
                            has_env_cwd = True
                            cur_cwd = _resolve_with_cwd(raw_seg_toks[j_ev + 1], cur_cwd)
                            break
                        if opt_ev.startswith("--chdir=") and len(opt_ev) > 8:
                            saved_env_cwd = cur_cwd
                            has_env_cwd = True
                            cur_cwd = _resolve_with_cwd(opt_ev.split("=", 1)[1], cur_cwd)
                            break
                        if opt_ev in ("-u", "-S") and j_ev + 1 < len(raw_seg_toks):
                            j_ev += 2
                            continue
                        j_ev += 1
                    break
            seg_cwd = cur_cwd
            tokens = _strip_env_and_sudo(raw_seg_toks)
            prog = Path(tokens[0]).name if tokens else ""
            rest = tokens[1:] if tokens else []

            # 1. Process redirections (> / >> / >| / &>)
            seg_env_vars = dict(shell_vars)
            for rt in raw_seg_toks:
                m_kv = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", rt)
                if not m_kv:
                    break
                val_kv = m_kv.group(2)
                if "$(" not in val_kv and "`" not in val_kv:
                    seg_env_vars[m_kv.group(1)] = _expand_tilde(_expand_shell_vars(val_kv, seg_env_vars, loop_vars)[0])
            for _m, target in redir_matches:
                for exp_t in _expand_shell_vars(target, seg_env_vars, loop_vars):
                    if not exp_t:
                        continue
                    exp_tilde = _expand_tilde(exp_t)
                    # Capture scratch scripts created by heredoc or echo/printf for later interpreter inspection
                    if SCRATCH_TARGET_RE.match(exp_tilde) and not _not_scratch(exp_tilde, cwd=seg_cwd, repo_root=repo_root):
                        created_scratch_paths.add(exp_tilde)
                        if seg_hd_ids:
                            scratch_scripts[exp_tilde] = "\n".join(hd_by_idx[i]["body"] for i in seg_hd_ids if i in hd_by_idx)
                        elif prog in ("echo", "printf") and rest:
                            scratch_scripts[exp_tilde] = " ".join(rest)
                        continue
                    if _is_output_capture_redirect(seg_clean_hd, tokens, exp_tilde):
                        continue
                    _emit("update", exp_t, seg_cwd, allow_secret_outside=True)

            # 2. Interpreter heredocs attached to this segment (evaluated at exact cur_cwd!)
            for hd_id in seg_hd_ids:
                hd = hd_by_idx.get(hd_id)
                if hd and HEREDOC_INTERPRETER_RE.match(hd["opener"]):
                    if prog in SHELL_PROGS:
                        out.extend(_extract_shell_write_targets(hd["body"], cwd=cur_cwd, repo_root=repo_root, _depth=_depth + 1, _scratch_scripts=scratch_scripts))
                    else:
                        is_py = prog.startswith("python") or bool(re.search(r"\bpython(?:\d+(?:\.\d+)*)?\b", hd["opener"]))
                        out.extend(_extract_inline_script_targets(hd["body"], cwd=cur_cwd, repo_root=repo_root, is_python=is_py))

            # 3. Handle CWD mutations (cd / pushd / popd)
            if prog == "cd":
                pos_cd = _non_flag_args(rest)
                if not pos_cd:
                    cur_cwd = Path.home()
                    cwd_unknown = False
                else:
                    raw_d = pos_cd[0]
                    cands = _expand_shell_vars(raw_d, shell_vars, loop_vars)
                    d = cands[0] if len(cands) == 1 else "__DYNAMIC__"
                    if d in ("-", "__DYNAMIC__") or "$" in d or "$(" in d or "`" in d or _has_glob_meta(d):
                        cwd_unknown = True
                    else:
                        cur_cwd = _resolve_with_cwd(d, cur_cwd)
                        cwd_unknown = False
                continue
            if prog == "pushd":
                dir_stack.append((cur_cwd, cwd_unknown))
                pos_pd = _non_flag_args(rest)
                if pos_pd:
                    cands = _expand_shell_vars(pos_pd[0], shell_vars, loop_vars)
                    d = cands[0] if len(cands) == 1 else "__DYNAMIC__"
                    if d in ("-", "__DYNAMIC__") or "$" in d or "$(" in d or "`" in d or _has_glob_meta(d):
                        cwd_unknown = True
                    else:
                        cur_cwd = _resolve_with_cwd(d, cur_cwd)
                        cwd_unknown = False
                continue
            if prog == "popd":
                if dir_stack:
                    cur_cwd, cwd_unknown = dir_stack.pop()
                else:
                    cwd_unknown = True
                continue

            # 4. Nested shell scripts (bash -c, eval, find -exec)
            for nested in _extract_nested_shell_scripts(tokens):
                out.extend(_extract_shell_write_targets(nested, cwd=cur_cwd, repo_root=repo_root, _depth=_depth + 1, _scratch_scripts=scratch_scripts))

            if not tokens:
                continue

            # 5. Command-specific write targets
            if prog == "tee":
                for t in _non_flag_args(rest):
                    if t != "-" and not t.lower().endswith(CAPTURE_SUFFIXES):
                        _emit("update", t, cur_cwd)
            elif prog in ("rm", "unlink", "truncate", "shred"):
                is_rec = prog == "rm" and any(
                    t in ("-r", "-R", "--recursive") or (t.startswith("-") and not t.startswith("--") and ("r" in t[1:] or "R" in t[1:]))
                    for t in rest
                )
                for t in _non_flag_args(rest):
                    _emit("delete", t, cur_cwd, recurse_delete=is_rec or prog == "rm", allow_secret_outside=True)
            elif prog == "touch":
                for t in _non_flag_args(rest):
                    _emit("create", t, cur_cwd)
            elif prog in ("cp", "mv", "ln", "install", "rsync"):
                target_dir: str | None = None
                pos: list[str] = []
                is_rec = prog == "rsync"
                is_sym = False
                after_dd = False
                idx_r = 0
                while idx_r < len(rest):
                    tok = rest[idx_r]
                    if not after_dd and tok == "--":
                        after_dd = True
                        idx_r += 1
                        continue
                    if not after_dd and tok in ("-t", "--target-directory") and idx_r + 1 < len(rest):
                        target_dir = rest[idx_r + 1]
                        idx_r += 2
                        continue
                    if not after_dd and tok.startswith("--target-directory="):
                        target_dir = tok.split("=", 1)[1]
                        idx_r += 1
                        continue
                    if not after_dd and prog == "install" and tok in ("-m", "-o", "-g", "-S") and idx_r + 1 < len(rest):
                        idx_r += 2
                        continue
                    if not after_dd and tok.startswith("-") and tok != "-":
                        if tok in ("--recursive", "--archive") or (not tok.startswith("--") and any(c in tok[1:] for c in ("r", "R", "a"))):
                            is_rec = True
                        if prog == "ln" and (tok == "--symbolic" or (not tok.startswith("--") and "s" in tok[1:])):
                            is_sym = True
                        idx_r += 1
                        continue
                    pos.append(tok)
                    idx_r += 1
                if target_dir is not None and pos:
                    _emit_copy_or_move(prog, pos, target_dir if target_dir.endswith("/") else target_dir + "/", cur_cwd, is_recursive=is_rec, is_symlink=is_sym)
                elif len(pos) >= 2:
                    _emit_copy_or_move(prog, pos[:-1], pos[-1], cur_cwd, is_recursive=is_rec, is_symlink=is_sym)
            elif prog == "tar":
                is_extract = False
                tar_dir = cur_cwd
                idx_t = 0
                while idx_t < len(rest):
                    tok = rest[idx_t]
                    if tok in ("-C", "--directory") and idx_t + 1 < len(rest):
                        tar_dir = _resolve_with_cwd(rest[idx_t + 1], cur_cwd)
                        idx_t += 2
                        continue
                    if tok.startswith("--directory="):
                        tar_dir = _resolve_with_cwd(tok.split("=", 1)[1], cur_cwd)
                        idx_t += 1
                        continue
                    if tok in ("-x", "--extract") or (tok.startswith("-") and not tok.startswith("--") and "x" in tok[1:]) or (idx_t == 0 and not tok.startswith("-") and "x" in tok):
                        is_extract = True
                    idx_t += 1
                if is_extract and (tar_dir is None or _not_scratch(str(tar_dir), cwd=cur_cwd, repo_root=repo_root)):
                    out.append(("update", "<inline-script-write>"))
            elif prog in ("ed", "ex", "vi", "vim", "nvim"):
                files_ed: list[str] = []
                idx_e = 0
                while idx_e < len(rest):
                    tok = rest[idx_e]
                    if tok in ("-p", "-c", "--cmd", "-u", "-i", "-S") and idx_e + 1 < len(rest):
                        idx_e += 2
                        continue
                    if tok.startswith(("-", "+")):
                        idx_e += 1
                        continue
                    files_ed.append(tok)
                    idx_e += 1
                for f in files_ed:
                    _emit("update", f, cur_cwd)
            elif prog == "curl":
                for idx_t, t in enumerate(rest):
                    if t in ("-o", "--output") and idx_t + 1 < len(rest):
                        dest = rest[idx_t + 1]
                        if dest != "-":
                            _emit("update", dest, cur_cwd)
                    elif t.startswith("--output="):
                        dest = t.split("=", 1)[1]
                        if dest and dest != "-":
                            _emit("update", dest, cur_cwd)
            elif prog == "wget":
                for idx_t, t in enumerate(rest):
                    if t in ("-O", "--output-document") and idx_t + 1 < len(rest):
                        dest = rest[idx_t + 1]
                        if dest != "-":
                            _emit("update", dest, cur_cwd)
                    elif t.startswith("--output-document="):
                        dest = t.split("=", 1)[1]
                        if dest and dest != "-":
                            _emit("update", dest, cur_cwd)
            elif prog == "dd":
                for t in rest:
                    if t.startswith("of=") and len(t) > 3:
                        _emit("update", t[3:], cur_cwd)
            elif prog == "patch":
                patch_inputs = list(input_redirs)
                pos_files: list[str] = []
                patch_cwd = cur_cwd
                skip_next = False
                for idx_t, t in enumerate(rest):
                    if skip_next:
                        skip_next = False
                        continue
                    if t in ("-i", "--input") and idx_t + 1 < len(rest):
                        patch_inputs.append(rest[idx_t + 1])
                        skip_next = True
                        continue
                    if t.startswith("--input="):
                        patch_inputs.append(t.split("=", 1)[1])
                        continue
                    if t == "-d" and idx_t + 1 < len(rest):
                        patch_cwd = _resolve_with_cwd(rest[idx_t + 1], cur_cwd)
                        skip_next = True
                        continue
                    if t in ("-p", "-o", "-r", "-F", "-b", "-B", "-Y", "-z", "-g", "-V"):
                        skip_next = True
                        continue
                    if t.startswith("-"):
                        continue
                    pos_files.append(t)
                extracted: list[str] = []
                for p_in in patch_inputs:
                    extracted.extend(_targets_from_patch_file(p_in, cur_cwd))
                if pos_files:
                    for t in pos_files[:1]:
                        _emit("update", t, patch_cwd)
                elif extracted:
                    for t in extracted:
                        _emit("update", t, patch_cwd)
                else:
                    out.append(("update", "<inline-script-write>"))
            elif prog in ("perl", "ruby"):
                has_inplace = any(t.startswith("-") and not t.startswith("--") and "i" in t[1:] for t in rest)
                if has_inplace:
                    files: list[str] = []
                    skip_next, saw_expr = False, False
                    for t in rest:
                        if skip_next:
                            skip_next = False
                            continue
                        if t in ("-e", "-E", "-I", "-M", "-m", "-r"):
                            saw_expr = saw_expr or t in ("-e", "-E")
                            skip_next = True
                            continue
                        if not t.startswith("-"):
                            files.append(t)
                    targets = files if saw_expr else files[1:]
                    if not targets or any("{}" in t for t in targets):
                        out.append(("update", "<inline-script-write>"))
                    else:
                        for t in targets:
                            _emit("update", t, cur_cwd)
                elif prog == "ruby":
                    rb_exprs = [rest[i + 1] for i, t in enumerate(rest) if t in ("-e", "-E") and i + 1 < len(rest)]
                    for expr in rb_exprs:
                        if re.search(r"\b(?:File\.(?:write|binwrite|open|delete|unlink|rename|truncate)|IO\.write|FileUtils\.)", expr):
                            rb_paths = re.findall(
                                r"""\b(?:File\.(?:write|binwrite|open|delete|unlink|truncate)|IO\.write|FileUtils\.(?:rm|rm_rf|rm_f|touch))\s*\(?\s*['"]([^'"]+)['"]""",
                                expr,
                            )
                            if rb_paths:
                                for rp in rb_paths:
                                    _emit("update", rp, cur_cwd, allow_secret_outside=True)
                            else:
                                out.append(("update", "<inline-script-write>"))
            elif prog in ("awk", "gawk"):
                has_inplace = any(t == "-iinplace" for t in rest) or any(
                    t == "-i" and idx + 1 < len(rest) and rest[idx + 1] == "inplace" for idx, t in enumerate(rest)
                )
                if has_inplace:
                    files, skip_next, saw_f = [], False, False
                    for t in rest:
                        if skip_next:
                            skip_next = False
                            continue
                        if t in ("-i", "-F", "-v", "-f"):
                            saw_f = saw_f or t == "-f"
                            skip_next = True
                            continue
                        if not t.startswith("-"):
                            files.append(t)
                    targets = files if saw_f else files[1:]
                    if not targets or any("{}" in t for t in targets):
                        out.append(("update", "<inline-script-write>"))
                    else:
                        for t in targets:
                            _emit("update", t, cur_cwd)
            elif prog == "unzip":
                uz_dir = seg_cwd
                for idx_u, t in enumerate(rest):
                    if t == "-d" and idx_u + 1 < len(rest):
                        uz_dir = _resolve_with_cwd(rest[idx_u + 1], seg_cwd)
                        break
                if uz_dir is None or _not_scratch(str(uz_dir), cwd=seg_cwd, repo_root=repo_root):
                    out.append(("update", "<inline-script-write>"))
            elif prog == "find":
                if "-delete" in rest and not _find_targets_only_ephemeral(rest):
                    f_roots = [t for t in rest if not t.startswith("-") and t not in ("!", "(", ")")]
                    cand_roots = f_roots[:1] if f_roots else ["."]
                    for fr in cand_roots:
                        fr_abs = _resolve_with_cwd(fr, seg_cwd)
                        if _not_scratch(str(fr_abs), cwd=seg_cwd, repo_root=repo_root) and not _is_ephemeral_or_ignored_path(fr_abs, repo_root):
                            out.append(("delete", "<inline-script-write>"))
            elif prog in ("ruff", "eslint", "prettier", "gofmt", "black", "isort"):
                has_write = (
                    (prog in ("black", "isort") and not any(t in ("--check", "--diff") for t in rest))
                    or (prog == "ruff" and "format" in rest and not any(t in ("--check", "--diff") for t in rest))
                    or any(t in ("--fix", "--unsafe-fixes", "--write", "-w") for t in rest)
                )
                if has_write:
                    pos = [t for t in _non_flag_args(rest) if t not in ("check", "format")]
                    if pos:
                        for t in pos:
                            _emit("update", t, seg_cwd)
                    else:
                        out.append(("update", "<inline-script-write>"))
            elif prog in ("sed", "gsed"):
                has_inplace = any(
                    t == "--in-place" or t.startswith("--in-place=")
                    or (t.startswith("-") and not t.startswith("--") and "i" in t[1:])
                    for t in rest
                )
                if has_inplace:
                    files, skip_next, saw_expr = [], False, False
                    for idx, t in enumerate(rest):
                        if skip_next:
                            skip_next = False
                            continue
                        if t in ("-e", "-f"):
                            saw_expr = True
                            skip_next = True
                            continue
                        if t == "-i":
                            if idx + 1 < len(rest) and (rest[idx + 1] == "" or rest[idx + 1].startswith(".")):
                                skip_next = True
                            continue
                        if not t.startswith("-"):
                            files.append(t)
                    targets = files if saw_expr else files[1:]
                    if not targets or any("{}" in t for t in targets):
                        out.append(("update", "<inline-script-write>"))
                    else:
                        for t in targets:
                            _emit("update", t, cur_cwd)
            elif prog == "git":
                sub = _git_subcommand_with_cwd(tokens, cur_cwd)
                if sub:
                    sub_name, sub_args, git_cwd = sub
                    if sub_name == "rm":
                        for t in _non_flag_args(sub_args):
                            _emit("delete", t, git_cwd, recurse_delete=True)
                    elif sub_name == "mv":
                        pos = _non_flag_args(sub_args)
                        if len(pos) >= 2:
                            _emit_copy_or_move("mv", pos[:-1], pos[-1], git_cwd, is_recursive=True)
                    elif sub_name == "apply":
                        patch_targets: list[str] = []
                        for p_in in (*_non_flag_args(sub_args), *input_redirs):
                            patch_targets.extend(_targets_from_patch_file(p_in, git_cwd))
                        # Opus P2: Extract targets from heredoc patches (`git apply <<'EOF'`) instead of blind reject
                        for hd_id in seg_hd_ids:
                            hd = hd_by_idx.get(hd_id)
                            if hd:
                                last_m = ""
                                for ln_h in hd["body"].splitlines():
                                    if ln_h.startswith("--- "):
                                        rm_h = ln_h[4:].strip().split("\t", 1)[0].strip()
                                        if rm_h.startswith(("a/", "b/")):
                                            rm_h = rm_h[2:]
                                        last_m = rm_h if rm_h != "/dev/null" else ""
                                    elif ln_h.startswith("+++ "):
                                        rp_h = ln_h[4:].strip().split("\t", 1)[0].strip()
                                        if rp_h == "/dev/null":
                                            if last_m:
                                                patch_targets.append(last_m)
                                        else:
                                            if rp_h.startswith(("a/", "b/")):
                                                rp_h = rp_h[2:]
                                            if rp_h:
                                                patch_targets.append(rp_h)
                                        last_m = ""
                        if patch_targets:
                            for t in patch_targets:
                                _emit("update", t, git_cwd)
                        else:
                            out.append(("update", "<inline-script-write>"))
                    elif sub_name == "checkout":
                        if "--" in sub_args:
                            dd = sub_args.index("--")
                            for t in sub_args[dd + 1 :]:
                                _emit("update", t, git_cwd)
                        elif not any(t in ("-b", "-B", "--orphan") for t in sub_args):
                            pos_co = _non_flag_args(sub_args)
                            if len(pos_co) >= 2:
                                for t in pos_co[1:]:
                                    _emit("update", t, git_cwd)
                    elif sub_name == "restore":
                        pos_rs: list[str] = []
                        idx_rs = 0
                        after_dd = False
                        while idx_rs < len(sub_args):
                            tok = sub_args[idx_rs]
                            if not after_dd and tok == "--":
                                after_dd = True
                                idx_rs += 1
                                continue
                            if not after_dd and tok in ("-s", "--source") and idx_rs + 1 < len(sub_args):
                                idx_rs += 2
                                continue
                            if not after_dd and tok.startswith("-"):
                                idx_rs += 1
                                continue
                            pos_rs.append(tok)
                            idx_rs += 1
                        for t in pos_rs:
                            _emit("update", t, git_cwd)

            # 6. Inline script writes ONLY for actual interpreter inline invocations
            if _is_interpreter_inline_segment(tokens):
                code_str = seg_clean_hd
                if prog.startswith("python"):
                    for idx_c, tok in enumerate(rest):
                        if (tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:])) and idx_c + 1 < len(rest):
                            code_str = rest[idx_c + 1]
                            break
                out.extend(_extract_inline_script_targets(code_str, cwd=cur_cwd, repo_root=repo_root, is_python=prog.startswith("python")))
            elif INTERPRETER_PROGS_RE.match(prog) or prog in SHELL_PROGS:
                # 7. Executing a scratch script (`/tmp/fix.py`, `/tmp/fix.sh`, `/var/folders/...`)
                script_arg: str | None = None
                idx_s = 0
                while idx_s < len(rest):
                    tok = rest[idx_s]
                    if tok in ("-m", "-c", "-e", "-E", "-r", "-W", "-X", "-O", "-I"):
                        if tok in ("-m", "-c", "-e", "-E", "-r"):
                            script_arg = None
                            break
                        idx_s += 2
                        continue
                    if tok.startswith("-"):
                        idx_s += 1
                        continue
                    script_arg = tok
                    break
                if script_arg:
                    for sa in _expand_shell_vars(script_arg, shell_vars, loop_vars):
                        sa_exp = _expand_tilde(sa)
                        if Path(sa_exp).name in ("spec_check.py", "check_indexes.py"):
                            continue
                        if not SCRATCH_TARGET_RE.match(sa_exp):
                            continue
                        # Carbon P0-1: Only scan scripts genuinely outside repo_root (or freshly created in scratch),
                        # never repo-internal scripts inside a /tmp git worktree or isolated HOME!
                        if sa_exp not in created_scratch_paths and _not_scratch(sa_exp, cwd=cur_cwd, repo_root=repo_root):
                            continue
                        script_text: str | None = scratch_scripts.get(sa_exp)
                        if script_text is None:
                            sp = Path(sa_exp)
                            if _safe_is_file(sp):
                                try:
                                    if sp.stat().st_size <= 2_000_000:
                                        script_text = sp.read_text(encoding="utf-8", errors="replace")
                                except OSError:
                                    script_text = None
                        if script_text is not None:
                            if prog in SHELL_PROGS:
                                out.extend(_extract_shell_write_targets(script_text, cwd=cur_cwd, repo_root=repo_root, _depth=_depth + 1, _scratch_scripts=scratch_scripts))
                            else:
                                out.extend(_extract_inline_script_targets(script_text, cwd=cur_cwd, repo_root=repo_root, is_python=prog.startswith("python")))
                        elif sa_exp in created_scratch_paths:
                            out.append(("update", "<inline-script-write>"))
        finally:
            if has_env_cwd:
                cur_cwd = saved_env_cwd
            for _ in range(exits):
                if scope_stack:
                    cur_cwd, cwd_unknown, dir_stack, shell_vars, loop_vars = scope_stack.pop()

    # Final safety pass on unexpanded `$` targets
    normalized_out: list[tuple[str, str]] = []
    for m_op, tgt in out:
        if "$" in tgt and not SCRATCH_TARGET_RE.match(tgt):
            normalized_out.append((m_op, "<inline-script-write>"))
        else:
            normalized_out.append((m_op, tgt))
    return normalized_out


def _is_force_push_to_protected(cmd: str, repo_root: Path, cwd: Path | None = None) -> bool:
    """Return True when `git push` force-pushes, deletes, or mirrors main/master (expands shell vars like `B=main`)."""
    marked, _ = _parse_heredocs(cmd)
    shell_vars: dict[str, str] = {"HOME": str(Path.home())}
    loop_vars: dict[str, list[str]] = {}
    for raw_seg in _split_segments(marked):
        seg = _strip_subshell_parens(raw_seg)
        if not seg:
            continue
        m_for = re.match(r"^\s*for\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\s+(.+)$", seg)
        if m_for:
            loop_vars[m_for.group(1)] = [
                ev for it in _shlex_tokens(m_for.group(2)) for ev in _expand_shell_vars(it, shell_vars, loop_vars)
            ]
            continue
        raw_toks = _shlex_tokens(seg)
        if _consume_var_assignments(raw_toks, shell_vars):
            continue
        local_vars = dict(shell_vars)
        for rt in raw_toks:
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", rt):
                break
            k, _, v = rt.partition("=")
            if "$(" not in v and "`" not in v:
                local_vars[k] = _expand_tilde(_expand_shell_vars(v, local_vars, loop_vars)[0])
        tokens = _strip_env_and_sudo(raw_toks)
        expanded_toks: list[str] = []
        for t in tokens:
            expanded_toks.extend(_expand_shell_vars(t, local_vars, loop_vars))
        sub = _git_subcommand_with_cwd(expanded_toks, cwd or repo_root)
        if not sub or sub[0] != "push":
            continue
        rest = sub[1]
        git_root = _find_repo_root(sub[2]) if sub[2] is not None else repo_root
        if any(t == "--mirror" for t in rest):
            return True
        is_force_flag = any(
            t in ("--force", "--force-with-lease") or t.startswith("--force-with-lease=")
            or _short_opt_has_flag(t, "f")
            for t in rest
        )
        is_delete_flag = any(t == "--delete" or _short_opt_has_flag(t, "d") for t in rest)
        pos: list[str] = []
        skip_next = False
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
                return True
            continue
        for spec in refspecs:
            dest = spec.lstrip("+").split(":", 1)[-1]
            is_del_ref = is_delete_flag or spec.startswith(":")
            forced_or_del = is_force_flag or spec.startswith("+") or is_del_ref
            if not forced_or_del:
                continue
            if dest in PROTECTED_BRANCH_TARGETS:
                return True
            if dest == "HEAD" and _git_current_branch(git_root) in ("main", "master"):
                return True
    return False


# ---- host response helpers (protocol & Codex exec parsers live in _harness_common) ---------

def _allow(is_agy: bool) -> dict:
    return {"decision": "allow"} if is_agy else {}


def _deny(is_agy: bool, reason: str, *, hard: bool = False, is_claude: bool = False) -> dict:
    """Enforce by default (and always when `hard=True`); warn visibly when guard mode is `warn`."""
    raw_mode = read_guard_mode(__file__)
    effective_mode = "warn" if (not hard and raw_mode == "warn") else "enforce"
    log_path_env = os.environ.get("TOOLKIT_GUARD_LOG", "").strip()
    log_path = Path(log_path_env) if log_path_env else (guard_warn_log_path() if effective_mode == "warn" else None)
    if log_path is not None:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"ts": int(time.time()), "mode": effective_mode, "hard": hard, "reason": reason}) + "\n")
        except OSError:
            pass
    if effective_mode != "enforce":
        print(f"[guard_check warn] {reason}", file=sys.stderr)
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
                cstr = item.get("command")
                c_cwd = _tool_cwd(item, eff_cwd)
            elif isinstance(item, str):
                cstr = item
                c_cwd = eff_cwd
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
    name: str, args: object, cwd: Path | None = None, repo_root: Path | None = None
) -> list[tuple[str, str]]:
    if name == "exec":
        out: list[tuple[str, str]] = []
        for sub_name, sub_args in _extract_codex_exec_calls(args):
            out.extend(_extract_edit_targets(sub_name, sub_args, cwd=cwd, repo_root=repo_root))
        return out
    parsed = _parse_args(args)
    eff_cwd = _tool_cwd(parsed, cwd)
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
            out.extend(_extract_shell_write_targets(vcmd, cwd=eff_cwd, repo_root=repo_root))
        return out
    if _is_mcp_run_checks(name):
        out = []
        for cmd, cmd_cwd in _extract_shell_commands_with_cwd(name, parsed, base_cwd=cwd):
            out.extend(_extract_shell_write_targets(cmd, cwd=cmd_cwd, repo_root=repo_root))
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
        return _extract_shell_write_targets(cmd, cwd=eff_cwd, repo_root=repo_root) if cmd else []
    return []


def _open_dec_ids(text: str) -> set[str]:
    return set(re.findall(r"\[DEC-[A-Z0-9-]+\]", "\n".join(ln for ln in text.splitlines() if UNCHECKED_DEC_RE.match(ln))))


def _checked_dec_ids(text: str) -> set[str]:
    return set(re.findall(r"\[DEC-[A-Z0-9-]+\]", "\n".join(ln for ln in text.splitlines() if CHECKED_DEC_RE.match(ln))))


def _adds_unchecked_dec(
    name: str,
    args: object,
    existing_text: str = "",
    target_rel: str = "",
    cwd: Path | None = None,
    repo_root: Path | None = None,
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
        pairs = [
            (str(parsed.get("old_string") or parsed.get("Target") or parsed.get("TargetContent") or ""),
             str(parsed.get("new_string") or parsed.get("Replacement") or parsed.get("ReplacementContent") or ""))
        ]
        for ed in (parsed.get("Edits") or parsed.get("edits") or parsed.get("ReplacementChunks") or []):
            if isinstance(ed, dict):
                pairs.append((
                    str(ed.get("Target") or ed.get("old_string") or ed.get("TargetContent") or ""),
                    str(ed.get("Replacement") or ed.get("new_string") or ed.get("ReplacementContent") or ""),
                ))
        return any(UNCHECKED_DEC_RE.search(n) and not UNCHECKED_DEC_RE.search(o) for o, n in pairs)
    if _is_mcp_apply_edits(name) and isinstance(parsed, dict):
        for ed in (parsed.get("edits") if isinstance(parsed.get("edits"), list) else []):
            if not isinstance(ed, dict):
                continue
            if isinstance(ed.get("create"), str) and UNCHECKED_DEC_RE.search(ed["create"]):
                return True
            for h in ed.get("hunks") or []:
                if isinstance(h, dict) and UNCHECKED_DEC_RE.search(str(h.get("replacement") or "")) and not UNCHECKED_DEC_RE.search(str(h.get("target") or "")):
                    return True
    if name == "apply_patch":
        added = "\n".join(ln[1:] for ln in _patch_text_of(parsed).splitlines() if ln.startswith("+") and not ln.startswith("+++"))
        return bool(UNCHECKED_DEC_RE.search(added))
    if name in EXEC_TOOLS:
        return bool(UNCHECKED_DEC_RE.search(_command_of(parsed) or ""))
    return False


def _checks_off_or_deletes_dec(
    name: str,
    args: object,
    existing_text: str,
    existed_on_disk: bool = True,
    target_rel: str = "",
    cwd: Path | None = None,
    repo_root: Path | None = None,
) -> bool:
    """True when this edit pre-checks a new proposal's [DEC-NN], checks off [DEC-NN], or removes open [DEC-NN] (full-file simulated)."""
    if name == "exec":
        return any(
            _checks_off_or_deletes_dec(sn, sa, existing_text, existed_on_disk, target_rel, cwd, repo_root)
            for sn, sa in _extract_codex_exec_calls(args)
        )
    old_open = _open_dec_ids(existing_text) if existed_on_disk else set()
    old_checked = _checked_dec_ids(existing_text) if existed_on_disk else set()
    ok, after_text = _simulate_file_edit(
        name, args, existing_text if existed_on_disk else "", target_rel,
        cwd=cwd, repo_root=repo_root, allow_static_heredoc=True,
    )
    if ok:
        if not existed_on_disk:
            return bool(CHECKED_DEC_RE.search(after_text))
        new_open = _open_dec_ids(after_text)
        new_checked = _checked_dec_ids(after_text)
        return bool(old_open - new_open) or bool(new_checked - old_checked)
    # Fail-closed when opaque shell/patch/ambiguous edit touches a proposal with open decisions or creates one
    if old_open or not existed_on_disk:
        return True
    return False


def _sets_parked_phase(name: str, args: object) -> bool:
    """True when an edit writes `phase: parked` or `phase: draft` into `.openspec.yaml`."""
    pat = re.compile(r"phase\s*:\s*['\"]?(?:parked|draft)['\"]?", re.I)
    if name == "exec":
        return any(_sets_parked_phase(sn, sa) for sn, sa in _extract_codex_exec_calls(args))
    parsed = _parse_args(args)
    if isinstance(parsed, str):
        return bool(pat.search(parsed))
    if isinstance(parsed, dict):
        return bool(pat.search(json.dumps(parsed)))
    return False


def _parse_meta_text(text: str) -> dict[str, object]:
    """Parse flat key: value YAML (exact-case keys, shared with spec_check.parse_simple_yaml_text)."""
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "parse_simple_yaml_text"):
        return dict(mod.parse_simple_yaml_text(text))
    data: dict[str, object] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip()
        if not key or " " in key:
            continue
        val = re.sub(r"\s+#.*$", "", val).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        low = val.lower()
        if low == "true":
            data[key] = True
        elif low == "false":
            data[key] = False
        else:
            data[key] = val
    return data


def _protected_meta_key_anomalies(text: str) -> str | None:
    """Detect duplicate or non-lowercase protected keys (legacy_unscoped/max_deltas/created) that could trick parsers."""
    counts: dict[str, int] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, _, _ = line.partition(":")
        key = key.strip()
        low = key.lower()
        if low in ("legacy_unscoped", "max_deltas", "created"):
            if key != low:
                return f"non-lowercase protected key `{key}`"
            counts[low] = counts.get(low, 0) + 1
            if counts[low] > 1:
                return f"duplicate protected key `{low}`"
    return None


def _apply_patch_to_text(
    patch_text: str, existing_text: str, target_rel: str, cwd: Path | None, repo_root: Path | None
) -> tuple[bool, str]:
    """Simulate an apply_patch section targeting `target_rel` in memory; fail-closed on Move-to or ambiguous/unmatched hunks."""
    sections: list[tuple[str, str, list[str]]] = []
    cur_op = ""
    cur_rel = ""
    cur_lines: list[str] = []
    saw_move_for_target = False
    ci = _is_case_insensitive_fs(repo_root) if repo_root is not None else False
    for ln in patch_text.splitlines():
        m = PATCH_FILE_RE.match(ln)
        if m:
            op = m.group(1) or m.group(2)
            raw_p = m.group(3).strip()
            rel = _resolve_rel(raw_p, cwd, repo_root, case_insensitive=ci) if (cwd and repo_root) else _norm_repo_rel(raw_p)
            if op == "Move":
                if rel == target_rel or cur_rel == target_rel or (ci and rel and rel.casefold() == target_rel.casefold()):
                    saw_move_for_target = True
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
    if saw_move_for_target:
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
            hunks: list[list[str]] = []
            cur_hunk: list[str] = []
            for ln in lines:
                if ln.startswith("@@"):
                    if cur_hunk:
                        hunks.append(cur_hunk)
                        cur_hunk = []
                    continue
                if ln.startswith(("+", "-", " ")):
                    cur_hunk.append(ln)
            if cur_hunk:
                hunks.append(cur_hunk)
            if not hunks:
                return False, ""
            for h in hunks:
                old_lines = [ln[1:] for ln in h if ln.startswith((" ", "-"))]
                new_lines = [ln[1:] for ln in h if ln.startswith((" ", "+"))]
                old_block = "\n".join(old_lines)
                new_block = "\n".join(new_lines)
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
    """If `cmd` is a single static `cat <<'EOF' > <target_rel>` overwrite, return (True, body); else (False, '')."""
    cleaned, heredocs = _parse_heredocs(cmd)
    if len(heredocs) != 1:
        return False, ""
    hd = heredocs[0]
    segs = _split_segments(cleaned)
    # Allow leading `mkdir -p ... && cat <<'EOF' > target` (Opus P2)
    non_mkdir = [s for s in segs if not re.match(r"^\s*(?:mkdir\b|true\b|:\s*$)", _strip_subshell_parens(s))]
    if len(non_mkdir) != 1:
        return False, ""
    seg = _strip_subshell_parens(re.sub(r"<<HEREDOC_\d+", " ", non_mkdir[0]))
    toks = _strip_env_and_sudo(_shlex_tokens(REDIRECT_RE.sub(" ", seg)))
    if not toks or Path(toks[0]).name != "cat":
        return False, ""
    if ">>" in _strip_quoted_text(seg):
        return False, ""
    redirs = [rm.group(1) or rm.group(2) or rm.group(3) or "" for rm in REDIRECT_RE.finditer(seg)]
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
    cur: str,
    t_s: str,
    r_s: str,
    rep_all: bool,
    start_line: object = None,
    end_line: object = None,
) -> tuple[bool, str]:
    """Perform exact (optionally 1-based line-windowed) replacement; fail-closed on missing or ambiguous match."""
    if not t_s:
        return False, ""
    has_bounds = start_line is not None or end_line is not None
    if has_bounds:
        lines = cur.splitlines(keepends=True)
        try:
            lo = max(0, int(start_line) - 1) if start_line is not None else 0
            hi = min(len(lines), int(end_line)) if end_line is not None else len(lines)
        except (TypeError, ValueError):
            return False, ""
        if lo > hi:
            return False, ""
        prefix = "".join(lines[:lo])
        window = "".join(lines[lo:hi])
        suffix = "".join(lines[hi:])
        cnt = window.count(t_s)
        if cnt == 0:
            # agy-fast auto-recovers drift if target is globally unique; otherwise fail-closed
            if cur.count(t_s) == 1:
                return True, cur.replace(t_s, r_s, 1)
            return False, ""
        if not rep_all and cnt > 1:
            return False, ""
        new_win = window.replace(t_s, r_s) if rep_all else window.replace(t_s, r_s, 1)
        return True, prefix + new_win + suffix
    cnt = cur.count(t_s)
    if cnt == 0:
        return False, ""
    if not rep_all and cnt > 1:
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
    """Simulate a tool edit against `existing_text` in memory; returns (ok, after_text), fail-closed if opaque/ambiguous."""
    ci = _is_case_insensitive_fs(repo_root) if repo_root is not None else False
    if name == "exec":
        cur = existing_text
        touched = False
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
        if _is_truthy_flag(parsed.get("Append")):
            return True, existing_text + content
        return True, content
    if name in ("Edit", "MultiEdit", "edit_file", "replace_file_content", "multi_replace_file_content") and isinstance(parsed, dict):
        cur = existing_text
        default_rep_all = name == "edit_file"
        specs: list[tuple[str, str, bool, object, object]] = []
        raw_edits = parsed.get("Edits") or parsed.get("edits") or parsed.get("ReplacementChunks")
        if isinstance(raw_edits, list) and raw_edits:
            for ed in raw_edits:
                if isinstance(ed, dict):
                    t_s = ed.get("Target") if "Target" in ed else (ed.get("old_string") if "old_string" in ed else ed.get("TargetContent"))
                    r_s = ed.get("Replacement") if "Replacement" in ed else (ed.get("new_string") if "new_string" in ed else ed.get("ReplacementContent"))
                    if not isinstance(t_s, str) or not isinstance(r_s, str):
                        return False, ""
                    rep_all = default_rep_all or _is_truthy_flag(ed.get("replace_all") or ed.get("replaceAll") or ed.get("AllowMultiple"))
                    specs.append((t_s, r_s, rep_all, ed.get("StartLine", ed.get("startLine")), ed.get("EndLine", ed.get("endLine"))))
        else:
            t_s = parsed.get("old_string") if "old_string" in parsed else (parsed.get("Target") if "Target" in parsed else parsed.get("TargetContent"))
            r_s = parsed.get("new_string") if "new_string" in parsed else (parsed.get("Replacement") if "Replacement" in parsed else parsed.get("ReplacementContent"))
            if not isinstance(t_s, str) or not isinstance(r_s, str):
                return False, ""
            rep_all = default_rep_all or _is_truthy_flag(parsed.get("replace_all") or parsed.get("replaceAll") or parsed.get("AllowMultiple"))
            specs.append((t_s, r_s, rep_all, parsed.get("StartLine", parsed.get("startLine")), parsed.get("EndLine", parsed.get("endLine"))))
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
        cur = existing_text
        touched = False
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
                    if not isinstance(h, dict):
                        return False, ""
                    t_s, r_s = h.get("target"), h.get("replacement")
                    if not isinstance(t_s, str) or not isinstance(r_s, str):
                        return False, ""
                    rep_all = _is_truthy_flag(h.get("replaceAll"))
                    ok, cur = _replace_with_optional_window(cur, t_s, r_s, rep_all, h.get("startLine"), h.get("endLine"))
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


def _meta_tamper_violation(
    name: str, args: object, existing_text: str, target_rel: str, cwd: Path | None = None, repo_root: Path | None = None
) -> str | None:
    """Return deny reason if tool call modifies protected `.openspec.yaml` keys or writes `.openspec.yaml` via shell."""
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
    """Returns (blocked, reason_detail) when an edit to a ratchet-locked delta spec adds or swaps in a new requirement."""
    ok, after_text = _simulate_file_edit(name, args, existing_text, target_rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=True)
    if not ok:
        return True, "cannot modify a `[DRAIN-ONLY]` delta spec via opaque shell command or move-patch; use structured `Edit`/`Write`"
    before_n = _count_req_headers(existing_text)
    after_n = _count_req_headers(after_text)
    if after_n > before_n:
        return True, f"cannot add new `### Requirement:` ({before_n} -> {after_n}) to `{target_rel}`"
    ref_ids = baseline_req_ids if baseline_req_ids else _extract_req_ids(existing_text)
    if ref_ids:
        new_ids = sorted(_extract_req_ids(after_text) - ref_ids)
        if new_ids:
            return True, f"cannot introduce new requirement ID(s) {', '.join(new_ids[:5])} into `{target_rel}` under `[DRAIN-ONLY]`"
    return False, ""


# ---- guard-specific path resolution & transcript helpers (shared base in _harness_common) --

def _resolve_rel(
    path_str: str, cwd: Path, repo_root: Path, *, case_insensitive: bool | None = None
) -> str | None:
    if path_str == "<inline-script-write>":
        return path_str
    expanded = _expand_tilde(path_str)
    p = Path(expanded)
    if not p.is_absolute():
        p = cwd / p
    rr = _safe_resolve(repo_root)
    if rr is None:
        return None
    rp = _safe_resolve(p)
    if rp is None:
        lex_s = posixpath.normpath(str(p).replace("\\", "/"))
        rr_s = posixpath.normpath(str(rr).replace("\\", "/"))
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
        rel = rp.relative_to(rr).as_posix()
        norm_rel = _norm_repo_rel(rel)
        ci = _is_case_insensitive_fs(rr) if case_insensitive is None else case_insensitive
        return _canonicalize_on_disk(norm_rel, rr, ci)
    except ValueError:
        return None


def _iter_transcript_tool_calls(
    entries: list[dict],
    only_current_turn: bool,
    before_current_turn: bool = False,
    skip_failed: bool = False,
) -> list[tuple[str, object]]:
    failed_ids = _collect_failed_call_ids(entries) if skip_failed else set()
    start = max((i for i, e in enumerate(entries) if _is_user_prompt(e)), default=-1)
    if before_current_turn:
        indexed = list(enumerate(entries[: start + 1])) if start >= 0 else []
    elif only_current_turn:
        indexed = list(enumerate(entries))[start + 1 :]
    else:
        indexed = list(enumerate(entries))
    calls: list[tuple[str, object]] = []
    for row_idx, e in indexed:
        etype = e.get("type")
        if etype == "assistant":
            msg = e.get("message")
            for c in (msg.get("content", []) if isinstance(msg, dict) else []) or []:
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    cid = str(c.get("id") or "")
                    if skip_failed and cid and cid in failed_ids:
                        continue
                    calls.append((str(c.get("name", "")), c.get("input")))
        elif etype == "PLANNER_RESPONSE":
            for tc_idx, tc in enumerate(e.get("tool_calls") or []):
                if isinstance(tc, dict):
                    cid = str(tc.get("id") or tc.get("call_id") or f"agy:{row_idx}:{tc_idx}")
                    if skip_failed and cid in failed_ids:
                        continue
                    calls.append((str(tc.get("name", "")), tc.get("args")))
        elif etype == "response_item":
            p = e.get("payload", {})
            if isinstance(p, dict) and p.get("type") in ("function_call", "custom_tool_call"):
                cid = str(p.get("call_id") or p.get("id") or "")
                if skip_failed and cid and cid in failed_ids:
                    continue
                calls.append((str(p.get("name", "")), p.get("arguments", p.get("input"))))
    return calls


def _load_transcript(path_str: object, max_bytes: int = TRANSCRIPT_TAIL_BYTES) -> list[dict]:
    if not isinstance(path_str, str) or not path_str.strip():
        return []
    p = Path(path_str)
    return _hc._load_transcript_entries(p) if p.is_file() else []


# ---- Active Harness spec/change helpers ----------------------------------------------------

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


def _validate_active_change(change: Path, baseline_ref: str | None = "HEAD") -> list[str]:
    mod = _load_spec_check()
    if mod is not None:
        try:
            try:
                errors, _ = mod.validate_change(change, require_signoff=True, baseline_ref=baseline_ref)
            except TypeError:
                errors, _ = mod.validate_change(change, require_signoff=True)
            return list(errors)
        except Exception as exc:
            return [f"change validation error ({type(exc).__name__}): {exc}"]
    errors: list[str] = []
    prop = change / "proposal.md"
    if not prop.is_file():
        errors.append("proposal.md is missing")
    else:
        for item in _proposal_unchecked_decisions(prop):
            errors.append(f"decision awaiting sign-off: {item}")
    return errors


def _is_legacy_stock_openspec(change: Path, repo_root: Path) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_legacy_stock_openspec"):
        return bool(mod.is_legacy_stock_openspec(change, repo_root))
    return False


def _is_grandfathered_change(change: Path, repo_root: Path, meta_written_by_agent: bool = False) -> bool:
    mod = _load_spec_check()
    if mod is not None and hasattr(mod, "is_grandfathered_change"):
        return bool(mod.is_grandfathered_change(change, repo_root, meta_written_by_agent=meta_written_by_agent))
    if meta_written_by_agent:
        return False
    meta = change / ".openspec.yaml"
    if not meta.is_file():
        return False
    return bool(re.search(r"^\s*legacy_unscoped\s*:\s*['\"]?true['\"]?\s*$", _safe_read_text(meta), re.I | re.M))


def _change_has_unchecked_tasks(change: Path) -> bool:
    files = [change / "tasks.md"] if (change / "tasks.md").is_file() else []
    tickets_dir = change / "ai-hero" / "tickets"
    if tickets_dir.is_dir():
        files.extend(sorted(tickets_dir.glob("*.md")))
    for f in files:
        try:
            for ln in _strip_markdown_fences(f.read_text(encoding="utf-8", errors="replace")).splitlines():
                if UNCHECKED_BOX_RE.match(ln):
                    return True
        except OSError:
            continue
    return False


def _active_changes(repo_root: Path, include_parked_slugs: set[str] | None = None) -> tuple[bool, list[Path]]:
    if not _is_managed_repo_dir(repo_root):
        return False, []
    return True, _discover_active_change_dirs(repo_root, include_parked_slugs=include_parked_slugs)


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
    out: list[str] = []
    skip_next = False
    after_dd = False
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


_SYSTEM_CRITICAL_ROOTS = frozenset({
    "/", "/etc", "/usr", "/bin", "/sbin", "/var", "/lib", "/lib64",
    "/System", "/Library", "/Users", "/home", "/root", "/boot", "/opt",
    "/private/etc", "/private/var",
})
_NODE_EXEC_RE = re.compile(r"\b(?:execSync|execFileSync|spawnSync|exec)\s*\(")


def _extract_node_exec_cmds(code: str) -> list[str]:
    """Extract shell commands passed to Node `child_process` exec/spawn calls (Carbon P1-4)."""
    if "child_process" not in code and not _NODE_EXEC_RE.search(code):
        return []
    js_vars = _collect_js_vars(code)
    out: list[str] = []
    for m in _NODE_EXEC_RE.finditer(code):
        arg_expr = _extract_balanced_call_arg(code, m.end())
        if not arg_expr:
            continue
        first_arg = arg_expr
        quote: str | None = None
        esc, depth = False, 0
        for i, c in enumerate(arg_expr):
            if quote:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == quote:
                    quote = None
            elif c in ('"', "'", "`"):
                quote = c
            elif c in "([{":
                depth += 1
            elif c in ")]}":
                depth = max(0, depth - 1)
            elif c == "," and depth == 0:
                first_arg = arg_expr[:i].strip()
                break
        val = _eval_js_str_expr(first_arg, js_vars)
        if val:
            out.append(val)
    return out


def _read_local_sql_file(raw_p: str, base_cwd: Path) -> str:
    p = Path(_expand_tilde(raw_p))
    if not p.is_absolute():
        p = base_cwd / p
    try:
        if _safe_is_file(p) and p.stat().st_size <= 512_000:
            return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        pass
    return ""


def _path_covers_repo_root(raw_p: str, base_cwd: Path, repo_root: Path) -> bool:
    if raw_p in (".", "./", ":/", ":", "*"):
        return True
    p = Path(_expand_tilde(raw_p))
    if not p.is_absolute():
        p = base_cwd / p
    rp = _safe_resolve(p)
    rr = _safe_resolve(repo_root)
    if rp is None or rr is None:
        return False
    if rp == rr:
        return True
    try:
        rr.relative_to(rp)
        return True
    except ValueError:
        return False


def _check_global_cmd(cmd: str, repo_root: Path, cwd: Path | None = None, _depth: int = 0) -> str | None:
    """Normalized Rule 1 checker: expands vars/exports/loops/cwd & unwraps wrappers before checking 4 core invariants."""
    if _depth > 3:
        return None
    marked, heredocs = _parse_heredocs(cmd)
    hd_by_idx = {hd["idx"]: hd for hd in heredocs}
    cur_cwd = cwd or repo_root
    dir_stack: list[Path] = []
    dirty_cache: list[bool] = []
    home_res = _safe_resolve(Path.home())
    global_vars: dict[str, str] = {"HOME": str(Path.home())}
    loop_vars: dict[str, list[str]] = {}
    scope_stack: list[tuple[Path, list[Path], dict[str, str], dict[str, list[str]]]] = []

    def _has_dirty() -> bool:
        if not dirty_cache:
            d = _git_dirty_files(repo_root)
            dirty_cache.append(bool(d))
        return dirty_cache[0]

    def _expand_toks(raw_list: list[str]) -> list[str]:
        out_t: list[str] = []
        for t in raw_list:
            for ev in _expand_shell_vars(t, global_vars, loop_vars):
                out_t.append(_expand_tilde(ev))
        return out_t

    def _is_catastrophic_dir_target(raw_t: str) -> bool:
        for cand in _expand_shell_vars(raw_t, global_vars, loop_vars):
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
                p_t = cur_cwd / p_t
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
        return False

    def _inspect_python_code(py_code: str) -> str | None:
        py_info = extract_python_ast_info(py_code, cwd=cur_cwd, repo_root=repo_root)
        if py_info is None:
            return None
        _py_writes, py_sub_cmds, py_dels = py_info
        for sub_c, sub_cwd in py_sub_cmds:
            err = _check_global_cmd(sub_c, repo_root, cwd=sub_cwd or cur_cwd, _depth=_depth + 1)
            if err:
                return err
        for del_t in py_dels:
            if _is_catastrophic_dir_target(del_t):
                return f"Blocked: catastrophic recursive delete `{del_t}` in Python script requires explicit human confirmation."
            if _is_secret_path(del_t):
                return f"Blocked: deleting secret/key file `{del_t}` in Python script is forbidden."
        return None

    prev_piped_seg = ""
    prev_sep = ""
    for raw_seg, enters, exits, sep_after in _split_segments_with_scopes(marked):
        for _ in range(enters):
            scope_stack.append((cur_cwd, list(dir_stack), dict(global_vars), dict(loop_vars)))
        try:
            seg = _strip_subshell_parens(raw_seg)
            if not seg:
                prev_sep = sep_after
                continue
            seg_hd_ids = re.findall(r"<<HEREDOC_(\d+)", seg)
            seg_clean = re.sub(r"<<HEREDOC_\d+", " ", seg)

            m_for = re.match(r"^\s*for\s+([A-Za-z_][A-Za-z0-9_]*)\s+in\s+(.+)$", seg_clean)
            if m_for:
                loop_vars[m_for.group(1)] = _expand_toks(_shlex_tokens(m_for.group(2)))
                prev_piped_seg = seg_clean
                prev_sep = sep_after
                continue

            raw_toks_g = _shlex_tokens(seg_clean)
            if _consume_var_assignments(raw_toks_g, global_vars):
                prev_piped_seg = seg_clean
                prev_sep = sep_after
                continue

            for sub_cmd in _extract_cmd_substitutions(seg_clean):
                err = _check_global_cmd(sub_cmd, repo_root, cwd=cur_cwd, _depth=_depth + 1)
                if err:
                    return err

            seg_vars = dict(global_vars)
            for rt in raw_toks_g:
                if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", rt):
                    break
                k, _, v = rt.partition("=")
                if "$(" not in v and "`" not in v:
                    seg_vars[k] = _expand_tilde(_expand_shell_vars(v, seg_vars, loop_vars)[0])
            tokens = _strip_env_and_sudo(raw_toks_g)
            prog = Path(tokens[0]).name if tokens else ""
            raw_rest = tokens[1:] if tokens else []
            rest: list[str] = []
            for t in raw_rest:
                for ev in _expand_shell_vars(t, seg_vars, loop_vars):
                    rest.append(_expand_tilde(ev))
            exp_tokens = [tokens[0], *rest] if tokens else []

            if prog in ("cd", "pushd"):
                if prog == "pushd":
                    dir_stack.append(cur_cwd)
                pos_cd = _non_flag_args(rest)
                if not pos_cd:
                    cur_cwd = Path.home()
                elif "$" not in pos_cd[0]:
                    p_d = Path(pos_cd[0])
                    cur_cwd = p_d if p_d.is_absolute() else (cur_cwd / p_d)
                prev_piped_seg = seg_clean
                prev_sep = sep_after
                continue
            if prog == "popd":
                if dir_stack:
                    cur_cwd = dir_stack.pop()
                prev_piped_seg = seg_clean
                prev_sep = sep_after
                continue

            for hd_id in seg_hd_ids:
                hd = hd_by_idx.get(hd_id)
                if not hd:
                    continue
                if prog in SHELL_PROGS:
                    err = _check_global_cmd(hd["body"], repo_root, cwd=cur_cwd, _depth=_depth + 1)
                    if err:
                        return err
                elif prog.startswith("python"):
                    err = _inspect_python_code(hd["body"])
                    if err:
                        return err
                elif prog == "node":
                    for n_cmd in _extract_node_exec_cmds(hd["body"]):
                        err = _check_global_cmd(n_cmd, repo_root, cwd=cur_cwd, _depth=_depth + 1)
                        if err:
                            return err

            if prog.startswith("python"):
                for idx_c, tok in enumerate(raw_rest):
                    if (tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:])) and idx_c + 1 < len(raw_rest):
                        err = _inspect_python_code(raw_rest[idx_c + 1])
                        if err:
                            return err
                        break
            elif prog == "node":
                for idx_e, tok in enumerate(raw_rest):
                    if tok in ("-e", "--eval") and idx_e + 1 < len(raw_rest):
                        for n_cmd in _extract_node_exec_cmds(raw_rest[idx_e + 1]):
                            err = _check_global_cmd(n_cmd, repo_root, cwd=cur_cwd, _depth=_depth + 1)
                            if err:
                                return err
                        break

            for nested in _extract_nested_shell_scripts(exp_tokens):
                err = _check_global_cmd(nested, repo_root, cwd=cur_cwd, _depth=_depth + 1)
                if err:
                    return err

            if prog == "rm":
                is_rec = any(
                    t == "--recursive" or (t.startswith("-") and not t.startswith("--") and ("r" in t[1:] or "R" in t[1:]))
                    for t in rest
                )
                if is_rec:
                    for raw_t in _non_flag_args(rest):
                        if _is_catastrophic_dir_target(raw_t):
                            return f"Blocked: catastrophic recursive delete `{raw_t}` requires explicit human confirmation."
            if prog == "shred":
                for raw_t in _non_flag_args(rest):
                    if _is_secret_path(raw_t) or _is_catastrophic_dir_target(raw_t):
                        return f"Blocked: `shred` on protected target `{raw_t}` is forbidden."
            if prog == "find" and "-delete" in rest:
                for fr in _find_roots_before_predicates(rest):
                    if _is_catastrophic_dir_target(fr):
                        return f"Blocked: catastrophic `find {fr} -delete` requires explicit human confirmation."

            if prog == "dropdb" or (prog == "mysqladmin" and "drop" in _non_flag_args(rest)):
                return f"Blocked: `{prog}` permanently destroys a database; ask the user for explicit confirmation first."
            if prog in ("psql", "mysql", "mariadb", "sqlite3", "mongosh", "mongo", "clickhouse-client", "cockroach"):
                sql_parts: list[str] = [" ".join(rest)]
                for idx_f, tok in enumerate(rest):
                    if tok in ("-f", "--file") and idx_f + 1 < len(rest):
                        sql_parts.append(_read_local_sql_file(rest[idx_f + 1], cur_cwd))
                    elif tok.startswith("--file=") and len(tok) > 7:
                        sql_parts.append(_read_local_sql_file(tok.split("=", 1)[1], cur_cwd))
                if prev_sep == "|" and prev_piped_seg:
                    sql_parts.append(prev_piped_seg)
                    up_toks = _strip_env_and_sudo(_shlex_tokens(prev_piped_seg))
                    if up_toks and Path(up_toks[0]).name == "cat":
                        for cat_f in _non_flag_args(_expand_toks(up_toks[1:])):
                            sql_parts.append(_read_local_sql_file(cat_f, cur_cwd))
                uq_sql = _strip_quoted_text(seg_clean)
                for m_in in INPUT_REDIRECT_RE.finditer(seg_clean):
                    if m_in.start() < len(uq_sql) and uq_sql[m_in.start()] == " ":
                        continue
                    in_raw = (m_in.group(1) or m_in.group(2) or m_in.group(3) or "").strip("'\"")
                    if in_raw:
                        sql_parts.append(_read_local_sql_file(_expand_toks([in_raw])[0], cur_cwd))
                for h_id in seg_hd_ids:
                    if h_id in hd_by_idx:
                        sql_parts.append(hd_by_idx[h_id]["body"])
                if re.search(r"\b(?:DROP\s+(?:DATABASE|SCHEMA|TABLE)|TRUNCATE\s+TABLE)\b|dropDatabase\s*\(", "\n".join(sql_parts), re.I):
                    return f"Blocked: destructive database statement in `{prog}` requires explicit human confirmation."

            if prog in ("docker", "docker-compose", "podman", "podman-compose"):
                dk_pos: list[str] = []
                i_dk = 0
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
                    down_idx = next((i for i, t in enumerate(rest) if t == "down"), -1)
                    after_down = rest[down_idx + 1 :] if down_idx >= 0 else []
                    if any(
                        t in ("-v", "--volumes")
                        or (t.startswith("--volumes=") and t.split("=", 1)[1].lower() not in ("false", "0", "no"))
                        or (t.startswith("-") and not t.startswith("--") and "v" in t[1:])
                        for t in after_down
                    ):
                        return "Blocked: `docker compose down -v` destroys database/service volumes; ask the user for explicit confirmation first."
                elif len(dk_pos) >= 2 and dk_pos[0] == "volume" and dk_pos[1] in ("rm", "prune"):
                    return f"Blocked: `{prog} volume {dk_pos[1]}` permanently deletes volumes; ask the user for explicit confirmation first."
                elif len(dk_pos) >= 2 and dk_pos[0] == "system" and dk_pos[1] == "prune" and any(
                    t == "--volumes" or (t.startswith("--volumes=") and t.split("=", 1)[1].lower() not in ("false", "0", "no"))
                    for t in rest
                ):
                    return f"Blocked: `{prog} system prune --volumes` permanently deletes volumes; ask the user for explicit confirmation first."

            sub = _git_subcommand_with_cwd(exp_tokens, cur_cwd)
            prev_piped_seg = seg_clean
            prev_sep = sep_after
            if sub:
                sub_name, sub_args, git_cwd = sub
                eff_git_cwd = git_cwd or cur_cwd
                if sub_name in ("add", "stage"):
                    pos_add = _non_flag_args(sub_args)
                    is_force_add = any(t == "--force" or _short_opt_has_flag(t, "f") for t in sub_args)
                    if is_force_add and any(_is_secret_path(p) for p in pos_add):
                        return "Blocked: force-staging secret/key file(s) (`git add -f .env`/keys) is forbidden."
                    if any(
                        _is_all_flag(t) or t == "--update" or _short_opt_has_flag(t, "A") or _short_opt_has_flag(t, "u")
                        for t in sub_args
                    ) or any(_path_covers_repo_root(p, eff_git_cwd, repo_root) for p in pos_add):
                        return "Blocked: bulk `git add`/`stage` (`-A`, `--all`, `-u`, `--update`, `.`, `..`, `:/`, `*`) is forbidden; stage explicit files for this task only."
                if sub_name == "commit":
                    if any(_is_all_flag(t) or _short_opt_has_flag(t, "a", value_opts="mFCcuSt") for t in sub_args) or any(
                        p in (".", "./", ":/", "*") for p in _commit_positional_args(sub_args)
                    ):
                        return "Blocked: bulk `git commit -a/--all/.` is forbidden; stage explicit files for this task only."
                if sub_name == "reset" and "--hard" in sub_args and _has_dirty():
                    return "Blocked: `git reset --hard` would destroy uncommitted work; ask the user for explicit confirmation first."
                if sub_name == "clean":
                    is_dry = any(t in ("-n", "--dry-run") or _short_opt_has_flag(t, "n") for t in sub_args)
                    is_force = any(t == "--force" or _short_opt_has_flag(t, "f") for t in sub_args)
                    deletes_ignored = any(_short_opt_has_flag(t, "X") or _short_opt_has_flag(t, "x") for t in sub_args)
                    if is_force and not is_dry and (_has_dirty() or deletes_ignored):
                        return "Blocked: `git clean -f` (especially `-X`/`-x`) would permanently delete untracked/ignored files (such as `.env`); ask the user for explicit confirmation first."
                if sub_name == "checkout" and not any(t in ("-b", "-B", "--orphan") for t in sub_args):
                    pos_co = sub_args[sub_args.index("--") + 1 :] if "--" in sub_args else _non_flag_args(sub_args)
                    if any(p in (".", "./", ":/") for p in pos_co) and _has_dirty():
                        return "Blocked: `git checkout .` would discard uncommitted changes across the tree; revert explicit file path(s) only."
                if sub_name == "restore":
                    staged_only = any(t in ("--staged", "-S") for t in sub_args) and not any(t in ("--worktree", "-W") for t in sub_args)
                    pos_rs = sub_args[sub_args.index("--") + 1 :] if "--" in sub_args else _non_flag_args(sub_args)
                    if not staged_only and any(p in (".", "./", ":/") for p in pos_rs) and _has_dirty():
                        return "Blocked: `git restore .` would discard uncommitted changes across the tree; restore explicit file path(s) only."
                if sub_name == "stash" and "clear" in _non_flag_args(sub_args) and _git_has_stash(repo_root):
                    return "Blocked: `git stash clear` permanently drops all stashes; ask the user for explicit confirmation first."
        finally:
            for _ in range(exits):
                if scope_stack:
                    cur_cwd, dir_stack, global_vars, loop_vars = scope_stack.pop()

    if _is_force_push_to_protected(cmd, repo_root, cwd=cwd):
        return "Blocked: force-pushing, deleting, or mirroring main/master requires explicit human confirmation."
    return None


def _check_global_guardrails(tool_name: str, tool_input: object, repo_root: Path, cwd: Path | None = None) -> str | None:
    for cmd, cmd_cwd in _extract_shell_commands_with_cwd(tool_name, tool_input, base_cwd=cwd):
        err = _check_global_cmd(cmd, repo_root, cwd=cmd_cwd)
        if err:
            return err
    for _, target in _extract_edit_targets(tool_name, tool_input, cwd=cwd, repo_root=repo_root):
        if _is_secret_path(target):
            return f"Blocked: modifying secret/key file `{target}` directly is forbidden."
        if target != "<inline-script-write>":
            p = Path(_expand_tilde(target))
            if not p.is_absolute() and cwd is not None:
                p = cwd / p
            rp = _safe_resolve(p)
            if rp is not None and _is_secret_path(str(rp)):
                return f"Blocked: target `{target}` resolves to secret/key file `{rp.name}`, which is forbidden."
    return None


def _is_git_commit_call(name: str, args: object) -> bool:
    for cmd in _extract_shell_commands(name, args):
        marked, _ = _parse_heredocs(cmd)
        for raw_seg in _split_segments(marked):
            sub = _git_subcommand(_strip_env_and_sudo(_shlex_tokens(_strip_subshell_parens(raw_seg))))
            if sub and sub[0] == "commit":
                return True
    return False


def _extract_git_head_revert_paths(
    name: str, args: object, cwd: Path | None = None, repo_root: Path | None = None
) -> tuple[bool, set[str]]:
    """Return (is_only_head_reverts, reverted_repo_rels) for `git checkout -- <paths>` / `git restore <paths>`."""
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
            prog = Path(tokens[0]).name
            if prog == "cd":
                pos_cd = _non_flag_args(tokens[1:])
                if pos_cd and "$" not in pos_cd[0]:
                    p_d = Path(_expand_tilde(pos_cd[0]))
                    cur_cwd = p_d if p_d.is_absolute() else ((cur_cwd / p_d) if cur_cwd else p_d)
                continue
            rev_paths, g_cwd = _extract_git_head_revert_paths_from_tokens(tokens, cur_cwd)
            if rev_paths:
                for raw_p in rev_paths:
                    if raw_p and "$" not in raw_p and (not _has_glob_meta(raw_p) or _is_literal_bracket_route(raw_p, g_cwd or cur_cwd)):
                        r = _resolve_rel(raw_p, g_cwd or cur_cwd or Path.cwd(), repo_root, case_insensitive=ci) if repo_root else _norm_repo_rel(raw_p)
                        if r and r != "<inline-script-write>":
                            reverted.add(r)
                continue
            # Any non-revert mutating segment invalidates `only_reverts`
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
    """Locate the exact change directory named by `rel` (preventing cross-layout slug shadowing)."""
    m = _rx_match(CHANGE_DIR_PREFIX_RE, rel, ci)
    if m:
        exact_prefix = m.group(1)
        slug = m.group(2)
        cand = repo_root / exact_prefix
        if _safe_is_dir(cand):
            return cand, exact_prefix
        return cand, exact_prefix
    m_any = _rx_search(CHANGE_ANY_ARTIFACT_RE, rel, ci)
    if m_any:
        slug = m_any.group(1)
        found = _find_change_dir_by_slug(repo_root, slug)
        return found, slug
    return None, ""


# ---- main evaluation -----------------------------------------------------------------------

def _latest_user_turn_fingerprint(entries: list[dict], fallback: str = "") -> str:
    """Stable per-turn fingerprint from the latest user prompt's own UUID/timestamp/text (immune to 4 MB window slides)."""
    for e in reversed(entries):
        if not _is_user_prompt(e):
            continue
        parts: list[str] = []
        for k in ("uuid", "promptId", "id", "timestamp", "created_at", "step_index"):
            v = e.get(k)
            if v is not None and str(v):
                parts.append(f"{k}={v}")
        if not parts:
            parts.append(json.dumps(e, sort_keys=True)[:512])
        return "|".join(parts)
    return fallback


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
    gdir: Path | None,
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
    last_user_fallback = str(payload.get("lastUserInput") or "") if is_agy else ""
    if session_id and not turn_id:
        fp = _latest_user_turn_fingerprint(entries, fallback=last_user_fallback)
        if fp:
            turn_id = hashlib.sha256(fp.encode("utf-8")).hexdigest()[:12]
    turn_key = f"turn:{repo_root}:{session_id}:{turn_id}" if (session_id and turn_id) else ""
    sess_key = f"sess:{repo_root}:{session_id}" if session_id else ""

    # Snapshot session baseline_dirty & baseline_head early so Stop-time git reconciliation covers commits & edits
    if sess_key:
        srec_init = _read_receipt(gdir, sess_key)
        srec_changed = False
        if "baseline_dirty" not in srec_init:
            d0 = _git_dirty_files(repo_root)
            if d0 is not None:
                srec_init["baseline_dirty"] = sorted(d0)
                srec_changed = True
        if "baseline_head" not in srec_init:
            h0 = _git_head_sha(repo_root)
            if h0:
                srec_init["baseline_head"] = h0
                srec_changed = True
        if srec_changed:
            _write_receipt(gdir, sess_key, srec_init)
    sess_base_head: str | None = str(_read_receipt(gdir, sess_key).get("baseline_head") or "") or "HEAD" if sess_key else "HEAD"

    # Collect same-turn created change slugs from receipt + current-turn transcript
    same_turn_created: set[str] = set(_read_receipt(gdir, turn_key).get("created_proposals", []))
    preexisting_slugs: set[str] = set(_read_receipt(gdir, turn_key).get("preexisting_proposals", []))
    preexisting_slugs.update(_read_receipt(gdir, sess_key).get("preexisting_proposals", []))
    same_turn_parked: set[str] = set(_read_receipt(gdir, turn_key).get("parked_changes", []))
    same_turn_meta_written: set[str] = set(_read_receipt(gdir, turn_key).get("meta_written", []))

    def _ch_key(ch: Path) -> str:
        rr = _safe_resolve(repo_root)
        cr = _safe_resolve(ch)
        if rr is not None and cr is not None:
            try:
                return cr.relative_to(rr).as_posix()
            except ValueError:
                pass
        return ch.name

    prior_changes: set[str] = set()
    if entries:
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
        for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=True, skip_failed=True):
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
                        same_turn_parked.add(slug)
                        if ck:
                            same_turn_parked.add(ck)
                    if t_name in EXEC_TOOLS or _is_mcp_run_checks(t_name):
                        same_turn_meta_written.add(slug)
                        if ck:
                            same_turn_meta_written.add(ck)
                if _rx_search(CHANGE_NON_LOCKING_ARTIFACT_RE, r, ci):
                    if ch_dir and _safe_is_file(ch_dir / "proposal.md") and slug not in same_turn_created and ck not in same_turn_created:
                        continue
                if _rx_search(CHANGE_PROPOSAL_RE, r, ci) and _adds_unchecked_dec(t_name, t_args):
                    same_turn_created.add(slug)
                    if ck:
                        same_turn_created.add(ck)
                elif mode == "create" or (t_name in EXEC_TOOLS and mode != "delete"):
                    existed_before = slug in prior_changes or ck in prior_changes or slug in preexisting_slugs or ck in preexisting_slugs or _git_file_exists_in_head(repo_root, r)
                    if not existed_before:
                        same_turn_created.add(slug)
                        if ck:
                            same_turn_created.add(ck)

    _emergency_checked: list[bool] = []

    def _has_valid_emergency() -> bool:
        if _emergency_checked:
            return _emergency_checked[0]
        if not _safe_is_dir(repo_root / ".harness" / "emergency"):
            _emergency_checked.append(False)
            return False
        agent_emergencies: set[str] = set()
        if entries:
            for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=False, skip_failed=True):
                for _, raw_p in _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root):
                    r = _resolve_rel(raw_p, cwd, repo_root, case_insensitive=ci)
                    if r and _rx_search(EMERGENCY_FILE_RE, r, ci):
                        agent_emergencies.add(r)
        for rk in (k for k in (turn_key, sess_key) if k):
            agent_emergencies.update(_read_receipt(gdir, rk).get("created_emergencies", []))
        res = _emergency_active(repo_root, agent_emergencies, has_turn_context=bool(entries or turn_key))
        _emergency_checked.append(res)
        return res

    # Track current call's metadata writes (emergency, proposal, .openspec.yaml, change artifacts, drain-only ratchet)
    for mode, raw_target in targets:
        rel = _resolve_rel(raw_target, cwd, repo_root, case_insensitive=ci)
        if not rel:
            continue
        if rel == "<inline-script-write>":
            continue
        if _rx_search(EMERGENCY_FILE_RE, rel, ci):
            for rk in (k for k in (turn_key, sess_key) if k):
                rec = _read_receipt(gdir, rk)
                rec["created_emergencies"] = sorted(set(rec.get("created_emergencies", [])) | {rel})
                _write_receipt(gdir, rk, rec)
            continue

        # Carbon P0-2 / Opus P1-5: Archived changes are immutable history (only standard whole-package archive mv allowed)
        if mode != "archive" and _rx_search(ARCHIVE_ANY_PATH_RE, rel, ci):
            return _deny(
                is_agy,
                f"Blocked: `{rel}` is inside `changes/archive/`, which is immutable history; "
                "cannot create, edit, or delete archived change artifacts directly.",
                is_claude=is_claude,
            )

        m_meta = _rx_search(CHANGE_META_RE, rel, ci)
        if m_meta:
            slug = m_meta.group(1)
            ch_dir, ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            abs_meta = repo_root / rel
            existing_meta = _safe_read_text(abs_meta) if _safe_is_file(abs_meta) else ""
            if mode == "delete":
                before_meta = _parse_meta_text(existing_meta)
                if before_meta.get("legacy_unscoped") is not None or before_meta.get("max_deltas") is not None or before_meta.get("created") not in (None, ""):
                    return _deny(
                        is_agy,
                        f"Blocked: cannot delete `{rel}` while it holds protected metadata (`legacy_unscoped`/`max_deltas`/`created`).",
                        is_claude=is_claude,
                    )
            else:
                meta_err = _meta_tamper_violation(tool_name, tool_input, existing_meta, rel, cwd=cwd, repo_root=repo_root)
                if meta_err:
                    same_turn_meta_written.add(slug)
                    if ck:
                        same_turn_meta_written.add(ck)
                    if turn_key:
                        rec = _read_receipt(gdir, turn_key)
                        rec["meta_written"] = sorted(set(rec.get("meta_written", [])) | {slug, ck})
                        _write_receipt(gdir, turn_key, rec)
                    return _deny(is_agy, meta_err, is_claude=is_claude)
            if _sets_parked_phase(tool_name, tool_input):
                if ch_dir and _proposal_unchecked_decisions(ch_dir / "proposal.md"):
                    if turn_key:
                        rec = _read_receipt(gdir, turn_key)
                        rec["parked_changes"] = sorted(set(rec.get("parked_changes", [])) | {slug, ck})
                        _write_receipt(gdir, turn_key, rec)
                    return _deny(
                        is_agy,
                        f"Blocked: cannot self-park `changes/{slug}/` while `proposal.md` still has unchecked `[DEC-NN]` items.",
                        is_claude=is_claude,
                    )
                if ch_dir and _safe_is_dir(ch_dir) and _change_has_unchecked_tasks(ch_dir) and not _has_valid_emergency():
                    if turn_key:
                        rec = _read_receipt(gdir, turn_key)
                        rec["parked_changes"] = sorted(set(rec.get("parked_changes", [])) | {slug, ck})
                        _write_receipt(gdir, turn_key, rec)
                    return _deny(
                        is_agy,
                        f"Blocked: cannot self-park in-progress `changes/{slug}/` while tasks remain unfinished; "
                        "only a human may set `phase: parked`.",
                        is_claude=is_claude,
                    )

        m_delta = _rx_search(CHANGE_DELTA_SPEC_RE, rel, ci)
        m_delta_dir = _rx_search(CHANGE_DELTA_SPECS_DIR_RE, rel, ci) if not m_delta else None
        if (m_delta or m_delta_dir) and mode != "delete":
            slug = (m_delta or m_delta_dir).group(1)
            ch_dir, _ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            if ch_dir and not _has_valid_emergency():
                cap_st = _change_capacity_status(ch_dir, baseline_ref=sess_base_head) if _safe_is_dir(ch_dir) else {}
                abs_delta = repo_root / rel
                if cap_st.get("ratchet_locked"):
                    if m_delta_dir:
                        return _deny(
                            is_agy,
                            f"Blocked ([DRAIN-ONLY] ratchet): `changes/{slug}/` exceeds scope/age limits; "
                            f"cannot copy/write into `{rel}`. Split new capabilities into a separate `changes/<new-slug>/`.",
                            is_claude=is_claude,
                        )
                    if not _safe_is_file(abs_delta):
                        return _deny(
                            is_agy,
                            f"Blocked ([DRAIN-ONLY] ratchet): `changes/{slug}/` exceeds scope/age limits; "
                            f"cannot create new capability spec `{rel}`. Split new scope into a separate `changes/<new-slug>/`.",
                            is_claude=is_claude,
                        )
                    existing_delta = _safe_read_text(abs_delta)
                    base_ids = set(cap_st.get("base_req_ids") or [])
                    blocked_r, detail_r = _ratchet_adds_requirement(
                        tool_name, tool_input, existing_delta, rel, cwd=cwd, repo_root=repo_root,
                        baseline_req_ids=base_ids or None,
                    )
                    if blocked_r:
                        return _deny(
                            is_agy,
                            f"Blocked ([DRAIN-ONLY] ratchet): `changes/{slug}/` exceeds scope/age limits; {detail_r}. "
                            "Only fixes to existing wording/scenarios, code completion, `tasks.md` updates, and `merge --write` are allowed.",
                            is_claude=is_claude,
                        )
                elif m_delta and not cap_st.get("legacy_unscoped") and not cap_st.get("hist_over"):
                    # Carbon Design #3: Block single-shot Write creating >max_deltas_limit reqs or >4 caps on a new package
                    existing_delta = _safe_read_text(abs_delta) if _safe_is_file(abs_delta) else ""
                    ok_sim, after_txt = _simulate_file_edit(tool_name, tool_input, existing_delta, rel, cwd=cwd, repo_root=repo_root, allow_static_heredoc=True)
                    if ok_sim:
                        cur_total = int(cap_st.get("reqs") or 0)
                        max_lim = int(cap_st.get("max_deltas_limit") or 24)
                        proj_total = cur_total - _count_req_headers(existing_delta) + _count_req_headers(after_txt)
                        if proj_total > max_lim:
                            return _deny(
                                is_agy,
                                f"Blocked (scope limit): writing `{rel}` would push `changes/{slug}/` to {proj_total} requirements "
                                f"(hard limit {max_lim}). Split into smaller focused changes.",
                                is_claude=is_claude,
                            )
                        cur_caps = int(cap_st.get("caps") or 0)
                        if not _safe_is_file(abs_delta) and (cur_caps + 1) > 4:
                            return _deny(
                                is_agy,
                                f"Blocked (scope limit): creating `{rel}` would push `changes/{slug}/` to {cur_caps + 1} capabilities "
                                "(hard limit 4). Split into focused capability changes.",
                                is_claude=is_claude,
                            )

        m_any = _rx_search(CHANGE_ANY_ARTIFACT_RE, rel, ci)
        if m_any and mode in ("delete", "archive"):
            slug = m_any.group(1)
            ch_dir, _ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            if ch_dir and _safe_is_dir(ch_dir) and _proposal_unchecked_decisions(ch_dir / "proposal.md"):
                return _deny(
                    is_agy,
                    f"Blocked: cannot delete/archive `changes/{slug}/` while `proposal.md` has unchecked `[DEC-NN]` items.",
                    is_claude=is_claude,
                )
        if mode == "archive":
            ch_dir, _ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            if ch_dir and _safe_is_dir(ch_dir):
                for md_f in sorted(ch_dir.glob("*.md")):
                    if re.search(r"\bESCALATE\b", _strip_markdown_fences(_safe_read_text(md_f))):
                        return _deny(
                            is_agy,
                            f"Blocked: cannot archive `changes/{ch_dir.name}/` while `{md_f.name}` still contains `ESCALATE`.",
                            is_claude=is_claude,
                        )
            continue

        m_prop = _rx_search(CHANGE_PROPOSAL_RE, rel, ci)
        if m_prop:
            slug = m_prop.group(1)
            _ch_dir, ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            abs_prop = repo_root / rel
            existed_on_disk = _safe_is_file(abs_prop)
            existing_text = _safe_read_text(abs_prop) if existed_on_disk else ""
            creating_new = (mode != "delete" and not existed_on_disk) or (mode == "create" and tool_name == "apply_patch")
            adding_dec = _adds_unchecked_dec(tool_name, tool_input, existing_text, rel, cwd=cwd, repo_root=repo_root)
            # Record state BEFORE any warn-mode return so same-turn lock stays intact!
            if creating_new or adding_dec:
                same_turn_created.add(slug)
                if ck:
                    same_turn_created.add(ck)
                if turn_key:
                    rec = _read_receipt(gdir, turn_key)
                    rec["created_proposals"] = sorted(set(rec.get("created_proposals", [])) | {slug, ck})
                    _write_receipt(gdir, turn_key, rec)
            elif existed_on_disk:
                for rk in (k for k in (turn_key, sess_key) if k):
                    rec = _read_receipt(gdir, rk)
                    rec["preexisting_proposals"] = sorted(set(rec.get("preexisting_proposals", [])) | {slug, ck})
                    _write_receipt(gdir, rk, rec)
            if _checks_off_or_deletes_dec(
                tool_name, tool_input, existing_text, existed_on_disk=existed_on_disk,
                target_rel=rel, cwd=cwd, repo_root=repo_root,
            ):
                if not existed_on_disk or slug in same_turn_created or ck in same_turn_created:
                    return _deny(
                        is_agy,
                        f"Blocked: cannot pre-check, check off, or remove `[DEC-NN]` in `{rel}` in the same turn it was created. "
                        "Halt and let the human review and reply in the next turn first.",
                        is_claude=is_claude,
                    )
        elif m_any and mode != "delete":
            slug = m_any.group(1)
            ch_dir, ck = _resolve_change_dir_from_rel(repo_root, rel, ci)
            # Creating handoff.md / learnings.md / workers/*.md / design.md inside an ALREADY-existing change MUST NOT lock it!
            proposal_already_exists = bool(ch_dir and _safe_is_file(ch_dir / "proposal.md") and slug not in same_turn_created and ck not in same_turn_created)
            if not _safe_exists(repo_root / rel) and not (proposal_already_exists and _rx_search(CHANGE_NON_LOCKING_ARTIFACT_RE, rel, ci)):
                same_turn_created.add(slug)
                if ck:
                    same_turn_created.add(ck)
                if turn_key:
                    rec = _read_receipt(gdir, turn_key)
                    rec["created_proposals"] = sorted(set(rec.get("created_proposals", [])) | {slug, ck})
                    _write_receipt(gdir, turn_key, rec)

    # Re-discover active changes (including any parked in this turn so self-parking cannot bypass Rule 3)
    managed, active = _active_changes(repo_root, include_parked_slugs=same_turn_parked)

    # Dynamic/unbounded inline script writes (or symlink-loop / ENAMETOOLONG targets) cannot bypass managed-repo guards
    resolved_rels = [_resolve_rel(raw_t, cwd, repo_root, case_insensitive=ci) for _, raw_t in targets]
    if managed and not _has_valid_emergency() and any(r == "<inline-script-write>" for r in resolved_rels):
        return _deny(
            is_agy,
            "Blocked: dynamic, unexpandable, or unresolvable shell/script write (<inline-script-write>) cannot be statically bounded to "
            "File Plan, living-spec, or metadata rules. Use explicit literal paths or structured edit tools.",
            is_claude=is_claude,
        )

    # H1: Block direct edits/deletes/copies to living specs (`specs/<cap>/spec.md` or capability dirs) while any active change is in flight
    if managed and active and not _has_valid_emergency():
        for mode, raw_target in targets:
            rel = _resolve_rel(raw_target, cwd, repo_root, case_insensitive=ci)
            if not rel:
                continue
            low_rel = rel.lower()
            is_index_md = low_rel in ("specs/index.md", "openspec/specs/index.md")
            is_living_dir = bool(
                not is_index_md
                and _rx_match(LIVING_SPEC_DIR_RE, rel, ci)
                and (mode == "delete" or tool_name in EXEC_TOOLS or _is_mcp_run_checks(tool_name))
            )
            if _rx_search(LIVING_SPEC_PATH_RE, rel, ci) or is_living_dir:
                slugs_str = ", ".join(f"`changes/{ch.name}/`" for ch in active)
                return _deny(
                    is_agy,
                    f"Blocked: cannot directly modify living spec `{rel}` while active change(s) ({slugs_str}) are in flight. "
                    "Update the delta under `changes/<slug>/specs/` and run `spec_check.py merge --write`.",
                    is_claude=is_claude,
                )

    srec_cap = _read_receipt(gdir, sess_key) if sess_key else {}
    captured_outs = set(srec_cap.get("captured_output_files", []))
    prod_targets_tier0: list[str] = []
    prod_targets_strict: list[str] = []
    for t_mode, raw_target in targets:
        rel = _resolve_rel(raw_target, cwd, repo_root, case_insensitive=ci)
        if not rel:
            continue
        # Opus P1-2: Deleting a session-captured output file (e.g., `rm out.txt` / `rm custom.txt`) is allowed in both Tier 0 and Tier 1
        if t_mode == "delete" and rel in captured_outs:
            continue
        if _is_production_source(rel, allow_companion_configs=True, repo_root=repo_root):
            prod_targets_tier0.append(rel)
        if _is_production_source(rel, allow_companion_configs=False, repo_root=repo_root):
            prod_targets_strict.append(rel)
    if not prod_targets_strict or not managed:
        return _allow(is_agy)

    if _has_valid_emergency():
        return _allow(is_agy)

    # Opus P1-1: During an active git merge/rebase/cherry-pick, allow resolving conflicted (unmerged) files
    if _git_in_progress_op(repo_root) in ("merge", "rebase", "cherry-pick"):
        unmerged = _git_unmerged_files(repo_root)
        if unmerged and prod_targets_tier0 and all(r in unmerged for r in prod_targets_tier0):
            return _allow(is_agy)

    # Check if this call is purely reverting already-dirty tracked file(s) back to HEAD (`git checkout --` / `git restore`)
    is_only_revert, cur_reverted = _extract_git_head_revert_paths(tool_name, tool_input, cwd=cwd, repo_root=repo_root)
    if is_only_revert and cur_reverted:
        cur_dirty = _git_dirty_files(repo_root)
        if cur_dirty is not None and all(r in cur_dirty for r in cur_reverted) and not any(_is_structural_boundary(r) for r in cur_reverted):
            for rk in (k for k in (turn_key, sess_key) if k):
                rec = _read_receipt(gdir, rk)
                if "touched_source_files" in rec:
                    rec["touched_source_files"] = sorted(set(rec["touched_source_files"]) - cur_reverted)
                    _write_receipt(gdir, rk, rec)
            return _allow(is_agy)

    def _run_tier0_gate(
        approved_fileplan_slugs: list[str] | None = None,
        approved_declared_union: set[str] | None = None,
        undeclared_slugs: list[str] | None = None,
    ) -> dict:
        if not prod_targets_tier0:
            return _allow(is_agy)
        if "<inline-script-write>" in prod_targets_tier0:
            return _deny(
                is_agy,
                "Blocked (Tier 0 boundary): dynamic or bulk shell write (<inline-script-write>) cannot be "
                "bounded to a single production file. Edit explicit file path(s) directly, or create and "
                "obtain sign-off on a `changes/<slug>/` package first.",
                is_claude=is_claude,
            )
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
                    "(migrations/SQL/schema/Terraform/Dockerfile/CI). Create a `changes/<slug>/` package "
                    "for human sign-off first.",
                    is_claude=is_claude,
                )

        dirty = _git_dirty_files(repo_root)
        # Current-turn non-failed edits (pruned on git commit and git checkout -- / git restore)
        turn_edits: set[str] = set()
        if entries:
            for t_name, t_args in _iter_transcript_tool_calls(entries, only_current_turn=True, skip_failed=True):
                if _is_git_commit_call(t_name, t_args):
                    turn_edits = {f for f in turn_edits if dirty is not None and f in dirty}
                    continue
                is_rev, rev_paths = _extract_git_head_revert_paths(t_name, t_args, cwd=cwd, repo_root=repo_root)
                if rev_paths:
                    turn_edits -= rev_paths
                if is_rev:
                    continue
                for _, raw_p in _extract_edit_targets(t_name, t_args, cwd=cwd, repo_root=repo_root):
                    r = _resolve_rel(raw_p, cwd, repo_root, case_insensitive=ci)
                    if r and r not in captured_outs and _is_production_source(r, allow_companion_configs=True, repo_root=repo_root):
                        turn_edits.add(r)

        # Opus P1-1: PreToolUse Tier 0 counts ONLY agent-edited files (`turn_edits` + `receipt["touched_source_files"]` filtered by dirty),
        # so concurrent human IDE edits in unrelated files never block the agent's single-file fix! (Stop git reconciliation still catches opaque bypasses.)
        touched: set[str] = set(turn_edits)
        srec_t0 = _read_receipt(gdir, sess_key) if sess_key else {}
        t0_captured_outs = set(srec_t0.get("captured_output_files", [])) | captured_outs
        if dirty is not None and sess_key and "baseline_dirty" not in srec_t0:
            srec_t0["baseline_dirty"] = sorted(dirty - turn_edits)
            _write_receipt(gdir, sess_key, srec_t0)

        # Allow deleting a captured output file created in this session (e.g., `rm custom_out.txt`)
        if targets and all(m == "delete" for m, _ in targets) and prod_targets_tier0 and all(p in t0_captured_outs for p in prod_targets_tier0):
            return _allow(is_agy)

        for rk in (k for k in (turn_key, sess_key) if k):
            for r in _read_receipt(gdir, rk).get("touched_source_files", []):
                if r in t0_captured_outs:
                    continue
                if dirty is None or r in dirty:
                    if _is_production_source(r, allow_companion_configs=True, repo_root=repo_root):
                        touched.add(r)

        projected = touched | set(prod_targets_tier0)
        # Opus P2: Allow a pure single-file rename (`mv A B` / `git mv A B`) under Tier 0 when no other source file is dirty
        is_single_mv_rename = (
            len(targets) == 2
            and targets[0][0] == "delete"
            and targets[1][0] == "update"
            and len(set(prod_targets_tier0)) == 2
            and not (touched - set(prod_targets_tier0))
        )
        if len(projected) > 1 and not is_single_mv_rename:
            files_list = ", ".join(sorted(projected))
            if approved_fileplan_slugs:
                slugs_str = ", ".join(f"`changes/{s}/`" for s in approved_fileplan_slugs)
                declared_u = approved_declared_union or set()
                unlisted_set = {p for p in prod_targets_tier0 if not _file_plan_matches(p, declared_u, case_insensitive=ci)} or set(prod_targets_tier0)
                unlisted = ", ".join(sorted(unlisted_set))
                return _deny(
                    is_agy,
                    f"Blocked (outside approved File Plan): {unlisted} is not listed in the File Plan of "
                    f"approved {slugs_str}. If in scope, add `- [Modify] <path>` to its `design.md` or `tasks.md` "
                    "and inform the user of the scope update.",
                    is_claude=is_claude,
                )
            if undeclared_slugs:
                slugs_str = ", ".join(f"`changes/{s}/`" for s in undeclared_slugs)
                return _deny(
                    is_agy,
                    f"Blocked (missing File Plan): active {slugs_str} declares no `## File Plan`, so edits are "
                    f"bounded to a single non-structural production file ({len(projected)} files touched: {files_list}). "
                    "Add a `## File Plan` section (`- [Modify] <path>` or a depth >= 2 narrow glob) to its `design.md` or `tasks.md`.",
                    is_claude=is_claude,
                )
            return _deny(
                is_agy,
                f"Blocked (Tier 0 single-file boundary): no approved `changes/<slug>/` covers this edit, "
                f"and this change touches {len(projected)} production source files ({files_list}). "
                "Create a `changes/<slug>/` package with proposal.md and tasks.md (you may omit delta specs "
                "with `skip_specs: true` for pure refactors) and obtain human sign-off before multi-file edits.",
                is_claude=is_claude,
            )

        for rk in (k for k in (turn_key, sess_key) if k):
            rec = _read_receipt(gdir, rk)
            rec["touched_source_files"] = sorted(projected)
            _write_receipt(gdir, rk, rec)
        return _allow(is_agy)

    # Rule 2: Managed repo with EMPTY active changes/ -> Tier 0 1-source-file boundary
    if not active:
        return _run_tier0_gate()

    # Rule 3: Active changes/<slug>/ exists -> enforce validation, same-turn lock, grandfathering, and File Plan scope
    legacy_stock = [
        ch for ch in active
        if ch.name not in same_turn_created and _ch_key(ch) not in same_turn_created and _is_legacy_stock_openspec(ch, repo_root)
    ]
    gated = [ch for ch in active if ch not in legacy_stock]
    if not gated:
        check_leg = set(prod_targets_tier0) or set(prod_targets_strict)
        for ch in legacy_stock:
            declared_leg = _change_declared_files(ch)
            if (declared_leg and all(_file_plan_matches(p, declared_leg, case_insensitive=ci) for p in check_leg)) or (
                not declared_leg and _change_has_unchecked_tasks(ch)
            ):
                return _allow(is_agy)
        return _run_tier0_gate()

    prod_set = set(prod_targets_strict)
    blocking_errors: list[tuple[Path, str]] = []
    valid_declared: list[tuple[Path, set[str]]] = []
    grandfathered_undeclared: list[Path] = []
    valid_undeclared: list[Path] = []

    for ch in gated:
        ck = _ch_key(ch)
        if ch.name in same_turn_created or ck in same_turn_created:
            blocking_errors.append((
                ch,
                f"Blocked: `changes/{ch.name}/` was created or given new open decisions in this same turn. "
                "Halt and present the proposal/decisions for explicit human sign-off before editing product code.",
            ))
            continue
        errs = _validate_active_change(ch, baseline_ref=sess_base_head)
        if errs:
            blocking_errors.append((ch, f"Blocked: active `changes/{ch.name}/` is not approved/valid ({errs[0]})."))
        else:
            declared = _change_declared_files(ch)
            if declared:
                valid_declared.append((ch, declared))
            elif (
                _is_grandfathered_change(ch, repo_root, meta_written_by_agent=(ch.name in same_turn_meta_written or ck in same_turn_meta_written))
                or bool(_change_capacity_status(ch, baseline_ref=sess_base_head).get("hist_over"))
            ):
                grandfathered_undeclared.append(ch)
            else:
                valid_undeclared.append(ch)

    # 1) Same-turn unapproved change or blocking error whose declared File Plan overlaps our targets denies immediately
    for ch, msg in blocking_errors:
        declared = _change_declared_files(ch)
        if ch.name in same_turn_created or _ch_key(ch) in same_turn_created or (declared and any(_file_plan_matches(p, declared, case_insensitive=ci) for p in prod_set)):
            return _deny(is_agy, msg, is_claude=is_claude)

    # 2) Explicit File Plan match (exact or valid depth >= 2 narrow glob; supports multi-change union for cross-change batch edits)
    check_set = set(prod_targets_tier0) or prod_set
    approved_union: set[str] = set()
    for _, declared in valid_declared:
        approved_union.update(declared)
    for ch in legacy_stock:
        approved_union.update(_change_declared_files(ch))
    if approved_union and all(_file_plan_matches(p, approved_union, case_insensitive=ci) for p in check_set):
        return _allow(is_agy)

    # 3) Structural/irreversible boundaries ALWAYS require explicit exact File Plan declaration
    for rel in prod_targets_tier0:
        if _is_structural_boundary(rel):
            return _deny(
                is_agy,
                f"Blocked (structural boundary): `{rel}` must be explicitly declared (exact path, no wildcards) "
                f"in an approved change's File Plan (e.g. `- [Create] {rel}` or `- [Modify] {rel}` in "
                "`design.md`/`tasks.md`) before editing.",
                is_claude=is_claude,
            )

    # 4) H2 (BEFORE grandfathered undeclared!): In-progress approved change WITH File Plan immediately denies unlisted production files
    active_declared = [(ch, declared) for ch, declared in valid_declared if _change_has_unchecked_tasks(ch)]
    if active_declared and prod_targets_tier0:
        slugs_str = ", ".join(f"`changes/{ch.name}/`" for ch, _ in active_declared)
        unlisted = ", ".join(sorted(
            {p for p in prod_targets_tier0 if not any(_file_plan_matches(p, d, case_insensitive=ci) for _, d in active_declared)}
            or set(prod_targets_tier0)
        ))
        return _deny(
            is_agy,
            f"Blocked (outside approved File Plan): {unlisted} is not listed in the File Plan of "
            f"in-progress {slugs_str}. If in scope, add `- [Modify] <path>` (or a depth >= 2 narrow glob) "
            "to its `design.md` or `tasks.md` and inform the user of the scope update.",
            is_claude=is_claude,
        )

    # 5) Grandfathered or historical [DRAIN-ONLY] undeclared changes with open tasks allow non-structural files (+ 1-time notice)
    for ch in grandfathered_undeclared + [c for c in legacy_stock if not _change_declared_files(c)]:
        if _change_has_unchecked_tasks(ch):
            if sess_key:
                srec_fp = _read_receipt(gdir, sess_key)
                warned = set(srec_fp.get("fp_warned", []))
                if ch.name not in warned:
                    warned.add(ch.name)
                    srec_fp["fp_warned"] = sorted(warned)
                    _write_receipt(gdir, sess_key, srec_fp)
                    print(
                        f"[guard_check notice] changes/{ch.name}/ has no ## File Plan (historical/drain-only; structural boundaries remain guarded)",
                        file=sys.stderr,
                    )
            return _allow(is_agy)

    # 6) Remaining blocking errors on active changes (prevents unapproved changes with File Plan from leaking into Tier 0)
    if blocking_errors:
        return _deny(is_agy, blocking_errors[0][1], is_claude=is_claude)

    # 7) H5: New undeclared changes (or finished File-Plan changes awaiting archive) fall back to Tier 0 single-file boundary
    approved_fp_slugs = [ch.name for ch, _ in valid_declared]
    approved_declared_union = set().union(*(d for _, d in valid_declared)) if valid_declared else set()
    undeclared_open = [ch.name for ch in valid_undeclared if _change_has_unchecked_tasks(ch)]
    return _run_tier0_gate(
        approved_fileplan_slugs=approved_fp_slugs or None,
        approved_declared_union=approved_declared_union,
        undeclared_slugs=undeclared_open or None,
    )


def _read_git_head_fast(repo_dir: Path) -> str | None:
    """Pure file I/O (<1ms, zero subprocess) git HEAD SHA lookup for SessionStart version-lag check."""
    git_entry = repo_dir / ".git"
    if git_entry.is_file():
        try:
            txt = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
            if txt.startswith("gitdir:"):
                gd = Path(txt.split(":", 1)[1].strip())
                git_entry = gd if gd.is_absolute() else (repo_dir / gd)
        except OSError:
            return None
    if not git_entry.is_dir():
        return None
    try:
        head = (git_entry / "HEAD").read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    if not head.startswith("ref:"):
        return head if len(head) >= 7 else None
    ref_name = head.split(":", 1)[1].strip()
    ref_file = git_entry / ref_name
    if ref_file.is_file():
        try:
            return ref_file.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return None
    packed = git_entry / "packed-refs"
    if packed.is_file():
        try:
            for ln in packed.read_text(encoding="utf-8", errors="ignore").splitlines():
                if not ln or ln.startswith(("#", "^")):
                    continue
                parts = ln.split()
                if len(parts) >= 2 and parts[1] == ref_name:
                    return parts[0]
        except OSError:
            return None
    return None


def _compute_core_digest(repo_dir: Path) -> str | None:
    rel_files = (
        "install.sh",
        "toolkit/rules/core.md",
        "toolkit/engineering/skills/spec/scripts/spec_check.py",
        "toolkit/hooks/_harness_common.py",
        "toolkit/hooks/guard-check/guard_check.py",
        "toolkit/hooks/claim-check/claim_check.py",
    )
    h = hashlib.sha256()
    found = 0
    for rel in rel_files:
        p = repo_dir / rel
        if p.is_file():
            try:
                h.update(rel.encode("utf-8"))
                h.update(b"\x00")
                h.update(p.read_bytes())
                found += 1
            except OSError:
                return None
    return h.hexdigest()[:16] if found else None


def _check_version_lag(gdir: Path, session_id: str) -> str | None:
    """<1ms offline check comparing sibling `version.json` against source repo; deduped once per session."""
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
    if not src_raw:
        return None
    src_dir = Path(src_raw)
    if not src_dir.is_dir():
        return None
    inst_sha = str(meta.get("head_sha") or "").strip()
    inst_digest = str(meta.get("core_digest") or "").strip()
    cur_sha = _read_git_head_fast(src_dir) or ""
    cur_digest = _compute_core_digest(src_dir) or ""
    behind_sha = bool(inst_sha and cur_sha and inst_sha != cur_sha)
    behind_digest = bool(inst_digest and cur_digest and inst_digest != cur_digest)
    if not (behind_sha or behind_digest):
        return None
    _write_receipt(gdir, dedup_key, {"shown": True})
    inst_short = inst_sha[:7] if inst_sha else "unknown"
    cur_short = cur_sha[:7] if cur_sha else "unknown"
    dirty_note = " + local edits" if (behind_digest and not behind_sha) else (" + edits" if (behind_digest and behind_sha) else "")
    return (
        f"[ai-toolkit] Installed copy ({inst_short}) is behind source repo ({cur_short}{dirty_note}). "
        f"Run `{src_dir}/install.sh all --apply` (or `update.sh --no-external --yes`) to sync hooks & skills."
    )


def _extract_capture_output_rels(tool_name: str, tool_input: object, cwd: Path, repo_root: Path) -> list[str]:
    """Return repo-relative paths written via output-capture redirects (e.g. `pytest > custom_out.txt`)."""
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
            unquoted = _strip_quoted_text(seg)
            seg_no_redir = seg
            redirs: list[str] = []
            for m in REDIRECT_RE.finditer(seg):
                if m.start() < len(unquoted) and unquoted[m.start()] == " ":
                    continue
                t = m.group(1) or m.group(2) or m.group(3) or ""
                if t:
                    redirs.append(t)
                seg_no_redir = seg_no_redir[: m.start()] + " " + seg_no_redir[m.end() :]
            tokens = _strip_env_and_sudo(_shlex_tokens(seg_no_redir))
            for tgt in redirs:
                if _is_output_capture_redirect(seg, tokens, tgt):
                    rel = _resolve_rel(tgt, cmd_cwd or cwd, repo_root, case_insensitive=ci)
                    if rel and rel != "<inline-script-write>":
                        out_rels.append(rel)
    return out_rels


def _check_commit_capacity_guard(tool_name: str, tool_input: object, repo_root: Path, baseline_head: str | None) -> str | None:
    """Prevent laundering an oversized new change (>24 reqs / >4 caps) or ratchet violation into HEAD via `git commit`."""
    if not _is_git_commit_call(tool_name, tool_input):
        return None
    managed, active = _active_changes(repo_root)
    if not managed or not active:
        return None
    for ch in active:
        cap_st = _change_capacity_status(ch, baseline_ref=baseline_head or "HEAD")
        if cap_st.get("ratchet_exceeded_reasons"):
            return (
                f"Blocked: cannot commit `changes/{ch.name}/` with [DRAIN-ONLY] ratchet violation "
                f"({cap_st['ratchet_exceeded_reasons'][0]}). Revert additions or split into a new change."
            )
        if not cap_st.get("legacy_unscoped") and not cap_st.get("hist_over"):
            if cap_st.get("over_reqs_hard"):
                return (
                    f"Blocked: cannot commit new `changes/{ch.name}/` with {cap_st.get('reqs')} requirements "
                    f"(hard limit {cap_st.get('max_deltas_limit')}). Split before committing."
                )
            if cap_st.get("over_caps_hard"):
                return (
                    f"Blocked: cannot commit new `changes/{ch.name}/` with {cap_st.get('caps')} capabilities "
                    "(hard limit 4). Split before committing."
                )
    return None


def _session_start_hud(gdir: Path, session_id: str, cwd_raw: object) -> str | None:
    """Emit a 1-line OPC status HUD once per SessionStart when in a spec-managed repo with active change(s) / handoff.md."""
    if not cwd_raw:
        return None
    if session_id:
        hkey = f"hud:{session_id}"
        if _read_receipt(gdir, hkey).get("shown"):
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
        seg += ")"
        items.append(seg)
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

    # Carbon Design #4 + Opus/Carbon OPC HUD: SessionStart version-lag + 1-line active change & handoff.md notice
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
        tool_name = str(tc.get("name") or "")
        tool_input = tc.get("args")
        cwd_raw = payload.get("cwd") or (payload.get("workspacePaths") or [None])[0]
        transcript_path = _resolve_agy_transcript(payload)
        session_id = str(payload.get("conversationId") or "")
        turn_id = ""
    else:
        tool_name = str(payload.get("tool_name") or "")
        tool_input = payload.get("tool_input")
        cwd_raw = payload.get("cwd")
        transcript_path = payload.get("transcript_path")
        session_id = str(payload.get("session_id") or "")
        turn_id = str(payload.get("turn_id") or "")
        if (not isinstance(transcript_path, str) or not transcript_path.strip()) and session_id:
            transcript_path = _resolve_codex_transcript(session_id)

    cwd = Path(str(cwd_raw)) if cwd_raw else Path.cwd()
    eff_cwd = _tool_cwd(_parse_args(tool_input), cwd) or cwd
    cwd_repo_root = _find_repo_root(eff_cwd)

    # Opus P1-5 + P0-1: Snapshot session `baseline_dirty` AND `baseline_head` on VERY FIRST tool call in a managed repo
    cwd_managed = _find_managed_root_for_path(eff_cwd)
    early_base_head: str | None = None
    if cwd_managed is not None and session_id:
        early_sess_key = f"sess:{cwd_managed}:{session_id}"
        early_srec = _read_receipt(gdir, early_sess_key)
        s_changed = False
        if "baseline_dirty" not in early_srec:
            d0 = _git_dirty_files(cwd_managed)
            if d0 is not None:
                early_srec["baseline_dirty"] = sorted(d0)
                s_changed = True
        if "baseline_head" not in early_srec:
            h0 = _git_head_sha(cwd_managed)
            if h0:
                early_srec["baseline_head"] = h0
                s_changed = True
        if "baseline_reflog_len" not in early_srec:
            try:
                rf0 = subprocess.run(
                    ["git", "log", "-g", "--format=%H", "HEAD"],
                    cwd=cwd_managed, capture_output=True, text=True, check=False, timeout=2,
                )
                if rf0.returncode == 0:
                    early_srec["baseline_reflog_len"] = len([ln for ln in rf0.stdout.splitlines() if ln.strip()])
                    s_changed = True
            except (OSError, subprocess.SubprocessError):
                pass
        if "baseline_stash_oids" not in early_srec:
            st_oids = _git_stash_oids(cwd_managed)
            if st_oids:
                early_srec["baseline_stash_oids"] = st_oids
                s_changed = True
        early_base_head = str(early_srec.get("baseline_head") or "") or None
        cap_rels = _extract_capture_output_rels(tool_name, tool_input, eff_cwd, cwd_managed)
        if cap_rels:
            merged_cap = sorted(set(early_srec.get("captured_output_files", [])) | set(cap_rels))
            if merged_cap != early_srec.get("captured_output_files"):
                early_srec["captured_output_files"] = merged_cap
                s_changed = True
        if s_changed:
            _write_receipt(gdir, early_sess_key, early_srec)

    def _allow_with_notice() -> dict:
        if not is_agy:
            lag_msg = _check_version_lag(gdir, session_id)
            if lag_msg:
                print(lag_msg, file=sys.stderr)
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": lag_msg}}
        return _allow(is_agy)

    # Rule 1: Global high-risk Worker guardrails (ALWAYS enforced, even in default warn mode)
    global_err = _check_global_guardrails(tool_name, tool_input, cwd_repo_root, cwd=cwd)
    if global_err:
        return _deny(is_agy, global_err, hard=True, is_claude=is_claude)

    # Carbon Design #3: Block committing a new oversized change or [DRAIN-ONLY] ratchet violation into HEAD
    if cwd_managed is not None:
        commit_cap_err = _check_commit_capacity_guard(tool_name, tool_input, cwd_managed, early_base_head)
        if commit_cap_err:
            return _deny(is_agy, commit_cap_err, is_claude=is_claude)

    targets = _extract_edit_targets(tool_name, tool_input, cwd=cwd, repo_root=cwd_repo_root)
    if not targets:
        return _allow_with_notice()

    # Opus P0-3: Group targets by each target's own managed root (supports out-of-repo cwd & monorepo sub-packages!)
    root_groups: dict[Path, list[tuple[str, str]]] = {}
    fallback_root = cwd_managed if cwd_managed is not None else cwd_repo_root
    for mode, raw_t in targets:
        target_root: Path | None = None
        if raw_t != "<inline-script-write>":
            p = Path(_expand_tilde(raw_t))
            if not p.is_absolute():
                p = eff_cwd / p
            target_root = _find_managed_root_for_path(p)
        chosen = target_root if target_root is not None else fallback_root
        root_groups.setdefault(chosen, []).append((mode, raw_t))

    for target_root, group_targets in root_groups.items():
        res = _evaluate_for_root(
            repo_root=target_root,
            targets=group_targets,
            payload=payload,
            tool_name=tool_name,
            tool_input=tool_input,
            cwd=eff_cwd,
            transcript_path=transcript_path,
            session_id=session_id,
            turn_id=turn_id,
            is_agy=is_agy,
            is_claude=is_claude,
            gdir=gdir,
        )
        if res != _allow(is_agy):
            return res
    return _allow_with_notice()


def main() -> int:
    is_agy = False
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        is_agy = _is_antigravity(payload)
        out = evaluate(payload)
        print(json.dumps(out))
    except Exception:
        if is_agy:
            print(json.dumps({"decision": "allow"}))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
