#!/usr/bin/env python3
"""Layer 1 minimal Shell & SQL safety/write analyzer for ai-toolkit hooks.

Imports ONLY stdlib + `_harness_common` (Python 3.9+).
Designed for clarity, linearity, and everyday developer/LLM commands — NOT an adversarial shell VM.
Provides:
  - `split_shell_segments`: linear quote/paren/heredoc-aware splitter (`;`, `&&`, `||`, `|`, `\\n`)
  - `shlex_tokens` & `unwrap_command_tokens`: clean wrapper unwrapping (`env`, `sudo`, `bash -c`, `uv run`, etc.)
  - `strip_sql_literals_and_comments`: prevents false SQL hits inside strings/comments
  - `check_rule1_shell`: Rule 1 hard blocks (bulk git add/commit-a, force-push main, reset --hard, rm -rf, .env, SQL, docker -v)
  - `extract_shell_write_targets`: clean write/delete/archive target extraction (tracking `cd` & `git -C`)
  - `is_pure_git_restore` & `is_readonly_shell_cmd`
"""
from __future__ import annotations

import posixpath
import re
import shlex
from pathlib import Path

from _harness_common import (
    BUILD_ARTIFACT_DIRS,
    EPHEMERAL_CLEANUP_DIRS,
    PATCH_FILE_RE,
    SAFE_ENV_BASENAME_RE,
    SECRET_BASENAME_RE,
    expand_tilde,
    find_git_worktree_root,
    is_scratch_temp_path,
    safe_is_dir,
    safe_is_file,
    safe_read_text,
)

_WRAPPER_PROGS = frozenset({"sudo", "env", "command", "nohup", "time", "nice", "exec", "doas", "stdbuf", "xargs"})
_PROTECTED_BRANCHES = frozenset({"main", "master"})
_SQL_CLI_PROGS = frozenset({"psql", "mysql", "mariadb", "sqlite3", "duckdb", "clickhouse-client", "mongosh"})
_DELETE_FROM_RE = re.compile(r"\bdelete\s+from\s+([^\s;]+)(.*)", re.I | re.S)
_HEREDOC_RE = re.compile(r"(?<!<)<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_-]*)['\"]?")
_READONLY_PROGS = frozenset({
    "ls", "ll", "cat", "head", "tail", "wc", "pwd", "echo", "printf", "true", "false",
    "rg", "grep", "egrep", "fgrep", "ag", "fd", "which", "whereis", "type", "file", "stat",
    "du", "df", "ps", "uname", "id", "whoami", "date", "env", "printenv", "tree", "diff",
})
_READONLY_GIT_SUBS = frozenset({
    "status", "diff", "log", "show", "branch", "tag", "rev-parse", "rev-list", "ls-files",
    "ls-tree", "cat-file", "describe", "shortlog", "blame", "grep", "config", "remote",
    "merge-base", "for-each-ref", "show-ref", "reflog", "check-ignore",
})
_SAFE_POST_VERIFY_GIT_SUBS = _READONLY_GIT_SUBS | frozenset({"add", "stage", "commit", "push", "fetch", "switch"})


# ---- Linear shell segment splitter, heredoc capture & quote-aware redirects ----------------

