#!/usr/bin/env python3
"""Layer 2 minimal PreToolUse & SessionStart guard hook (Claude Code, Codex, Antigravity).

Turn-scoped deterministic enforcement (Python 3.9+ stdlib only):
  - Rule 1 (hard, always enforced): bulk git add/commit-a, force-push/delete main, reset --hard /
    clean -fd / stash drop, rm -rf /|~|.git, secret/.env writes, destructive SQL, docker down -v.
  - Rules 2 & 3 (spec-managed repos only; `--guard-mode warn` downgrades to warning):
      * Turn-Start `[DEC-NN]` anti-self-sign-off invariant
      * Archive immutability (`changes/archive/`) & pre-archive DEC/ESCALATE check
      * H1 living-spec protection (never delete without `--retire`; never direct-edit with active changes)
      * Tier 0 (1 non-structural prod file) vs Tier 1 (approved change + `spec_check.validate_change` + File Plan)
      * Pure docs/tests/specs/manifests-and-lockfiles edits are NEVER blocked
  - SessionStart: offline `version.json` core-digest check + 1-line active-change HUD.
"""
from __future__ import annotations

import hashlib
import json
import os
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
    ARCHIVE_ANY_PATH_RE,
    CHANGE_PROPOSAL_RE,
    EDIT_TOOLS,
    EMERGENCY_FILE_RE,
    EXEC_TOOLS,
    LIVING_SPEC_DIR_RE,
    LIVING_SPEC_PATH_RE,
    PATCH_FILE_RE,
    check_turn_dec_invariant,
    command_of,
    discover_active_change_dirs,
    expand_tilde,
    extract_file_plan,
    file_plan_matches,
    find_git_worktree_root,
    find_managed_root,
    find_repo_root,
    is_antigravity,
    is_claude_code,
    is_mcp_apply_edits,
    is_mcp_run_checks,
    is_prod_source_path,
    is_scratch_temp_path,
    is_structural_boundary,
    is_truthy,
    latest_user_turn_fingerprint,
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
    snapshot_active_proposals,
    tool_cwd,
    update_state,
)
from _harness_git import (  # noqa: E402
    compute_core_digest,
    emergency_active,
    git_code_state,
    git_dirty_paths,
    git_file_exists_in_head,
    git_show_text,
    proposal_approved_by_prior_git_commit,
)
from _harness_shell import (  # noqa: E402
    check_rule1_shell,
    cmd_runs_git_commit,
    extract_shell_write_targets,
    is_pure_git_commit_or_switch_cmd,
    is_pure_git_restore,
    is_readonly_shell_cmd,
    is_secret_path,
)


# ---- Host responses ------------------------------------------------------------------------

def _allow(is_agy: bool) -> dict:
    return {"decision": "allow"} if is_agy else {}


def _deny(is_agy: bool, reason: str, *, hard: bool = False) -> dict:
    raw_mode = read_guard_mode(__file__)
    eff_mode = "warn" if (not hard and raw_mode == "warn") else "enforce"
    if eff_mode == "warn" or os.environ.get("TOOLKIT_GUARD_LOG", "").strip():
        log_guard_warning("guard-check", reason, mode=eff_mode, hard=hard)
    if eff_mode != "enforce":
        if is_agy:
            return _allow(True)
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "additionalContext": f"[guard_check warn] {reason}",
            }
        }
    if is_agy:
        return {"decision": "deny", "reason": reason}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


# ---- Version-lag & SessionStart HUD --------------------------------------------------------

