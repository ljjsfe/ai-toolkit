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
import subprocess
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
_READONLY_PROGS = frozenset({
    "ls", "ll", "cat", "head", "tail", "wc", "pwd", "echo", "printf", "true", "false",
    "test", "[", "[[",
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

def _is_group_open_brace(src: str, i: int) -> bool:
    """True if `{` at `src[i]` opens a POSIX `{ ...; }` command group (command position + whitespace after `{`)."""
    if i + 1 >= len(src) or src[i + 1] not in (" ", "\t", "\n"):
        return False
    prefix = src[max(0, i - 120) : i].rstrip(" \t")
    if not prefix or prefix[-1] in ";|&(\n{":
        return True
    # Function header: `foo() {` or `function foo() {`
    if prefix.endswith(")"):
        k = len(prefix) - 2
        while k >= 0 and prefix[k] in " \t":
            k -= 1
        if k >= 0 and prefix[k] == "(" and (k == 0 or prefix[k - 1] != "$"):
            before = prefix[:k].rstrip(" \t")
            j = len(before) - 1
            while j >= 0 and (before[j].isalnum() or before[j] == "_"):
                j -= 1
            ident = before[j + 1 :]
            if ident and (ident[0].isalpha() or ident[0] == "_"):
                return True
        return False
    # Control-flow keyword (`do`, `then`, `else`, `elif`, `!`) or `function foo {`
    j = len(prefix) - 1
    while j >= 0 and prefix[j] not in " \t\n;|&({":
        j -= 1
    word = prefix[j + 1 :]
    if word in ("do", "then", "else", "elif", "if", "while", "until", "!"):
        return True
    if word and (word[0].isalpha() or word[0] == "_") and all(c.isalnum() or c == "_" for c in word):
        prev_prefix = prefix[: j + 1].rstrip(" \t")
        p = len(prev_prefix) - 1
        while p >= 0 and prev_prefix[p] not in " \t\n;|&({":
            p -= 1
        if prev_prefix[p + 1 :] == "function":
            return True
    return False


def _advance_quote_stack(src: str, i: int, quote_stack: list[str]) -> int:
    """Advance `quote_stack` at `src[i]` (handling `'`, `$'`, `"`, `` ` ``, `$(`, `$((`, `((`, `[[`, `${`, `(`, `{`, `)`, `}`, `]]`); return chars consumed (0 if ordinary)."""
    n = len(src)
    ch = src[i]
    top = quote_stack[-1] if quote_stack else ""
    if top == "'":
        if ch == "'":
            quote_stack.pop()
            return 1
        return 0
    if top == "$'":
        if ch == "'":
            quote_stack.pop()
            return 1
        return 0
    if top == "`":
        if ch == "`":
            quote_stack.pop()
            return 1
        return 0
    if top == '"':
        if ch == '"':
            quote_stack.pop()
            return 1
        if ch == "`":
            quote_stack.append("`")
            return 1
        if ch == "$" and i + 2 < n and src[i + 1 : i + 3] == "((":
            quote_stack.append("$((")
            return 3
        if ch == "$" and i + 1 < n and src[i + 1] == "(":
            quote_stack.append("$(")
            return 2
        return 0
    if top in ("$((", "(("):
        if ch == ")" and i + 1 < n and src[i + 1] == ")":
            quote_stack.pop()
            return 2
        if ch == "(":
            quote_stack.append("(")
            return 1
        return 0
    if top == "${":
        if ch == "}":
            quote_stack.pop()
            return 1
        if ch == "'":
            quote_stack.append("'")
            return 1
        if ch == '"':
            quote_stack.append('"')
            return 1
        if ch == "$" and i + 2 < n and src[i + 1 : i + 3] == "((":
            quote_stack.append("$((")
            return 3
        if ch == "$" and i + 1 < n and src[i + 1] == "(":
            quote_stack.append("$(")
            return 2
        return 0
    # Unquoted context (top-level, inside `$(...)`, `(...)`, `{ ...; }`, or `[[ ... ]]`)
    if top == "[[" and ch == "]" and i + 1 < n and src[i + 1] == "]":
        prev_ch = src[i - 1] if i > 0 else ""
        next_ch = src[i + 2] if i + 2 < n else ""
        if prev_ch in " \t\n" and (not next_ch or next_ch in " \t\n;|&)"):
            quote_stack.pop()
            return 2
    if ch == "'":
        quote_stack.append("'")
        return 1
    if ch == "$" and i + 1 < n and src[i + 1] == "'":
        quote_stack.append("$'")
        return 2
    if ch == '"':
        quote_stack.append('"')
        return 1
    if ch == "`":
        quote_stack.append("`")
        return 1
    if ch == "$" and i + 2 < n and src[i + 1 : i + 3] == "((":
        quote_stack.append("$((")
        return 3
    if ch == "$" and i + 1 < n and src[i + 1] == "(":
        quote_stack.append("$(")
        return 2
    if ch == "$" and i + 1 < n and src[i + 1] == "{":
        quote_stack.append("${")
        return 2
    if ch == "(" and i + 1 < n and src[i + 1] == "(" and (i == 0 or src[i - 1] in " \t\n;|&({"):
        quote_stack.append("((")
        return 2
    if ch == "[" and i + 1 < n and src[i + 1] == "[" and (i == 0 or src[i - 1] in " \t\n;|&({") and i + 2 < n and src[i + 2] in " \t\n":
        quote_stack.append("[[")
        return 2
    if ch == "(":
        quote_stack.append("(")
        return 1
    if ch == ")" and top in ("$(", "("):
        quote_stack.pop()
        return 1
    if ch == "{" and _is_group_open_brace(src, i):
        quote_stack.append("{")
        return 1
    if ch == "}" and top == "{":
        prev_ch = src[i - 1] if i > 0 else ""
        next_ch = src[i + 1] if i + 1 < n else ""
        if prev_ch in " \t\n;" and (not next_ch or next_ch in " \t\n;|&)><"):
            quote_stack.pop()
            return 1
    return 0


def _scan_heredoc_line(line: str, quote_stack: list[str]) -> tuple[list[str], str]:
    """Scan `line` updating cross-line `quote_stack` (handling nested arithmetic, `$'...'`, and `#` comments) and return `(heredoc_delims, comment_stripped_line)`."""
    delims: list[str] = []
    esc = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        top = quote_stack[-1] if quote_stack else ""
        in_sq = top in ("'", "$'")
        in_dq = top == '"'
        in_arith = any(t in ("$((", "((") for t in quote_stack)
        if esc:
            esc = False
            i += 1
            continue
        if ch == "\\" and top != "'":
            esc = True
            i += 1
            continue
        step = _advance_quote_stack(line, i, quote_stack)
        if step:
            i += step
            continue
        if in_sq or in_dq or in_arith or top == "${":
            i += 1
            continue
        if ch == "#" and (i == 0 or line[i - 1] in " \t;|&("):
            return delims, line[:i]
        if ch == "<" and i + 1 < n and line[i + 1] == "<":
            if i + 2 < n and line[i + 2] == "<":
                i += 3
                continue
            j = i + 2
            if j < n and line[j] == "-":
                j += 1
            while j < n and line[j] in (" ", "\t"):
                j += 1
            q = ""
            if j < n and line[j] == "\\":
                j += 1
            elif j < n and line[j] in ("'", '"'):
                q = line[j]
                j += 1
            start_d = j
            if q:
                while j < n and line[j] != q:
                    j += 1
            else:
                while j < n and (line[j].isalnum() or line[j] in ("_", "-", ".")):
                    j += 1
            delim = line[start_d:j]
            if q:
                if j < n and line[j] == q:
                    j += 1
                else:
                    delim = ""
            if delim:
                delims.append(delim)
                i = j
                continue
        i += 1
    return delims, line


def _find_unquoted_heredocs(line: str) -> list[str]:
    """Extract unquoted heredoc delimiters (`<<EOF`, `<<\\EOF`, `<<'END OF'`, `\"$(cat <<'EOF')\"`) from `line`, ignoring quotes, `<<<`, arithmetic, and `#` comments."""
    return _scan_heredoc_line(line, [])[0]


def _line_ends_with_unquoted_continuation(line: str, quote_stack: list[str] | None = None) -> bool:
    st = list(quote_stack) if quote_stack is not None else []
    esc = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        top = st[-1] if st else ""
        if esc:
            esc = False
            i += 1
            continue
        if ch == "\\" and top != "'":
            esc = True
            i += 1
            continue
        step = _advance_quote_stack(line, i, st)
        if step:
            i += step
            continue
        if (
            top not in ("'", "$'", '"', "${")
            and not any(t in ("$((", "((") for t in st)
            and ch == "#"
            and (i == 0 or line[i - 1] in " \t;|&(")
        ):
            return False
        i += 1
    return esc and (not st or st[-1] != "'")


def _split_with_heredocs(cmd: str) -> list[tuple[str, str, str]]:
    """Split shell command into `(segment, sep_after, heredoc_body)` handling quotes, `\"$(...)\"`, continuations, `&`, and heredocs."""
    if not cmd or not cmd.strip():
        return []
    raw_lines = cmd.splitlines()
    # Join unquoted `\` line continuations & collect heredoc bodies in FIFO order while tracking cross-line quotes!
    cmd_lines: list[str] = []
    hd_bodies: list[str] = []
    pending_delims: list[str] = []
    cur_body: list[str] = []
    continuing = False
    quote_stack: list[str] = []
    for ln in raw_lines:
        if pending_delims:
            if ln.strip() == pending_delims[0]:
                hd_bodies.append("\n".join(cur_body))
                cur_body = []
                pending_delims.pop(0)
            else:
                cur_body.append(ln)
            continue
        if continuing and cmd_lines:
            cmd_lines[-1] = cmd_lines[-1][:-1] + ln
        else:
            cmd_lines.append(ln)
        if _line_ends_with_unquoted_continuation(cmd_lines[-1], quote_stack):
            continuing = True
            continue
        continuing = False
        found, clean_ln = _scan_heredoc_line(cmd_lines[-1], quote_stack)
        cmd_lines[-1] = clean_ln
        if found:
            pending_delims.extend(found)
            cur_body = []
    if pending_delims:
        hd_bodies.append("\n".join(cur_body))

    src = "\n".join(cmd_lines)
    out: list[tuple[str, str, str]] = []
    buf: list[str] = []
    hd_cursor = 0
    qstack: list[str] = []
    esc = False
    i = 0
    n = len(src)

    def _flush(sep: str) -> None:
        nonlocal buf, hd_cursor
        seg = "".join(buf).strip()
        if seg:
            n_hd = len(_find_unquoted_heredocs(seg))
            parts: list[str] = []
            for _ in range(n_hd):
                if hd_cursor < len(hd_bodies):
                    parts.append(hd_bodies[hd_cursor])
                    hd_cursor += 1
            out.append((seg, sep, "\n".join(p for p in parts if p)))
        buf = []

    while i < n:
        ch = src[i]
        top = qstack[-1] if qstack else ""
        if esc:
            buf.append(ch)
            esc = False
            i += 1
            continue
        if ch == "\\" and top != "'":
            buf.append(ch)
            esc = True
            i += 1
            continue
        step = _advance_quote_stack(src, i, qstack)
        if step:
            buf.append(src[i : i + step])
            i += step
            continue
        if not qstack:
            if ch == "#" and (not buf or buf[-1] in " \t\n;"):
                while i < n and src[i] != "\n":
                    i += 1
                continue
            two = src[i : i + 2]
            if two in ("&&", "||"):
                _flush(two)
                i += 2
                continue
            if two == "|&":
                _flush("|")
                i += 2
                continue
            prev_ch = src[i - 1] if i > 0 else ""
            next_ch = src[i + 1] if i + 1 < n else ""
            if ch == "|" and prev_ch == ">":
                buf.append(ch)
                i += 1
                continue
            if ch in (";", "|", "\n"):
                _flush(ch)
                i += 1
                continue
            # Background `&` (NOT `>&`, `<&`, `&>`, or `&&`)
            if ch == "&" and prev_ch not in (">", "<") and next_ch not in (">", "&"):
                _flush("&")
                i += 1
                continue
        buf.append(ch)
        i += 1
    _flush("")
    return out


def _extract_cmd_substs(seg: str) -> list[str]:
    """Extract inner commands from unquoted or double-quoted `$(...)` and backtick substitutions inside `seg`."""
    out: list[str] = []
    in_sq = False
    in_ansi_sq = False
    in_dq = False
    esc = False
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
        if in_ansi_sq:
            if ch == "'":
                in_ansi_sq = False
            i += 1
            continue
        if not in_sq and not in_dq and ch == "$" and i + 1 < n and seg[i + 1] == "'":
            in_ansi_sq = True
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            i += 1
            continue
        if not in_sq and ch == "`":
            j = i + 1
            b_esc = False
            while j < n:
                c = seg[j]
                if b_esc:
                    b_esc = False
                    j += 1
                    continue
                if c == "\\":
                    b_esc = True
                    j += 1
                    continue
                if c == "`":
                    inner = seg[i + 1 : j].strip()
                    if inner:
                        out.append(inner)
                    j += 1
                    break
                j += 1
            i = j
            continue
        if not in_sq and ch == "$" and i + 1 < n and seg[i + 1] == "(":
            if i + 2 < n and seg[i + 2] == "(":
                i += 3
                continue
            st = ["$("]
            j = i + 2
            s_esc = False
            while j < n and st:
                c = seg[j]
                if s_esc:
                    s_esc = False
                    j += 1
                    continue
                if c == "\\" and st[-1] != "'":
                    s_esc = True
                    j += 1
                    continue
                step = _advance_quote_stack(seg, j, st)
                j += step if step else 1
            if not st:
                inner = seg[i + 2 : j - 1].strip()
                if inner:
                    out.append(inner)
                i = j
                continue
        i += 1
    return out


def _strip_leading_shell_keyword(seg: str) -> str:
    """Strip leading control-flow prefixes (`do`, `then`, `else`, `if`, `while`, `until`, `!`, `case` arms, function headers) before subshell unwrapping."""
    s = seg.strip()
    while True:
        m = re.match(r"^(?:do|then|else|elif|if|while|until|!)\s+(.*)$", s, re.S)
        if m:
            s = m.group(1).strip()
            continue
        m_fn = re.match(r"^(?:function\s+[A-Za-z_][A-Za-z0-9_]*\s*(?:\(\s*\))?|[A-Za-z_][A-Za-z0-9_]*\s*\(\s*\))\s*(\{.*)$", s, re.S)
        if m_fn:
            s = m_fn.group(1).strip()
            continue
        m_case = re.match(r"^(?:case\s+\S+\s+in\s+)?[^\s()'\"`;|&]+(?:\|[^\s()'\"`;|&]+)*\)\s+(.*)$", s, re.S)
        if m_case and not s.startswith("("):
            s = m_case.group(1).strip()
            continue
        return s


def split_shell_segments(cmd: str) -> list[tuple[str, str]]:
    """Split a shell command into `(segment, sep_after)` handling quotes, `$(...)`, `&`, and heredocs linearly."""
    return [(s, sep) for s, sep, _ in _split_with_heredocs(cmd)]


def unwrap_subshell(seg: str) -> tuple[str | None, str]:
    """If `seg` is a subshell `(...)` or group `{ ...; }`, return `(inner_cmd, trailing_text)` else `(None, '')`."""
    s = seg.strip()
    if len(s) < 2 or s[0] not in ("(", "{") or s.startswith("(("):
        return None, ""
    if s[0] == "{" and s[1] not in (" ", "\t", "\n"):
        return None, ""
    st = [s[0]]
    esc = False
    i = 1
    n = len(s)
    while i < n and st:
        ch = s[i]
        if esc:
            esc = False
            i += 1
            continue
        if ch == "\\" and st[-1] != "'":
            esc = True
            i += 1
            continue
        step = _advance_quote_stack(s, i, st)
        if step:
            if not st:
                return s[1:i].strip(), s[i + step :].strip()
            i += step
            continue
        i += 1
    return None, ""


def extract_unquoted_redirects(seg: str) -> list[str]:
    """Extract output redirection target paths from top-level unquoted shell syntax only (respects nested `\"$(...)\"`)."""
    targets: list[str] = []
    qstack: list[str] = []
    esc = False
    i = 0
    n = len(seg)
    while i < n:
        ch = seg[i]
        top = qstack[-1] if qstack else ""
        if esc:
            esc = False
            i += 1
            continue
        if ch == "\\" and top != "'":
            esc = True
            i += 1
            continue
        step = _advance_quote_stack(seg, i, qstack)
        if step:
            i += step
            continue
        if not qstack and ch == ">":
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
                if (
                    (prog in ("env", "sudo") and tokens[i] in ("-u", "-C", "-g"))
                    or (prog == "nice" and tokens[i] in ("-n", "--adjustment"))
                    or (prog == "stdbuf" and tokens[i] in ("-i", "-o", "-e"))
                ) and i + 1 < n:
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
        # `uv [opts] run <cmd>`, `poetry [opts] run <cmd>`, `pdm [opts] run <cmd>`, `pipenv run <cmd>`
        if prog in ("uv", "poetry", "pdm", "pipenv", "hatch", "pixi", "conda") and len(cur) >= 3:
            _runner_pre_vflags = frozenset({"-p", "--project", "-C", "--directory", "--manifest-path", "--config-file", "-n", "--name", "-e", "--env"})
            ri = 1
            while ri < len(cur) and cur[ri].startswith("-"):
                ri += 2 if cur[ri] in _runner_pre_vflags else 1
            if ri + 1 < len(cur) and cur[ri] == "run":
                j = ri + 1
                while j < len(cur) and cur[j].startswith("-"):
                    j += 2 if cur[j] in ("--with", "-p", "--python", "--package", "--env-file", "-n", "--name", "-e", "--env", "--extra", "--group", "--directory", "--project") else 1
                cur = _strip_leading_assignments_and_wrappers(cur[j:])
                continue
        if prog in ("bundle", "pnpm", "yarn", "npm") and len(cur) >= 3:
            _js_pre_vflags = frozenset({"--filter", "-F", "--prefix", "-C", "--dir", "--directory", "--workspace", "-w", "--cwd"})
            ei = 1
            while ei < len(cur) and cur[ei].startswith("-"):
                ei += 2 if cur[ei] in _js_pre_vflags else 1
            if ei + 1 < len(cur) and cur[ei] == "exec":
                j = ei + 1
                if j < len(cur) and cur[j] == "--":
                    j += 1
                cur = _strip_leading_assignments_and_wrappers(cur[j:])
                continue
        if prog in ("npx", "bunx", "uvx", "pipx", "cross-env", "dotenv") and len(cur) >= 2:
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
    """Read current branch name directly from `.git/HEAD` (0 subprocesses on `files`; `reftable` falls back to git)."""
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
        branch = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
        if branch and branch != ".invalid":
            return branch
    is_reftable = safe_is_dir(entry / "reftable")
    if not is_reftable:
        cd = safe_read_text(entry / "commondir").strip()
        if cd:
            cdp = Path(cd)
            if not cdp.is_absolute():
                cdp = entry / cdp
            is_reftable = safe_is_dir(cdp / "reftable")
    if is_reftable or head == "ref: refs/heads/.invalid":
        try:
            r = subprocess.run(
                ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
                cwd=git_root, capture_output=True, text=True, check=False, timeout=2,
            )
            return r.stdout.strip() if r.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            return ""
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


def _sql_args_destructive(args: list[str], hd_body: str, pipe_in: str) -> bool:
    """Scan each SQL CLI argument separately (handling `--command=`, `-c "-- comment\\nDROP..."`, heredocs, and pipes)."""
    if any(a == ":memory:" or ":memory:" in a for a in args):
        return False
    expect_sql = False
    for a in args:
        if not a:
            continue
        if expect_sql:
            expect_sql = False
            if _has_destructive_sql(a):
                return True
            continue
        if a in ("-c", "-e", "-q", "--command", "--execute", "--query", "--eval", "--sql"):
            expect_sql = True
            continue
        if a.startswith("--") and re.match(r"^--[A-Za-z0-9][A-Za-z0-9_-]*(?:=|$)", a):
            if "=" in a:
                opt, val = a.split("=", 1)
                if opt.lower() in ("--command", "--execute", "--query", "--eval", "--sql") and _has_destructive_sql(val):
                    return True
            continue
        if a.startswith("-") and not a.startswith("--"):
            # Handle attached inline SQL flags like `-c"DROP TABLE x"` or `-e"DROP TABLE x"`
            if len(a) > 2 and a[1] in ("c", "e", "q") and _has_destructive_sql(a[2:]):
                return True
            continue
        if _has_destructive_sql(a):
            return True
    if hd_body and _has_destructive_sql(hd_body):
        return True
    if pipe_in and _has_destructive_sql(pipe_in):
        return True
    return False


def _extract_output_flag_targets(prog: str, rest: list[str]) -> list[str]:
    """Extract output file paths from `curl`/`wget` without misreading value-taking short options (`-d@req.json`, `-w%{http_code}`)."""
    short_ch = "o" if prog == "curl" else "O"
    long_opts = ("--output",) if prog == "curl" else ("--output-document",)
    val_shorts = "dFHuwXAbcDeEKmrTxYyzCQP" if prog == "curl" else "PUTtBaeioQ"
    out: list[str] = []
    i = 0
    n = len(rest)
    while i < n:
        a = rest[i]
        if a == "--":
            break
        if a in long_opts and i + 1 < n:
            out.append(rest[i + 1])
            i += 2
            continue
        matched_eq = False
        for lo in long_opts:
            if a.startswith(lo + "="):
                val = a.split("=", 1)[1]
                if val:
                    out.append(val)
                matched_eq = True
                break
        if matched_eq:
            i += 1
            continue
        if a.startswith("-") and not a.startswith("--") and len(a) >= 2:
            consumed_next = False
            for idx_c, ch in enumerate(a[1:], start=1):
                if ch == short_ch:
                    tail = a[idx_c + 1 :]
                    if tail:
                        out.append(tail)
                    elif i + 1 < n:
                        out.append(rest[i + 1])
                        consumed_next = True
                    break
                if ch in val_shorts:
                    if idx_c == len(a) - 1 and i + 1 < n:
                        consumed_next = True
                    break
            i += 2 if consumed_next else 1
            continue
        i += 1
    return out


def _extract_sed_perl_targets(prog: str, rest: list[str]) -> list[str]:
    """Extract target file paths for in-place `sed -i` / `-Ei` (GNU & macOS `-i ''` / `-e`) and `perl -pi -e`."""
    if prog == "sed":
        if not any(_short_flag_has(a, "i", value_flags="ef") or a == "--in-place" or a.startswith("--in-place=") for a in rest):
            return []
    else:
        if not any(_short_flag_has(a, "i", value_flags="eE") or a == "-i" or a.startswith("-i") for a in rest):
            return []
    has_expr = False
    pos: list[str] = []
    i = 0
    n = len(rest)
    while i < n:
        a = rest[i]
        if a == "--":
            pos.extend(rest[i + 1 :])
            break
        if prog == "sed" and a.startswith("-") and not a.startswith("--") and _short_flag_has(a, "i", value_flags="ef") and a.endswith("i"):
            if i + 1 < n and (
                rest[i + 1] == ""
                or (rest[i + 1].startswith(".") and (n - (i + 2)) >= (1 if has_expr else 2))
            ):
                i += 2
                continue
            i += 1
            continue
        if prog == "sed" and a in ("-e", "-f", "--expression", "--file") and i + 1 < n:
            has_expr = True
            i += 2
            continue
        if prog == "sed" and a.startswith(("-e", "-f", "--expression=", "--file=")):
            has_expr = True
            i += 1
            continue
        if prog == "perl" and (a in ("-e", "-E") or (_short_flag_has(a, "eE") and a[-1] in ("e", "E"))) and i + 1 < n:
            has_expr = True
            i += 2
            continue
        if prog == "perl" and _short_flag_has(a, "eE"):
            has_expr = True
            i += 1
            continue
        if a.startswith("-"):
            i += 1
            continue
        pos.append(a)
        i += 1
    if not has_expr and pos:
        pos = pos[1:]
    return pos


# ---- Rule 1 Global Safety Check ------------------------------------------------------------

def check_rule1_shell(cmd: str, cwd: Path | None = None, *, _inherited_hd: str = "") -> str | None:
    """Return a hard-deny reason if `cmd` violates Rule 1 global safety guardrails, else None."""
    cur_cwd = cwd or Path.cwd()
    prev_pipe_sql = ""
    home_str = str(Path.home()).rstrip("/")

    for seg, sep, hd_body in _split_with_heredocs(cmd):
        pipe_in = prev_pipe_sql
        prev_pipe_sql = ""
        if not hd_body and _inherited_hd and _find_unquoted_heredocs(seg):
            hd_body = _inherited_hd

        # Recurse into unquoted `$(...)` command substitutions
        for subst in _extract_cmd_substs(seg):
            sub_err = check_rule1_shell(subst, cur_cwd)
            if sub_err:
                return sub_err

        # Strip leading `do`/`then`/`else`/`!`/case-arm/function headers before unwrapping subshells
        seg_unwrapped = _strip_leading_shell_keyword(seg)
        sub_inner, sub_tail = unwrap_subshell(seg_unwrapped)
        if sub_inner is not None:
            for tgt in extract_unquoted_redirects(sub_tail):
                if is_secret_path(tgt):
                    return f"Blocked: direct shell redirect to secret/credential file `{tgt}`."
            inner_err = check_rule1_shell(sub_inner, cur_cwd, _inherited_hd=hd_body)
            if inner_err:
                return inner_err
            if sep == "|":
                # Carry stdout from grouped `(cat <<EOF ...)` or `{ echo '...'; } | psql` into next pipe segment
                if hd_body:
                    prev_pipe_sql = hd_body
                else:
                    grp_parts: list[str] = []
                    for g_seg, _, g_hd in _split_with_heredocs(sub_inner):
                        gt = _strip_leading_assignments_and_wrappers(shlex_tokens(g_seg))
                        if not gt:
                            continue
                        gn = Path(gt[0]).name
                        if gn in ("echo", "printf"):
                            grp_parts.append(" ".join(a for a in gt[1:] if not a.startswith("-")))
                        elif gn == "cat" and g_hd:
                            grp_parts.append(g_hd)
                    prev_pipe_sql = "\n".join(p for p in grp_parts if p)
            continue

        # Check unquoted redirections targeting secret files (`.env`, private keys)
        for tgt in extract_unquoted_redirects(seg):
            if is_secret_path(tgt):
                return f"Blocked: direct shell redirect to secret/credential file `{tgt}`."

        raw_toks = _strip_leading_assignments_and_wrappers(shlex_tokens(seg_unwrapped))
        if not raw_toks:
            continue

        # Capture unquoted stdout text for piped SQL detection (`echo "DROP TABLE..." | psql db`)
        if sep == "|":
            p_name = Path(raw_toks[0]).name
            if p_name in ("echo", "printf"):
                prev_pipe_sql = " ".join(a for a in raw_toks[1:] if not a.startswith("-"))
            elif p_name == "cat" and hd_body:
                prev_pipe_sql = hd_body

        # Expand `bash -c "..."` / `bash <<EOF` recursively
        if Path(raw_toks[0]).name in ("bash", "sh", "zsh"):
            c_idx = next((idx for idx in range(1, min(len(raw_toks) - 1, 5)) if raw_toks[idx] == "-c" or _short_flag_has(raw_toks[idx], "c")), None)
            if c_idx is not None and c_idx + 1 < len(raw_toks):
                inner_err = check_rule1_shell(raw_toks[c_idx + 1], cur_cwd)
                if inner_err:
                    return inner_err
                continue
            if hd_body:
                inner_err = check_rule1_shell(hd_body, cur_cwd)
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

        # 0. Heredoc `apply_patch <<'EOF'` targeting secret/credential files
        if prog == "apply_patch" and hd_body:
            for _op, _mv, raw_p in PATCH_FILE_RE.findall(hd_body):
                if is_secret_path(raw_p.strip()):
                    return f"Blocked: `apply_patch` targeting secret/credential file `{raw_p.strip()}`."
            continue

        # 1. Git Rule 1 guardrails
        if prog == "git":
            gcwd, sub, grest = _parse_git_invocation(toks, cur_cwd)
            if sub in ("add", "stage"):
                flags = [a for a in grest if a.startswith("-")]
                pos = [a for a in grest if not a.startswith("-")]
                is_dry_add = any(f in ("-n", "--dry-run") or _short_flag_has(f, "n") for f in flags)
                if not is_dry_add:
                    if any(f in ("-A", "--all", "-u", "--update") or _short_flag_has(f, "Au") for f in flags):
                        return "Blocked: bulk `git add`/`stage` (`-A`, `--all`, `-u`, `--update`) is forbidden; stage explicit files for this task only."
                    if any(p in (".", "..", "./", ":/", "*", "./*") for p in pos):
                        return "Blocked: bulk `git add`/`stage` (`.`, `..`, `:/`, `*`) is forbidden; stage explicit files for this task only."
                    if any(f in ("-f", "--force") or _short_flag_has(f, "f") for f in flags) and any(is_secret_path(p) for p in pos):
                        return "Blocked: `git add -f` on secret/credential file is forbidden."
            elif sub == "commit":
                _cm_val_flags = frozenset({
                    "-m", "--message", "-F", "--file", "-C", "--reuse-message", "-c", "--reedit-message",
                    "-t", "--template", "--author", "--date", "--fixup", "--squash", "--cleanup", "--trailer",
                })
                ci = 0
                while ci < len(grest):
                    a = grest[ci]
                    if a == "--":
                        break
                    if a in _cm_val_flags and ci + 1 < len(grest):
                        ci += 2
                        continue
                    if a in ("-a", "--all") or _short_flag_has(a, "a", value_flags="mFCcutS"):
                        return "Blocked: `git commit -a` / `--all` is forbidden; explicitly `git add <files>` for this task only."
                    ci += 1
            elif sub == "push":
                is_mirror = any(a == "--mirror" for a in grest)
                is_all_refs = is_mirror or any(a in ("--all", "--branches") for a in grest)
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
                targets_protected = is_all_refs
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
                if any(a in (".", "./", ":/", "*", "./*") for a in grest if not a.startswith("-")):
                    return "Blocked: `git checkout -- .` discards the whole working tree; ask the user or target specific files."
            elif sub == "switch":
                if any(a in ("-f", "--force", "--discard-changes") or _short_flag_has(a, "f", value_flags="cC") for a in grest):
                    return "Blocked: `git switch --discard-changes` / `-f` discards uncommitted work; ask the user first."
            elif sub == "restore":
                has_staged = any(a in ("-S", "--staged") or _short_flag_has(a, "S", value_flags="s") for a in grest)
                has_wt = any(a in ("-W", "--worktree") or _short_flag_has(a, "W", value_flags="s") for a in grest)
                if (not has_staged or has_wt) and any(a in (".", "./", ":/", "*", "./*") for a in grest if not a.startswith("-")):
                    return "Blocked: `git restore .` discards the whole working tree; target specific files or ask the user."
            elif sub == "clean":
                is_dry = any(a in ("-n", "--dry-run") or _short_flag_has(a, "n", value_flags="e") for a in grest)
                is_force_c = any(a == "--force" or _short_flag_has(a, "f", value_flags="e") for a in grest)
                if is_force_c and not is_dry:
                    return "Blocked: `git clean -f` permanently deletes untracked files; ask the user first."
            elif sub == "stash":
                stash_sub = ""
                si = 0
                while si < len(grest):
                    ga = grest[si]
                    if ga == "--":
                        break
                    if ga in ("-m", "--message", "--pathspec-from-file") and si + 1 < len(grest):
                        si += 2
                        continue
                    if ga.startswith("-"):
                        si += 1
                        continue
                    stash_sub = ga
                    break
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
            _docker_short_vflags = frozenset({"-f", "-p", "-H", "-c", "-l"})
            _docker_long_vflags = frozenset({
                "--file", "--project-name", "--project-directory", "--profile",
                "--env-file", "--host", "--context", "--config",
                "--ansi", "--progress", "--parallel", "--log-level",
                "--tlscacert", "--tlscert", "--tlskey",
            })
            d_pos: list[str] = []
            di = 0
            while di < len(rest):
                raw_a = rest[di]
                da = raw_a.lower()
                if (raw_a in _docker_short_vflags or da in _docker_long_vflags) and di + 1 < len(rest):
                    di += 2
                    continue
                if raw_a.startswith("-"):
                    di += 1
                    continue
                d_pos.append(da)
                di += 1
            is_compose_down = (
                (prog == "docker-compose" and bool(d_pos) and d_pos[0] == "down")
                or (len(d_pos) >= 2 and d_pos[0] == "compose" and d_pos[1] == "down")
            )
            has_vol_flag = any(
                a.lower() in ("-v", "--volumes")
                or (a.lower().startswith("--volumes=") and a.lower().split("=", 1)[1] not in ("false", "0", "no"))
                or _short_flag_has(a, "v")
                for a in rest
            )
            if is_compose_down and has_vol_flag:
                return "Blocked: `docker compose down -v` destroys persistent database volumes; ask the user first."
            low_args = [a.lower() for a in rest]
            if "exec" in d_pos or "run" in d_pos:
                sub_d = "exec" if "exec" in d_pos else "run"
                idx_e = low_args.index(sub_d)
                inner_list = rest[idx_e + 1 :]
                cli_idx = next((k for k, tok in enumerate(inner_list) if Path(tok).name in _SQL_CLI_PROGS), -1)
                if cli_idx >= 0 and _sql_args_destructive(inner_list[cli_idx + 1 :], hd_body, pipe_in):
                    return "Blocked: destructive SQL (`DROP`/`TRUNCATE`/unfiltered `DELETE`) via `docker exec`; ask the user first."
            continue

        # 4. Destructive SQL CLIs (scan args separately so `--long-flag` isn't a SQL `--` comment; plus heredoc & pipe)
        if prog in _SQL_CLI_PROGS:
            if _sql_args_destructive(rest, hd_body, pipe_in):
                return f"Blocked: destructive SQL (`DROP`/`TRUNCATE`/unfiltered `DELETE`) in `{prog}`; ask the user first."
            continue

        # 5. Direct shell writes to `.env*` / private keys (`cp`, `mv`, `tee`, `sed -i`, `perl -pi`, `touch`, `curl/wget -o`)
        if prog in ("tee", "touch"):
            for t in (a for a in rest if not a.startswith("-") and not a.startswith((">(", "<("))):
                if is_secret_path(t):
                    return f"Blocked: direct modification of secret/credential file `{t}`."
        elif prog in ("sed", "perl"):
            for t in _extract_sed_perl_targets(prog, rest):
                if is_secret_path(t):
                    return f"Blocked: direct modification of secret/credential file `{t}`."
        elif prog in ("curl", "wget"):
            for out_t in _extract_output_flag_targets(prog, rest):
                if is_secret_path(out_t):
                    return f"Blocked: `{prog}` writing to secret/credential file `{out_t}`."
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


def extract_shell_write_targets(cmd: str, cwd: Path | None = None, *, _inherited_hd: str = "") -> list[tuple[str, str]]:
    """Extract `(mode, path)` targets (`write` | `delete` | `archive`) from standard shell commands."""
    cur_cwd = cwd or Path.cwd()
    out: list[tuple[str, str]] = []

    def _emit(mode: str, raw_p: str, base_cwd: Path) -> None:
        s = raw_p.strip("'\"")
        if not s or s.startswith(("-", ">(", "<(", "/dev/")):
            return
        # Skip unexpanded shell variables (`> "$OUT"`), except explicit `$HOME`/`${HOME}`
        if s.startswith("$") and not s.startswith(("$HOME", "${HOME}")):
            return
        # Skip explicit scratch-temp paths (`/tmp/...`, `$TMPDIR/...`), NOT relative paths when cwd itself is in `/tmp`!
        if (s.startswith("/") or s.startswith(("$TMPDIR", "${TMPDIR}"))) and is_scratch_temp_path(s, None) and mode != "delete":
            return
        p = Path(expand_tilde(s))
        if not p.is_absolute():
            p = base_cwd / p
        out.append((mode, str(p)))

    for seg, _sep, hd_body in _split_with_heredocs(cmd):
        if not hd_body and _inherited_hd and _find_unquoted_heredocs(seg):
            hd_body = _inherited_hd
        seg_unwrapped = _strip_leading_shell_keyword(seg)
        sub_inner, sub_tail = unwrap_subshell(seg_unwrapped)
        if sub_inner is not None:
            out.extend(extract_shell_write_targets(sub_inner, cur_cwd, _inherited_hd=hd_body))
            for tgt in extract_unquoted_redirects(sub_tail):
                _emit("write", tgt, cur_cwd)
            continue

        # Quote-aware output redirections
        for tgt in extract_unquoted_redirects(seg):
            _emit("write", tgt, cur_cwd)

        raw_toks = _strip_leading_assignments_and_wrappers(shlex_tokens(seg_unwrapped))
        if not raw_toks:
            continue
        if Path(raw_toks[0]).name in ("bash", "sh", "zsh"):
            c_idx = next((idx for idx in range(1, min(len(raw_toks) - 1, 5)) if raw_toks[idx] == "-c" or _short_flag_has(raw_toks[idx], "c")), None)
            if c_idx is not None and c_idx + 1 < len(raw_toks):
                out.extend(extract_shell_write_targets(raw_toks[c_idx + 1], cur_cwd))
                continue
            if hd_body:
                out.extend(extract_shell_write_targets(hd_body, cur_cwd))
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
            for a in _extract_sed_perl_targets(prog, rest):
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
            for out_t in _extract_output_flag_targets(prog, rest):
                _emit("write", out_t, cur_cwd)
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
        if not args or any(a in (".", "./", "./*") for a in args):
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
        s_strip = seg.strip()
        if s_strip.startswith("((") and s_strip.endswith("))"):
            continue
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
            if "--" in grest or any(a in ("-f", "--force", ".", "./", "./*") for a in grest):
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
        seg_unwrapped = _strip_leading_shell_keyword(seg)
        sub_inner, _ = unwrap_subshell(seg_unwrapped)
        if sub_inner is not None:
            if cmd_runs_git_commit(sub_inner):
                return True
            continue
        toks = unwrap_command_tokens(shlex_tokens(seg_unwrapped))
        if toks and Path(toks[0]).name == "git":
            _, sub, _ = _parse_git_invocation(toks, Path.cwd())
            if sub == "commit":
                return True
    return False