def _split_with_heredocs(cmd: str) -> list[tuple[str, str, str]]:
    """Split shell command into `(segment, sep_after, heredoc_body)` preserving quotes, parens, `&`, and heredocs."""
    if not cmd or not cmd.strip():
        return []
    lines = cmd.splitlines()
    cleaned_lines: list[str] = []
    line_heredocs: list[str] = []
    heredoc_end: str | None = None
    cur_body: list[str] = []
    cur_header_idx: int | None = None
    for ln in lines:
        if heredoc_end is not None:
            if ln.strip() == heredoc_end:
                if cur_header_idx is not None:
                    line_heredocs[cur_header_idx] = "\n".join(cur_body)
                heredoc_end = None
                cur_body = []
                cur_header_idx = None
            else:
                cur_body.append(ln)
            continue
        cleaned_lines.append(ln)
        line_heredocs.append("")
        m_hd = _HEREDOC_RE.search(ln)
        if m_hd and "<<<" not in ln:
            heredoc_end = m_hd.group(1)
            cur_header_idx = len(cleaned_lines) - 1
            cur_body = []
    if heredoc_end is not None and cur_header_idx is not None and cur_body:
        line_heredocs[cur_header_idx] = "\n".join(cur_body)

    src = "\n".join(cleaned_lines)
    out: list[tuple[str, str, str]] = []
    buf: list[str] = []
    seg_bodies: list[str] = []
    line_idx = 0
    if line_heredocs and line_heredocs[0]:
        seg_bodies.append(line_heredocs[0])
    in_sq = False
    in_dq = False
    esc = False
    paren_depth = 0
    i = 0
    n = len(src)

    def _flush(sep: str) -> None:
        nonlocal buf, seg_bodies
        seg = "".join(buf).strip()
        if seg:
            body = "\n".join(b for b in seg_bodies if b)
            out.append((seg, sep, body))
        buf = []
        seg_bodies = []

    while i < n:
        ch = src[i]
        if esc:
            buf.append(ch)
            esc = False
            i += 1
            continue
        if ch == "\\" and not in_sq:
            buf.append(ch)
            esc = True
            i += 1
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            buf.append(ch)
            i += 1
            continue
        if not in_sq and not in_dq:
            if ch == "#" and (not buf or buf[-1] in " \t\n;"):
                while i < n and src[i] != "\n":
                    i += 1
                continue
            if ch == "(" or (ch == "$" and i + 1 < n and src[i + 1] == "("):
                paren_depth += 1
                buf.append(ch)
                if ch == "$":
                    buf.append("(")
                    i += 2
                else:
                    i += 1
                continue
            if ch == ")" and paren_depth > 0:
                paren_depth -= 1
                buf.append(ch)
                i += 1
                continue
            if paren_depth == 0:
                two = src[i : i + 2]
                if two in ("&&", "||"):
                    _flush(two)
                    i += 2
                    continue
                if two == "|&":
                    _flush("|")
                    i += 2
                    continue
                if ch == "\n":
                    _flush("\n")
                    line_idx += 1
                    if line_idx < len(line_heredocs) and line_heredocs[line_idx]:
                        seg_bodies.append(line_heredocs[line_idx])
                    i += 1
                    continue
                if ch in (";", "|"):
                    _flush(ch)
                    i += 1
                    continue
                # Background `&` (NOT `>&`, `<&`, `&>`, or `&&`)
                prev_ch = src[i - 1] if i > 0 else ""
                next_ch = src[i + 1] if i + 1 < n else ""
                if ch == "&" and prev_ch not in (">", "<") and next_ch not in (">", "&"):
                    _flush("&")
                    i += 1
                    continue
        if ch == "\n":
            line_idx += 1
            if line_idx < len(line_heredocs) and line_heredocs[line_idx]:
                seg_bodies.append(line_heredocs[line_idx])
        buf.append(ch)
        i += 1
    _flush("")
    return out


def split_shell_segments(cmd: str) -> list[tuple[str, str]]:
    """Split a shell command into `(segment, sep_after)` handling quotes, `$(...)`, `&`, and heredocs linearly."""
    return [(s, sep) for s, sep, _ in _split_with_heredocs(cmd)]


def unwrap_subshell(seg: str) -> tuple[str | None, str]:
    """If `seg` is a subshell `(...)` or group `{ ...; }`, return `(inner_cmd, trailing_text)` else `(None, '')`."""
    s = seg.strip()
    if len(s) < 2 or s[0] not in ("(", "{"):
        return None, ""
    open_ch = s[0]
    close_ch = ")" if open_ch == "(" else "}"
    if open_ch == "{" and len(s) >= 2 and s[1] not in (" ", "\t", "\n"):
        return None, ""
    depth = 0
    in_sq = False
    in_dq = False
    esc = False
    for i, ch in enumerate(s):
        if esc:
            esc = False
            continue
        if ch == "\\" and not in_sq:
            esc = True
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            continue
        if not in_sq and not in_dq:
            if ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return s[1:i].strip(), s[i + 1 :].strip()
    return None, ""


def extract_unquoted_redirects(seg: str) -> list[str]:
    """Extract output redirection target paths from unquoted shell syntax only (never matches `>` inside quotes)."""
    targets: list[str] = []
    in_sq = False
    in_dq = False
    esc = False
    paren_depth = 0
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        if esc:
            esc = False
            i += 1
            continue
        if ch == "\\" and not in_sq:
            esc = True
            i += 1
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            i += 1
            continue
        if not in_sq and not in_dq:
            if ch == "(" or (ch == "$" and i + 1 < n and seg[i + 1] == "("):
                paren_depth += 1
                i += 2 if ch == "$" else 1
                continue
            if ch == ")" and paren_depth > 0:
                paren_depth -= 1
                i += 1
                continue
            if paren_depth == 0 and ch == ">":
                # Skip process substitution `>(...)` and fd dup `>&2`
                if i + 1 < n and seg[i + 1] in ("(", "&"):
                    i += 2
                    continue
                j = i + 1
                if j < n and seg[j] in (">", "|"):
                    j += 1
                while j < n and seg[j] in (" ", "\t"):
                    j += 1
                if j < n and seg[j] == "&":
                    i = j + 1
                    continue
                # Read next shell word (respecting quotes around target filename)
                wbuf: list[str] = []
                w_sq = False
                w_dq = False
                w_esc = False
                while j < n:
                    c = seg[j]
                    if w_esc:
                        wbuf.append(c)
                        w_esc = False
                        j += 1
                        continue
                    if c == "\\" and not w_sq:
                        w_esc = True
                        j += 1
                        continue
                    if c == "'" and not w_dq:
                        w_sq = not w_sq
                        j += 1
                        continue
                    if c == '"' and not w_sq:
                        w_dq = not w_dq
                        j += 1
                        continue
                    if not w_sq and not w_dq and c in (" ", "\t", "\n", ";", "|", "&", "(", ")", "<", ">"):
                        break
                    wbuf.append(c)
                    j += 1
                word = "".join(wbuf).strip()
                if word:
                    targets.append(word)
                i = j
                continue
        i += 1
    return targets


