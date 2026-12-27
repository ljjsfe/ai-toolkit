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
    EPHEMERAL_CLEANUP_DIRS,
    SAFE_ENV_BASENAME_RE,
    SECRET_BASENAME_RE,
    expand_tilde,
    is_scratch_temp_path,
)

_WRAPPER_PROGS = frozenset({"sudo", "env", "command", "nohup", "time", "nice", "exec", "doas", "stdbuf", "xargs"})
_PROTECTED_BRANCHES = frozenset({"main", "master"})
_SQL_CLI_PROGS = frozenset({"psql", "mysql", "mariadb", "sqlite3", "duckdb", "clickhouse-client", "mongosh"})
_DELETE_FROM_RE = re.compile(r"\bdelete\s+from\s+([^\s;]+)(.*)", re.I | re.S)
_REDIRECT_RE = re.compile(r"(?<![>0-9])(?:&>>?|[012]?>>?|[012]?>\|)\s*(?!&)(\S+)")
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


# ---- Linear shell segment splitter ---------------------------------------------------------

def split_shell_segments(cmd: str) -> list[tuple[str, str]]:
    """Split a shell command into `(segment, sep_after)` handling quotes, `$(...)`, and heredocs linearly."""
    if not cmd or not cmd.strip():
        return []
    # Strip heredoc bodies so code/text inside `<<'EOF' ... EOF` is never misparsed as shell commands
    lines = cmd.splitlines()
    cleaned_lines: list[str] = []
    heredoc_end: str | None = None
    for ln in lines:
        if heredoc_end is not None:
            if ln.strip() == heredoc_end:
                heredoc_end = None
            continue
        cleaned_lines.append(ln)
        m_hd = re.search(r"(?<!<)<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_-]*)['\"]?", ln)
        if m_hd and not re.search(r"<<<", ln):
            heredoc_end = m_hd.group(1)
    src = "\n".join(cleaned_lines)

    out: list[tuple[str, str]] = []
    buf: list[str] = []
    in_sq = False
    in_dq = False
    esc = False
    paren_depth = 0
    i = 0
    n = len(src)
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
                # Shell comment to end of line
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
                    seg = "".join(buf).strip()
                    if seg:
                        out.append((seg, two))
                    buf = []
                    i += 2
                    continue
                if ch in (";", "\n") or (ch == "|" and two != "|&"):
                    seg = "".join(buf).strip()
                    if seg:
                        out.append((seg, ch))
                    buf = []
                    i += 1
                    continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append((tail, ""))
    return out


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
    for seg, _sep in split_shell_segments(cmd):
        # Expand `bash -c "..."` / `sh -c "..."` with multiple inner commands recursively
        raw_toks = _strip_leading_assignments_and_wrappers(shlex_tokens(seg))
        if not raw_toks:
            continue
        if Path(raw_toks[0]).name in ("bash", "sh", "zsh") and len(raw_toks) >= 3:
            c_idx = next((idx for idx in range(1, min(len(raw_toks) - 1, 5)) if raw_toks[idx] == "-c" or (raw_toks[idx].startswith("-") and not raw_toks[idx].startswith("--") and "c" in raw_toks[idx][1:])), None)
            if c_idx is not None and c_idx + 1 < len(raw_toks):
                inner_err = check_rule1_shell(raw_toks[c_idx + 1], cur_cwd)
                if inner_err:
                    return inner_err
                continue

        # Check redirections targeting secret files (`.env`, private keys)
        for m_r in _REDIRECT_RE.finditer(seg):
            tgt = m_r.group(1).strip("'\"")
            if is_secret_path(tgt):
                return f"Blocked: direct shell redirect to secret/credential file `{tgt}`."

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
            _gcwd, sub, grest = _parse_git_invocation(toks, cur_cwd)
            if sub in ("add", "stage"):
                flags = [a for a in grest if a.startswith("-")]
                pos = [a for a in grest if not a.startswith("-")]
                if any(f in ("-A", "--all", "-u", "--update") or (f.startswith("-") and not f.startswith("--") and ("A" in f[1:] or "u" in f[1:])) for f in flags):
                    return "Blocked: bulk `git add`/`stage` (`-A`, `--all`, `-u`, `--update`) is forbidden; stage explicit files for this task only."
                if any(p in (".", "..", "./", ":/", "*") for p in pos):
                    return "Blocked: bulk `git add`/`stage` (`.`, `..`, `:/`, `*`) is forbidden; stage explicit files for this task only."
                if any(f in ("-f", "--force") for f in flags) and any(is_secret_path(p) for p in pos):
                    return "Blocked: `git add -f` on secret/credential file is forbidden."
            elif sub == "commit":
                if any(a in ("-a", "--all") or (a.startswith("-") and not a.startswith("--") and "a" in a[1:]) for a in grest):
                    return "Blocked: `git commit -a` / `--all` is forbidden; explicitly `git add <files>` for this task only."
            elif sub == "push":
                is_mirror = any(a == "--mirror" for a in grest)
                is_force = is_mirror or any(
                    a in ("-f", "--force", "--force-with-lease")
                    or a.startswith("--force-with-lease=")
                    or (a.startswith("-") and not a.startswith("--") and "f" in a[1:])
                    or a.startswith("+")
                    for a in grest
                )
                is_delete = any(a in ("-d", "--delete") or (a.startswith(":") and len(a) > 1) for a in grest)
                pos = [a for a in grest if not a.startswith("-")]
                targets_protected = is_mirror or any(
                    (p.lstrip("+").split(":")[-1].removeprefix("refs/heads/") in _PROTECTED_BRANCHES)
                    or ("*" in p)
                    for p in pos[1:]
                ) or (len(pos) <= 1 and is_force)
                if (is_force or is_delete) and targets_protected:
                    return "Blocked: force-pushing or deleting `main`/`master` requires explicit human approval."
            elif sub == "reset" and any(a == "--hard" for a in grest):
                return "Blocked: `git reset --hard` discards uncommitted work; ask the user before running."
            elif sub == "checkout" and ("." in grest or (len(grest) >= 2 and grest[-2] == "--" and grest[-1] == ".")):
                return "Blocked: `git checkout -- .` discards the whole working tree; ask the user or target specific files."
            elif sub == "restore" and any(a in (".", "./") for a in grest if not a.startswith("-")):
                return "Blocked: `git restore .` discards the whole working tree; target specific files or ask the user."
            elif sub == "clean" and any(a.startswith("-") and ("f" in a or a == "--force") for a in grest):
                return "Blocked: `git clean -f` permanently deletes untracked files; ask the user first."
            elif sub == "stash" and any(a in ("drop", "clear") for a in grest):
                return "Blocked: `git stash drop/clear` permanently destroys stashed work; ask the user first."
            continue

        # 2. Catastrophic `rm -rf` on `/`, `~`, `$HOME`, `.`, `..`, `.git`
        if prog in ("rm", "shred"):
            pos = [a for a in rest if not a.startswith("-")]
            for p in pos:
                norm_p = p.rstrip("/") or ("/" if p.startswith("/") else "")
                if norm_p in ("/", "~", "$HOME", "${HOME}", ".", "..", ".git") or norm_p.endswith("/.git"):
                    return f"Blocked: destructive `{prog}` on protected path `{p}`."
                if is_secret_path(p):
                    return f"Blocked: destructive `{prog}` on secret/credential file `{p}`."
            continue

        # 3. `docker compose down -v` / `--volumes`
        if prog in ("docker", "docker-compose"):
            low_args = [a.lower() for a in rest]
            if "down" in low_args and any(a in ("-v", "--volumes") or (a.startswith("-") and not a.startswith("--") and "v" in a[1:]) for a in low_args):
                return "Blocked: `docker compose down -v` destroys persistent database volumes; ask the user first."
            if prog == "docker" and "exec" in low_args:
                # Inspect inner command passed to `docker exec ... <container> <cmd...>`
                idx_e = low_args.index("exec")
                inner_sql = " ".join(rest[idx_e + 1 :])
                if any(cli in inner_sql for cli in _SQL_CLI_PROGS) and _has_destructive_sql(inner_sql):
                    return "Blocked: destructive SQL (`DROP`/`TRUNCATE`/unfiltered `DELETE`) via `docker exec`; ask the user first."
            continue

        # 4. Destructive SQL CLIs (skip `:memory:`)
        if prog in _SQL_CLI_PROGS:
            joined = " ".join(rest)
            if ":memory:" not in joined and _has_destructive_sql(joined):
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

    for seg, _sep in split_shell_segments(cmd):
        raw_toks = _strip_leading_assignments_and_wrappers(shlex_tokens(seg))
        if not raw_toks:
            continue
        if Path(raw_toks[0]).name in ("bash", "sh", "zsh") and len(raw_toks) >= 3:
            c_idx = next((idx for idx in range(1, min(len(raw_toks) - 1, 5)) if raw_toks[idx] == "-c" or (raw_toks[idx].startswith("-") and not raw_toks[idx].startswith("--") and "c" in raw_toks[idx][1:])), None)
            if c_idx is not None and c_idx + 1 < len(raw_toks):
                out.extend(extract_shell_write_targets(raw_toks[c_idx + 1], cur_cwd))
                continue

        # Output redirections
        for m_r in _REDIRECT_RE.finditer(seg):
            _emit("write", m_r.group(1), cur_cwd)

        toks = unwrap_command_tokens(raw_toks)
        if not toks:
            continue
        prog = Path(toks[0]).name
        rest = toks[1:]

        if prog == "cd" and rest and not rest[0].startswith("-"):
            d = Path(expand_tilde(rest[0]))
            cur_cwd = d if d.is_absolute() else (cur_cwd / d)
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
                if posixpath.basename(a.rstrip("/")) in EPHEMERAL_CLEANUP_DIRS:
                    continue
                _emit("delete", a, cur_cwd)
        elif prog in ("cp", "mv"):
            pos = [a for a in rest if not a.startswith("-")]
            if len(pos) >= 2:
                dst = pos[-1]
                dst_norm = dst.replace("\\", "/")
                if prog == "mv" and "changes/archive" in dst_norm and len(pos) == 2 and "changes/" in pos[0].replace("\\", "/"):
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
                if "changes/archive" in dst.replace("\\", "/") and len(pos) == 2 and "changes/" in pos[0].replace("\\", "/"):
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
    """Fast heuristic: True when every segment in `cmd` is purely read-only (no redirects or mutating commands)."""
    if not cmd or _REDIRECT_RE.search(cmd):
        return False
    segs = split_shell_segments(cmd)
    if not segs:
        return True
    for seg, _ in segs:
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