def _check_version_lag(session_id: str) -> str | None:
    if session_id and read_state(f"ver:{session_id}").get("checked"):
        return None
    vf_env = os.environ.get("TOOLKIT_VERSION_FILE", "").strip()
    vpath = Path(vf_env) if vf_env else Path(__file__).resolve().with_name("version.json")
    if not safe_is_file(vpath):
        return None
    try:
        meta = json.loads(vpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(meta, dict):
        return None
    src_raw = str(meta.get("source_repo") or "").strip()
    inst_digest = str(meta.get("core_digest") or "").strip()
    if not src_raw or not inst_digest:
        return None
    src_repo = Path(src_raw)
    if not safe_is_dir(src_repo):
        return None
    if session_id:
        update_state(f"ver:{session_id}", lambda d: (d.update({"checked": True}) or True))
    cur_digest = compute_core_digest(src_repo)
    if cur_digest and cur_digest != inst_digest:
        return (
            f"[ai-toolkit] Installed hooks lag source repo ({src_repo.name}: {inst_digest} -> {cur_digest}). "
            "Run `./install.sh all --apply --no-external` in the toolkit repo to update."
        )
    return None


def _session_start_hud(session_id: str, cwd_raw: object) -> str | None:
    if not cwd_raw:
        return None
    if session_id and read_state(f"hud:{session_id}").get("shown"):
        return None
    managed = find_managed_root(Path(str(cwd_raw)))
    if managed is None:
        return None
    mod = load_spec_check()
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
        update_state(f"hud:{session_id}", lambda d: (d.update({"shown": True}) or True))
    extra = f" (+{len(active_list) - 3} more)" if len(active_list) > 3 else ""
    return f"[ai-toolkit] Active change(s): {'; '.join(items)}{extra}"


# ---- Tool command & write-target extraction ------------------------------------------------

def _extract_shell_commands(tool_name: str, tool_input: object, base_cwd: Path) -> list[tuple[str, Path]]:
    parsed = parse_args(tool_input)
    eff = tool_cwd(parsed, base_cwd)
    if tool_name in EXEC_TOOLS:
        cmd = command_of(parsed)
        return [(cmd, eff)] if cmd else []
    if is_mcp_apply_edits(tool_name) and isinstance(parsed, dict):
        v = parsed.get("verify")
        if isinstance(v, str) and v.strip():
            return [(v.strip(), eff)]
        return []
    if is_mcp_run_checks(tool_name) and isinstance(parsed, dict):
        cmds = parsed.get("commands")
        if isinstance(cmds, str):
            try:
                cmds = json.loads(cmds)
            except json.JSONDecodeError:
                cmds = []
        out: list[tuple[str, Path]] = []
        if isinstance(cmds, list):
            for item in cmds:
                if isinstance(item, dict) and isinstance(item.get("command"), str) and item["command"].strip():
                    out.append((item["command"], tool_cwd(item, eff)))
        return out
    return []


def _extract_targets(tool_name: str, tool_input: object, base_cwd: Path) -> list[tuple[str, str]]:
    """Return `(mode, abs_or_rel_path)` targets for structured edit tools and shell commands."""
    parsed = parse_args(tool_input)
    eff = tool_cwd(parsed, base_cwd)
    out: list[tuple[str, str]] = []

    if tool_name == "apply_patch":
        pt = parsed if isinstance(parsed, str) else (
            parsed.get("input") or parsed.get("patch") or parsed.get("command") or ""
            if isinstance(parsed, dict) else ""
        )
        if isinstance(pt, str):
            for op, mv, raw_p in PATCH_FILE_RE.findall(pt):
                p = Path(expand_tilde(raw_p.strip()))
                full_p = str(p if p.is_absolute() else (eff / p))
                if mv == "Move" and out and out[-1][0] == "write":
                    out[-1] = ("delete", out[-1][1])
                    out.append(("write", full_p))
                else:
                    mode = "delete" if op == "Delete" else "write"
                    out.append((mode, full_p))
        return out

    if is_mcp_apply_edits(tool_name) and isinstance(parsed, dict):
        if is_truthy(parsed.get("dryRun")):
            return []
        edits = parsed.get("edits")
        if isinstance(edits, str):
            try:
                edits = json.loads(edits)
            except json.JSONDecodeError:
                edits = []
        if isinstance(edits, list):
            for item in edits:
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    p = Path(expand_tilde(item["path"].strip()))
                    out.append(("write", str(p if p.is_absolute() else (eff / p))))
        return out

    if tool_name in EDIT_TOOLS and isinstance(parsed, dict):
        if parsed.get("ArtifactMetadata"):
            return []
        for k in ("file_path", "path", "Path", "TargetFile", "target_file", "notebook_path", "AbsolutePath"):
            v = parsed.get(k)
            if isinstance(v, str) and v.strip():
                p = Path(expand_tilde(v.strip()))
                out.append(("write", str(p if p.is_absolute() else (eff / p))))
                break
        return out

    for cmd, cmd_cwd in _extract_shell_commands(tool_name, tool_input, base_cwd):
        out.extend(extract_shell_write_targets(cmd, cmd_cwd))
    return out


# ---- Rule 2 & 3 Spec-Managed Evaluation ----------------------------------------------------

def _reset_turn_state(d: dict, turn_fp: str, dec_snap: dict) -> bool:
    """Reset per-turn fields while preserving session-long `agent_emergencies` & `retired_living_specs`."""
    d["turn_fp"] = turn_fp
    d["turn_dec_snap"] = dec_snap
    d["turn_tier0_file"] = ""
    d["turn_committed_proposals"] = []
    d["pre_exec_snaps"] = {}
    d.setdefault("agent_emergencies", [])
    return True


def _check_spec_managed(
    repo_root: Path,
    targets: list[tuple[str, str]],
    *,
    cwd: Path,
    cmds: list[tuple[str, Path]],
    session_id: str,
    turn_fp: str,
    is_agy: bool,
) -> dict | None:
    skey = session_state_key(repo_root, session_id) if session_id else ""
    srec = read_state(skey) if skey else {}
    # Refresh Turn-Start `[DEC-NN]` snapshot & Tier 0 slot on each new user turn (NEVER wipes `agent_emergencies`!)
    if skey and (not srec or (turn_fp and srec.get("turn_fp") != turn_fp)):
        new_dec_snap = snapshot_active_proposals(repo_root)
        srec = update_state(skey, lambda d: _reset_turn_state(d, turn_fp, new_dec_snap))

    # Record emergency files created/edited by the agent (persisted for the entire session!)
    for _m, raw_t in targets:
        rel_e = resolve_rel(raw_t, cwd, repo_root)
        if rel_e and EMERGENCY_FILE_RE.search(rel_e) and skey:
            srec = update_state(
                skey,
                lambda d, r=rel_e: (d.setdefault("agent_emergencies", []).append(r) or True)
                if r not in d.get("agent_emergencies", [])
                else False,
            )

    agent_ems = set(srec.get("agent_emergencies") or ())
    if emergency_active(repo_root, agent_ems):
        return None

    # 1. Turn-Start `[DEC-NN]` anti-self-sign-off disk invariant (allows `[x]` brought in by `git switch`/`git merge`)
    absorbed_proposals: list[tuple[str, set[str]]] = []
    committed_props = set(srec.get("turn_committed_proposals") or ())

    def _approved_from_git(rel_p: str, added_decs: set[str]) -> bool:
        if proposal_approved_by_prior_git_commit(
            repo_root, rel_p, added_decs, turn_committed_proposals=committed_props
        ):
            absorbed_proposals.append((rel_p, added_decs))
            return True
        return False

    dec_err = check_turn_dec_invariant(repo_root, srec.get("turn_dec_snap"), approved_from_git=_approved_from_git)
    if absorbed_proposals and skey:
        def _absorb(d: dict) -> bool:
            snap_d = d.setdefault("turn_dec_snap", {})
            if not isinstance(snap_d, dict):
                return False
            for rel_p, decs in absorbed_proposals:
                entry = snap_d.setdefault(rel_p, {"unchecked": [], "checked": []})
                entry["checked"] = sorted(set(entry.get("checked") or ()) | decs)
            return True
        srec = update_state(skey, _absorb)
    # Track proposals that could be committed by this command (also in `warn` mode before early return!)
    if skey and (not dec_err or read_guard_mode(__file__) == "warn") and any(cmd_runs_git_commit(c) for c, _ in cmds):
        touched_for_commit: set[str] = set()
        for _, rt in targets:
            r_p = resolve_rel(rt, cwd, repo_root)
            if r_p and CHANGE_PROPOSAL_RE.search(r_p):
                touched_for_commit.add(r_p)
        dirty_now = git_dirty_paths(repo_root) or set()
        for r_d in dirty_now:
            if CHANGE_PROPOSAL_RE.search(r_d):
                touched_for_commit.add(r_d)
        if any(cmd_runs_git_commit(c) and not is_pure_git_commit_or_switch_cmd(c)[0] for c, _ in cmds):
            touched_for_commit.add("*")
        if touched_for_commit:
            update_state(
                skey,
                lambda d, tp=touched_for_commit: (
                    d.update({"turn_committed_proposals": sorted(set(d.get("turn_committed_proposals") or ()) | tp)}) or True
                ),
            )
    if dec_err:
        only_props = (
            bool(targets)
            and not any(cmd_runs_git_commit(c) for c, _ in cmds)
            and all(
                (r := resolve_rel(rt, cwd, repo_root)) and CHANGE_PROPOSAL_RE.search(r)
                for _, rt in targets
            )
        )
        if not only_props:
            return _deny(is_agy, dec_err)

    # Determine pure `git restore` paths (allowed to restore tracked living specs back to HEAD)
    pure_restore_paths: set[str] = set()
    if len(cmds) == 1:
        ok_r, rpaths = is_pure_git_restore(cmds[0][0], cmds[0][1])
        if ok_r:
            for rp in rpaths:
                rr = resolve_rel(rp, cwd, repo_root)
                if rr:
                    pure_restore_paths.add(rr)

    active = discover_active_change_dirs(repo_root)
    prod_targets: list[str] = []

    for mode, raw_t in targets:
        rel = resolve_rel(raw_t, cwd, repo_root)
        if not rel:
            continue

        # 2. Archive immutability & pre-archive DEC/ESCALATE check
        if mode == "archive":
            ch_dir = safe_resolve(Path(raw_t)) or (repo_root / rel)
            if safe_is_dir(ch_dir):
                if proposal_has_open_decisions(ch_dir / "proposal.md"):
                    return _deny(is_agy, f"Blocked: cannot archive `{rel}` while `proposal.md` still has unchecked `[DEC-NN]` items.")
                for md in sorted(ch_dir.glob("*.md")):
                    if "ESCALATE" in safe_read_text(md):
                        return _deny(is_agy, f"Blocked: cannot archive `{rel}` while `{md.name}` still contains `ESCALATE`.")
            continue
        if mode == "archive_dest":
            continue
        if ARCHIVE_ANY_PATH_RE.search(rel):
            return _deny(is_agy, f"Blocked: `{rel}` is inside `changes/archive/`, which is immutable history; cannot edit or delete directly.")

        # 3. H1 living-spec protection (including deleting the whole `specs/` or `openspec/specs/` directory!)
        low_rel = rel.lower()
        is_index = low_rel in ("specs/index.md", "openspec/specs/index.md")
        is_living_root_del = (
            mode == "delete"
            and low_rel in ("specs", "openspec/specs")
            and safe_is_dir(repo_root / rel)
            and any(safe_is_file(p) for p in (repo_root / rel).glob("*/spec.md"))
        )
        is_living = (not is_index) and (
            is_living_root_del
            or bool(LIVING_SPEC_PATH_RE.match(rel))
            or (mode == "delete" and bool(LIVING_SPEC_DIR_RE.match(rel)))
        )
        if is_living:
            if rel in pure_restore_paths and git_file_exists_in_head(repo_root, rel):
                continue
            if mode == "delete":
                return _deny(
                    is_agy,
                    f"Blocked: cannot delete living spec `{rel}` directly. Create an approved change with "
                    "`## REMOVED Requirements` and run `spec_check.py merge --retire <cap> --write`.",
                )
            if active:
                slugs = ", ".join(f"`changes/{c.name}/`" for c in active)
                return _deny(
                    is_agy,
                    f"Blocked: cannot directly modify living spec `{rel}` while active change(s) ({slugs}) are in flight. "
                    "Update the delta under `changes/<slug>/specs/` and run `spec_check.py merge --write`.",
                )
            continue

        # 4. Collect production code targets (docs, tests, specs, companion configs pass freely!)
        if is_prod_source_path(rel) or is_structural_boundary(rel):
            prod_targets.append(rel)

    if not prod_targets:
        return None

    # 5. Tier 0 (0 active changes) vs Tier 1 (>=1 active change)
    if not active:
        for rel in prod_targets:
            if is_structural_boundary(rel):
                return _deny(
                    is_agy,
                    f"Blocked: `{rel}` is a structural boundary (migration/schema/IaC/workflow) and requires a Tier 1 spec change before editing.",
                )
        prev_t0 = str(srec.get("turn_tier0_file") or "")
        # Single-file rename (`mv src/a.py src/b.py` / `git mv` / `apply_patch Move`) counts as 1 logical Tier 0 file
        is_single_rename = (
            len(targets) == 2
            and targets[0][0] == "delete"
            and targets[1][0] == "write"
            and len(prod_targets) == 2
            and len(cmds) <= 1
        )
        if is_single_rename:
            old_r, new_r = prod_targets[0], prod_targets[1]
            if prev_t0 and prev_t0 not in (old_r, new_r):
                return _deny(
                    is_agy,
                    f"Blocked: Tier 0 allows editing at most 1 non-structural source file without a spec change (attempted: {prev_t0}, {old_r} -> {new_r}). "
                    "Create a spec change under `changes/<slug>/` first.",
                )
            if skey and new_r != prev_t0:
                update_state(skey, lambda d, f=new_r: (d.update({"turn_tier0_file": f}) or True))
            return None
        distinct = sorted({r for r in prod_targets} | ({prev_t0} if prev_t0 else set()))
        if len(distinct) > 1:
            return _deny(
                is_agy,
                f"Blocked: Tier 0 allows editing at most 1 non-structural source file without a spec change (attempted: {', '.join(distinct[:3])}). "
                "Create a spec change under `changes/<slug>/` first.",
            )
        if skey and distinct and distinct[0] != prev_t0:
            update_state(skey, lambda d, f=distinct[0]: (d.update({"turn_tier0_file": f}) or True))
        return None

    # Active changes exist -> require an approved, valid active change whose File Plan covers each prod file
    mod = load_spec_check()
    approved_plans: list[tuple[Path, list[str]]] = []
    has_legacy_unscoped = False
    block_reasons: list[str] = []
    for ch in active:
        prop = ch / "proposal.md"
        if not safe_is_file(prop):
            block_reasons.append(f"`changes/{ch.name}/` is missing `proposal.md`")
            continue
        if proposal_has_open_decisions(prop):
            block_reasons.append(f"`changes/{ch.name}/proposal.md` has unchecked `[DEC-NN]` items awaiting human sign-off")
            continue
        if mod is not None and hasattr(mod, "validate_change"):
            try:
                errs, _warns = mod.validate_change(ch, require_signoff=True)
            except Exception:
                errs = []
            if errs:
                block_reasons.append(f"`changes/{ch.name}/` failed validation: {errs[0]}")
                continue
        has_fp, pats = extract_file_plan(ch)
        if not has_fp or not pats:
            fp_mode = ""
            if mod is not None and hasattr(mod, "file_plan_status"):
                try:
                    fp_mode = str(mod.file_plan_status(ch, repo_root=repo_root) or "")
                except Exception:
                    fp_mode = ""
            if fp_mode == "disabled_legacy":
                # Require HEAD commitment (or legacy stock OpenSpec / hist_over from HEAD) so uncommitted agent stamps never bypass File Plan
                rel_meta = resolve_rel(str(ch / ".openspec.yaml"), repo_root, repo_root)
                head_meta = git_show_text(repo_root, "HEAD", rel_meta) if (rel_meta and find_git_worktree_root(repo_root) is not None) else None
                is_stock = bool(mod is not None and hasattr(mod, "is_legacy_stock_openspec") and mod.is_legacy_stock_openspec(ch, repo_root))
                is_hist_over = bool(mod is not None and hasattr(mod, "change_capacity_status") and mod.change_capacity_status(ch).get("hist_over"))
                head_legacy_flag = bool(head_meta and re.search(r"^\s*legacy_unscoped\s*:\s*['\"]?true['\"]?\s*(?:#.*)?$", head_meta, re.I | re.M))
                meta_committed = is_stock or is_hist_over or head_legacy_flag or (find_git_worktree_root(repo_root) is None)
                if meta_committed:
                    has_legacy_unscoped = True
                    continue
            block_reasons.append(f"`changes/{ch.name}/tasks.md` has no `## File Plan` entries")
            continue
        approved_plans.append((ch, pats))

    if not approved_plans and not has_legacy_unscoped:
        detail = "; ".join(block_reasons[:2]) or "no approved active change found"
        return _deny(is_agy, f"Blocked: cannot edit production code (`{prod_targets[0]}`) — {detail}.")

    for rel in prod_targets:
        if any(file_plan_matches(rel, pats) for _, pats in approved_plans):
            continue
        # Only allow unscoped legacy edits when NO scoped change with a File Plan is active alongside it
        if has_legacy_unscoped and not approved_plans and not is_structural_boundary(rel):
            continue
        slugs = ", ".join(f"`changes/{c.name}/`" for c, _ in approved_plans) or ", ".join(f"`changes/{c.name}/`" for c in active)
        return _deny(
            is_agy,
            f"Blocked: `{rel}` is not listed in the `## File Plan` of any approved active change ({slugs}). "
            "Add it to `tasks.md` `## File Plan` first.",
        )
    return None


# ---- Top-level evaluate() ------------------------------------------------------------------

def evaluate(payload: dict) -> dict:
    is_agy = is_antigravity(payload)
    ev_name = str(payload.get("hookEventName") or payload.get("hook_event_name") or "")

    if ev_name == "SessionStart":
        sid = str(payload.get("conversationId") or payload.get("session_id") or "")
        cwd_ss = payload.get("cwd") or (payload.get("workspacePaths") or [None])[0]
        if sid and cwd_ss:
            mr_ss = find_managed_root(Path(str(cwd_ss)))
            if mr_ss is not None:
                skey_ss = session_state_key(mr_ss, sid)
                if not read_state(skey_ss):
                    snap_ss = snapshot_active_proposals(mr_ss)
                    update_state(skey_ss, lambda d: _reset_turn_state(d, "", snap_ss))
        parts = [m for m in (_check_version_lag(sid), _session_start_hud(sid, cwd_ss)) if m]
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
        transcript_path = resolve_agy_transcript(payload)
        session_id = str(payload.get("conversationId") or "")
        turn_id = ""
        tool_call_id = str(tc.get("id") or tc.get("call_id") or "")
    else:
        tool_name, tool_input = str(payload.get("tool_name") or ""), payload.get("tool_input")
        cwd_raw, transcript_path = payload.get("cwd"), payload.get("transcript_path")
        session_id = str(payload.get("session_id") or "")
        turn_id = str(payload.get("turn_id") or "")
        tool_call_id = str(payload.get("tool_use_id") or payload.get("call_id") or "")
        if (not isinstance(transcript_path, str) or not transcript_path.strip()) and session_id:
            transcript_path = resolve_codex_transcript(session_id)

    cwd = Path(str(cwd_raw)) if cwd_raw else Path.cwd()
    eff_cwd = tool_cwd(parse_args(tool_input), cwd)
    cmds = _extract_shell_commands(tool_name, tool_input, cwd)
    targets = _extract_targets(tool_name, tool_input, cwd)

    # 1. Rule 1 Global Safety (ALWAYS enforced, never downgraded by warn mode)
    for cmd, cmd_cwd in cmds:
        err = check_rule1_shell(cmd, cmd_cwd)
        if err:
            return _deny(is_agy, err, hard=True)
    if not cmds or is_mcp_apply_edits(tool_name):
        for _mode, raw_t in targets:
            if is_secret_path(raw_t):
                return _deny(is_agy, f"Blocked: direct modification of secret/credential file `{Path(raw_t).name}`.", hard=True)

    # Resolve turn fingerprint (prefer transcript fingerprint when readable so PreToolUse & Stop always match across all 3 hosts)
    turn_fp = ""
    if isinstance(transcript_path, str) and transcript_path.strip() and safe_is_file(Path(transcript_path)):
        turn_fp = latest_user_turn_fingerprint(
            load_transcript_entries(Path(transcript_path)),
            fallback=str(payload.get("lastUserInput") or "") if is_agy else turn_id,
        )
    if not turn_fp:
        turn_fp = turn_id

    # 2. Spec-managed repo checks (group targets by managed root; skip deleting an ENTIRE external /tmp throwaway clone)
    groups: dict[Path, list[tuple[str, str]]] = {}
    cwd_managed = find_managed_root(eff_cwd)
    for mode, raw_t in targets:
        p = Path(expand_tilde(raw_t))
        if not p.is_absolute():
            p = eff_cwd / p
        mr = find_managed_root(p)
        if mr is not None:
            # Allow `rm -rf /tmp/throwaway-clone` when deleting the whole external scratch repo outside current managed root
            if mode == "delete" and mr != cwd_managed and is_scratch_temp_path(str(mr), None) and (safe_resolve(p) == safe_resolve(mr)):
                continue
            groups.setdefault(mr, []).append((mode, raw_t))
    # `git commit` has no write targets: also gate every managed root with dirty proposals (monorepo opened at `<top>`)
    if any(cmd_runs_git_commit(c) for c, _ in cmds):
        commit_tops: set[Path] = {find_repo_root(eff_cwd)}
        for _c, c_cwd in cmds:
            commit_tops.add(find_repo_root(c_cwd))
        for top in sorted(commit_tops, key=str):
            for r_d in sorted(git_dirty_paths(top) or ()):
                if CHANGE_PROPOSAL_RE.search(r_d):
                    mr_d = find_managed_root(top / r_d)
                    if mr_d is not None:
                        groups.setdefault(mr_d, [])
    if not groups and cwd_managed is not None:
        if session_id and (not cmds or not all(is_readonly_shell_cmd(c) for c, _ in cmds)):
            groups[cwd_managed] = []
        elif session_id:
            # Even on pure read-only first call of a turn, initialize Turn-Start `[DEC-NN]` snapshot once in HOME state dir
            skey0 = session_state_key(cwd_managed, session_id)
            srec0 = read_state(skey0)
            if not srec0 or (turn_fp and srec0.get("turn_fp") != turn_fp):
                snap0 = snapshot_active_proposals(cwd_managed)
                update_state(skey0, lambda d: _reset_turn_state(d, turn_fp, snap0))

    for mr, grp_targets in groups.items():
        res = _check_spec_managed(
            mr, grp_targets, cwd=eff_cwd, cmds=cmds, session_id=session_id, turn_fp=turn_fp, is_agy=is_agy
        )
        if res is not None:
            return res

    # 3. Record lightweight pre-exec Git code state before non-readonly shell commands (keyed on git worktree root for monorepo parity)
    if session_id and cmds and not is_mcp_apply_edits(tool_name) and not all(is_readonly_shell_cmd(c) for c, _ in cmds):
        verif_root = find_repo_root(eff_cwd)
        if find_git_worktree_root(verif_root) is not None:
            h, d_hashes = git_code_state(verif_root)
            skey = session_state_key(verif_root, session_id)
            cmd_hash = hashlib.sha256("\n".join(c for c, _ in cmds).encode("utf-8")).hexdigest()[:12]
            def _save_snap(rec: dict) -> bool:
                if turn_fp and rec.get("turn_fp") != turn_fp:
                    rec["turn_fp"] = turn_fp
                    rec["pre_exec_snaps"] = {}
                snaps = rec.setdefault("pre_exec_snaps", {})
                if isinstance(snaps, dict):
                    if len(snaps) >= 48:
                        snaps.clear()
                    snap_val = {"head": h, "dirty": d_hashes}
                    if tool_call_id:
                        snaps[tool_call_id] = snap_val
                    snaps[f"cmd:{cmd_hash}"] = snap_val
                return True
            update_state(skey, _save_snap)

    # Codex version-lag notice on first PreToolUse
    if not is_agy and not is_claude_code(payload) and session_id:
        notice = _check_version_lag(session_id)
        if notice:
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": notice}}
    return _allow(is_agy)


def main() -> int:
    is_agy = False
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        is_agy = is_antigravity(payload)
        print(json.dumps(evaluate(payload)))
    except Exception:
        if is_agy:
            print(json.dumps({"decision": "allow"}))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