def shlex_tokens(seg: str) -> list[str]:
    try:
        return shlex.split(seg, posix=True)
    except ValueError:
        return seg.split()


def _strip_leading_assignments_and_wrappers(tokens: list[str]) -> list[str]:
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok in ("!", "if", "then", "else", "elif", "do", "{", "("):
            i += 1
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
            i += 1
            continue
        prog = Path(tok).name
        if prog in _WRAPPER_PROGS:
            i += 1
            while i < n and tokens[i].startswith("-"):
                if prog in ("env", "sudo") and tokens[i] in ("-u", "-C", "-g"):
                    i += 2
                else:
                    i += 1
            continue
        if prog == "timeout" and i + 1 < n:
            i += 1
            while i < n and tokens[i].startswith("-"):
                i += 2 if tokens[i] in ("-k", "-s", "--signal", "--kill-after") else 1
            if i < n:
                i += 1  # duration
            continue
        break
    return tokens[i:]


def unwrap_command_tokens(tokens: list[str]) -> list[str]:
    """Strip wrappers (`env`, `sudo`, `timeout`, `uv run`, `poetry run`, `npx`, `bash -c`, etc.)."""
    cur = _strip_leading_assignments_and_wrappers(tokens)
    for _ in range(4):
        if not cur:
            return []
        prog = Path(cur[0]).name
        # `bash -c "..."` / `sh -c "..."`
        if prog in ("bash", "sh", "zsh") and len(cur) >= 3:
            c_idx = next((idx for idx in range(1, min(len(cur) - 1, 5)) if cur[idx] == "-c" or (cur[idx].startswith("-") and not cur[idx].startswith("--") and "c" in cur[idx][1:])), None)
            if c_idx is not None and c_idx + 1 < len(cur):
                inner = cur[c_idx + 1]
                segs = split_shell_segments(inner)
                if len(segs) == 1:
                    cur = _strip_leading_assignments_and_wrappers(shlex_tokens(segs[0][0]))
                    continue
                return cur
        # `uv run <cmd>`, `poetry run <cmd>`, `pdm run <cmd>`, `pipenv run <cmd>`, `bundle exec <cmd>`
        if prog in ("uv", "poetry", "pdm", "pipenv", "hatch", "pixi", "conda") and len(cur) >= 3 and cur[1] == "run":
            j = 2
            while j < len(cur) and cur[j].startswith("-"):
                j += 2 if cur[j] in ("--with", "-p", "--python", "-n", "--name", "-e", "--env") else 1
            cur = _strip_leading_assignments_and_wrappers(cur[j:])
            continue
        if prog in ("bundle", "pnpm", "yarn", "npm") and len(cur) >= 3 and cur[1] == "exec":
            j = 2
            if j < len(cur) and cur[j] == "--":
                j += 1
            cur = _strip_leading_assignments_and_wrappers(cur[j:])
            continue
        if prog in ("npx", "uvx", "pipx", "cross-env", "dotenv") and len(cur) >= 2:
            j = 1
            while j < len(cur) and (cur[j].startswith("-") or "=" in cur[j]):
                j += 1
            if prog == "pipx" and j < len(cur) and cur[j] == "run":
                j += 1
            cur = _strip_leading_assignments_and_wrappers(cur[j:])
            continue
        break
    return cur


# ---- SQL literal/comment sanitizer ---------------------------------------------------------

