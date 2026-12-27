#!/usr/bin/env python3
"""Stop hook: catch a completion claim that this turn's own record contradicts.

Blocks, at most once per stop, only when one of these is true:
  1. Repository code was edited, nothing was executed after the last edit, and the reply claims
     the work is done without saying it is unverified.
  2. The last test/build/lint command of the turn failed, and the reply claims the checks pass.
  3. The agent wrote a `[DEC-NN]` decision into a change's `proposal.md` and ticked it in the same
     turn, so no human can have seen it.

A tripwire, not proof: it does not judge whether what ran was the right check (the `verification`
skill does). When unsure it allows, and it fails open. Hosts: Claude Code, Codex, Antigravity.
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
    BG_OUTPUT_RE,
    DEC_LINE_RE,
    DENIED_OUTPUT_RE,
    EDIT_TOOLS,
    EXEC_TOOLS,
    PATCH_FILE_RE,
    RUN_TOOL_PREFIXES,
    SUBAGENT_TOOLS,
    checked_decisions,
    command_of,
    edited_paths,
    find_managed_root,
    find_repo_root,
    is_antigravity,
    is_mcp_apply_edits,
    is_scratch_temp_path,
    is_user_prompt,
    is_verifiable_code_path,
    iter_turn_events,
    load_transcript_entries,
    parse_args,
    resolve_agy_transcript,
    resolve_codex_transcript,
    resolve_rel,
    safe_is_file,
    safe_read_text,
    tool_cwd,
)
from _harness_git import text_before  # noqa: E402
from _harness_shell import extract_sed_perl_targets, walk_commands  # noqa: E402

# ---- What the reply claims -----------------------------------------------------------------

_CODE_OR_QUOTE_RE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]+`|\"[^\"\n]{1,300}\"|“[^”\n]{1,300}”", re.S)
_CLAUSE_SPLIT_RE = re.compile(r"[.!?;:,\n—–。！？；：，、|]")
_DONE_RE = re.compile(
    r"\b(?:fixed|implemented|completed|resolved|verified|deployed|shipped)\b|"
    r"\b(?:all|is|are|now|it's)\s+(?:done|complete|working)\b|^\W*done\W*$|"
    r"\b(?:works\s+now|now\s+works|ready\s+to\s+(?:merge|ship|deploy))\b|"
    r"(?:完成了|已完成|全部完成|修好了|已修复|修复完成|改好了|写好了|搞定|已解决|解决了|已修改|已实现|已上线|已部署|部署好了|没问题了)",
    re.I,
)
_PASS_RE = re.compile(
    r"\b(?:tests?|suite|build|lint|typecheck|ci|checks?|everything)\s+(?:(?:is|are|has|have|all|now)\s+){0,2}"
    r"(?:pass(?:ed|es|ing)?|succeed(?:ed|s)?|green|clean)\b|"
    r"(?:测试|单测|构建|检查|校验)(?:已经|已|全部|都|均)*(?:通过|成功)",
    re.I,
)
# In the claim's own clause: a negation, a condition or a plan ("once tests pass", "测试通过后再上线").
_NOT_A_CLAIM_RE = re.compile(
    r"\b(?:not|never|no|cannot|without|if|once|when|until|unless|after|before|whether|will|should|must|to\s+be)\b|n't\b|"
    r"[没未不若如等要请待]|之后|以后|后(?:再|就|我|续)?$",
    re.I,
)
_UNVERIFIED_RE = re.compile(
    r"\bunverified\b|\buntested\b|\bnot\s+(?:yet\s+)?(?:been\s+)?(?:verified|tested|run|checked)\b|"
    r"(?:haven't|have\s+not|didn't|did\s+not|couldn't|could\s+not)\s+(?:yet\s+)?(?:been\s+able\s+to\s+)?(?:run|test|verif|check|execut)|"
    r"\bnot\s+executed\b|\bwithout\s+(?:running|testing|verifying|checking)\b|\bno\s+(?:tests?|checks?|verification)\s+(?:was|were|has|have|ran|run)\b|"
    r"(?:尚未|还未|还没|没有|没|未)(?:能|有|经|经过|运行|跑|执行|做|完整|任何)*(?:测试|验证|单测|检查|跑)",
    re.I,
)
_ADMITS_FAILURE_RE = re.compile(
    r"\b[1-9]\d*\s+(?:tests?\s+)?(?:failed|failing|failures?|errors?)\b|"
    r"\b(?:still|now)\s+(?:fail|red|broken)|\b(?:tests?|build|lint|check|suite|it)\s+(?:is\s+|are\s+)?(?:fail(?:s|ed|ing)?|broken|red)\b|"
    r"\b(?:not|n't)\s+(?:yet\s+)?(?:pass|passing|green|fixed|working)\b|"
    r"失败|报错|未通过|不通过|没通过|没过",
    re.I,
)

# A test summary that shows failures although `| tail` or `; echo` hid the exit code.
_FAILED_SUMMARY_RE = re.compile(r"\b[1-9]\d* (?:tests? )?(?:failed|failing)\b")


def _claims(text: str, pattern: re.Pattern[str]) -> bool:
    prose = _CODE_OR_QUOTE_RE.sub(" ", text).replace("**", "")
    pos = 0
    for clause in _CLAUSE_SPLIT_RE.split(prose):
        pos += len(clause)
        ends_as_question = prose[pos : pos + 1] in ("?", "？")
        pos += 1
        if ends_as_question:
            continue
        for m in pattern.finditer(clause):
            after = clause[m.end() :].strip()
            if not _NOT_A_CLAIM_RE.search(clause[: m.start()]) and not re.match(r"后|之后|以后|的话|再", after):
                return True
    return False


# ---- What the turn did ---------------------------------------------------------------------

# Commands that inspect, move or publish files but exercise no project code.
_NOT_A_RUN = frozenset({
    "git", "gh", "rm", "mv", "cp", "mkdir", "rmdir", "touch", "chmod", "ln", "tee", "sed", "perl", "awk",
    "ls", "ll", "cat", "head", "tail", "wc", "pwd", "echo", "printf", "true", "false", "test", "[", "[[",
    "rg", "grep", "egrep", "fgrep", "ag", "fd", "find", "which", "whereis", "type", "file", "stat", "du", "df",
    "ps", "uname", "id", "whoami", "date", "env", "printenv", "tree", "diff", "sort", "uniq", "cut", "tr",
    "cd", "sleep", "wait", "export", "source", ".", "set", "unset", "exit", "return", "kill", "pkill", "pgrep",
    "open", "apply_patch", "fi", "done", "esac", "for", "case", "read", "local", ":",
})
_TEST_CMD_RE = re.compile(
    r"^(?:pytest|py\.test|jest|vitest|mocha|rspec|phpunit|mypy|pyright|tsc|eslint|ruff|flake8|tox|nox|ctest|golangci-lint)\b|"
    r"^(?:npm|pnpm|yarn|bun|make|just|go|cargo|dotnet|mvn|mvnw|gradle|gradlew|flutter|deno|mix|swift|playwright)\s(?:.*\s)?"
    r"(?:run\s+)?(?:test|tests|check|build|lint|typecheck|vet|clippy|verify)(?::\S+)?(?:\s|$)|"
    r"^python[\d.]*\s+(?:-\S+\s+)*(?:-m\s+(?:pytest|unittest|mypy|ruff)\b|\S*(?:^|/)?(?:test_\w+|\w+_test|check|manage)\.py\b)",
)
_INLINE_WRITE_RE = re.compile(r"\.write_text\(|\.write_bytes\(|writeFileSync|open\([^)]*['\"][wa]\+?b?['\"]")
_PATH_LITERAL_RE = re.compile(r"['\"]([\w@./~-]+\.\w{1,6})['\"]")
_INTERPRETERS_RE = re.compile(r"^(?:python[\d.]*|node|ruby)$")


def _is_repo_code(raw: str, cwd: Path, repo_root: Path) -> bool:
    if "$" in raw or "*" in raw:
        return False
    rel = resolve_rel(raw, cwd, repo_root)
    # A project that itself lives in a temp directory is still a project; loose scratch files are not.
    if rel is None or (not (repo_root / ".git").exists() and is_scratch_temp_path(raw, cwd)):
        return False
    return is_verifiable_code_path(rel)


def _command_effect(cmd: str, cwd: Path, repo_root: Path) -> tuple[bool, bool, bool]:
    """`(edited repository code, executed something after that edit, ran a test/build/lint command)`."""
    edited = ran = tested = False
    for c in walk_commands(cmd, cwd):
        targets: list[str] = []
        if c.prog in ("cat", "echo", "printf"):
            targets = c.redirects  # `pytest > out.json` is captured output, not an edit
        elif c.prog == "tee":
            targets = [a for a in c.args if not a.startswith("-")]
        elif c.prog in ("sed", "perl"):
            targets = extract_sed_perl_targets(c.prog, c.args)
        elif c.prog == "apply_patch":
            targets = [m[2] for m in PATCH_FILE_RE.findall(c.heredoc)]
        elif _INTERPRETERS_RE.match(c.prog):
            body = c.heredoc or " ".join(c.args if any(a in ("-c", "-e") for a in c.args) else [])
            if _INLINE_WRITE_RE.search(body):
                targets = [p for p in _PATH_LITERAL_RE.findall(body) if safe_is_file(c.cwd / p)]
        if any(_is_repo_code(t, c.cwd, repo_root) for t in targets):
            edited, ran = True, False
        elif c.prog not in _NOT_A_RUN:
            ran = True
        tested = tested or bool(_TEST_CMD_RE.search(" ".join([c.prog, *c.args])))
    return edited, ran, tested


def turn_start(entries: list[dict]) -> int:
    return max((i for i, e in enumerate(entries) if is_user_prompt(e)), default=-1) + 1


def scan_turn(entries: list[dict], cwd: Path) -> dict[str, object]:
    events = list(iter_turn_events(entries[turn_start(entries) :]))
    results = {cid: (str(txt or ""), bool(failed)) for kind, txt, failed, cid in events if kind == "result" and cid}
    repo_root = find_repo_root(cwd)
    st: dict[str, object] = {"unexercised": False, "tests_failed": False, "text": ""}
    for kind, name, args, cid in events:
        if kind == "text":
            st["text"] = str(name)
        if kind != "tool":
            continue
        name = str(name)
        out, failed = results.get(cid or "", ("", False))
        if failed and DENIED_OUTPUT_RE.search(out):
            continue
        if name in EDIT_TOOLS or is_mcp_apply_edits(name):
            eff = tool_cwd(parse_args(args), cwd)
            if not failed and any(_is_repo_code(p, eff, repo_root) for p in edited_paths(name, args)):
                st["unexercised"] = True
        elif name in EXEC_TOOLS:
            edited, ran, tested = _command_effect(command_of(args) or "", tool_cwd(parse_args(args), cwd), repo_root)
            if edited or ran:
                st["unexercised"] = edited and not ran
            if tested and not BG_OUTPUT_RE.search(out):
                st["tests_failed"] = failed or bool(_FAILED_SUMMARY_RE.search(out))
        elif name in SUBAGENT_TOOLS or name.lower().startswith((*RUN_TOOL_PREFIXES, "mcp_")):
            st["unexercised"] = False
    return st


# ---- `[DEC-NN]` self sign-off --------------------------------------------------------------

_CHANGE_DIR_RE = re.compile(r"changes/(?!archive\b)([\w.-]*\w)")

def self_signed_decisions(entries: list[dict], cwd: Path) -> tuple[str, list[str]] | None:
    """Return `(proposal, ids)` for decisions this turn both introduced and ticked.

    A decision was already open to the human if its line appeared earlier in the session, in a file
    this turn read before writing it, or in a commit older than the turn, or if their prompt names it.
    """
    root = find_managed_root(cwd)
    if root is None:
        return None
    start = turn_start(entries)
    prompt = entries[start - 1] if start else {}
    named = set(re.findall(r"DEC-[A-Z0-9-]+", json.dumps(prompt, ensure_ascii=False)))
    known: set[tuple[str, str]] = set()  # (change slug, decision id)
    written: set[tuple[str, str]] = set()
    for in_turn, part in ((False, entries[:start]), (True, entries[start:])):
        slugs_of_call: dict[str | None, set[str]] = {}
        for kind, name, args, cid in iter_turn_events(part):
            if kind == "result":
                known |= {(s, d) for s in slugs_of_call.get(cid, ()) for d in _decision_ids(str(name))}
            if kind != "tool":
                continue
            # Scripts often build the path (`D / "proposal.md"`), so match the change folder; disk decides below.
            blob = json.dumps(args, ensure_ascii=False)
            slugs = slugs_of_call[cid] = set(_CHANGE_DIR_RE.findall(blob))
            parsed = parse_args(args)
            old = str(parsed.get("old_string") or "") if isinstance(parsed, dict) else ""
            # An id already in `written` stays there, so re-reading its own draft clears nothing.
            known |= {(s, d) for s in slugs for d in _decision_ids(old)}
            mentioned = {(s, d) for s in slugs for d in _decision_ids(blob)}
            if in_turn:
                written |= mentioned - known
            else:
                known |= mentioned
    for slug in sorted({s for s, _ in written}):
        for base in ("openspec/changes", "specs/changes", "changes"):
            rel = f"{base}/{slug}/proposal.md"
            if not safe_is_file(root / rel):
                continue
            mine = {d for s, d in written if s == slug} - named
            ticked = mine & checked_decisions(safe_read_text(root / rel))
            if ticked:
                ticked -= _decision_ids(text_before(root, rel, str(prompt.get("timestamp") or "")))
            if ticked:
                return rel, sorted(ticked)
    return None


def _decision_ids(text: str) -> set[str]:
    """IDs on decision lines (`- [ ] [DEC-01] …`), also inside JSON-escaped text or a quoted fragment."""
    return {m[1] for m in DEC_LINE_RE.findall(re.sub(r"\\n|\\?[\"']", "\n", text))}


# ---- Verdict -------------------------------------------------------------------------------

def block_reason(entries: list[dict], final_text: str | None, cwd: Path) -> str | None:
    st = scan_turn(entries, cwd)
    text = final_text if final_text is not None else str(st["text"])
    done = _claims(text, _DONE_RE) and not _UNVERIFIED_RE.search(text)
    if st["tests_failed"] and (done or _claims(text, _PASS_RE)) and not _ADMITS_FAILURE_RE.search(text):
        return (
            "The last test/build/lint command this turn failed, but your message says the work is done or the checks pass. "
            "Fix it and re-run, or report the failure."
        )
    if st["unexercised"] and not _UNVERIFIED_RE.search(text) and (_claims(text, _DONE_RE) or _claims(text, _PASS_RE)):
        return (
            "You edited code and ran nothing after the last edit, but your message says the work is done. "
            "Run the check that proves it and report the result, or say explicitly that it is unverified."
        )
    signed = self_signed_decisions(entries, cwd)
    if signed:
        return (
            f"`{signed[0]}` has {', '.join(signed[1])} written and ticked `[x]` in the same turn. Only the human signs off "
            "`[DEC-NN]` items: set them back to `- [ ]` and ask."
        )
    return None


def main() -> int:
    is_agy = False
    reason = None
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        is_agy = is_antigravity(payload)
        cwd = Path(str(payload.get("cwd") or (payload.get("workspacePaths") or [None])[0] or Path.cwd()))
        if is_agy:
            exec_num = payload.get("executionNum", 0)
            retry = payload.get("continuationActive") is True or (isinstance(exec_num, int) and exec_num > 0)
            skip = retry or payload.get("terminationReason") not in (None, "", "NO_TOOL_CALL")
            transcript, final = resolve_agy_transcript(payload), None
        else:
            skip = bool(payload.get("stop_hook_active"))
            transcript = payload.get("transcript_path") or resolve_codex_transcript(str(payload.get("session_id") or ""))
            final = payload.get("last_assistant_message")
        if not skip and transcript and safe_is_file(Path(transcript)):
            reason = block_reason(load_transcript_entries(Path(transcript)), final if isinstance(final, str) else None, cwd)
    except Exception:  # fail open: a broken hook must never trap the session
        reason = None
    if reason:
        print(json.dumps({"decision": "continue" if is_agy else "block", "reason": reason}))
    elif is_agy:
        print(json.dumps({"decision": "allow"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