def strip_sql_literals_and_comments(sql: str) -> str:
    """Replace SQL comments (`--`, `/* */`) and string literals (`'...'`) with spaces to avoid false positives."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        two = sql[i : i + 2]
        if two == "--":
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
            continue
        if two == "/*":
            end = sql.find("*/", i + 2)
            i = (end + 2) if end >= 0 else n
            out.append(" ")
            continue
        if sql[i] == "'":
            i += 1
            while i < n:
                if sql[i] == "'" and i + 1 < n and sql[i + 1] == "'":
                    i += 2
                    continue
                if sql[i] == "'":
                    i += 1
                    break
                i += 1
            out.append("''")
            continue
        out.append(sql[i])
        i += 1
    return "".join(out)


def _has_destructive_sql(sql: str) -> bool:
    clean = strip_sql_literals_and_comments(sql)
    for stmt in clean.split(";"):
        s = stmt.strip()
        if not s:
            continue
        if re.search(r"\b(?:drop\s+(?:table|database|schema)|truncate\s+(?:table\s+)?\w+)", s, re.I):
            return True
        m_del = _DELETE_FROM_RE.search(s)
        if m_del and not re.search(r"\bwhere\b", m_del.group(2), re.I):
            return True
    return False


# ---- Secret-file & git helpers -------------------------------------------------------------

def is_secret_path(raw: str) -> bool:
    base = posixpath.basename(raw.replace("\\", "/").strip().rstrip("/"))
    if not base or SAFE_ENV_BASENAME_RE.match(base):
        return False
    return bool(SECRET_BASENAME_RE.match(base))


def _short_flag_has(tok: str, chars: str, value_flags: str = "") -> bool:
    """True if short-flag bundle `tok` (e.g. `-am`) contains any char in `chars` before any value-taking flag."""
    if not tok.startswith("-") or tok.startswith("--") or len(tok) < 2:
        return False
    for ch in tok[1:]:
        if ch in value_flags:
            return False
        if ch in chars:
            return True
    return False


def _current_git_branch(cwd: Path) -> str:
    """Read current branch name directly from `.git/HEAD` (0 subprocesses, stays acyclic in Layer 1)."""
    git_root = find_git_worktree_root(cwd)
    if git_root is None:
        return ""
    entry = git_root / ".git"
    if safe_is_file(entry):
        txt = safe_read_text(entry).strip()
        if txt.startswith("gitdir:"):
            gd = Path(txt.split(":", 1)[1].strip())
            entry = gd if gd.is_absolute() else (git_root / gd)
    if not safe_is_dir(entry):
        return ""
    head = safe_read_text(entry / "HEAD").strip()
    if head.startswith("ref:"):
        ref = head.split(":", 1)[1].strip()
        return ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
    return ""


def _parse_git_invocation(tokens: list[str], cwd: Path) -> tuple[Path, str, list[str]]:
    """Parse `git [-C dir] [global flags] <subcmd> <rest>` -> `(eff_cwd, subcmd, rest)`."""
    eff = cwd
    i = 1
    n = len(tokens)
    while i < n:
        t = tokens[i]
        if t == "-C" and i + 1 < n:
            d = Path(expand_tilde(tokens[i + 1]))
            eff = d if d.is_absolute() else (eff / d)
            i += 2
            continue
        if t.startswith("-C") and len(t) > 2:
            d = Path(expand_tilde(t[2:]))
            eff = d if d.is_absolute() else (eff / d)
            i += 1
            continue
        if t in ("-c", "--git-dir", "--work-tree", "--namespace") and i + 1 < n:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        return eff, t, tokens[i + 1 :]
    return eff, "", []


# ---- Rule 1 Global Safety Check ------------------------------------------------------------

def check_rule1_shell(cmd: str, cwd: Path | None = None) -> str | None:
    """Return a hard-deny reason if `cmd` violates Rule 1 global safety guardrails, else None."""
    cur_cwd = cwd or Path.cwd()
    prev_pipe_sql = ""
    home_str = str(Path.home()).rstrip("/")

    for seg, sep, hd_body in _split_with_heredocs(cmd):
        pipe_in = prev_pipe_sql
        prev_pipe_sql = ""

        # Recurse into subshell `(...)` / `{ ...; }` (and inspect any trailing redirects after `)`!)
        sub_inner, sub_tail = unwrap_subshell(seg)
        if sub_inner is not None:
            for tgt in extract_unquoted_redirects(sub_tail):
                if is_secret_path(tgt):
                    return f"Blocked: direct shell redirect to secret/credential file `{tgt}`."
            inner_err = check_rule1_shell(sub_inner, cur_cwd)
            if inner_err:
                return inner_err
            continue

        # Check unquoted redirections targeting secret files (`.env`, private keys)
        for tgt in extract_unquoted_redirects(seg):
            if is_secret_path(tgt):
                return f"Blocked: direct shell redirect to secret/credential file `{tgt}`."

        raw_toks = _strip_leading_assignments_and_wrappers(shlex_tokens(seg))
        if not raw_toks:
            continue

        # Capture unquoted stdout text for piped SQL detection (`echo "DROP TABLE..." | psql db`)
        if sep == "|":
            p_name = Path(raw_toks[0]).name
            if p_name in ("echo", "printf"):
                prev_pipe_sql = " ".join(a for a in raw_toks[1:] if not a.startswith("-"))
            elif p_name == "cat" and hd_body:
                prev_pipe_sql = hd_body

        # Expand `bash -c "..."` / `sh -c "..."` recursively
        if Path(raw_toks[0]).name in ("bash", "sh", "zsh") and len(raw_toks) >= 3:
            c_idx = next((idx for idx in range(1, min(len(raw_toks) - 1, 5)) if raw_toks[idx] == "-c" or _short_flag_has(raw_toks[idx], "c")), None)
            if c_idx is not None and c_idx + 1 < len(raw_toks):
                inner_err = check_rule1_shell(raw_toks[c_idx + 1], cur_cwd)
                if inner_err:
                    return inner_err
                continue

        toks = unwrap_command_tokens(raw_toks)
        if not toks:
            continue
        prog = Path(toks[0]).name
        rest = toks[1:]

        if prog == "cd" and rest and not rest[0].startswith("-"):
            d = Path(expand_tilde(rest[0]))
            cur_cwd = d if d.is_absolute() else (cur_cwd / d)
            continue

        # 1. Git Rule 1 guardrails
        if prog == "git":
            gcwd, sub, grest = _parse_git_invocation(toks, cur_cwd)
            if sub in ("add", "stage"):
                flags = [a for a in grest if a.startswith("-")]
                pos = [a for a in grest if not a.startswith("-")]
                if any(f in ("-A", "--all", "-u", "--update") or _short_flag_has(f, "Au") for f in flags):
                    return "Blocked: bulk `git add`/`stage` (`-A`, `--all`, `-u`, `--update`) is forbidden; stage explicit files for this task only."
                if any(p in (".", "..", "./", ":/", "*") for p in pos):
                    return "Blocked: bulk `git add`/`stage` (`.`, `..`, `:/`, `*`) is forbidden; stage explicit files for this task only."
                if any(f in ("-f", "--force") for f in flags) and any(is_secret_path(p) for p in pos):
                    return "Blocked: `git add -f` on secret/credential file is forbidden."
            elif sub == "commit":
                if any(a in ("-a", "--all") or _short_flag_has(a, "a", value_flags="mFCcutS") for a in grest):
                    return "Blocked: `git commit -a` / `--all` is forbidden; explicitly `git add <files>` for this task only."
            elif sub == "push":
                is_mirror = any(a == "--mirror" for a in grest)
                is_force = is_mirror or any(
                    a in ("-f", "--force", "--force-with-lease")
                    or a.startswith("--force-with-lease=")
                    or _short_flag_has(a, "f", value_flags="o")
                    or a.startswith("+")
                    for a in grest
                )
                is_delete = any(a in ("-d", "--delete") or (a.startswith(":") and len(a) > 1) for a in grest)
                pos = []
                idx_g = 0
                while idx_g < len(grest):
                    g = grest[idx_g]
                    if g in ("-o", "--push-option", "--repo", "--receive-pack", "--exec") and idx_g + 1 < len(grest):
                        idx_g += 2
                        continue
                    if not g.startswith("-"):
                        pos.append(g)
                    idx_g += 1
                cur_branch = _current_git_branch(gcwd)
                targets_protected = is_mirror
                if len(pos) >= 2:
                    for p in pos[1:]:
                        dst_ref = p.lstrip("+").split(":")[-1]
                        if dst_ref.startswith("refs/heads/"):
                            dst_ref = dst_ref[len("refs/heads/"):]
                        if dst_ref == "HEAD" or (dst_ref == "" and p.lstrip("+") == "HEAD"):
                            dst_ref = cur_branch
                        if dst_ref in _PROTECTED_BRANCHES or "*" in p:
                            targets_protected = True
                elif is_force and cur_branch in _PROTECTED_BRANCHES:
                    targets_protected = True
                if (is_force or is_delete) and targets_protected:
                    return "Blocked: force-pushing or deleting `main`/`master` requires explicit human approval."
            elif sub == "reset" and any(a == "--hard" for a in grest):
                return "Blocked: `git reset --hard` discards uncommitted work; ask the user before running."
            elif sub == "checkout":
                if any(a in ("-f", "--force") or _short_flag_has(a, "f", value_flags="bB") for a in grest):
                    return "Blocked: `git checkout -f` discards uncommitted work; ask the user first."
                if any(a in (".", "./") for a in grest if not a.startswith("-")):
                    return "Blocked: `git checkout -- .` discards the whole working tree; ask the user or target specific files."
            elif sub == "switch":
                if any(a in ("-f", "--force", "--discard-changes") or _short_flag_has(a, "f", value_flags="cC") for a in grest):
                    return "Blocked: `git switch --discard-changes` / `-f` discards uncommitted work; ask the user first."
            elif sub == "restore":
                has_staged = any(a in ("-S", "--staged") or _short_flag_has(a, "S", value_flags="s") for a in grest)
                has_wt = any(a in ("-W", "--worktree") or _short_flag_has(a, "W", value_flags="s") for a in grest)
                if (not has_staged or has_wt) and any(a in (".", "./") for a in grest if not a.startswith("-")):
                    return "Blocked: `git restore .` discards the whole working tree; target specific files or ask the user."
            elif sub == "clean":
                is_dry = any(a in ("-n", "--dry-run") or _short_flag_has(a, "n", value_flags="e") for a in grest)
                is_force_c = any(a == "--force" or _short_flag_has(a, "f", value_flags="e") for a in grest)
                if is_force_c and not is_dry:
                    return "Blocked: `git clean -f` permanently deletes untracked files; ask the user first."
            elif sub == "stash":
                stash_sub = next((a for a in grest if not a.startswith("-")), "")
                if stash_sub in ("drop", "clear"):
                    return "Blocked: `git stash drop/clear` permanently destroys stashed work; ask the user first."
            continue

        # 2. Catastrophic `rm -rf` on `/`, `/*`, `~`, `~/*`, `$HOME`, `$HOME/*`, resolved home, `.`, `..`, `.git`
        if prog in ("rm", "shred"):
            pos = [a for a in rest if not a.startswith("-")]
            for p in pos:
                norm_p = p.rstrip("/") or ("/" if p.startswith("/") else "")
                exp_p = expand_tilde(p.replace("$HOME", home_str).replace("${HOME}", home_str))
                exp_norm = exp_p.rstrip("/") or ("/" if exp_p.startswith("/") else "")
                if (
                    norm_p in ("/", "/*", "~", "~/*", "$HOME", "${HOME}", "$HOME/*", "${HOME}/*", ".", "..", ".git")
                    or exp_norm in ("/", "/*", home_str, f"{home_str}/*")
                    or norm_p.endswith("/.git")
                ):
                    return f"Blocked: destructive `{prog}` on protected path `{p}`."
                if is_secret_path(p):
                    return f"Blocked: destructive `{prog}` on secret/credential file `{p}`."
            continue

        # 3. `docker compose down -v` / `--volumes` & `docker [compose] exec ... <sql_cli>`
        if prog in ("docker", "docker-compose"):
            low_args = [a.lower() for a in rest]
            if "down" in low_args and any(a in ("-v", "--volumes") or _short_flag_has(a, "v") for a in low_args):
                return "Blocked: `docker compose down -v` destroys persistent database volumes; ask the user first."
            if "exec" in low_args or "run" in low_args:
                idx_e = low_args.index("exec") if "exec" in low_args else low_args.index("run")
                inner_args = " ".join(rest[idx_e + 1 :])
                if any(cli in inner_args for cli in _SQL_CLI_PROGS):
                    sql_payload = "\n".join(x for x in (inner_args, hd_body, pipe_in) if x)
                    if ":memory:" not in inner_args and _has_destructive_sql(sql_payload):
                        return "Blocked: destructive SQL (`DROP`/`TRUNCATE`/unfiltered `DELETE`) via `docker exec`; ask the user first."
            continue

        # 4. Destructive SQL CLIs (inline args, heredoc body, or piped stdin; skip `:memory:`)
        if prog in _SQL_CLI_PROGS:
            joined = " ".join(rest)
            sql_payload = "\n".join(x for x in (joined, hd_body, pipe_in) if x)
            if ":memory:" not in joined and _has_destructive_sql(sql_payload):
                return f"Blocked: destructive SQL (`DROP`/`TRUNCATE`/unfiltered `DELETE`) in `{prog}`; ask the user first."
            continue

        # 5. Direct shell writes to `.env*` / private keys (`cp`, `mv`, `tee`, `sed -i`, `touch`)
        if prog in ("tee", "touch", "sed"):
            if prog == "sed" and not any(a == "-i" or a.startswith("-i") for a in rest):
                continue
            targets_s = [a for a in rest if not a.startswith("-") and not a.startswith((">(", "<("))]
            if prog == "sed" and targets_s:
                targets_s = targets_s[1:]
            for t in targets_s:
                if is_secret_path(t):
                    return f"Blocked: direct modification of secret/credential file `{t}`."
        elif prog in ("cp", "mv"):
            pos = [a for a in rest if not a.startswith("-")]
            if len(pos) >= 2:
                src_p, dst_p = pos[0], pos[-1]
                # Allow `cp .env.example .env` / `.env.local` (standard fresh-setup workflow)
                if prog == "cp" and SAFE_ENV_BASENAME_RE.match(posixpath.basename(src_p)):
                    continue
                if is_secret_path(dst_p) or (prog == "mv" and is_secret_path(src_p)):
                    return f"Blocked: `{prog}` targeting secret/credential file `{dst_p}`."
    return None


# ---- Shell write-target extraction ---------------------------------------------------------

def _resolve_joined_posix(raw_p: str, base_cwd: Path) -> str:
    p = Path(expand_tilde(raw_p))
    if not p.is_absolute():
        p = base_cwd / p
    return posixpath.normpath(p.as_posix())


def extract_shell_write_targets(cmd: str, cwd: Path | None = None) -> list[tuple[str, str]]:
    """Extract `(mode, path)` targets (`write` | `delete` | `archive`) from standard shell commands."""
    cur_cwd = cwd or Path.cwd()
    out: list[tuple[str, str]] = []

    def _emit(mode: str, raw_p: str, base_cwd: Path) -> None:
        s = raw_p.strip("'\"")
        if not s or s.startswith(("-", ">(", "<(", "/dev/")):
            return
        # Skip explicit scratch-temp paths (`/tmp/...`, `$TMPDIR/...`), NOT relative paths when cwd itself is in `/tmp`!
        if (s.startswith("/") or s.startswith(("$TMPDIR", "${TMPDIR}"))) and is_scratch_temp_path(s, None) and mode != "delete":
            return
        p = Path(expand_tilde(s))
        if not p.is_absolute():
            p = base_cwd / p
        out.append((mode, str(p)))

    for seg, _sep, hd_body in _split_with_heredocs(cmd):
        sub_inner, sub_tail = unwrap_subshell(seg)
        if sub_inner is not None:
            out.extend(extract_shell_write_targets(sub_inner, cur_cwd))
            for tgt in extract_unquoted_redirects(sub_tail):
                _emit("write", tgt, cur_cwd)
            continue

        # Quote-aware output redirections
        for tgt in extract_unquoted_redirects(seg):
            _emit("write", tgt, cur_cwd)

        raw_toks = _strip_leading_assignments_and_wrappers(shlex_tokens(seg))
        if not raw_toks:
            continue
        if Path(raw_toks[0]).name in ("bash", "sh", "zsh") and len(raw_toks) >= 3:
            c_idx = next((idx for idx in range(1, min(len(raw_toks) - 1, 5)) if raw_toks[idx] == "-c" or _short_flag_has(raw_toks[idx], "c")), None)
            if c_idx is not None and c_idx + 1 < len(raw_toks):
                out.extend(extract_shell_write_targets(raw_toks[c_idx + 1], cur_cwd))
                continue

        toks = unwrap_command_tokens(raw_toks)
        if not toks:
            continue
        prog = Path(toks[0]).name
        rest = toks[1:]

        if prog == "cd" and rest and not rest[0].startswith("-"):
            d = Path(expand_tilde(rest[0]))
            cur_cwd = d if d.is_absolute() else (cur_cwd / d)
            continue

        # Codex shell-heredoc `apply_patch <<'EOF'`
        if prog == "apply_patch" and hd_body:
            for op, mv, raw_p in PATCH_FILE_RE.findall(hd_body):
                if mv == "Move" and out:
                    prev_m, prev_p = out[-1]
                    if prev_m == "write":
                        out[-1] = ("delete", prev_p)
                    _emit("write", raw_p.strip(), cur_cwd)
                else:
                    _emit("delete" if op == "Delete" else "write", raw_p.strip(), cur_cwd)
            continue

        if prog == "tee":
            for a in rest:
                if a.startswith(("-", ">(", "<(")):
                    continue
                _emit("write", a, cur_cwd)
        elif prog in ("touch",):
            for a in rest:
                if not a.startswith("-"):
                    _emit("write", a, cur_cwd)
        elif prog in ("sed", "perl"):
            if any(a == "-i" or a.startswith("-i") for a in rest):
                pos = [a for a in rest if not a.startswith("-")]
                for a in pos[1:]:
                    _emit("write", a, cur_cwd)
        elif prog in ("rm", "rmdir", "unlink", "shred"):
            for a in rest:
                if a.startswith("-"):
                    continue
                if posixpath.basename(a.rstrip("/")) in (EPHEMERAL_CLEANUP_DIRS | BUILD_ARTIFACT_DIRS):
                    continue
                _emit("delete", a, cur_cwd)
        elif prog in ("cp", "mv"):
            pos = [a for a in rest if not a.startswith("-")]
            if len(pos) >= 2:
                dst = pos[-1]
                src_full = _resolve_joined_posix(pos[0], cur_cwd)
                dst_full = _resolve_joined_posix(dst, cur_cwd)
                if prog == "mv" and len(pos) == 2 and "changes/archive" in dst_full and "changes/" in src_full:
                    _emit("archive", pos[0], cur_cwd)
                    _emit("archive_dest", dst, cur_cwd)
                else:
                    if prog == "mv":
                        for s_arg in pos[:-1]:
                            _emit("delete", s_arg, cur_cwd)
                    _emit("write", dst, cur_cwd)
        elif prog == "git":
            gcwd, sub, grest = _parse_git_invocation(toks, cur_cwd)
            pos = [a for a in grest if not a.startswith("-")]
            if sub == "mv" and len(pos) >= 2:
                dst = pos[-1]
                src_full = _resolve_joined_posix(pos[0], gcwd)
                dst_full = _resolve_joined_posix(dst, gcwd)
                if len(pos) == 2 and "changes/archive" in dst_full and "changes/" in src_full:
                    _emit("archive", pos[0], gcwd)
                    _emit("archive_dest", dst, gcwd)
                else:
                    _emit("delete", pos[0], gcwd)
                    _emit("write", dst, gcwd)
            elif sub == "rm":
                for a in pos:
                    _emit("delete", a, gcwd)
        elif prog in ("curl", "wget"):
            for idx_a, a in enumerate(rest):
                if a in ("-o", "-O", "--output", "--output-document") and idx_a + 1 < len(rest):
                    _emit("write", rest[idx_a + 1], cur_cwd)
    return out


def is_pure_git_restore(cmd: str, cwd: Path | None = None) -> tuple[bool, set[str]]:
    """True if `cmd` ONLY restores tracked paths from `HEAD` (`git checkout -- <p>` / `git restore <p>`)."""
    segs = split_shell_segments(cmd)
    if not segs:
        return False, set()
    cur_cwd = cwd or Path.cwd()
    paths: set[str] = set()
    for seg, _ in segs:
        toks = unwrap_command_tokens(shlex_tokens(seg))
        if not toks or Path(toks[0]).name != "git":
            return False, set()
        gcwd, sub, grest = _parse_git_invocation(toks, cur_cwd)
        if sub == "checkout" and "--" in grest:
            idx = grest.index("--")
            args = grest[idx + 1 :]
        elif sub == "restore":
            args = [a for a in grest if not a.startswith("-")]
        else:
            return False, set()
        if not args or any(a in (".", "./") for a in args):
            return False, set()
        for a in args:
            p = Path(expand_tilde(a))
            paths.add(str(p if p.is_absolute() else (gcwd / p)))
    return bool(paths), paths


def is_readonly_shell_cmd(cmd: str) -> bool:
    """Fast heuristic: True when every segment in `cmd` is purely read-only (no unquoted redirects or mutations)."""
    if not cmd:
        return True
    segs = split_shell_segments(cmd)
    if not segs:
        return True
    for seg, _ in segs:
        sub_inner, sub_tail = unwrap_subshell(seg)
        if sub_inner is not None:
            if extract_unquoted_redirects(sub_tail) or not is_readonly_shell_cmd(sub_inner):
                return False
            continue
        if extract_unquoted_redirects(seg):
            return False
        toks = unwrap_command_tokens(shlex_tokens(seg))
        if not toks:
            continue
        prog = Path(toks[0]).name
        rest = toks[1:]
        if prog in _READONLY_PROGS:
            continue
        if prog == "find" and not any(a in ("-delete", "-exec", "-execdir", "-ok") for a in rest):
            continue
        if prog == "git":
            _, sub, _ = _parse_git_invocation(toks, Path.cwd())
            if sub in _READONLY_GIT_SUBS:
                continue
        if prog == "cd":
            continue
        return False
    return True


def is_pure_git_commit_or_switch_cmd(cmd: str) -> tuple[bool, bool]:
    """Return `(all_safe_post_verify, contains_branch_switch)` for post-verify commit/switch detection."""
    segs = split_shell_segments(cmd)
    if not segs:
        return True, False
    has_switch = False
    for seg, _ in segs:
        sub_inner, sub_tail = unwrap_subshell(seg)
        if sub_inner is not None:
            if extract_unquoted_redirects(sub_tail):
                return False, False
            ok_sub, sw_sub = is_pure_git_commit_or_switch_cmd(sub_inner)
            if not ok_sub:
                return False, False
            has_switch = has_switch or sw_sub
            continue
        if extract_unquoted_redirects(seg):
            return False, False
        if is_readonly_shell_cmd(seg):
            continue
        toks = unwrap_command_tokens(shlex_tokens(seg))
        if not toks or Path(toks[0]).name != "git":
            return False, False
        _, sub, grest = _parse_git_invocation(toks, Path.cwd())
        if sub == "switch":
            has_switch = True
            continue
        if sub == "checkout":
            if "--" in grest or any(a in ("-f", "--force", ".", "./") for a in grest):
                return False, False
            has_switch = True
            continue
        if sub in _SAFE_POST_VERIFY_GIT_SUBS:
            continue
        return False, False
    return True, has_switch


def cmd_runs_git_commit(cmd: str) -> bool:
    """True when any segment runs `git commit` (used to distinguish branch switch from same-turn self-signed commits)."""
    for seg, _ in split_shell_segments(cmd):
        sub_inner, _ = unwrap_subshell(seg)
        if sub_inner is not None:
            if cmd_runs_git_commit(sub_inner):
                return True
            continue
        toks = unwrap_command_tokens(shlex_tokens(seg))
        if toks and Path(toks[0]).name == "git":
            _, sub, _ = _parse_git_invocation(toks, Path.cwd())
            if sub == "commit":
                return True
    return False
