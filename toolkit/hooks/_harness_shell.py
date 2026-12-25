#!/usr/bin/env python3
"""Linear shell lexer, shared parsed-segment walker, Shell write-effect IR, and minimal Rule 1 script tripwires.

Layer 2 module (imports only stdlib + `_harness_common`).
Single source of truth shared by `guard_check.py` (Rule 1 + Rules 2/3) and `claim_check.py` (Stop).
Intentionally avoids static JS/Python/Bash symbolic execution: opaque inline scripts and dynamic `$VAR`
writes are reconciled on disk by language-agnostic Turn-Start `[DEC-NN]` and Stop Git OID invariants.
Python 3.9+ stdlib only; no external dependencies.
"""
from __future__ import annotations

import ast
from functools import lru_cache
import glob
import json
import os
import posixpath
import re
import shlex
from pathlib import Path
from typing import Callable, Iterator

from _harness_common import (
    CAPTURE_ONLY_PROGS,
    CAPTURE_SUFFIXES,
    CONFIG_TXT_BASENAMES,
    CONTENT_WRITERS_RE,
    DOC_SUFFIXES,
    EPHEMERAL_ARTIFACT_BASENAME_RE,
    EPHEMERAL_CLEANUP_DIRS,
    EPHEMERAL_GLOB_SUFFIXES,
    HEREDOC_INTERPRETER_RE,
    INPUT_REDIRECT_RE,
    MAX_SHELL_PARSE_BYTES,
    NON_PROD_PREFIXES,
    REDIRECT_RE,
    SCRATCH_TARGET_RE,
    SHELL_PROGS,
    _HEREDOC_OPENER_RE,
    _SHELL_WORD_ATOM_PAT,
    _expand_tilde,
    _find_git_worktree_root,
    _find_managed_root_for_path,
    _is_ephemeral_or_ignored_path,
    _is_production_source,
    _is_safe_env_template,
    _is_secret_path,
    _is_test_dir_path,
    _norm_repo_rel,
    _read_git_common_dir_fast,
    _safe_exists,
    _safe_is_dir,
    _safe_is_file,
    _safe_resolve,
)

# ---- Declarative wrapper & container option tables -----------------------------------------

_DOCKER_GLOBAL_VALUE_FLAGS = frozenset({
    "-H", "--host", "--context", "-c", "--config", "-l", "--log-level",
    "--tlscacert", "--tlscert", "--tlskey",
})
_DOCKER_EXEC_VALUE_FLAGS = frozenset({
    "-u", "--user", "-w", "--workdir", "-e", "--env", "--env-file", "--detach-keys", "--index",
    "-v", "--volume", "-p", "--publish", "--name", "--network", "--entrypoint", "--label", "-l",
    "--mount", "--platform", "--pull", "--restart", "--memory", "-m", "--cpus",
})
_SHELL_KEYWORDS = frozenset({"if", "then", "elif", "else", "do", "while", "until", "!", "done", "fi"})
# Wrapper -> (consumes_options, value_flags_taking_next_token, consumes_duration_positional)
_WRAPPER_SPEC: dict[str, tuple[bool, frozenset[str], bool]] = {
    "sudo": (True, frozenset({"-u", "-g", "-C", "-h", "-p", "-r", "-t", "-U", "--user", "--group"}), False),
    "doas": (True, frozenset({"-u", "-C"}), False),
    "exec": (True, frozenset({"-a"}), False),
    "command": (True, frozenset(), False),
    "nohup": (False, frozenset(), False),
    "time": (True, frozenset({"-f", "-o", "--format", "--output"}), False),
    "nice": (True, frozenset({"-n", "--adjustment"}), False),
    "stdbuf": (True, frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}), False),
    "timeout": (True, frozenset({"-k", "-s", "--signal", "--kill-after"}), True),
    "gtimeout": (True, frozenset({"-k", "-s", "--signal", "--kill-after"}), True),
    "xargs": (True, frozenset({"-n", "-I", "-L", "-P", "-d", "-s", "-E", "-a", "--max-args", "--replace", "--max-procs"}), False),
    "npx": (True, frozenset({"-p", "--package"}), False),
}
_FOLD_DELIM_RE = re.compile(r"""['"#\\]|\$'""")
_FOLD_PLACEHOLDER_RE = re.compile(r"__FOLD_(\d+)__")
_BARE_LONG_ALNUM_RE = re.compile(r"(?<![A-Za-z0-9_./-])[A-Za-z0-9_]{4096,}(?![A-Za-z0-9_./-])")
_DQ_SPECIAL_RE = re.compile(r'(?:\\.)+|["`]|\$\(', re.DOTALL)
_DQ_INNER_RE = re.compile(r'(?:\\.)+|\$\(|\$\{[^}]*\}|\$[A-Za-z_][A-Za-z0-9_]*|`', re.DOTALL)
_DQ_UNESC_RE = re.compile(r'\\(["\\$`])')
_SUB_HEREDOC_RE = re.compile(rf"""<<(-?)\s*(?!<)({_SHELL_WORD_ATOM_PAT})""")
_SQL_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


def _unquote_shell_word(raw_word: str) -> tuple[str, bool]:
    """Apply POSIX quote removal to a compound shell word (incl. `$'...'`); returns `(unquoted, was_quoted)`."""
    if not raw_word or ("'" not in raw_word and '"' not in raw_word and "\\" not in raw_word):
        return raw_word, False
    out: list[str] = []
    quoted = False
    i, n = 0, len(raw_word)
    while i < n:
        ch = raw_word[i]
        if ch == "$" and i + 1 < n and raw_word[i + 1] == "'":
            quoted = True
            end = _skip_ansi_squote(raw_word, i)
            dec_toks = _shlex_tokens(_decode_ansi_c_quotes(raw_word[i:end]))
            out.append(dec_toks[0] if dec_toks else raw_word[i + 2 : max(i + 2, end - 1)])
            i = end
            continue
        if ch == "'":
            quoted = True
            end = raw_word.find("'", i + 1)
            if end == -1:
                out.append(raw_word[i + 1 :])
                break
            out.append(raw_word[i + 1 : end])
            i = end + 1
            continue
        if ch == '"':
            quoted = True
            i += 1
            while i < n and raw_word[i] != '"':
                if raw_word[i] == "\\" and i + 1 < n and raw_word[i + 1] in ('"', "\\", "$", "`"):
                    out.append(raw_word[i + 1])
                    i += 2
                    continue
                out.append(raw_word[i])
                i += 1
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            quoted = True
            out.append(raw_word[i + 1])
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out), quoted


def _parse_heredoc_delim_token(raw_tok: str) -> tuple[str, str]:
    delim, quoted = _unquote_shell_word(raw_tok)
    return delim, ("'" if quoted else "")


def _unquote_redir_word(raw_word: str) -> str:
    return _unquote_shell_word(raw_word)[0]


def _extract_redir_matches(
    seg: str,
    *,
    regex: re.Pattern[str] = REDIRECT_RE,
    unquoted: str | None = None,
    folded_map: dict[str, str] | None = None,
) -> list[tuple[re.Match[str], str]]:
    """Shared POSIX compound-word redirect target extractor (eliminates duplicated regex unpacking across hooks)."""
    uq = unquoted if unquoted is not None else _strip_quoted_text(seg)
    res: list[tuple[re.Match[str], str]] = []
    for m in regex.finditer(seg):
        if m.start() < len(uq) and uq[m.start()] == " ":
            continue
        raw_t = _unquote_redir_word(m.group(1) or "")
        if folded_map and raw_t:
            raw_t = _unfold_small_literals(raw_t, folded_map)
        res.append((m, raw_t))
    return res


# ---- Single-pass O(N) lossless literal folder & SQL sanitizer ------------------------------

def _unfold_literals(text: str, folded_map: dict[str, str] | None) -> str:
    """Restore `__FOLD_N__` placeholders back to their original literal contents from the side-table."""
    if not text or not folded_map or "__FOLD_" not in text:
        return text
    return _FOLD_PLACEHOLDER_RE.sub(lambda m: folded_map.get(m.group(0), m.group(0)), text)


def _unfold_small_literals(text: str, folded_map: dict[str, str] | None, *, max_len: int = 65_536) -> str:
    """Restore `__FOLD_N__` placeholders whose values fit within `max_len` (paths, vars, redirects)."""
    if not text or not folded_map or "__FOLD_" not in text:
        return text

    def _rep(m: re.Match[str]) -> str:
        val = folded_map.get(m.group(0))
        return val if (val is not None and len(val) <= max_len) else m.group(0)

    return _FOLD_PLACEHOLDER_RE.sub(_rep, text)


def _skip_ansi_squote(text: str, start: int) -> int:
    """Return index immediately after closing `'` for ANSI-C `$'...'` starting at `start` (or `len(text)`)."""
    n = len(text)
    j = start + 2
    while j < n:
        ch = text[j]
        if ch == "\\":
            j += 2
            continue
        if ch == "'":
            return j + 1
        j += 1
    return n


def _consume_heredoc_bodies(text: str, pos: int, pending: list[tuple[str, bool]]) -> int:
    """Starting immediately after `\\n`, skip all pending heredoc bodies and return the next index."""
    n = len(text)
    j = pos
    for delim, strip_tabs in pending:
        while j < n:
            nl = text.find("\n", j)
            if nl == -1:
                line = text[j:].rstrip("\r")
                j = n
            else:
                line = text[j:nl].rstrip("\r")
                j = nl + 1
            chk = line.lstrip("\t") if strip_tabs else line
            if chk == delim:
                break
    return j


def _skip_backtick_subst(text: str, start: int, _depth: int = 0) -> int:
    """Return index immediately after the closing backtick starting at `start` (POSIX §2.6.3: only `\\` escapes `` ` ``)."""
    n = len(text)
    j = start + 1
    while j < n:
        ch = text[j]
        if ch == "\\":
            j += 2
            continue
        if ch == "`":
            return j + 1
        j += 1
    return n


def _skip_cmd_subst(text: str, start: int, _depth: int = 0) -> int:
    """Return index immediately after balanced `$(...)` starting at `start` (handling heredocs, comments, ANSI-C & nested quotes)."""
    n = len(text)
    j = start + 2
    paren = 1
    pending_heredocs: list[tuple[str, bool]] = []
    while j < n and paren > 0:
        ch = text[j]
        if ch == "\\":
            j += 2
            continue
        if ch == "\n":
            j += 1
            if pending_heredocs:
                j = _consume_heredoc_bodies(text, j, pending_heredocs)
                pending_heredocs.clear()
            continue
        if ch == "#" and (j == start + 2 or text[j - 1].isspace() or text[j - 1] in (";", "&", "|", "(")):
            nl = text.find("\n", j)
            j = nl if nl != -1 else n
            continue
        if ch == "<" and j + 1 < n and text[j + 1] == "<" and not (j + 2 < n and text[j + 2] == "<"):
            m_hd = _SUB_HEREDOC_RE.match(text, j)
            if m_hd:
                delim, _ = _parse_heredoc_delim_token(m_hd.group(2))
                if delim and not delim.startswith("HEREDOC_"):
                    pending_heredocs.append((delim, m_hd.group(1) == "-"))
                    j = m_hd.end()
                    continue
        if ch == "$" and j + 1 < n and text[j + 1] == "'":
            j = _skip_ansi_squote(text, j)
            continue
        if ch == "'":
            end_sq = text.find("'", j + 1)
            j = (end_sq + 1) if end_sq != -1 else n
            continue
        if ch == '"':
            end_dq = _skip_dquote_end(text, j, _depth=_depth + 1) if _depth < 8 else text.find('"', j + 1)
            j = (end_dq + 1) if end_dq != -1 else n
            continue
        if ch == "`" and _depth < 8:
            j = _skip_backtick_subst(text, j, _depth=_depth + 1)
            continue
        if ch == "$" and j + 1 < n and text[j + 1] == "(" and _depth < 8:
            j = _skip_cmd_subst(text, j, _depth=_depth + 1)
            continue
        if ch == "(":
            paren += 1
        elif ch == ")":
            paren -= 1
        j += 1
    return j


def _skip_dquote_end(text: str, start: int, _depth: int = 0) -> int:
    """Return index of matching closing `"` for double-quoted string at `start` (or `-1` if unclosed), O(N)."""
    n = len(text)
    j = start + 1
    while j < n:
        m = _DQ_SPECIAL_RE.search(text, j)
        if m is None:
            return -1
        c = text[m.start()]
        if c == '"':
            return m.start()
        if c == "\\":
            j = m.end()
            continue
        if c == "$":
            j = _skip_cmd_subst(text, m.start(), _depth=_depth + 1) if _depth < 8 else m.end()
            continue
        j = _skip_backtick_subst(text, m.start(), _depth=_depth + 1) if _depth < 8 else m.end()
    return -1


def _fold_dquote_preserving_substs(
    inner_s: str, max_lit: int = 2048, folded_map: dict[str, str] | None = None
) -> str:
    """Fold plain-text spans >max_lit inside double quotes into `folded_map` while preserving unique `$(...)`, `` `...` ``, and `$VAR`."""
    out: list[str] = []
    plain_start, pos, n = 0, 0, len(inner_s)
    dedup_large = n > 16_384
    seen_substs: set[str] = set()
    unique_vars, seen_vars, unique_substs = [], set(), []

    def _store(span: str) -> str:
        if len(span) <= max_lit:
            return span
        if folded_map is not None:
            key = f"__FOLD_{len(folded_map)}__"
            folded_map[key] = _DQ_UNESC_RE.sub(r"\1", span[:2_097_152])
            return key
        return "__LONG_LITERAL__"

    while pos < n:
        m = _DQ_INNER_RE.search(inner_s, pos)
        if m is None:
            out.append(_store(inner_s[plain_start:]))
            plain_start = n
            break
        ms = m.start()
        ch = inner_s[ms]
        if ch == "\\":
            pos = m.end()
            continue
        out.append(_store(inner_s[plain_start:ms]))
        if (ch == "$" and ms + 1 < n and inner_s[ms + 1] == "(") or ch == "`":
            j = _skip_cmd_subst(inner_s, ms) if ch == "$" else _skip_backtick_subst(inner_s, ms)
            sub_chunk = inner_s[ms:j]
            if not dedup_large or sub_chunk not in seen_substs:
                seen_substs.add(sub_chunk)
                sub_f = _fold_large_shell_literals_with_map(sub_chunk, max_lit=max_lit, _out_map=folded_map)[0] if len(sub_chunk) > max_lit else sub_chunk
                out.append(sub_f)
                unique_substs.append(sub_f)
            pos = plain_start = j
        else:
            vtok = m.group(0)
            if vtok not in seen_vars:
                seen_vars.add(vtok)
                unique_vars.append(vtok)
            out.append(vtok)
            pos = plain_start = m.end()
    if plain_start < n:
        out.append(_store(inner_s[plain_start:]))
    joined = "".join(out)
    if dedup_large and len(joined) > 32_768:
        parts = list(unique_substs[:64]) + list(unique_vars[:64])
        if folded_map is not None:
            key = f"__FOLD_{len(folded_map)}__"
            folded_map[key] = _DQ_UNESC_RE.sub(r"\1", inner_s[:2_097_152])
            parts.append(key)
        return " ".join(parts) if parts else "__LONG_LITERAL__"
    return joined


@lru_cache(maxsize=64)
def _fold_large_shell_literals_cached(cmd: str, max_lit: int) -> tuple[str, tuple[tuple[str, str], ...]]:
    fmap: dict[str, str] = {}
    folded, _ = _fold_large_shell_literals_impl(cmd, max_lit, fmap)
    return folded, tuple(fmap.items())


def _fold_large_shell_literals_with_map(
    cmd: str, max_lit: int = 2048, *, _out_map: dict[str, str] | None = None
) -> tuple[str, dict[str, str]]:
    """Fold >2KB quoted literals into lossless `__FOLD_N__` placeholders in true O(N) time."""
    if len(cmd) <= max_lit:
        return cmd, (_out_map if _out_map is not None else {})
    if (_out_map is None or not _out_map) and len(cmd) <= 2_500_000:
        folded, items = _fold_large_shell_literals_cached(cmd, max_lit)
        if _out_map is not None:
            _out_map.update(items)
            return folded, _out_map
        return folded, dict(items)
    return _fold_large_shell_literals_impl(cmd, max_lit, _out_map if _out_map is not None else {})


def _fold_large_shell_literals_impl(
    cmd: str, max_lit: int, folded_map: dict[str, str]
) -> tuple[str, dict[str, str]]:
    out: list[str] = []
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if ch not in ("'", '"', "#", "\\") and not (ch == "$" and i + 1 < n and cmd[i + 1] == "'"):
            m_d = _FOLD_DELIM_RE.search(cmd, i)
            next_i = m_d.start() if m_d is not None else n
            seg_raw = cmd[i:next_i]
            out.append(_BARE_LONG_ALNUM_RE.sub("__LONG_TOKEN__", seg_raw) if len(seg_raw) >= 4096 else seg_raw)
            i = next_i
            continue
        if ch == "\\":
            out.append(cmd[i : min(i + 2, n)])
            i += 2
            continue
        if ch == "#":
            prev = out[-1][-1] if (out and out[-1]) else ""
            if not prev or prev.isspace() or prev in (";", "&", "|", "(", "{"):
                nl = cmd.find("\n", i)
                if nl == -1:
                    if n - i <= 256:
                        out.append(cmd[i:])
                    break
                out.append("\n" if nl - i > 256 else cmd[i : nl + 1])
                i = nl + 1
                continue
            out.append("#")
            i += 1
            continue
        if ch == "$" and i + 1 < n and cmd[i + 1] == "'":
            end_a = _skip_ansi_squote(cmd, i)
            if end_a - i - 3 > max_lit:
                key = f"__FOLD_{len(folded_map)}__"
                folded_map[key] = cmd[i + 2 : min(end_a - 1, i + 2 + 2_097_152)]
                out.append(f"$'{key}'")
            else:
                out.append(cmd[i:end_a])
            i = end_a
            continue
        if ch == "'":
            end = cmd.find("'", i + 1)
            if end == -1:
                out.append("'__LONG_UNCLOSED__'" if n - i > max_lit else cmd[i:])
                break
            if end - i - 1 > max_lit:
                key = f"__FOLD_{len(folded_map)}__"
                folded_map[key] = cmd[i + 1 : min(end, i + 1 + 2_097_152)]
                out.append(f"'{key}'")
            else:
                out.append(cmd[i : end + 1])
            i = end + 1
            continue
        found_end = _skip_dquote_end(cmd, i)
        if found_end == -1:
            if n - i > max_lit:
                tail_s = cmd[i + 1 :]
                out.append('"' + _fold_dquote_preserving_substs(tail_s, max_lit=max_lit, folded_map=folded_map) if ("$(" in tail_s or "`" in tail_s) else '"__LONG_UNCLOSED__"')
            else:
                out.append(cmd[i:])
            break
        if found_end - i - 1 > max_lit:
            inner_s = cmd[i + 1 : found_end]
            if "$" not in inner_s and "`" not in inner_s:
                key = f"__FOLD_{len(folded_map)}__"
                folded_map[key] = _DQ_UNESC_RE.sub(r"\1", inner_s[:2_097_152])
                out.append(f'"{key}"')
            else:
                out.append('"' + _fold_dquote_preserving_substs(inner_s, max_lit=max_lit, folded_map=folded_map) + '"')
        else:
            out.append(cmd[i : found_end + 1])
        i = found_end + 1
    return "".join(out), folded_map


def _fold_large_shell_literals(cmd: str, max_lit: int = 2048) -> str:
    return _fold_large_shell_literals_with_map(cmd, max_lit=max_lit)[0]


def _strip_sql_literals_and_comments(sql: str, *, backslash_escapes: bool = False) -> str:
    """Replace SQL string literals (`'...'`, `$tag$...$tag$`), quoted identifiers (`"..."`), and comments before DDL checks.

    Respects dialect semantics:
    - `\\'` escapes quotes only when `backslash_escapes=True` (MySQL/MariaDB/ClickHouse) or inside PostgreSQL `E'...'`.
    - PostgreSQL dollar-quoted strings (`$$...$$`, `$tag$...$tag$`) are stripped when `not backslash_escapes`.
    - MySQL/MariaDB `#` line comments are stripped, while executable conditional comments `/*!50000 ... */` keep inner SQL.
    """
    out: list[str] = []
    cur_word: list[str] = []
    in_execute_stmt = False
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch.isalnum() or ch == "_":
            cur_word.append(ch)
            out.append(ch)
            i += 1
            continue
        if cur_word:
            if "".join(cur_word).upper() == "EXECUTE":
                in_execute_stmt = True
            cur_word = []
        if ch == ";":
            in_execute_stmt = False
            out.append(ch)
            i += 1
            continue
        if in_execute_stmt and ch == "|" and i + 1 < n and sql[i + 1] == "|":
            out.append(" ")
            i += 2
            continue
        if ch == "'":
            pg_esc_str = (
                not backslash_escapes
                and i > 0
                and sql[i - 1] in ("E", "e")
                and (i == 1 or not (sql[i - 2].isalnum() or sql[i - 2] == "_"))
            )
            allow_bs = backslash_escapes or pg_esc_str
            inner_q: list[str] = []
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        if in_execute_stmt:
                            inner_q.append("'")
                        i += 2
                        continue
                    i += 1
                    break
                if allow_bs and sql[i] == "\\" and i + 1 < n:
                    if in_execute_stmt:
                        inner_q.append(sql[i + 1])
                    i += 2
                    continue
                if in_execute_stmt:
                    inner_q.append(sql[i])
                i += 1
            if in_execute_stmt and inner_q:
                out.append(" " + _strip_sql_literals_and_comments("".join(inner_q), backslash_escapes=backslash_escapes) + " ")
            else:
                out.append(" ")
            continue
        if ch == "$" and not backslash_escapes:
            m_dq = _SQL_DOLLAR_TAG_RE.match(sql, i)
            if m_dq:
                tag = m_dq.group(0)
                end_dq = sql.find(tag, m_dq.end())
                prev_tail = "".join(out[-36:])
                if in_execute_stmt or re.search(r"\bDO(?:\s+LANGUAGE(?:\s+[A-Za-z_][A-Za-z0-9_]*|\s+))?\s*$", prev_tail, re.I):
                    inner_end = end_dq if end_dq != -1 else n
                    out.append(" " + _strip_sql_literals_and_comments(sql[m_dq.end() : inner_end], backslash_escapes=False) + " ")
                else:
                    out.append(" ")
                i = (end_dq + len(tag)) if end_dq != -1 else n
                continue
        if ch == '"':
            out.append(" __IDENT__ ")
            i += 1
            while i < n:
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    break
                if backslash_escapes and sql[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                i += 1
            continue
        if ch == "`" and backslash_escapes:
            out.append(" __IDENT__ ")
            i += 1
            while i < n:
                if sql[i] == "`":
                    if i + 1 < n and sql[i + 1] == "`":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        if ch == "#" and backslash_escapes:
            nl = sql.find("\n", i + 1)
            out.append("\n" if nl != -1 else " ")
            i = (nl + 1) if nl != -1 else n
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            nl = sql.find("\n", i + 2)
            out.append("\n" if nl != -1 else " ")
            i = (nl + 1) if nl != -1 else n
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            if backslash_escapes and i + 2 < n and sql[i + 2] == "!":
                # MySQL executable conditional comment (`/*!50000 DROP TABLE users */`): preserve inner SQL
                j_in = i + 3
                while j_in < n and sql[j_in].isdigit():
                    j_in += 1
                inner_end = end if end != -1 else n
                out.append(" " + _strip_sql_literals_and_comments(sql[j_in:inner_end], backslash_escapes=True) + " ")
            else:
                out.append(" ")
            i = (end + 2) if end != -1 else n
            continue
        out.append(ch)
        i += 1
    return "".join(out)


# ---- Minimal Codex `js_repl` & Node Rule 1 literal extractors (no JS VM / regex lexer) -----

def _strip_js_comments_simple(code: str) -> str:
    """Replace `//` and `/* */` comments with spaces while preserving string/template literals."""
    if "//" not in code and "/*" not in code:
        return code
    out: list[str] = []
    i, n, q = 0, len(code), None
    while i < n:
        c = code[i]
        if q:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(code[i + 1])
                i += 2
                continue
            if c == q:
                q = None
            i += 1
        elif c in ('"', "'", "`"):
            q = c
            out.append(c)
            i += 1
        elif c == "/" and i + 1 < n and code[i + 1] == "/":
            nl = code.find("\n", i)
            end = nl if nl != -1 else n
            out.append(" " * (end - i))
            i = end
        elif c == "/" and i + 1 < n and code[i + 1] == "*":
            end_c = code.find("*/", i + 2)
            end = (end_c + 2) if end_c != -1 else n
            out.append(" " * (end - i))
            i = end
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _extract_balanced_span(text: str, open_idx: int, open_ch: str, close_ch: str) -> str | None:
    """Extract a balanced `{...}` or `(...)` span starting at `open_idx`, skipping JS string literals."""
    n = len(text)
    if open_idx >= n or text[open_idx] != open_ch:
        return None
    depth, q, esc = 0, None, False
    for i in range(open_idx, n):
        c = text[i]
        if q:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == q:
                q = None
        elif c in ('"', "'", "`"):
            q = c
        elif c == open_ch:
            depth += 1
        elif c == close_ch:
            depth -= 1
            if depth == 0:
                return text[open_idx : i + 1]
    return None


def _unquote_js_lit(raw: str) -> str | None:
    """Decode a single direct JS string literal (`"..."`, `'...'`, or plain non-interpolated backtick)."""
    s = raw.strip()
    if len(s) < 2 or s[0] not in ('"', "'", "`") or s[-1] != s[0]:
        return None
    if s[0] == "`":
        body = s[1:-1]
        return None if "${" in body else body
    if s[0] == '"':
        try:
            val = json.loads(s)
            return val if isinstance(val, str) else None
        except json.JSONDecodeError:
            return s[1:-1]
    return re.sub(r"\\([\\'\"nrt])", lambda m: {"n": "\n", "r": "\r", "t": "\t"}.get(m.group(1), m.group(1)), s[1:-1])


_JS_STR_LIT_RE = re.compile(r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)""", re.S)
_CODEX_CALL_PAT = re.compile(
    r"""\btools(?:\.(exec_command|apply_patch|write_stdin)|\[\s*(['"`])(exec_command|apply_patch|write_stdin)\2\s*\])\s*\("""
)
_NODE_RULE1_FS_RE = re.compile(
    r"\b(writeFileSync|writeFile|appendFileSync|appendFile|createWriteStream|"
    r"unlinkSync|unlink|rmSync|rm|rmdirSync|rmdir|truncateSync|truncate|"
    r"renameSync|rename|copyFileSync|copyFile|cpSync|cp|symlinkSync|symlink)\s*\("
)
_NODE_RULE1_EXEC_RE = re.compile(r"\b(execSync|exec|spawnSync|spawn|execFileSync|execFile)\s*\(")
_NODE_DEL_FNS = frozenset({"unlinkSync", "unlink", "rmSync", "rm", "rmdirSync", "rmdir"})


def _extract_js_literal_field(obj_raw: str, keys: tuple[str, ...]) -> str | None:
    key_pat = "|".join(re.escape(k) for k in keys)
    m = re.search(rf"""(?:^|[{{,\s])["']?(?:{key_pat})["']?\s*:\s*({_JS_STR_LIT_RE.pattern})""", obj_raw, re.S)
    return _unquote_js_lit(m.group(1)) if m else None


def _extract_codex_exec_calls(raw_code: object) -> list[tuple[str, object]]:
    """Extract direct literal `tools.exec_command`/`apply_patch`/`write_stdin` calls from Codex `js_repl`."""
    if not isinstance(raw_code, str) or not raw_code.strip():
        return []
    cleaned = _strip_js_comments_simple(raw_code)
    calls: list[tuple[str, object]] = []
    if "tools" in cleaned:
        for m in _CODEX_CALL_PAT.finditer(cleaned):
            sub_name = m.group(1) or m.group(3)
            span = _extract_balanced_span(cleaned, m.end() - 1, "(", ")")
            if not sub_name or not span:
                continue
            arg = span[1:-1].strip()
            if arg.startswith("{"):
                try:
                    parsed_obj = json.loads(arg)
                    if isinstance(parsed_obj, dict):
                        if sub_name == "write_stdin":
                            ch = str(parsed_obj.get("chars") or "").strip()
                            if ch:
                                sid = str(parsed_obj.get("session_id") or "")
                                calls.append(("exec_command", {"cmd": ch, **({"session_id": sid} if sid else {})}))
                        else:
                            calls.append((sub_name, parsed_obj))
                        continue
                except json.JSONDecodeError:
                    pass
                wd = _extract_js_literal_field(arg, ("workdir", "cwd", "Cwd"))
                sid = _extract_js_literal_field(arg, ("session_id",))
                if sub_name == "exec_command":
                    val = _extract_js_literal_field(arg, ("cmd", "command"))
                    if val is not None:
                        obj: dict[str, str] = {"cmd": val}
                        if wd:
                            obj["workdir"] = wd
                        if sid:
                            obj["session_id"] = sid
                        calls.append(("exec_command", obj))
                elif sub_name == "write_stdin":
                    val = _extract_js_literal_field(arg, ("chars",))
                    if val and val.strip():
                        obj = {"cmd": val.strip()}
                        if sid:
                            obj["session_id"] = sid
                        calls.append(("exec_command", obj))
                elif sub_name == "apply_patch":
                    val = _extract_js_literal_field(arg, ("patch", "input"))
                    if val is not None:
                        calls.append(("apply_patch", {"patch": val}))
            else:
                lit = _unquote_js_lit(arg)
                if lit is not None:
                    if sub_name == "apply_patch":
                        calls.append(("apply_patch", lit))
                    elif sub_name == "exec_command":
                        calls.append(("exec_command", {"cmd": lit}))
                    elif sub_name == "write_stdin" and lit.strip():
                        calls.append(("exec_command", {"cmd": lit.strip()}))
    if not calls and re.search(r"\beval\s*\(\s*load\s*\(", cleaned):
        if "*** Begin Patch" in raw_code:
            calls.append(("apply_patch", raw_code))
        for m_ev in re.finditer(r"\beval\s*\(\s*load\s*\([^)]*\)\s*\)\s*\(", cleaned):
            span = _extract_balanced_span(cleaned, m_ev.end() - 1, "(", ")")
            if not span:
                continue
            arg = span[1:-1].strip()
            inner = _extract_js_literal_field(arg, ("cmd", "command", "patch", "input")) if arg.startswith("{") else _unquote_js_lit(arg)
            if inner:
                calls.append(("apply_patch", inner) if "*** Begin Patch" in inner else ("exec_command", {"cmd": inner}))
    return calls


def inspect_node_rule1(code: str) -> tuple[list[str], list[str], list[str]]:
    """Minimal literal Rule 1 tripwire for `node -e` returning `(secret_targets, delete_targets, shell_cmds)`."""
    if not code or not code.strip():
        return [], [], []
    cleaned = _strip_js_comments_simple(code)
    secrets: list[str] = []
    dels: list[str] = []
    cmds: list[str] = []
    for m in _NODE_RULE1_FS_RE.finditer(cleaned):
        fn = m.group(1)
        span = _extract_balanced_span(cleaned, m.end() - 1, "(", ")")
        if not span:
            continue
        lits = [u for lm in _JS_STR_LIT_RE.finditer(span[1:-1]) if (u := _unquote_js_lit(lm.group(0))) is not None]
        if fn in _NODE_DEL_FNS and lits:
            dels.append(lits[0])
        for cand in lits[:2]:
            if _is_secret_path(cand):
                secrets.append(cand)
    for m in _NODE_RULE1_EXEC_RE.finditer(cleaned):
        span = _extract_balanced_span(cleaned, m.end() - 1, "(", ")")
        if not span:
            continue
        inner = span[1:-1].strip()
        m_first = _JS_STR_LIT_RE.match(inner)
        if not m_first:
            continue
        prog_lit = _unquote_js_lit(m_first.group(0))
        if not prog_lit:
            continue
        rest_after = inner[m_first.end() :].lstrip()
        if rest_after.startswith(","):
            arr_s = rest_after[1:].lstrip()
            if arr_s.startswith("["):
                arr_span = _extract_balanced_span(arr_s, 0, "[", "]")
                if arr_span:
                    arr_lits = [u for lm in _JS_STR_LIT_RE.finditer(arr_span[1:-1]) if (u := _unquote_js_lit(lm.group(0))) is not None]
                    if arr_lits:
                        cmds.append(" ".join(shlex.quote(x) for x in [prog_lit, *arr_lits]))
                        continue
        cmds.append(prog_lit)
    return secrets, dels, cmds


# ---- Shell tokenization, heredocs, scopes, wrappers, vars, arrays & functions --------------

@lru_cache(maxsize=4096)
def _strip_quoted_text(seg: str) -> str:
    """Replace quoted string contents with spaces 1:1 (preserving exact length) so operators inside quotes are ignored."""
    if "'" not in seg and '"' not in seg and "\\" not in seg:
        return seg
    out: list[str] = []
    quote: str | None = None
    i, n = 0, len(seg)
    while i < n:
        ch = seg[i]
        if quote:
            if quote == '"' and ch == "$" and i + 1 < n and seg[i + 1] == "(":
                j = _skip_cmd_subst(seg, i)
                out.append(" " * (j - i))
                i = j
                continue
            if quote == '"' and ch == "`":
                j = _skip_backtick_subst(seg, i)
                out.append(" " * (j - i))
                i = j
                continue
            if ch == quote:
                quote = None
                out.append(" ")
            elif ch == "\\" and quote == '"' and i + 1 < n:
                out.append("  ")
                i += 1
            else:
                out.append(" ")
        elif ch == "$" and i + 1 < n and seg[i + 1] == "'":
            j = _skip_ansi_squote(seg, i)
            out.append(" " * (j - i))
            i = j
            continue
        elif ch in ("'", '"'):
            quote = ch
            out.append(" ")
        elif ch == "\\" and i + 1 < n:
            out.append("  ")
            i += 1
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _strip_quotes(tok: str) -> str:
    if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
        return tok[1:-1]
    return tok


_ANSI_C_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", "'": "'", '"': '"'}
_ANSI_C_ESC_RE = re.compile(r"\\([nrt\\'\"])")


def _decode_ansi_c_quotes(seg: str) -> str:
    """Convert standard ANSI-C `$'...'` newline/tab/quote escapes into POSIX-quoted strings for `shlex.split`."""
    if "$'" not in seg:
        return seg
    out: list[str] = []
    in_sq, in_dq, i, n = False, False, 0, len(seg)
    while i < n:
        ch = seg[i]
        if in_sq:
            out.append(ch)
            in_sq = ch != "'"
            i += 1
        elif in_dq or ch == "\\":
            if ch == "\\" and i + 1 < n:
                out.append(seg[i : i + 2])
                i += 2
            else:
                out.append(ch)
                if ch == '"':
                    in_dq = False
                i += 1
        elif ch in ("'", '"'):
            in_sq, in_dq = (ch == "'"), (ch == '"')
            out.append(ch)
            i += 1
        elif ch == "$" and i + 1 < n and seg[i + 1] == "'":
            j = _skip_ansi_squote(seg, i)
            if j > i + 2 and seg[j - 1] == "'":
                decoded = _ANSI_C_ESC_RE.sub(lambda m: _ANSI_C_ESCAPES[m.group(1)], seg[i + 2 : j - 1])
                out.append(f"'{decoded}'" if "'" not in decoded else ('"' + decoded.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`") + '"'))
                i = j
            else:
                out.append(ch)
                i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _strip_line_continuations(cmd: str) -> str:
    """Remove POSIX `\\<newline>` line continuations outside `'...'`, `$'...'`, and `#` comments, recursing into `$(...)`."""
    if "\\\n" not in cmd and "\\\r\n" not in cmd:
        return cmd
    out: list[str] = []
    in_sq, in_dq, i, n = False, False, 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if in_sq:
            out.append(ch)
            if ch == "'":
                in_sq = False
            i += 1
        elif not in_dq and ch == "#" and (i == 0 or cmd[i - 1].isspace() or cmd[i - 1] in (";", "&", "|", "(", "{")):
            nl = cmd.find("\n", i)
            if nl == -1:
                out.append(cmd[i:])
                break
            out.append(cmd[i : nl + 1])
            i = nl + 1
        elif not in_dq and ch == "$" and i + 1 < n and cmd[i + 1] == "'":
            j = _skip_ansi_squote(cmd, i)
            out.append(cmd[i:j])
            i = j
        elif ch == "$" and i + 1 < n and cmd[i + 1] == "(":
            j = _skip_cmd_subst(cmd, i)
            sub = cmd[i:j]
            if j > i + 2 and cmd[j - 1] == ")" and ("\\\n" in sub or "\\\r\n" in sub) and "<<" not in sub:
                out.append("$(" + _strip_line_continuations(cmd[i + 2 : j - 1]) + ")")
            else:
                out.append(sub)
            i = j
        elif ch == "`":
            j = _skip_backtick_subst(cmd, i)
            out.append(cmd[i:j])
            i = j
        elif ch == "'" and not in_dq:
            in_sq = True
            out.append(ch)
            i += 1
        elif ch == '"':
            in_dq = not in_dq
            out.append(ch)
            i += 1
        elif ch == "\\" and i + 1 < n:
            if cmd[i + 1] == "\n":
                i += 2
            elif cmd[i + 1] == "\r" and i + 2 < n and cmd[i + 2] == "\n":
                i += 3
            else:
                out.append(cmd[i : i + 2])
                i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _ends_with_active_continuation(line: str) -> bool:
    """True when `line` ends with an unescaped `\\<newline>` outside `'...'`, `$'...'`, and `#` comments."""
    if not (line.endswith("\\\n") or line.endswith("\\\r\n")):
        return False
    body = line[:-2] if line.endswith("\r\n") else line[:-1]
    in_sq, in_dq, i, n = False, False, 0, len(body)
    while i < n:
        ch = body[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
        elif not in_dq and ch == "#" and (i == 0 or body[i - 1].isspace() or body[i - 1] in (";", "&", "|", "(", "{")):
            return False
        elif not in_dq and ch == "$" and i + 1 < n and body[i + 1] == "'":
            i = _skip_ansi_squote(body, i)
        elif ch == "'" and not in_dq:
            in_sq = True
            i += 1
        elif ch == '"':
            in_dq = not in_dq
            i += 1
        elif ch == "\\":
            if i == n - 1:
                return True
            i += 2
        else:
            i += 1
    return False


_FAST_SHLEX_WORD_RE = re.compile(r"""(?:[^\s'"\\]|\\.|'[^']*'|"[^"\\]*(?:\\.[^"\\]*)*")+""", re.S)
_FAST_SHLEX_ATOM_RE = re.compile(r"""'([^']*)'|"([^"\\]*(?:\\.[^"\\]*)*)"|\\(.)|([^\s'"\\]+)""", re.S)


def _fast_large_shlex_split(norm_seg: str) -> tuple[str, ...]:
    """O(N) C-regex POSIX tokenizer for >32KB segments (avoids slow stdlib `shlex.split`)."""
    out: list[str] = []
    for m in _FAST_SHLEX_WORD_RE.finditer(norm_seg):
        word = m.group(0)
        parts: list[str] = []
        for am in _FAST_SHLEX_ATOM_RE.finditer(word):
            if am.group(1) is not None:
                parts.append(am.group(1))
            elif am.group(2) is not None:
                parts.append(re.sub(r'\\(["\\$`])', r"\1", am.group(2)))
            elif am.group(3) is not None:
                parts.append(am.group(3))
            elif am.group(4) is not None:
                parts.append(am.group(4))
        out.append("".join(parts))
    return tuple(out)


@lru_cache(maxsize=4096)
def _shlex_tokens_cached(seg: str) -> tuple[str, ...]:
    norm_seg = _decode_ansi_c_quotes(seg) if "$'" in seg else seg
    if len(norm_seg) > 32_768:
        return _fast_large_shlex_split(norm_seg)
    try:
        return tuple(shlex.split(norm_seg))
    except ValueError:
        return tuple(_strip_quotes(t) for t in norm_seg.split())


def _shlex_tokens(seg: str) -> list[str]:
    return list(_shlex_tokens_cached(seg))


def _strip_subshell_parens(seg: str) -> str:
    """O(N) index-based stripping of outer subshell/brace wrappers (never slices inside a loop)."""
    lo, hi = 0, len(seg)
    while lo < hi and seg[lo].isspace():
        lo += 1
    while hi > lo and seg[hi - 1].isspace():
        hi -= 1
    while hi - lo >= 2 and seg[lo] in ("(", "{") and seg[hi - 1] in (")", "}"):
        lo += 1
        hi -= 1
        while lo < hi and seg[lo].isspace():
            lo += 1
        while hi > lo and seg[hi - 1].isspace():
            hi -= 1
    while lo < hi and seg[lo] in ("(", "{"):
        lo += 1
        while lo < hi and seg[lo].isspace():
            lo += 1
    if lo < hi and seg[hi - 1] in (")", "}"):
        extra_close = seg.count(")", lo, hi) - seg.count("(", lo, hi)
        while extra_close > 0 and hi > lo and seg[hi - 1] in (")", "}"):
            if seg[hi - 1] == ")":
                extra_close -= 1
            hi -= 1
            while hi > lo and seg[hi - 1].isspace():
                hi -= 1
    return seg[lo:hi]


def _parse_heredocs(cmd: str) -> tuple[str, list[dict[str, str]]]:
    """Single-pass O(N) heredoc parser + POSIX line-continuation joining before heredoc opener recognition."""
    if "<<" not in cmd:
        return _strip_line_continuations(cmd), []
    lines = cmd.splitlines(keepends=True)
    out_lines: list[str] = []
    heredocs: list[dict[str, str]] = []
    i, n = 0, len(lines)
    while i < n:
        ln = lines[i]
        i += 1
        while i < n and _ends_with_active_continuation(ln):
            ln = (ln[:-3] if ln.endswith("\\\r\n") else ln[:-2]) + lines[i]
            i += 1
        ln_scan = _fold_large_shell_literals(ln) if (len(ln) > 8192 and "<<" not in ln[:4096]) else ln
        unq = _strip_quoted_text(ln_scan)
        cpos = next((ci for ci, ch in enumerate(unq) if ch == "#" and (ci == 0 or unq[ci - 1].isspace())), -1)
        scan_unq = unq[:cpos] if cpos >= 0 else unq
        pending: list[tuple[int, int, str, str, str]] = []
        for m in _HEREDOC_OPENER_RE.finditer(ln_scan[: len(scan_unq)]):
            if m.start() < len(scan_unq) and scan_unq[m.start()] == "<":
                delim, qch = _parse_heredoc_delim_token(m.group(2))
                if delim:
                    pending.append((m.start(), m.end(), m.group(1), qch, delim))
        if not pending:
            out_lines.append(ln)
            continue
        rebuilt = ln_scan
        idx_map: list[tuple[int, str, str, str]] = []
        for start_p, end_p, dash, qch, delim in reversed(pending):
            hd_idx = len(heredocs) + len(pending) - 1 - len(idx_map)
            rebuilt = rebuilt[:start_p] + f" <<HEREDOC_{hd_idx} " + rebuilt[end_p:]
            idx_map.append((hd_idx, dash, qch, delim))
        idx_map.reverse()
        out_lines.append(rebuilt)
        opener_clean = ln_scan.rstrip("\r\n")
        for hd_idx, dash, qch, delim in idx_map:
            body_chunks: list[str] = []
            while i < n:
                cand = lines[i].rstrip("\r\n")
                chk = cand.lstrip("\t") if dash == "-" else cand
                if chk == delim or chk.strip(" \t") == delim:
                    i += 1
                    break
                body_chunks.append(lines[i])
                i += 1
            heredocs.append({
                "idx": str(hd_idx), "opener": opener_clean, "quote": qch, "delim": delim, "body": "".join(body_chunks),
            })
    return _strip_line_continuations("".join(out_lines)), heredocs


_LEADING_CLAUSE_KWS = frozenset({"then", "else", "elif", "do"})


@lru_cache(maxsize=32)
def _iter_shell_segments_cached(cmd: str, folded: bool) -> tuple[tuple[str, int, int, str, int, int], ...]:
    return tuple(_iter_shell_segments_impl(cmd, folded=folded))


def _iter_shell_segments(cmd: str, *, folded: bool = False) -> list[tuple[str, int, int, str, int, int]]:
    """Split shell command into `(segment, enters, exits, sep_after, scope_depth, brace_depth)` preserving quotes, subshells & brace groups."""
    if len(cmd) <= 2_500_000:
        return list(_iter_shell_segments_cached(cmd, folded))
    return _iter_shell_segments_impl(cmd, folded=folded)


def _iter_shell_segments_impl(cmd: str, *, folded: bool = False) -> list[tuple[str, int, int, str, int, int]]:
    cmd = _strip_line_continuations(cmd)
    if not folded:
        cmd = _fold_large_shell_literals(cmd)
    raw_items: list[tuple[str, str]] = []
    cur: list[str] = []
    quote: str | None = None
    i, n = 0, len(cmd)
    while i < n:
        ch = cmd[i]
        if quote:
            if quote == '"' and ch == "$" and i + 1 < n and cmd[i + 1] == "(":
                j = _skip_cmd_subst(cmd, i)
                cur.append(cmd[i:j])
                i = j
                continue
            if quote == '"' and ch == "`":
                j = _skip_backtick_subst(cmd, i)
                cur.append(cmd[i:j])
                i = j
                continue
            cur.append(ch)
            if ch == quote:
                quote = None
            elif ch == "\\" and quote == '"' and i + 1 < n:
                cur.append(cmd[i + 1])
                i += 1
        elif ch == "$" and i + 1 < n and cmd[i + 1] == "'":
            j = _skip_ansi_squote(cmd, i)
            cur.append(cmd[i:j])
            i = j
            continue
        elif ch == "$" and i + 1 < n and cmd[i + 1] == "(":
            j = _skip_cmd_subst(cmd, i)
            if j > i + 2 and cmd[j - 1] == ")":
                cur.append(cmd[i:j])
                i = j
                continue
            cur.append(ch)
        elif ch == "`":
            j = _skip_backtick_subst(cmd, i)
            if j > i + 1 and cmd[j - 1] == "`":
                cur.append(cmd[i:j])
                i = j
                continue
            cur.append(ch)
        elif ch == "#" and (not cur or cur[-1].isspace()):
            nl = cmd.find("\n", i)
            i = nl if nl != -1 else n
            continue
        elif ch in ("'", '"'):
            quote = ch
            cur.append(ch)
        elif ch == "\\" and i + 1 < n:
            cur += [ch, cmd[i + 1]]
            i += 1
        elif ch == "|" and i > 0 and cmd[i - 1] == ">" and not cmd.startswith("||", i):
            cur.append(ch)
        elif ch in ";|\n" or cmd.startswith("&&", i):
            if cmd.startswith(("&&", "||", ";;"), i):
                sep = cmd[i : i + 2]
                i += 1
            else:
                sep = ch
            raw_items.append(("".join(cur), sep))
            cur = []
        elif ch == "&":
            prev_ch = cmd[i - 1] if i > 0 else ""
            next_ch = cmd[i + 1] if i + 1 < n else ""
            if prev_ch in (">", "<") or next_ch == ">":
                cur.append(ch)
            else:
                raw_items.append(("".join(cur), "&"))
                cur = []
        else:
            cur.append(ch)
        i += 1
    raw_items.append(("".join(cur), ""))

    out: list[tuple[str, int, int, str, int, int]] = []
    scope_depth, brace_depth = 0, 0
    for raw_s, sep in raw_items:
        s = raw_s.strip()
        if not s:
            continue
        enters, exits, closed_braces = 0, 0, 0
        lo, hi = 0, len(s)
        while lo < hi:
            while lo < hi and s[lo].isspace():
                lo += 1
            if lo >= hi:
                break
            if s[lo] == "(":
                enters += 1
                scope_depth += 1
                lo += 1
                continue
            if s[lo] == "{" and (lo + 1 == hi or s[lo + 1].isspace()):
                brace_depth += 1
                lo += 1
                continue
            sp = lo
            while sp < hi and not s[sp].isspace():
                sp += 1
            if s[lo:sp] in _LEADING_CLAUSE_KWS:
                lo = sp
                continue
            break

        body = s[lo:hi].strip()
        if body:
            uq = _strip_quoted_text(body)
            open_c, close_c = uq.count("("), uq.count(")")
            if open_c > close_c:
                enters += open_c - close_c
                scope_depth += open_c - close_c
            hi_b = len(body)
            while hi_b > 0:
                while hi_b > 0 and body[hi_b - 1].isspace():
                    hi_b -= 1
                if hi_b == 0:
                    break
                if close_c > open_c and body[hi_b - 1] == ")":
                    exits += 1
                    close_c -= 1
                    hi_b -= 1
                    continue
                if body[hi_b - 1] == "}" and (hi_b == 1 or body[hi_b - 2].isspace() or body[hi_b - 2] == ";"):
                    closed_braces += 1
                    hi_b -= 1
                    continue
                break
            body = body[:hi_b].strip()

        if body or enters or exits:
            out.append((body, enters, exits, sep, scope_depth, brace_depth))
        elif closed_braces > 0 and sep in ("|", "||") and out:
            pb, pen, pex, _psep, psd, pbd = out[-1]
            out[-1] = (pb, pen, pex, sep, psd, pbd)
        brace_depth = max(0, brace_depth - closed_braces)
        scope_depth = max(0, scope_depth - exits)
    return out


def _split_segments_with_scopes(cmd: str, *, folded: bool = False) -> list[tuple[str, int, int, str]]:
    """Split shell command into `(segment, enter_subshells, exit_subshells, sep_after)` preserving subshell scopes."""
    return [(s, en, ex, sep) for s, en, ex, sep, _, _ in _iter_shell_segments(cmd, folded=folded)]


def _split_segments(cmd: str) -> list[str]:
    return [seg for seg, _, _, _ in _split_segments_with_scopes(cmd) if seg]


_RUNNER_VALUE_FLAGS: dict[str, frozenset[str]] = {
    "npx": frozenset({"-p", "--package", "-c", "--call", "--cache", "--userconfig"}),
    "pnpx": frozenset({"-p", "--package", "-c", "--call"}),
    "bunx": frozenset({"-p", "--package"}),
    "uvx": frozenset({
        "--from", "--with", "--with-editable", "--with-requirements", "-p", "--python",
        "--index-url", "--extra-index-url", "--config-file", "--cache-dir",
    }),
    "dotenv": frozenset({"-e", "--env", "-f", "--file", "-v", "--var", "-c", "--cascade", "-p"}),
    "cross-env": frozenset(),
    "uv": frozenset({
        "-p", "--python", "--with", "--with-editable", "--with-requirements", "--from",
        "--directory", "--project", "--group", "--only-group", "--no-group", "--extra",
        "--package", "--env-file", "-C", "--config-file", "--cache-dir",
        "--index-url", "--extra-index-url",
    }),
    "poetry": frozenset({"-C", "--directory", "-P", "--project"}),
    "pipenv": frozenset({"--python"}),
    "rye": frozenset({"--pyproject"}),
    "pdm": frozenset({"-p", "--project", "-G", "--group"}),
    "hatch": frozenset({"-e", "--env", "--project", "--data-dir", "--cache-dir", "--config"}),
    "conda": frozenset({"-n", "--name", "-p", "--prefix", "--cwd"}),
    "pipx": frozenset({"--spec", "--python", "--index-url", "--pip-args"}),
    "bundle": frozenset({"--gemfile"}),
    "npm": frozenset({"-w", "--workspace", "--prefix", "-C", "--userconfig"}),
    "pnpm": frozenset({"--filter", "-F", "-C", "--dir", "--prefix", "--config"}),
    "yarn": frozenset({"--cwd", "--mode"}),
    "bun": frozenset({"--cwd", "-c", "--config", "--env-file"}),
}
_VERIFY_SCRIPT_NAMES = frozenset({
    "test", "tests", "check", "checks", "lint", "typecheck", "verify",
    "validate", "ci", "e2e", "audit", "vet", "build", "compile",
})
_VERIFY_COLON_PREFIXES = frozenset({"test", "tests", "lint", "typecheck", "types", "check", "e2e", "verify"})
_NON_VERIFY_COLON_SUFFIXES = frozenset({
    "clean", "fix", "autofix", "format", "fmt", "watch", "release", "deploy",
    "publish", "dev", "serve", "server", "start", "stop", "restart", "up", "down",
    "docs", "doc", "gen", "generate", "codegen", "install", "info", "help", "list",
})


def _normalize_tool_name(raw: str) -> str:
    """Normalize scoped/version-pinned tool tokens (`ruff@latest`, `black==24.1`, `@biomejs/biome@1.9.0`, `@playwright/test`, `vitest@2`)."""
    name = raw
    if name.startswith("@") and "/" in name:
        scope, pkg = name.split("/", 1)
        for sep in ("@", "==", ">=", "<=", "~=", "!="):
            if sep in pkg and not pkg.startswith(sep):
                pkg = pkg.split(sep, 1)[0]
        if scope == "@playwright" and pkg == "test":
            return "playwright"
        return pkg
    name = Path(name).name
    for sep in ("@", "==", ">=", "<=", "~=", "!="):
        if sep in name and not name.startswith(sep):
            name = name.split(sep, 1)[0]
    return name


def _expand_simple_braces(word: str, limit: int = 64) -> list[str]:
    """Expand non-nested shell brace lists (`src/{auth,other}/{a,x}.py`), bounded by `limit`."""
    if "{" not in word or "}" not in word or "${" in word:
        return [word]
    results = [word]
    for _ in range(4):
        changed = False
        next_res: list[str] = []
        for cur in results:
            pos = 0
            expanded_one = False
            while True:
                lb = cur.find("{", pos)
                if lb == -1:
                    break
                rb = cur.find("}", lb + 1)
                if rb == -1 or "{" in cur[lb + 1 : rb]:
                    return [word]
                inner = cur[lb + 1 : rb]
                if "," not in inner:
                    pos = rb + 1
                    continue
                parts = inner.split(",")
                if len(next_res) + len(parts) > limit:
                    return [word]
                pre, suf = cur[:lb], cur[rb + 1 :]
                next_res.extend(f"{pre}{p}{suf}" for p in parts)
                changed = True
                expanded_one = True
                break
            if not expanded_one:
                next_res.append(cur)
        results = next_res
        if not changed:
            break
    return results


def _normalize_git_pathspec(raw_p: str, git_cwd: Path | None, repo_root: Path | None) -> tuple[str, Path | None]:
    """Strip Git `:/` or `:(top)` root pathspec prefix and resolve relative to Git worktree root."""
    if raw_p.startswith(":/") or raw_p.startswith(":(top)"):
        stripped = (raw_p[2:] if raw_p.startswith(":/") else raw_p[6:]) or "."
        git_top = _find_git_worktree_root(git_cwd or repo_root)
        return stripped, (git_top or repo_root or git_cwd)
    return raw_p, git_cwd


def _unwrap_exec_runners(tokens: list[str]) -> list[str]:
    """Single-source transparent runner unwrapper supporting per-runner value flags, `uv tool run`, `bun x`, `dotenv run`, and colon-scoped `hatch`/`pdm` scripts."""
    u = list(tokens)
    sub_runners = {
        "run": frozenset({"uv", "poetry", "pipenv", "rye", "pdm", "hatch", "conda", "pipx"}),
        "exec": frozenset({"bundle", "npm", "pnpm", "yarn"}),
        "dlx": frozenset({"yarn", "pnpm"}),
    }
    sub_progs = frozenset({"uv", "poetry", "pipenv", "rye", "pdm", "hatch", "conda", "pipx", "bundle", "npm", "pnpm", "yarn", "bun"})
    for _ in range(4):
        if len(u) < 2:
            break
        p0 = Path(u[0]).name
        vflags = _RUNNER_VALUE_FLAGS.get(p0, frozenset())
        if p0 in ("npx", "pnpx", "bunx", "uvx", "dotenv", "cross-env"):
            idx = 1
            while idx < len(u) and (
                u[idx].startswith("-")
                or (p0 == "dotenv" and u[idx] in ("--", "run"))
                or (p0 == "cross-env" and "=" in u[idx])
            ):
                if u[idx] == "--":
                    idx += 1
                    break
                if p0 == "dotenv" and u[idx] == "run":
                    idx += 1
                    continue
                idx += 2 if u[idx] in vflags else 1
            if idx < len(u):
                u = u[idx:]
                continue
        if p0 in sub_progs:
            j = 1
            while j < len(u) and u[j].startswith("-"):
                if u[j] == "--":
                    j = len(u)
                    break
                j += 2 if u[j] in vflags else 1
            if j < len(u):
                sub_w = u[j]
                idx = -1
                is_run_sub = False
                if p0 == "uv" and sub_w == "tool" and j + 1 < len(u) and u[j + 1] == "run":
                    idx = j + 2
                elif p0 == "bun" and sub_w == "x":
                    idx = j + 1
                elif sub_w in sub_runners and p0 in sub_runners[sub_w]:
                    idx = j + 1
                    is_run_sub = (sub_w == "run")
                if idx >= 0:
                    while idx < len(u) and (u[idx].startswith("-") or (sub_w == "exec" and u[idx] == "--")):
                        if u[idx] == "--":
                            idx += 1
                            break
                        idx += 2 if u[idx] in vflags else 1
                    if idx < len(u):
                        # Preserve named project scripts like `hatch run dev:test`, `hatch run py312:test`, `pdm run e2e`, `pdm run test:unit`
                        if is_run_sub:
                            sc_parts = u[idx].lower().split(":")
                            if (
                                sc_parts[-1] in _VERIFY_SCRIPT_NAMES
                                or (len(sc_parts) > 1 and sc_parts[0] in _VERIFY_COLON_PREFIXES and sc_parts[-1] not in _NON_VERIFY_COLON_SUFFIXES)
                            ):
                                break
                        u = u[idx:]
                        continue
        break
    return u


def _unwrap_python_module_tool(tokens: list[str]) -> list[str]:
    """Unwrap `python[3[.x]] [flags] -m <mod> ...` to `[<mod>, ...]` for tool/formatter recognition."""
    if not tokens:
        return tokens
    p0 = Path(tokens[0]).name
    if not (p0.startswith("python") and (p0 == "python" or p0[6:7].isdigit())):
        return tokens
    i = 1
    while i < len(tokens) and tokens[i].startswith("-"):
        if tokens[i] == "-m" and i + 1 < len(tokens):
            return tokens[i + 1 :]
        i += 2 if tokens[i] in ("-W", "-X") else 1
    return tokens


def _strip_shell_wrappers(tokens: list[str]) -> list[str]:
    """Strip shell keywords, `VAR=val` prefixes, command wrappers (`_WRAPPER_SPEC`), and transparent runners."""
    toks = list(tokens)
    for _round in range(4):
        i = 0
        while i < len(toks):
            tok = toks[i]
            if tok in _SHELL_KEYWORDS:
                i += 1
                continue
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=(?!=)", tok):
                i += 1
                continue
            base = Path(tok).name
            if base == "env":
                i += 1
                while i < len(toks) and toks[i].startswith("-"):
                    opt = toks[i]
                    i += 1
                    if opt == "-S" and i < len(toks):
                        spliced = _shlex_tokens(toks[i])
                        toks = toks[: i - 1] + spliced + toks[i + 1 :]
                        i -= 1
                        break
                    if opt.startswith("-S") and len(opt) > 2:
                        spliced = _shlex_tokens(opt[2:])
                        toks = toks[: i - 1] + spliced + toks[i:]
                        i -= 1
                        break
                    if opt.startswith("--split-string="):
                        spliced = _shlex_tokens(opt.split("=", 1)[1])
                        toks = toks[: i - 1] + spliced + toks[i:]
                        i -= 1
                        break
                    if opt in ("-u", "-C", "--chdir") and i < len(toks):
                        i += 1
                continue
            if base == "command":
                # `command -v`/`-V` is a read-only PATH lookup, NOT a command wrapper
                j_c = i + 1
                is_lookup = False
                while j_c < len(toks) and toks[j_c].startswith("-"):
                    if toks[j_c] == "--":
                        break
                    if any(c in ("v", "V") for c in toks[j_c][1:]):
                        is_lookup = True
                        break
                    j_c += 1
                if is_lookup:
                    break
            spec = _WRAPPER_SPEC.get(base)
            if spec is not None:
                has_opts, val_flags, has_dur = spec
                i += 1
                if has_opts:
                    while i < len(toks) and toks[i].startswith("-"):
                        opt = toks[i]
                        if opt == "--":
                            i += 1
                            break
                        i += 1
                        if opt in val_flags and i < len(toks):
                            i += 1
                if has_dur and i < len(toks) and re.match(r"^\d+(?:\.\d+)?[smhd]?$", toks[i]):
                    i += 1
                continue
            break
        rem = toks[i:]
        unwrapped = _unwrap_exec_runners(rem)
        if unwrapped == rem:
            return rem
        toks = unwrapped
    return toks


def _non_flag_args(tokens: list[str]) -> list[str]:
    out: list[str] = []
    after_dd = False
    for tok in tokens:
        if not after_dd and tok == "--":
            after_dd = True
            continue
        if not after_dd and tok.startswith("-") and tok != "-":
            continue
        out.append(tok)
    return out


def _expand_shell_vars_rich(
    raw: str,
    shell_vars: dict[str, str],
) -> list[str]:
    """POSIX variable expander supporting `$V`, `${V}`, `${V:?msg}`, `${V:-def}`, `${V:+alt}`, `$(pwd)`, and `$(git rev-parse --show-toplevel)`."""
    if "$" not in raw and "`" not in raw:
        return [raw]
    if "PWD" in shell_vars and ("$(pwd" in raw or "`pwd`" in raw or "$( pwd" in raw):
        raw = re.sub(r"\$\(\s*pwd\s*\)|`\s*pwd\s*`", lambda _: shell_vars["PWD"], raw)
        if "$" not in raw and "`" not in raw:
            return [raw]
    if "GIT_TOPLEVEL" in shell_vars and "git rev-parse" in raw and "--show-toplevel" in raw:
        raw = re.sub(
            r"\$\(\s*git\s+rev-parse\s+--show-toplevel\s*\)|`\s*git\s+rev-parse\s+--show-toplevel\s*`",
            lambda _: shell_vars["GIT_TOPLEVEL"],
            raw,
        )
        if "$" not in raw and "`" not in raw:
            return [raw]

    def _lookup(vname: str) -> str | None:
        if vname in shell_vars:
            return shell_vars[vname]
        if vname == "TMPDIR":
            return os.environ.get("TMPDIR", "/tmp")
        if vname == "HOME":
            return str(Path.home())
        return None

    def _sub(m: re.Match[str]) -> str:
        if m.group(1) is not None:
            vname, op, arg = m.group(1), m.group(2) or "", m.group(3) or ""
            val = _lookup(vname)
            if op in ("-", ":-"):
                return val if (val if op == ":-" else val is not None) else arg
            if op in ("?", ":?"):
                return val if val else m.group(0)
            if op in ("+", ":+"):
                return arg if (val if op == ":+" else val is not None) else ""
            return val if val is not None else m.group(0)
        val2 = _lookup(m.group(4) or "")
        return val2 if val2 is not None else m.group(0)

    expanded = re.sub(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:?[-?+])([^}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*)",
        _sub,
        raw,
    )
    return [expanded]


def _subst_known_dir_cmdsubsts(seg_str: str, shell_vars: dict[str, str]) -> str:
    """Expand `$(pwd)` / `$(git rev-parse --show-toplevel)` outside single quotes BEFORE tokenization so unquoted paths like `cd $(git rev-parse --show-toplevel)/src` stay intact."""
    has_pwd = "PWD" in shell_vars and ("$(pwd" in seg_str or "`pwd`" in seg_str or "$( pwd" in seg_str)
    has_top = "GIT_TOPLEVEL" in shell_vars and "git rev-parse" in seg_str and "--show-toplevel" in seg_str
    if not has_pwd and not has_top:
        return seg_str
    out: list[str] = []
    in_sq, in_dq, i, n = False, False, 0, len(seg_str)
    while i < n:
        ch = seg_str[i]
        if in_sq:
            out.append(ch)
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(ch)
            out.append(seg_str[i + 1])
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_dq = not in_dq
            out.append(ch)
            i += 1
            continue
        if (ch == "$" and i + 1 < n and seg_str[i + 1] == "(") or ch == "`":
            j = _skip_cmd_subst(seg_str, i) if ch == "$" else _skip_backtick_subst(seg_str, i)
            inner = seg_str[i + 2 : j - 1].strip() if ch == "$" else seg_str[i + 1 : j - 1].strip()
            repl: str | None = None
            if has_pwd and inner == "pwd":
                repl = shell_vars["PWD"]
            elif has_top and re.fullmatch(r"git\s+rev-parse\s+--show-toplevel", inner):
                repl = shell_vars["GIT_TOPLEVEL"]
            if repl is not None:
                out.append(repl if in_dq else shlex.quote(repl))
                i = j
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _consume_var_assignments(
    raw_toks: list[str],
    shell_vars: dict[str, str],
    raw_seg: str = "",
) -> bool:
    """Record pure literal `VAR=val` / `export VAR=val` assignments (dynamic `$(...)` clears the variable)."""
    if raw_seg and "=" not in raw_seg:
        return False
    words = _split_raw_shell_words(raw_seg) if raw_seg else list(raw_toks)
    if not words:
        return False
    if words[0] in ("export", "local", "declare", "typeset", "readonly"):
        words = [w for w in words[1:] if not w.startswith("-")]
    if not words or not all(re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w) for w in words):
        return False
    for rw in words:
        k, _, raw_v = rw.partition("=")
        if raw_seg and len(raw_v) >= 2 and raw_v[0] == "'" and raw_v[-1] == "'" and "'" not in raw_v[1:-1]:
            shell_vars[k] = raw_v[1:-1]
            continue
        unq_v = (
            raw_v[1:-1]
            if (raw_seg and len(raw_v) >= 2 and raw_v[0] == '"' and raw_v[-1] == '"' and _skip_dquote_end(raw_v, 0) == len(raw_v) - 1)
            else raw_v
        )
        if "$(" in unq_v or "`" in unq_v:
            exp_known = _expand_shell_vars_rich(unq_v, shell_vars)[0]
            if "$(" not in exp_known and "`" not in exp_known:
                shell_vars[k] = _expand_tilde(exp_known)
            else:
                shell_vars.pop(k, None)
            continue
        toks_v = _shlex_tokens(raw_v) if (raw_seg and ("'" in raw_v or '"' in raw_v or "\\" in raw_v)) else [raw_v]
        val_s = toks_v[0] if toks_v else ""
        exp_vals = _expand_shell_vars_rich(val_s, shell_vars)
        shell_vars[k] = _expand_tilde(exp_vals[0]) if exp_vals else val_s
    return True


_HERESTRING_RE = re.compile(r"""<<<\s*(?:"((?:[^"\\]|\\.)*)"|'([^']*)'|([^\s|&;<>'"]+))""")


def _extract_herestring_texts(seg: str, shell_vars: dict[str, str]) -> tuple[str, list[str]]:
    if "<<<" not in seg:
        return seg, []
    unq = _strip_quoted_text(seg)
    matches: list[tuple[re.Match[str], str, bool]] = []
    for m in _HERESTRING_RE.finditer(seg):
        if m.start() < len(unq) and unq[m.start()] == " ":
            continue
        if m.group(1) is not None:
            matches.append((m, m.group(1).replace('\\"', '"').replace("\\n", "\n"), True))
        elif m.group(2) is not None:
            matches.append((m, m.group(2), False))
        elif m.group(3) is not None:
            matches.append((m, m.group(3), True))
    if not matches:
        return seg, []
    cleaned = seg
    texts: list[str] = []
    for m, raw_s, expand_v in reversed(matches):
        cleaned = cleaned[: m.start()] + " " + cleaned[m.end() :]
        texts.append(_expand_shell_vars_rich(raw_s, shell_vars)[0] if expand_v else raw_s)
    texts.reverse()
    return cleaned, texts


def _strip_single_quoted(seg: str) -> str:
    if "'" not in seg and "\\" not in seg:
        return seg
    out: list[str] = []
    in_sq, in_dq, i, n = False, False, 0, len(seg)
    while i < n:
        ch = seg[i]
        if in_sq:
            out.append(" ")
            if ch == "'":
                in_sq = False
        elif in_dq:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(seg[i + 1])
                i += 1
            elif ch == '"':
                in_dq = False
        elif ch == "'":
            in_sq = True
            out.append(" ")
        elif ch == '"':
            in_dq = True
            out.append(ch)
        elif ch == "\\" and i + 1 < n:
            out.append("  ")
            i += 1
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _expand_seg_tokens(
    seg_no_redir: str,
    raw_toks: list[str],
    shell_vars: dict[str, str],
) -> list[str]:
    """Expand known literal `$VAR` values across tokens while preserving single-quoted literals."""
    unq = _strip_quoted_text(seg_no_redir)
    expandable_text = _strip_single_quoted(seg_no_redir)
    expandable_vars = set(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", expandable_text))
    unquoted_vars = set(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", unq))
    eff_vars = {k: v for k, v in shell_vars.items() if k in expandable_vars}
    if "PWD" in shell_vars and ("$(pwd" in expandable_text or "`pwd`" in expandable_text or "$( pwd" in expandable_text):
        eff_vars["PWD"] = shell_vars["PWD"]
    if "GIT_TOPLEVEL" in shell_vars and "git rev-parse" in expandable_text and "--show-toplevel" in expandable_text:
        eff_vars["GIT_TOPLEVEL"] = shell_vars["GIT_TOPLEVEL"]
    out: list[str] = []
    if not eff_vars:
        return [_expand_tilde(tok) if tok.startswith("~") else tok for tok in raw_toks]
    for tok in raw_toks:
        if "$" in tok:
            m_exact = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", tok)
            if m_exact and m_exact.group(1) in unquoted_vars and m_exact.group(1) in eff_vars:
                val = eff_vars[m_exact.group(1)]
                if any(ch.isspace() for ch in val):
                    out.extend(_expand_tilde(p) for p in _shlex_tokens(val))
                    continue
            out.append(_expand_tilde(_expand_shell_vars_rich(tok, eff_vars)[0]))
        else:
            out.append(_expand_tilde(tok) if tok.startswith("~") else tok)
    return out


def _render_simple_printf(args: list[str]) -> str | None:
    """Render POSIX `printf` with cyclic format reuse over operands (returns None on unsupported formats)."""
    if not args:
        return ""
    fmt = args[0].replace("\\n", "\n").replace("\\t", "\t")
    if len(args) == 1:
        return fmt
    if "%" not in fmt:
        return " ".join(args)
    specs = [sp for sp in re.findall(r"%(?:%|[-+#0 ]*\d*(?:\.\d+)?([diuoxXfFeEgGcsp]))", fmt) if sp]
    if not specs:
        return fmt.replace("%%", "%")
    vals, parts, idx = args[1:], [], 0
    while idx < len(vals):
        chunk: list[object] = []
        for sp in specs:
            raw_v = vals[idx] if idx < len(vals) else ("0" if sp in "diuoxXfFeEgG" else "")
            idx += 1
            try:
                chunk.append(int(raw_v, 0) if sp in "diuoxX" else (float(raw_v) if sp in "fFeEgG" else raw_v))
            except ValueError:
                return None
        try:
            parts.append(fmt % tuple(chunk))
        except (TypeError, ValueError):
            return None
    return "".join(parts)


# ---- `find`, container `exec|run`, nested shells & git subcommand helpers ------------------

def _find_roots_before_predicates(rest: list[str]) -> list[str]:
    roots: list[str] = []
    for t in rest:
        if t.startswith("-") or t in ("!", "(", ")"):
            break
        roots.append(t)
    return roots or ["."]


def _find_extract_exec_clauses(rest: list[str]) -> list[list[str]]:
    clauses: list[list[str]] = []
    i = 0
    while i < len(rest):
        if rest[i] in ("-exec", "-execdir", "-ok", "-okdir"):
            end = i + 1
            while end < len(rest) and rest[end] not in (";", "+"):
                end += 1
            inner = rest[i + 1 : end]
            if inner:
                clauses.append(inner)
            i = end + 1
        else:
            i += 1
    return clauses


def _find_exec_is_pure_rm_placeholder(clause: list[str]) -> bool:
    """True only when a `find -exec` clause is strictly `rm [flags] {}` with no extra targets or shell wrapper."""
    toks = _strip_shell_wrappers(clause)
    if not toks or Path(toks[0]).name != "rm":
        return False
    pos = _non_flag_args(toks[1:])
    return bool(pos) and all(p == "{}" for p in pos)


def _find_secret_names(rest: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(rest):
        if rest[i] in ("-name", "-iname", "-path", "-ipath", "-wholename") and i + 1 < len(rest):
            cand = rest[i + 1].strip()
            base = Path(cand.replace("\\", "/")).name
            stripped = base.strip("*?")
            if _is_secret_path(cand) or (stripped and _is_secret_path(stripped)):
                out.append(cand)
            i += 2
            continue
        i += 1
    return out


def _find_targets_only_ephemeral(rest: list[str]) -> bool:
    """True when `find` constrains every matched entry to ephemeral names AND only runs `-delete` or pure `-exec rm {}`."""
    if any(t in ("-o", "-or", ",", "-not", "!") for t in rest):
        return False
    if any(t.startswith(("-fprint", "-fls")) for t in rest):
        return False
    for clause in _find_extract_exec_clauses(rest):
        if not _find_exec_is_pure_rm_placeholder(clause):
            return False
    for r in _find_roots_before_predicates(rest):
        low_r = r.lower().replace("\\", "/")
        if any(s in f"/{low_r}/" for s in ("/specs/", "/openspec/", "/changes/", "/.harness/")):
            return False
    names: list[str] = []
    i = 0
    while i < len(rest):
        if rest[i] in ("-name", "-iname") and i + 1 < len(rest):
            names.append(rest[i + 1])
            i += 2
            continue
        i += 1
    if not names:
        return False
    for nm in names:
        low = nm.strip().lower()
        if low in EPHEMERAL_CLEANUP_DIRS or low in (".ds_store", "thumbs.db", ".coverage", ".coverage.*"):
            continue
        if low.endswith(EPHEMERAL_GLOB_SUFFIXES + (".egg-info",)):
            continue
        if EPHEMERAL_ARTIFACT_BASENAME_RE.match(low):
            continue
        return False
    return True


def _extract_docker_exec_inner(tokens: list[str]) -> str | None:
    if not tokens:
        return None
    prog = Path(tokens[0]).name
    if prog not in ("docker", "docker-compose", "podman", "podman-compose"):
        return None
    rest = tokens[1:]
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        f = rest[i]
        i += 2 if f in _DOCKER_GLOBAL_VALUE_FLAGS else 1
    if i < len(rest) and rest[i] == "compose":
        i += 1
        while i < len(rest) and rest[i].startswith("-"):
            f = rest[i]
            i += 2 if f in ("-f", "--file", "-p", "--project-name", "--env-file", "--profile", "--project-directory") else 1
    if i >= len(rest) or rest[i] not in ("exec", "run"):
        return None
    i += 1
    while i < len(rest) and rest[i].startswith("-"):
        f = rest[i]
        i += 2 if f in _DOCKER_EXEC_VALUE_FLAGS else 1
    i += 1  # skip container/service/image name
    if i >= len(rest):
        return None
    return " ".join(shlex.quote(x) for x in rest[i:])


def _extract_nested_shell_scripts(
    tokens: list[str],
    *,
    folded_map: dict[str, str] | None = None,
) -> list[str]:
    if not tokens:
        return []
    prog = Path(tokens[0]).name
    rest = tokens[1:]
    scripts: list[str] = []
    if prog in SHELL_PROGS:
        for idx, t in enumerate(rest):
            if t.startswith("-") and not t.startswith("--") and "c" in t[1:] and idx + 1 < len(rest):
                body = _unfold_literals(rest[idx + 1], folded_map)
                if idx + 3 < len(rest) and "$" in body:
                    c_args = rest[idx + 3 :]
                    body = re.sub(
                        r"\$\{([1-9])\}|\$([1-9])",
                        lambda m: c_args[int(m.group(1) or m.group(2)) - 1] if int(m.group(1) or m.group(2)) <= len(c_args) else m.group(0),
                        body,
                    )
                scripts.append(body)
                break
    elif prog == "eval" and rest:
        scripts.append(_unfold_literals(" ".join(rest), folded_map))
    elif prog in ("docker", "docker-compose", "podman", "podman-compose"):
        inner_dk = _extract_docker_exec_inner(tokens)
        if inner_dk:
            scripts.append(inner_dk)
    elif prog == "find":
        ephem_ok = _find_targets_only_ephemeral(rest)
        f_roots = _find_roots_before_predicates(rest)
        f_names = [rest[ni + 1] for ni in range(len(rest) - 1) if rest[ni] in ("-name", "-iname")]
        if f_names and f_roots:
            subst_vals = [posixpath.join(r.rstrip("/"), "**", fn) if not fn.startswith("/") else fn for r in f_roots for fn in f_names]
        else:
            subst_vals = f_names if f_names else f_roots
        for inner in _find_extract_exec_clauses(rest):
            if ephem_ok and _find_exec_is_pure_rm_placeholder(inner):
                continue
            if any("{}" in tok for tok in inner) and subst_vals:
                for sv in subst_vals:
                    scripts.append(" ".join(shlex.quote(tok.replace("{}", sv)) for tok in inner))
            else:
                scripts.append(" ".join(shlex.quote(x) for x in inner))
    return scripts


def _git_subcommand_with_cwd(tokens: list[str], cwd: Path | None = None) -> tuple[str, list[str], Path | None] | None:
    if not tokens or Path(tokens[0]).name != "git":
        return None
    cur_cwd = cwd
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        if tok == "-C" and i + 1 < len(tokens):
            d = os.path.expanduser(tokens[i + 1])
            p = Path(d)
            cur_cwd = p if p.is_absolute() else ((cur_cwd / p) if cur_cwd is not None else p)
            i += 2
            continue
        if tok.startswith("-C") and len(tok) > 2:
            d = os.path.expanduser(tok[2:])
            p = Path(d)
            cur_cwd = p if p.is_absolute() else ((cur_cwd / p) if cur_cwd is not None else p)
            i += 1
            continue
        if tok in ("-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix"):
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok, tokens[i + 1 :], cur_cwd
    return None


def _git_subcommand(tokens: list[str]) -> tuple[str, list[str]] | None:
    res = _git_subcommand_with_cwd(tokens)
    return (res[0], res[1]) if res else None


def _extract_git_head_revert_paths_from_tokens(
    tokens: list[str], cur_cwd: Path | None
) -> tuple[list[str], Path | None]:
    sub = _git_subcommand_with_cwd(tokens, cur_cwd)
    if not sub:
        return [], cur_cwd
    sub_name, sub_args, g_cwd = sub
    if sub_name == "checkout" and "--" in sub_args:
        dd = sub_args.index("--")
        before_dd = [t for t in sub_args[:dd] if not t.startswith("-")]
        if not before_dd or before_dd == ["HEAD"]:
            return list(sub_args[dd + 1 :]), g_cwd
    elif sub_name == "restore":
        has_staged = False
        has_worktree = False
        has_non_head_src = False
        pos_rs: list[str] = []
        idx, after_dd = 0, False
        while idx < len(sub_args):
            tok = sub_args[idx]
            if not after_dd and tok == "--":
                after_dd = True
                idx += 1
                continue
            if not after_dd and tok in ("-s", "--source") and idx + 1 < len(sub_args):
                if sub_args[idx + 1] != "HEAD":
                    has_non_head_src = True
                idx += 2
                continue
            if not after_dd and tok.startswith("--source="):
                if tok.split("=", 1)[1] != "HEAD":
                    has_non_head_src = True
                idx += 1
                continue
            if not after_dd and tok.startswith("-") and not tok.startswith("--"):
                s_pos = tok.find("s", 1)
                if s_pos != -1:
                    pf = tok[1:s_pos]
                    if "S" in pf:
                        has_staged = True
                    if "W" in pf:
                        has_worktree = True
                    src_v = tok[s_pos + 1 :]
                    if src_v:
                        if src_v != "HEAD":
                            has_non_head_src = True
                        idx += 1
                    elif idx + 1 < len(sub_args):
                        if sub_args[idx + 1] != "HEAD":
                            has_non_head_src = True
                        idx += 2
                    else:
                        idx += 1
                    continue
                if "S" in tok[1:]:
                    has_staged = True
                if "W" in tok[1:]:
                    has_worktree = True
                idx += 1
                continue
            if not after_dd and tok.startswith("--"):
                if tok == "--staged":
                    has_staged = True
                elif tok == "--worktree":
                    has_worktree = True
                idx += 1
                continue
            pos_rs.append(tok)
            idx += 1
        if not (has_staged and not has_worktree) and not has_non_head_src:
            return pos_rs, g_cwd
    return [], g_cwd


def _effective_capture_prog(tokens: list[str]) -> str:
    if not tokens:
        return ""
    toks = list(tokens)
    while len(toks) >= 2:
        p0 = Path(toks[0]).name
        if p0 in ("uv", "poetry", "pipenv", "pdm", "hatch", "rye") and toks[1] == "run":
            toks = toks[2:]
            continue
        if p0 in ("bundle", "pnpm", "yarn") and toks[1] == "exec":
            toks = toks[2:]
            continue
        if p0 == "npx":
            toks = toks[1:]
            continue
        break
    if not toks:
        return ""
    toks = _unwrap_exec_runners(toks)
    if not toks:
        return ""
    prog = _normalize_tool_name(toks[0])
    if re.match(r"^python(?:\d+(?:\.\d+)*)?$", prog):
        idx = 1
        while idx < len(toks):
            t = toks[idx]
            if t == "-m" and idx + 1 < len(toks):
                return toks[idx + 1].split(".", 1)[0]
            if t in ("-W", "-X"):
                idx += 2
                continue
            if t.startswith("-"):
                idx += 1
                continue
            break
    return prog


def _is_output_capture_redirect(seg: str, tokens: list[str], target: str) -> bool:
    low = target.lower()
    if low.endswith(CAPTURE_SUFFIXES) and not CONTENT_WRITERS_RE.match(seg):
        return True
    if low.endswith(".txt") and not CONTENT_WRITERS_RE.match(seg):
        base = Path(low).name
        if base in CONFIG_TXT_BASENAMES or base.startswith(("requirements", "constraints")):
            return False
        norm_t = _norm_repo_rel(low)
        if any(s in f"/{norm_t}" for s in ("/specs/", "/openspec/", "/changes/", "/.harness/")):
            return False
        if _effective_capture_prog(tokens) in CAPTURE_ONLY_PROGS:
            return True
    return False


def _targets_from_patch_file(path_str: str, cwd: Path | None) -> list[str]:
    p = Path(path_str)
    if not p.is_absolute() and cwd is not None:
        p = cwd / p
    try:
        if not p.is_file() or p.stat().st_size > 2_000_000:
            return []
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return _extract_heredoc_patch_targets(text)


def _extract_heredoc_patch_targets(text: str) -> list[str]:
    targets: list[str] = []
    last_m = ""
    for ln in text.splitlines():
        if ln.startswith("--- "):
            raw_m = ln[4:].strip().split("\t", 1)[0].strip()
            if raw_m.startswith(("a/", "b/")):
                raw_m = raw_m[2:]
            last_m = raw_m if raw_m != "/dev/null" else ""
        elif ln.startswith("+++ "):
            raw_p = ln[4:].strip().split("\t", 1)[0].strip()
            if raw_p == "/dev/null":
                if last_m:
                    targets.append(last_m)
            else:
                rp_h = raw_p[2:] if raw_p.startswith(("a/", "b/")) else raw_p
                if rp_h:
                    targets.append(rp_h)
            last_m = ""
    return targets


def _has_glob_meta(s: str) -> bool:
    return any(ch in s for ch in ("*", "?", "["))


def _expand_shell_glob(pat: str, eff_cwd: Path | None, limit: int = 200) -> list[str] | None:
    p_exp = _expand_tilde(pat)
    if "[:" in p_exp and re.search(r"\[:[a-z]+:\]", p_exp):
        return None
    full_pat = p_exp if os.path.isabs(p_exp) else (os.path.join(str(eff_cwd), p_exp) if eff_cwd is not None else p_exp)
    try:
        matches = sorted(glob.glob(full_pat, recursive=True))
    except OSError:
        return None
    return None if len(matches) > limit else matches


def _walk_dir_files(dir_path: Path, limit: int = 200) -> list[Path] | None:
    files: list[Path] = []
    try:
        for root_s, dirs, fnames in os.walk(dir_path):
            dirs[:] = sorted(d for d in dirs if d != ".git" and d not in EPHEMERAL_CLEANUP_DIRS)
            for fn in sorted(fnames):
                files.append(Path(root_s) / fn)
                if len(files) > limit:
                    return None
    except OSError:
        return None
    return files


def _extract_cmd_substitutions(seg: str) -> list[str]:
    if "$(" not in seg and "`" not in seg:
        return []
    out: list[str] = []
    i, n = 0, len(seg)
    in_sq, in_dq = False, False
    while i < n:
        ch = seg[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if not in_dq and ch == "$" and i + 1 < n and seg[i + 1] == "'":
            i = _skip_ansi_squote(seg, i)
            continue
        if ch == "'" and not in_dq:
            in_sq = True
            i += 1
            continue
        if ch == '"':
            in_dq = not in_dq
            i += 1
            continue
        if ch == "$" and i + 1 < n and seg[i + 1] == "(" and not (i + 2 < n and seg[i + 2] == "("):
            j = _skip_cmd_subst(seg, i)
            if j <= n and j > i + 2 and seg[j - 1] == ")":
                inner = seg[i + 2 : j - 1].strip()
                if inner and not inner.startswith("mktemp"):
                    out.append(inner)
                i = j
                continue
        if ch == "`":
            j = _skip_backtick_subst(seg, i)
            if j <= n and j > i + 1 and seg[j - 1] == "`":
                raw_inner = seg[i + 1 : j - 1]
                inner = re.sub(r'\\([$`\\"])' if in_dq else r'\\([$`\\])', r"\1", raw_inner).strip()
                if inner and not inner.startswith("mktemp"):
                    out.append(inner)
                i = j
                continue
        i += 1
    return list(dict.fromkeys(out))


# ---- Minimal Python stdlib AST literal Rule 1 tripwire (no symbolic VM) --------------------

def _py_const_str(node: ast.AST | None) -> str | None:
    """Extract only compile-time literal path/command strings (no variable/branch/loop simulation)."""
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp):
        lv, rv = _py_const_str(node.left), _py_const_str(node.right)
        if lv is not None and rv is not None:
            if isinstance(node.op, ast.Add):
                return lv + rv
            if isinstance(node.op, ast.Div):
                return posixpath.join(lv.replace("\\", "/"), rv.replace("\\", "/"))
    if isinstance(node, ast.Call):
        fn = node.func
        fname = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
        if fname in ("Path", "PurePath", "PurePosixPath", "PosixPath", "str") or (fname == "join" and isinstance(fn, ast.Attribute)):
            vals = [_py_const_str(a) for a in node.args]
            if vals and all(v is not None for v in vals):
                acc = ""
                for v in vals:
                    assert v is not None
                    acc = posixpath.join(acc, v.replace("\\", "/")) if acc else v.replace("\\", "/")
                return acc
        if fname == "expanduser":
            base = _py_const_str(node.args[0]) if node.args else (_py_const_str(fn.value) if isinstance(fn, ast.Attribute) else None)
            return _expand_tilde(base) if base is not None else None
        if fname == "home" and isinstance(fn, ast.Attribute):
            return str(Path.home())
    return None


def _not_scratch_target(target: str, cwd: Path | None = None, repo_root: Path | None = None) -> bool:
    if not target:
        return False
    expanded = _expand_tilde(target)
    if not expanded.startswith("$"):
        p = Path(expanded)
        if not p.is_absolute() and cwd is not None:
            p = cwd / p
        rp = _safe_resolve(p)
        if repo_root is not None and rp is not None:
            rr = _safe_resolve(repo_root)
            if rr is not None:
                try:
                    rp.relative_to(rr)
                    return True
                except ValueError:
                    pass
        if rp is not None and _find_managed_root_for_path(rp) is not None:
            return True
        if rp is not None:
            rp_gdir = _read_git_common_dir_fast(rp)
            if rp_gdir is not None:
                for base_p in (repo_root, cwd):
                    if base_p is not None and _read_git_common_dir_fast(base_p) == rp_gdir:
                        return True
    return not SCRATCH_TARGET_RE.match(expanded)


def inspect_python_rule1(code: str) -> tuple[list[str], list[str], list[str]]:
    """Pure stdlib `ast.parse` literal Rule 1 tripwire returning `(secret_targets, delete_targets, shell_cmds)`."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return [], [], []
    mod_aliases: dict[str, str] = {}
    imp_ops: dict[str, str] = {}
    secrets: list[str] = []
    dels: list[str] = []
    cmds: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for al in node.names:
                mod_aliases[al.asname or al.name.split(".", 1)[0]] = al.name.split(".", 1)[0]
        elif isinstance(node, ast.ImportFrom) and node.module in ("os", "shutil", "io", "codecs", "subprocess"):
            for al in node.names:
                imp_ops[al.asname or al.name] = f"{node.module}.{al.name}"
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        attr = fn.attr if isinstance(fn, ast.Attribute) else ""
        name = fn.id if isinstance(fn, ast.Name) else ""
        raw_mod = fn.value.id if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) else ""
        mod = mod_aliases.get(raw_mod, raw_mod)
        if name in imp_ops:
            mod, attr = imp_ops[name].split(".", 1)
        if name == "open" or (mod in ("io", "codecs") and attr == "open"):
            mode_s = _py_const_str(node.args[1]) if len(node.args) >= 2 else "r"
            f_arg: ast.AST | None = node.args[0] if node.args else None
            for kw in node.keywords:
                if kw.arg == "mode":
                    mode_s = _py_const_str(kw.value)
                elif kw.arg in ("file", "filename"):
                    f_arg = kw.value
            if mode_s and any(c in mode_s for c in ("w", "a", "x", "+")):
                p_s = _py_const_str(f_arg)
                if p_s and _is_secret_path(p_s):
                    secrets.append(p_s)
        elif mod == "os" and attr == "open":
            if not (len(node.args) >= 2 and isinstance(node.args[1], ast.Attribute) and node.args[1].attr == "O_RDONLY"):
                p_s = _py_const_str(node.args[0] if node.args else None)
                if p_s and _is_secret_path(p_s):
                    secrets.append(p_s)
        elif attr == "open" and isinstance(fn, ast.Attribute):
            mode_s = _py_const_str(node.args[0]) if node.args else "r"
            for kw in node.keywords:
                if kw.arg == "mode":
                    mode_s = _py_const_str(kw.value)
            if mode_s and any(c in mode_s for c in ("w", "a", "x", "+")):
                p_s = _py_const_str(fn.value)
                if p_s and _is_secret_path(p_s):
                    secrets.append(p_s)
        elif attr in ("write_text", "write_bytes", "unlink", "touch", "rmdir") and isinstance(fn, ast.Attribute) and mod not in ("os", "shutil"):
            p_s = _py_const_str(fn.value)
            if p_s:
                if attr in ("unlink", "rmdir"):
                    dels.append(p_s)
                if _is_secret_path(p_s):
                    secrets.append(p_s)
        elif attr in ("remove", "unlink", "rmdir", "rmtree") and mod in ("os", "shutil", ""):
            p_s = _py_const_str(node.args[0] if node.args else None)
            if p_s:
                dels.append(p_s)
                if _is_secret_path(p_s):
                    secrets.append(p_s)
        elif attr in ("rename", "replace", "move", "copy", "copy2", "copyfile", "copytree", "symlink", "symlink_to"):
            cands = [_py_const_str(a) for a in node.args[:2]]
            if isinstance(fn, ast.Attribute) and mod not in ("os", "shutil"):
                cands.append(_py_const_str(fn.value))
            for p_s in cands:
                if p_s and _is_secret_path(p_s):
                    secrets.append(p_s)
        elif (mod == "os" and attr in ("system", "popen")) or (mod == "subprocess" and attr in ("run", "Popen", "call", "check_call", "check_output")):
            c_arg: ast.AST | None = node.args[0] if node.args else None
            for kw in node.keywords:
                if kw.arg in ("args", "cmd") and c_arg is None:
                    c_arg = kw.value
            c_val = _py_const_str(c_arg)
            if not c_val and isinstance(c_arg, (ast.List, ast.Tuple)):
                parts = [_py_const_str(el) for el in c_arg.elts]
                if parts and all(isinstance(x, str) for x in parts):
                    c_val = " ".join(shlex.quote(x) for x in parts if x is not None)
            if c_val:
                cmds.append(c_val)
    return secrets, dels, cmds


# ---- Unified Shell Write-Effect IR (single source of truth for Guard & Stop) ---------------

def _resolve_with_cwd(raw: str, base_cwd: Path | None) -> Path:
    p = Path(_expand_tilde(raw))
    return p if (p.is_absolute() or base_cwd is None) else (base_cwd / p)


def _word_suppresses_bracket_glob(raw_word: str) -> bool:
    """True when POSIX quoting/escaping in `raw_word` suppresses bracket pathname expansion (rejects unquoted `[` / `]` / `$`)."""
    if not raw_word:
        return False
    quote: str | None = None
    had_quoting = False
    i, n = 0, len(raw_word)
    while i < n:
        ch = raw_word[i]
        if quote:
            if quote == "$'" and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if quote == '"' and ch == "\\" and i + 1 < n:
                i += 2
                continue
            if (quote == "$'" and ch == "'") or ch == quote:
                quote = None
            i += 1
            continue
        if ch == "$" and i + 1 < n and raw_word[i + 1] == "'":
            quote = "$'"
            had_quoting = True
            i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            had_quoting = True
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            had_quoting = True
            i += 2
            continue
        if ch in ("[", "]", "$", "`"):
            return False
        i += 1
    return had_quoting


def _split_raw_shell_words(seg: str) -> list[str]:
    """Split a shell segment into raw words preserving quotes and escapes."""
    words: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    i, n = 0, len(seg)
    while i < n:
        ch = seg[i]
        if quote:
            if quote == '"' and ch == "$" and i + 1 < n and seg[i + 1] == "(":
                j = _skip_cmd_subst(seg, i)
                cur.append(seg[i:j])
                i = j
                continue
            if quote == '"' and ch == "`":
                j = _skip_backtick_subst(seg, i)
                cur.append(seg[i:j])
                i = j
                continue
            cur.append(ch)
            if ch == "\\" and quote in ('"', "$'") and i + 1 < n:
                cur.append(seg[i + 1])
                i += 2
                continue
            if (quote == "$'" and ch == "'") or ch == quote:
                quote = None
            i += 1
            continue
        if ch.isspace():
            if cur:
                words.append("".join(cur))
                cur = []
            i += 1
            continue
        if ch == "$" and i + 1 < n and seg[i + 1] == "'":
            quote = "$'"
            cur.append("$'")
            i += 2
            continue
        if ch == "$" and i + 1 < n and seg[i + 1] == "(":
            j = _skip_cmd_subst(seg, i)
            cur.append(seg[i:j])
            i = j
            continue
        if ch == "`":
            j = _skip_backtick_subst(seg, i)
            cur.append(seg[i:j])
            i = j
            continue
        if ch in ("'", '"'):
            quote = ch
            cur.append(ch)
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            cur.append(ch)
            cur.append(seg[i + 1])
            i += 2
            continue
        cur.append(ch)
        i += 1
    if cur:
        words.append("".join(cur))
    return words


def _extract_quoted_bracket_vals(
    seg: str,
    shell_vars: dict[str, str] | None = None,
    folded_map: dict[str, str] | None = None,
) -> set[str]:
    """Return expanded token values whose brackets are suppressed by quoting/escaping across every occurrence in `seg`."""
    if not seg or ("'" not in seg and '"' not in seg and "\\" not in seg):
        return set()
    sv = shell_vars or {}
    if "[" not in seg and not any("[" in v for v in sv.values()):
        return set()
    quoted_vals: set[str] = set()
    unquoted_vals: set[str] = set()
    for rw in _split_raw_shell_words(seg):
        if len(rw) > 4096:
            continue
        rw_eff = _unfold_small_literals(rw, folded_map, max_len=4096) if folded_map else rw
        toks = _shlex_tokens(rw_eff)
        if not toks:
            continue
        val = toks[0]
        expanded = _expand_shell_vars_rich(val, sv) if sv else [val]
        cands = {val, _expand_tilde(val)}
        for ev in expanded:
            cands.add(ev)
            cands.add(_expand_tilde(ev))
        if not any("[" in c for c in cands):
            continue
        if _word_suppresses_bracket_glob(rw_eff):
            quoted_vals.update(cands)
        else:
            unquoted_vals.update(cands)
    return quoted_vals - unquoted_vals


def _is_literal_bracket_route(raw_token: str, quoted: bool = False) -> bool:
    if not raw_token or "*" in raw_token or "?" in raw_token or "[" not in raw_token:
        return False
    return bool(quoted)


def _is_standard_archive_mv(
    prog_name: str, expanded_srcs: list[str], dest_abs: Path, base_cwd: Path | None, repo_root: Path | None
) -> bool:
    """True when `mv`/`git mv` moves an intact `changes/<slug>` dir into `changes/archive/` (resolving managed root from src)."""
    if prog_name != "mv" or len(expanded_srcs) != 1:
        return False
    src_abs = _resolve_with_cwd(expanded_srcs[0], base_cwd)
    eff_root = _find_managed_root_for_path(src_abs) or repo_root
    if eff_root is None or not _safe_is_dir(src_abs):
        return False
    rr = _safe_resolve(eff_root)
    rs = _safe_resolve(src_abs)
    rd = _safe_resolve(dest_abs) or dest_abs
    if rr is None or rs is None:
        return False
    try:
        s_rel = _norm_repo_rel(rs.relative_to(rr).as_posix())
        d_rel = _norm_repo_rel(rd.relative_to(rr).as_posix())
    except ValueError:
        return False
    m_s = re.match(r"^((?:openspec/|specs/)?changes)/(?!archive(?:/|$))([^/]+)$", s_rel, re.I)
    if not m_s:
        return False
    ch_root = m_s.group(1)
    return bool(re.match(rf"^{re.escape(ch_root)}/archive(?:/[^/]+)?$", d_rel, re.I))


def _is_env_backup_copy(srcs: list[str], dest_abs: Path, base_cwd: Path | None, repo_root: Path | None) -> bool:
    if len(srcs) != 1 or _safe_exists(dest_abs):
        return False
    if Path(srcs[0]).name.lower() != ".env":
        return False
    if dest_abs.name.lower() not in (".env.backup", ".env.bak"):
        return False
    anchor = repo_root or base_cwd
    if anchor is not None:
        ra, rd = _safe_resolve(anchor), _safe_resolve(dest_abs.parent)
        if ra is not None and rd is not None:
            try:
                rd.relative_to(ra)
                return True
            except ValueError:
                return False
    return not SCRATCH_TARGET_RE.match(str(dest_abs))


def _extract_git_write_ops(
    tokens: list[str],
    seg_cwd: Path | None,
    input_redirs: list[str],
    seg_hd_ids: list[str],
    hd_by_idx: dict[str, dict[str, str]],
    emit_fn: Callable[..., None],
    emit_copy_fn: Callable[..., None],
    out: list[tuple[str, str]],
    repo_root: Path | None = None,
) -> None:
    sub = _git_subcommand_with_cwd(tokens, seg_cwd)
    if not sub:
        return
    sub_name, sub_args, git_cwd = sub
    def _emit_git_paths(mode_g: str, raw_list: list[str], *, recurse_delete: bool = False) -> None:
        for raw_t in raw_list:
            for bt in _expand_simple_braces(raw_t):
                nt, ncwd = _normalize_git_pathspec(bt, git_cwd, repo_root)
                emit_fn(mode_g, nt, ncwd, recurse_delete=recurse_delete)
    if sub_name == "rm":
        if "--cached" in sub_args:
            return
        _emit_git_paths("delete", _non_flag_args(sub_args), recurse_delete=True)
    elif sub_name == "mv":
        pos = _non_flag_args(sub_args)
        if len(pos) >= 2:
            emit_copy_fn("mv", pos[:-1], pos[-1], git_cwd, is_recursive=True)
    elif sub_name in ("apply", "am"):
        patch_targets = [pt for p_in in (*_non_flag_args(sub_args), *input_redirs) for pt in _targets_from_patch_file(p_in, git_cwd)]
        for hd_id in seg_hd_ids:
            if hd_id in hd_by_idx:
                patch_targets.extend(_extract_heredoc_patch_targets(hd_by_idx[hd_id]["body"]))
        if patch_targets:
            for t in patch_targets:
                emit_fn("update", t, git_cwd)
        else:
            out.append(("update", "<inline-script-write>"))
    elif sub_name == "checkout":
        if "--" in sub_args:
            _emit_git_paths("update", sub_args[sub_args.index("--") + 1 :])
        elif not any(t in ("-b", "-B", "--orphan") for t in sub_args):
            pos_co = _non_flag_args(sub_args)
            if len(pos_co) >= 2:
                _emit_git_paths("update", pos_co[1:])
    elif sub_name in ("update-index", "read-tree", "update-ref", "commit-tree"):
        out.append(("update", "<inline-script-write>"))
    elif sub_name == "reset" and any(t in ("--hard", "--merge", "--keep") for t in sub_args):
        out.append(("update", "<inline-script-write>"))
    elif sub_name == "restore":
        pos_rs, idx_rs, after_dd = [], 0, False
        has_staged = False
        has_worktree = False
        while idx_rs < len(sub_args):
            tok = sub_args[idx_rs]
            if not after_dd and tok == "--":
                after_dd = True
                idx_rs += 1
                continue
            if not after_dd and tok in ("-s", "--source") and idx_rs + 1 < len(sub_args):
                idx_rs += 2
                continue
            if not after_dd and tok.startswith("-") and not tok.startswith("--"):
                s_pos = tok.find("s", 1)
                if s_pos != -1:
                    pf = tok[1:s_pos]
                    if "S" in pf:
                        has_staged = True
                    if "W" in pf:
                        has_worktree = True
                    idx_rs += 1 if tok[s_pos + 1 :] else (2 if idx_rs + 1 < len(sub_args) else 1)
                    continue
                if "S" in tok[1:]:
                    has_staged = True
                if "W" in tok[1:]:
                    has_worktree = True
                idx_rs += 1
                continue
            if not after_dd and tok.startswith("--"):
                if tok == "--staged":
                    has_staged = True
                elif tok == "--worktree":
                    has_worktree = True
                idx_rs += 1
                continue
            pos_rs.append(tok)
            idx_rs += 1
        if not (has_staged and not has_worktree):
            _emit_git_paths("update", pos_rs)


def _extract_command_write_ops(
    prog: str,
    tokens: list[str],
    rest: list[str],
    seg_cwd: Path | None,
    repo_root: Path | None,
    input_redirs: list[str],
    seg_hd_ids: list[str],
    hd_by_idx: dict[str, dict[str, str]],
    emit_fn: Callable[..., None],
    emit_copy_fn: Callable[..., None],
    out: list[tuple[str, str]],
    *,
    capture_pipe_src: bool = False,
) -> None:
    """Extract direct write targets for everyday shell commands (obscure tools are reconciled on disk by Stop Git OIDs)."""
    u_toks = _unwrap_exec_runners(tokens)
    if u_toks and u_toks != tokens:
        prog = Path(u_toks[0]).name
        tokens = u_toks
        rest = u_toks[1:]
    py_mod = _unwrap_python_module_tool(tokens)
    if py_mod != tokens and py_mod and py_mod[0] in ("ruff", "black", "isort"):
        prog = py_mod[0]
        tokens = py_mod
        rest = py_mod[1:]
    prog = _normalize_tool_name(tokens[0]) if tokens else prog
    if prog == "tee":
        for t in _non_flag_args(rest):
            if t == "-" or t.lower().endswith(CAPTURE_SUFFIXES):
                continue
            if capture_pipe_src and t.lower().endswith(".txt"):
                low_t = t.lower()
                base_t = Path(low_t).name
                norm_t = _norm_repo_rel(low_t)
                if (
                    base_t not in CONFIG_TXT_BASENAMES
                    and not base_t.startswith(("requirements", "constraints"))
                    and not any(s in f"/{norm_t}" for s in ("/specs/", "/openspec/", "/changes/", "/.harness/"))
                ):
                    continue
            emit_fn("update", t, seg_cwd)
    elif prog in ("rm", "unlink"):
        is_rec = prog == "rm" and any(
            t in ("-r", "-R", "--recursive") or (t.startswith("-") and not t.startswith("--") and ("r" in t[1:] or "R" in t[1:]))
            for t in rest
        )
        for t in _non_flag_args(rest):
            emit_fn("delete", t, seg_cwd, recurse_delete=is_rec or prog == "rm", allow_secret_outside=True)
    elif prog == "touch":
        for t in _non_flag_args(rest):
            emit_fn("create", t, seg_cwd)
    elif prog in ("cp", "mv", "ln"):
        target_dir: str | None = None
        pos: list[str] = []
        is_rec, is_sym, after_dd, idx_r = False, False, False, 0
        while idx_r < len(rest):
            tok = rest[idx_r]
            if not after_dd and tok == "--":
                after_dd = True
            elif not after_dd and tok in ("-t", "--target-directory") and idx_r + 1 < len(rest):
                target_dir = rest[idx_r + 1]
                idx_r += 1
            elif not after_dd and tok.startswith("--target-directory="):
                target_dir = tok.split("=", 1)[1]
            elif not after_dd and tok.startswith("-") and tok != "-":
                if tok in ("--recursive", "--archive") or (not tok.startswith("--") and any(c in tok[1:] for c in ("r", "R", "a"))):
                    is_rec = True
                if prog == "ln" and (tok == "--symbolic" or (not tok.startswith("--") and "s" in tok[1:])):
                    is_sym = True
            else:
                pos.append(tok)
            idx_r += 1
        if target_dir is not None and pos:
            emit_copy_fn(prog, pos, target_dir if target_dir.endswith("/") else target_dir + "/", seg_cwd, is_recursive=is_rec, is_symlink=is_sym)
        elif len(pos) >= 2:
            emit_copy_fn(prog, pos[:-1], pos[-1], seg_cwd, is_recursive=is_rec, is_symlink=is_sym)
    elif prog == "patch":
        patch_inputs = list(input_redirs)
        pos_files, patch_cwd, skip_next = [], seg_cwd, False
        for idx_t, t in enumerate(rest):
            if skip_next:
                skip_next = False
                continue
            if t in ("-i", "--input") and idx_t + 1 < len(rest):
                patch_inputs.append(rest[idx_t + 1])
                skip_next = True
            elif t.startswith("--input="):
                patch_inputs.append(t.split("=", 1)[1])
            elif t == "-d" and idx_t + 1 < len(rest):
                patch_cwd = _resolve_with_cwd(rest[idx_t + 1], seg_cwd)
                skip_next = True
            elif t in ("-p", "-o", "-r", "-F", "-b", "-B", "-Y", "-z", "-g", "-V"):
                skip_next = True
            elif not t.startswith("-"):
                pos_files.append(t)
        extracted = [pt for p_in in patch_inputs for pt in _targets_from_patch_file(p_in, seg_cwd)]
        for hd_id in seg_hd_ids:
            if hd_id in hd_by_idx:
                extracted.extend(_extract_heredoc_patch_targets(hd_by_idx[hd_id]["body"]))
        if pos_files:
            emit_fn("update", pos_files[0], patch_cwd)
        elif extracted:
            for t in extracted:
                emit_fn("update", t, patch_cwd)
        else:
            out.append(("update", "<inline-script-write>"))
    elif prog == "find" and "-delete" in rest:
        for sn in _find_secret_names(rest):
            emit_fn("delete", sn, seg_cwd, allow_secret_outside=True)
        if not _find_targets_only_ephemeral(rest):
            for fr in _find_roots_before_predicates(rest):
                fr_abs = _resolve_with_cwd(fr, seg_cwd)
                if _not_scratch_target(str(fr_abs), cwd=seg_cwd, repo_root=repo_root) and not _is_ephemeral_or_ignored_path(fr_abs, repo_root):
                    emit_fn("delete", fr, seg_cwd, recurse_delete=True)
                    out.append(("delete", "<inline-script-write>"))
    elif prog in ("ruff", "eslint", "prettier", "gofmt", "black", "isort", "biome", "rubocop"):
        if any(t in ("--version", "-V", "--help", "-h") for t in rest):
            return
        has_write = (
            (prog == "black" and not any(t in ("--check", "--diff") for t in rest))
            or (prog == "isort" and not any(t in ("--check", "--check-only", "--diff", "-c") for t in rest))
            or (prog == "ruff" and "format" in rest and not any(t in ("--check", "--diff") for t in rest))
            or (prog == "rubocop" and any(t in ("-a", "-A", "--autocorrect", "--autocorrect-all") for t in rest))
            or any(t in ("--fix", "--unsafe-fixes", "--write", "-w") for t in rest)
        )
        if has_write:
            pos = [t for t in _non_flag_args(rest) if t not in ("check", "format", "lint")]
            if pos:
                for t in pos:
                    emit_fn("update", t, seg_cwd)
            else:
                out.append(("update", "<inline-script-write>"))
    elif prog in ("uv", "hatch") and not any(t in ("--check", "--diff", "--help", "-h") for t in rest):
        vflags_uh = _RUNNER_VALUE_FLAGS.get(prog, frozenset())
        fmt_cwd, pos_uh, i_uh, after_dd_uh = seg_cwd, [], 0, False
        while i_uh < len(rest):
            t_uh = rest[i_uh]
            if not after_dd_uh and t_uh == "--":
                after_dd_uh = True
                i_uh += 1
                continue
            if not after_dd_uh and t_uh.startswith("-"):
                if t_uh in ("--directory", "--project", "-C") and i_uh + 1 < len(rest):
                    fmt_cwd = _resolve_with_cwd(rest[i_uh + 1], fmt_cwd)
                    i_uh += 2
                    continue
                if t_uh.startswith(("--directory=", "--project=")):
                    fmt_cwd = _resolve_with_cwd(t_uh.split("=", 1)[1], fmt_cwd)
                    i_uh += 1
                    continue
                i_uh += 2 if t_uh in vflags_uh else 1
                continue
            pos_uh.append(t_uh)
            i_uh += 1
        if (prog == "uv" and pos_uh[:1] == ["format"]) or (prog == "hatch" and pos_uh[:1] == ["fmt"]):
            pos_uf = pos_uh[1:]
            for t in (pos_uf if pos_uf else ["."]):
                emit_fn("update", t, fmt_cwd)
    elif (
        (prog == "cargo" and _non_flag_args(rest)[:1] == ["fmt"] and not any(t in ("--check", "--help", "-h") for t in rest))
        or (prog == "go" and _non_flag_args(rest)[:1] == ["fmt"] and not any(t in ("--help", "-h") for t in rest))
        or (prog == "dart" and _non_flag_args(rest)[:1] == ["format"] and not any(t in ("--output=none", "-o", "--help", "-h") for t in rest))
        or (prog == "prisma" and _non_flag_args(rest)[:1] == ["generate"])
    ):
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
                elif t == "-i":
                    if idx + 1 < len(rest) and (rest[idx + 1] == "" or rest[idx + 1].startswith(".")):
                        skip_next = True
                elif not t.startswith("-"):
                    files.append(t)
            targets = files if saw_expr else files[1:]
            if not targets or any("{}" in t for t in targets):
                out.append(("update", "<inline-script-write>"))
            else:
                for t in targets:
                    emit_fn("update", t, seg_cwd)
    elif prog == "curl":
        i_c = 0
        while i_c < len(rest):
            t = rest[i_c]
            if t in ("-o", "--output") and i_c + 1 < len(rest):
                if rest[i_c + 1] not in ("-", "/dev/null"):
                    emit_fn("update", rest[i_c + 1], seg_cwd, allow_secret_outside=True)
                i_c += 2
                continue
            if t.startswith("--output=") and len(t) > 9:
                val_o = t.split("=", 1)[1]
                if val_o not in ("-", "/dev/null"):
                    emit_fn("update", val_o, seg_cwd, allow_secret_outside=True)
            elif t.startswith("-o") and len(t) > 2 and not t.startswith("--"):
                if t[2:] not in ("-", "/dev/null"):
                    emit_fn("update", t[2:], seg_cwd, allow_secret_outside=True)
            i_c += 1
    elif prog == "wget":
        i_w = 0
        while i_w < len(rest):
            t = rest[i_w]
            if t in ("-O", "--output-document") and i_w + 1 < len(rest):
                if rest[i_w + 1] not in ("-", "/dev/null"):
                    emit_fn("update", rest[i_w + 1], seg_cwd, allow_secret_outside=True)
                i_w += 2
                continue
            if t.startswith("--output-document=") and len(t) > 18:
                val_o = t.split("=", 1)[1]
                if val_o not in ("-", "/dev/null"):
                    emit_fn("update", val_o, seg_cwd, allow_secret_outside=True)
            elif t.startswith("-O") and len(t) > 2 and not t.startswith("--"):
                if t[2:] not in ("-", "/dev/null"):
                    emit_fn("update", t[2:], seg_cwd, allow_secret_outside=True)
            i_w += 1
    elif prog == "git":
        _extract_git_write_ops(tokens, seg_cwd, input_redirs, seg_hd_ids, hd_by_idx, emit_fn, emit_copy_fn, out, repo_root=repo_root)


def _sample_dir_copy_files(dir_path: Path, limit: int = 16, max_walk: int = 5000) -> list[Path]:
    """Bounded file sample for large (>200-file) directory copies, prioritizing production source files over tests/docs."""
    prod: list[Path] = []
    other: list[Path] = []
    docs: list[Path] = []
    walked = 0
    try:
        for root_s, dirs, fnames in os.walk(dir_path):
            dirs[:] = sorted(
                (d for d in dirs if d != ".git" and d not in EPHEMERAL_CLEANUP_DIRS),
                key=lambda d: (1 if _is_test_dir_path(f"{d.lower()}/") or f"{d.lower()}/".startswith(NON_PROD_PREFIXES) else 0, d),
            )
            root_p = Path(root_s)
            for fn in sorted(fnames):
                walked += 1
                fp = root_p / fn
                try:
                    rel_sub = fp.relative_to(dir_path).as_posix()
                except ValueError:
                    rel_sub = fn
                if _is_production_source(rel_sub, allow_companion_configs=True, repo_root=None):
                    prod.append(fp)
                    if len(prod) >= limit:
                        return prod
                elif fn.lower().endswith(DOC_SUFFIXES):
                    if len(docs) < limit:
                        docs.append(fp)
                else:
                    if len(other) < limit:
                        other.append(fp)
                if walked >= max_walk:
                    return prod if prod else (other if other else docs)
    except OSError:
        pass
    return prod if prod else (other if other else docs)


def _emit_copy_or_move_target(
    prog_name: str,
    srcs: list[str],
    dest_raw: str,
    base_cwd: Path | None,
    repo_root: Path | None,
    shell_vars: dict[str, str],
    emit_fn: Callable[..., None],
    emit_concrete_fn: Callable[..., None],
    out: list[tuple[str, str]],
    *,
    is_recursive: bool = False,
    is_symlink: bool = False,
    quoted_vals: set[str] | None = None,
) -> None:
    qv = quoted_vals or set()
    dest_cands = _expand_shell_vars_rich(dest_raw, shell_vars)
    if len(dest_cands) != 1 or "__DYNAMIC__" in dest_cands[0] or ("$" in dest_cands[0] and not SCRATCH_TARGET_RE.match(dest_cands[0])):
        out.append(("update", "<inline-script-write>"))
        return
    dest_exp = _expand_tilde(dest_cands[0])
    dest_quoted = (dest_raw in qv) or (dest_exp in qv)
    if _has_glob_meta(dest_exp) and not _is_literal_bracket_route(dest_exp, quoted=dest_quoted):
        d_matches = _expand_shell_glob(dest_exp, base_cwd)
        if d_matches:
            dest_exp = d_matches[-1]
        else:
            out.append(("update", "<inline-script-write>"))
    dest_abs = _resolve_with_cwd(dest_exp, base_cwd)
    expanded_srcs: list[str] = []
    for s_raw in srcs:
        for s_v0 in _expand_shell_vars_rich(s_raw, shell_vars):
            for s_v in _expand_simple_braces(s_v0):
                bi = _expand_tilde(s_v)
                src_quoted = (s_raw in qv) or (bi in qv)
                if _has_glob_meta(bi) and not _is_literal_bracket_route(bi, quoted=src_quoted):
                    ms = _expand_shell_glob(bi, base_cwd)
                    expanded_srcs.extend(ms if ms else [bi])
                else:
                    expanded_srcs.append(bi)
    dest_is_dir_hint = dest_exp.endswith("/") or dest_exp in (".", "..") or len(expanded_srcs) > 1 or _safe_is_dir(dest_abs)

    if prog_name == "cp" and not is_recursive and not is_symlink and not dest_is_dir_hint and len(expanded_srcs) == 1:
        src_p = _resolve_with_cwd(expanded_srcs[0], base_cwd)
        if (
            _is_safe_env_template(expanded_srcs[0])
            and Path(dest_abs).name.lower() in (".env", ".env.local")
            and not _safe_exists(dest_abs)
            and not src_p.is_symlink()
        ):
            return
        if _is_env_backup_copy(expanded_srcs, dest_abs, base_cwd, repo_root):
            return

    if _is_standard_archive_mv(prog_name, expanded_srcs, dest_abs, base_cwd, repo_root):
        out.append(("archive", str(_resolve_with_cwd(expanded_srcs[0], base_cwd))))
        return

    if prog_name == "mv":
        for src in expanded_srcs:
            emit_fn("delete", src, base_cwd, recurse_delete=True)
    is_living_spec_dest = any(p.lower() == "specs" for p in dest_abs.parts) and not any(
        p.lower() == "changes" for p in dest_abs.parts
    )
    if is_symlink:
        emitted_child = False
        for src in expanded_srcs:
            link_path = (dest_abs / Path(src).name) if dest_is_dir_hint else dest_abs
            sym_target = Path(_expand_tilde(src))
            res_t = sym_target if sym_target.is_absolute() else (link_path.parent / sym_target)
            if _is_secret_path(str(res_t)):
                out.append(("update", str(res_t)))
            if dest_is_dir_hint and Path(src).name not in ("", ".", ".."):
                emit_concrete_fn("update", str(link_path), base_cwd, allow_secret_outside=True)
                emitted_child = True
        if not emitted_child or is_living_spec_dest:
            emit_fn("update", dest_exp, base_cwd)
        return
    if dest_is_dir_hint:
        emitted_child = False
        for src in expanded_srcs:
            src_abs = _resolve_with_cwd(src, base_cwd)
            if _safe_is_dir(src_abs) and (is_recursive or prog_name == "mv"):
                base_dst = dest_abs if (src in (".", "./") or src.endswith(("/.", "/"))) else (dest_abs / src_abs.name if _safe_is_dir(dest_abs) else dest_abs)
                children = _walk_dir_files(src_abs)
                if children is None:
                    children = _sample_dir_copy_files(src_abs)
                for ch in children:
                    emit_concrete_fn("update", str(base_dst / ch.relative_to(src_abs)), base_cwd)
                    emitted_child = True
            elif is_recursive and not _safe_is_file(src_abs):
                src_name = Path(src).name
                if prog_name == "mv" and src_name and src_name not in (".", "..") and _safe_is_file(dest_abs / src_name):
                    emit_concrete_fn("update", str(dest_abs / src_name), base_cwd, allow_secret_outside=True)
                    emitted_child = True
                elif _not_scratch_target(str(dest_abs), cwd=base_cwd, repo_root=repo_root):
                    out.append(("update", "<inline-script-write>"))
            else:
                src_name = Path(src).name
                if src_name and src_name not in (".", ".."):
                    emit_concrete_fn("update", str(dest_abs / src_name), base_cwd, allow_secret_outside=True)
                    emitted_child = True
        if (not emitted_child or is_living_spec_dest) and _not_scratch_target(str(dest_abs), cwd=base_cwd, repo_root=repo_root):
            out.append(("update", str(dest_abs)))
        return
    if len(expanded_srcs) == 1:
        src_abs = _resolve_with_cwd(expanded_srcs[0], base_cwd)
        if _safe_is_dir(src_abs) and (is_recursive or prog_name == "mv"):
            children = _walk_dir_files(src_abs)
            if children is None:
                children = _sample_dir_copy_files(src_abs)
            for ch in children:
                emit_concrete_fn("update", str(dest_abs / ch.relative_to(src_abs)), base_cwd, allow_secret_outside=True)
            if not children or is_living_spec_dest:
                emit_concrete_fn("update", str(dest_abs), base_cwd, allow_secret_outside=True)
            return
        if is_recursive and not _safe_is_file(src_abs):
            emit_concrete_fn("update", str(dest_abs), base_cwd, allow_secret_outside=True)
            if not (prog_name == "mv" and _safe_is_file(dest_abs)) and _not_scratch_target(str(dest_abs), cwd=base_cwd, repo_root=repo_root):
                out.append(("update", "<inline-script-write>"))
            return
    emit_concrete_fn("update", str(dest_abs), base_cwd, allow_secret_outside=True)


def iter_parsed_shell_segments(
    cmd: str,
    cwd: Path | None = None,
    repo_root: Path | None = None,
    *,
    folded_map: dict[str, str] | None = None,
) -> Iterator[dict[str, object]]:
    """Single shared shell segment walker for Guard Rule 1, Guard Rules 2/3, and Stop verification."""
    marked, heredocs = _parse_heredocs(cmd)
    hd_by_idx = {hd["idx"]: hd for hd in heredocs}
    fmap: dict[str, str] = dict(folded_map) if folded_map else {}
    cleaned_cmd, fmap = _fold_large_shell_literals_with_map(marked, _out_map=fmap)
    cur_cwd = cwd
    cwd_unknown = False
    dir_stack: list[tuple[Path | None, bool]] = []
    shell_vars: dict[str, str] = {"HOME": str(Path.home())}
    if cur_cwd is not None:
        shell_vars["PWD"] = str(cur_cwd)
    if repo_root is not None and _safe_exists(repo_root / ".git"):
        shell_vars["GIT_TOPLEVEL"] = str(repo_root)
    scope_stack: list[tuple[Path | None, bool, list[tuple[Path | None, bool]], dict[str, str]]] = []

    for seg, enters, exits, sep_after, scope_depth, brace_depth in _iter_shell_segments(cleaned_cmd, folded=True):
        for _ in range(enters):
            scope_stack.append((cur_cwd, cwd_unknown, list(dir_stack), dict(shell_vars)))
        has_env_cwd, saved_env_cwd = False, None
        try:
            if not seg:
                yield {"empty": True, "sep_after": sep_after}
                continue

            seg_hd_ids = re.findall(r"<<HEREDOC_(\d+)", seg) if "<<HEREDOC_" in seg else []
            seg_clean_hd = re.sub(r"<<HEREDOC_\d+", " ", seg) if seg_hd_ids else seg
            cmd_substs = _extract_cmd_substitutions(seg_clean_hd)

            if not _extract_redir_matches(seg, regex=REDIRECT_RE):
                assign_toks = [_unfold_small_literals(t, fmap) for t in _shlex_tokens(seg_clean_hd)] if fmap else _shlex_tokens(seg_clean_hd)
                if _consume_var_assignments(assign_toks, shell_vars, raw_seg=seg):
                    yield {
                        "empty": False, "is_assign_only": True, "seg": seg, "seg_clean": seg,
                        "sep_after": sep_after, "cwd": cur_cwd, "cwd_unknown": cwd_unknown,
                        "tokens": assign_toks, "prog": "", "rest": [], "env_vars": dict(shell_vars),
                        "hd_ids": seg_hd_ids, "hd_by_idx": hd_by_idx, "hs_texts": [],
                        "redir_matches": [], "input_redirs": [], "cmd_substs": cmd_substs,
                        "quoted_vals": set(), "folded_map": fmap,
                        "scope_depth": scope_depth, "brace_depth": brace_depth, "enters": enters, "exits": exits,
                    }
                    continue

            if "$'" in seg_clean_hd:
                seg_clean_hd = _decode_ansi_c_quotes(seg_clean_hd)
            seg_clean_hd, hs_texts = _extract_herestring_texts(seg_clean_hd, shell_vars)
            if fmap and hs_texts:
                hs_texts = [_unfold_literals(h, fmap) for h in hs_texts]

            unquoted = _strip_quoted_text(seg_clean_hd)
            seg_no_redir = seg_clean_hd
            redir_matches = _extract_redir_matches(seg_clean_hd, regex=REDIRECT_RE, unquoted=unquoted, folded_map=fmap)
            for m, _ in reversed(redir_matches):
                seg_no_redir = seg_no_redir[: m.start()] + " " + seg_no_redir[m.end() :]

            in_matches_pairs = _extract_redir_matches(seg_no_redir, regex=INPUT_REDIRECT_RE, folded_map=fmap)
            input_redirs = [t for _, t in in_matches_pairs if t]
            for m_in, _ in reversed(in_matches_pairs):
                seg_no_redir = seg_no_redir[: m_in.start()] + " " + seg_no_redir[m_in.end() :]

            uq3 = _strip_quoted_text(seg_no_redir)
            for m_fd in reversed(list(re.finditer(r"(?:^|\s)(\d*(?:>&|<&)(?:\d+|-))(?=\s|$)", seg_no_redir))):
                if m_fd.start(1) < len(uq3) and uq3[m_fd.start(1)] == " ":
                    continue
                seg_no_redir = seg_no_redir[: m_fd.start(1)] + " " + seg_no_redir[m_fd.end(1) :]

            seg_no_redir = _subst_known_dir_cmdsubsts(seg_no_redir, shell_vars)
            raw_seg_toks = _shlex_tokens(seg_no_redir)
            for idx_ev, rt in enumerate(raw_seg_toks):
                if rt == "env" or rt.endswith("/env"):
                    j_ev = idx_ev + 1
                    while j_ev < len(raw_seg_toks) and raw_seg_toks[j_ev].startswith("-"):
                        opt_ev = raw_seg_toks[j_ev]
                        if opt_ev == "-C" and j_ev + 1 < len(raw_seg_toks):
                            saved_env_cwd, has_env_cwd = cur_cwd, True
                            cur_cwd = _resolve_with_cwd(raw_seg_toks[j_ev + 1], cur_cwd)
                            break
                        if opt_ev.startswith("--chdir=") and len(opt_ev) > 8:
                            saved_env_cwd, has_env_cwd = cur_cwd, True
                            cur_cwd = _resolve_with_cwd(opt_ev.split("=", 1)[1], cur_cwd)
                            break
                        j_ev += 2 if opt_ev in ("-u", "-S") else 1
                    break
                if "=" in rt and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", rt):
                    continue
                base_ev = rt.rsplit("/", 1)[-1] if "/" in rt else rt
                if base_ev in _WRAPPER_SPEC or base_ev in _SHELL_KEYWORDS:
                    continue
                if idx_ev < 8 and (rt.startswith("-") or (idx_ev > 0 and raw_seg_toks[idx_ev - 1].startswith("-"))):
                    continue
                break
            seg_cwd = cur_cwd
            seg_env_vars = dict(shell_vars)
            if seg_cwd is not None:
                seg_env_vars["PWD"] = str(seg_cwd)
            for rt in raw_seg_toks:
                m_kv = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", rt)
                if not m_kv:
                    break
                if "$(" not in m_kv.group(2) and "`" not in m_kv.group(2):
                    seg_env_vars[m_kv.group(1)] = _expand_tilde(_expand_shell_vars_rich(m_kv.group(2), seg_env_vars)[0])
                else:
                    seg_env_vars.pop(m_kv.group(1), None)

            quoted_vals = _extract_quoted_bracket_vals(seg_no_redir, seg_env_vars, fmap)
            is_negated = False
            for _rt in raw_seg_toks:
                if _rt == "!":
                    is_negated = True
                    break
                if _rt in _SHELL_KEYWORDS:
                    continue
                break
            pre_tokens = _strip_shell_wrappers(raw_seg_toks)
            if fmap:
                pre_tokens = [_unfold_small_literals(t, fmap) for t in pre_tokens]
            tokens = _expand_seg_tokens(seg_no_redir, pre_tokens, seg_env_vars)
            prog = "." if (tokens and tokens[0] == ".") else (Path(tokens[0]).name if tokens else "")
            rest = tokens[1:] if tokens else []

            is_cd_op = prog in ("cd", "pushd", "popd")
            if prog in ("cd", "pushd"):
                if prog == "pushd":
                    dir_stack.append((cur_cwd, cwd_unknown))
                pos_cd = _non_flag_args(rest)
                if not pos_cd:
                    cur_cwd, cwd_unknown = Path.home(), False
                else:
                    d = pos_cd[0]
                    if d == "-" or "__DYNAMIC__" in d or "$" in d or "$(" in d or "`" in d:
                        cwd_unknown = True
                    elif _has_glob_meta(d) and not _is_literal_bracket_route(d, quoted=(d in quoted_vals)):
                        g_ms = _expand_shell_glob(d, cur_cwd)
                        cur_cwd, cwd_unknown = (Path(g_ms[0]) if g_ms else _resolve_with_cwd(d, cur_cwd)), False
                    else:
                        cur_cwd, cwd_unknown = _resolve_with_cwd(d, cur_cwd), False
                if cur_cwd is not None and not cwd_unknown:
                    shell_vars["PWD"] = str(cur_cwd)
            elif prog == "popd":
                if dir_stack:
                    cur_cwd, cwd_unknown = dir_stack.pop()
                    if cur_cwd is not None and not cwd_unknown:
                        shell_vars["PWD"] = str(cur_cwd)
                else:
                    cwd_unknown = True

            yield {
                "empty": False, "is_assign_only": False, "is_cd_op": is_cd_op, "is_negated": is_negated,
                "seg": seg, "seg_clean": seg_clean_hd, "sep_after": sep_after,
                "cwd": cur_cwd if is_cd_op else seg_cwd, "cwd_unknown": cwd_unknown,
                "tokens": tokens, "prog": prog, "rest": rest, "env_vars": seg_env_vars,
                "hd_ids": seg_hd_ids, "hd_by_idx": hd_by_idx, "hs_texts": hs_texts,
                "redir_matches": redir_matches, "input_redirs": input_redirs, "cmd_substs": cmd_substs,
                "quoted_vals": quoted_vals, "folded_map": fmap,
                "scope_depth": scope_depth, "brace_depth": brace_depth, "enters": enters, "exits": exits,
            }
        finally:
            if has_env_cwd:
                cur_cwd = saved_env_cwd
            for _ in range(exits):
                if scope_stack:
                    cur_cwd, cwd_unknown, dir_stack, shell_vars = scope_stack.pop()


def extract_shell_write_targets(
    cmd: str,
    cwd: Path | None = None,
    repo_root: Path | None = None,
    *,
    _depth: int = 0,
    segment_sink: list[dict[str, object]] | None = None,
    raw_segments_sink: list[dict[str, object]] | None = None,
    _folded_map: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Single-source Shell write-effect extractor shared by Guard & Stop (opaque/dynamic scripts reconcile on disk via Git OIDs)."""
    if _depth > 3 or not cmd or not cmd.strip():
        return []
    out: list[tuple[str, str]] = []
    cur_quoted_vals: set[str] = set()
    cur_shell_vars: dict[str, str] = {}
    cur_cwd_unknown = False

    def _emit_concrete(
        mode: str, raw_p: str, base_cwd: Path | None, *, recurse_delete: bool = False, allow_secret_outside: bool = False
    ) -> None:
        if not raw_p:
            return
        if cur_cwd_unknown and not Path(_expand_tilde(raw_p)).is_absolute() and not SCRATCH_TARGET_RE.match(raw_p):
            if allow_secret_outside and _is_secret_path(raw_p):
                out.append((mode, raw_p))
            return
        abs_p = _resolve_with_cwd(raw_p, base_cwd)
        if mode == "delete" and _is_ephemeral_or_ignored_path(abs_p, repo_root, is_delete=True):
            return
        if recurse_delete and _safe_is_dir(abs_p):
            if _is_ephemeral_or_ignored_path(abs_p, repo_root, is_delete=True):
                return
            children = _walk_dir_files(abs_p)
            if children is not None:
                for ch in children:
                    if _not_scratch_target(str(ch), cwd=base_cwd, repo_root=repo_root) or (allow_secret_outside and _is_secret_path(str(ch))):
                        out.append((mode, str(ch)))
        if _not_scratch_target(str(abs_p), cwd=base_cwd, repo_root=repo_root) or (allow_secret_outside and _is_secret_path(str(abs_p))):
            out.append((mode, str(abs_p) if base_cwd is not None else raw_p))

    def _emit(
        mode: str, raw_target: str, base_cwd: Path | None, *, recurse_delete: bool = False, allow_secret_outside: bool = False, quoted: bool = False
    ) -> None:
        if not raw_target:
            return
        for cand0 in _expand_shell_vars_rich(raw_target, cur_shell_vars):
            for cand in (_expand_simple_braces(cand0) if not quoted else [cand0]):
                if not cand:
                    continue
                if "__DYNAMIC__" in cand or ("$" in cand and not SCRATCH_TARGET_RE.match(cand)):
                    if "__DYNAMIC__" not in cand and _is_secret_path(cand):
                        out.append((mode, cand))
                    continue
                item = _expand_tilde(cand)
                if item == "/dev/null" or (SCRATCH_TARGET_RE.match(item) and not _not_scratch_target(item, cwd=base_cwd, repo_root=repo_root)):
                    continue
                if _has_glob_meta(item):
                    is_q = quoted or (raw_target in cur_quoted_vals) or (item in cur_quoted_vals)
                    if _is_literal_bracket_route(item, quoted=is_q):
                        _emit_concrete(mode, item, base_cwd, recurse_delete=recurse_delete, allow_secret_outside=allow_secret_outside)
                        continue
                    matches = _expand_shell_glob(item, base_cwd)
                    if matches:
                        for m_p in matches:
                            _emit_concrete(mode, m_p, base_cwd, recurse_delete=recurse_delete, allow_secret_outside=allow_secret_outside)
                else:
                    _emit_concrete(mode, item, base_cwd, recurse_delete=recurse_delete, allow_secret_outside=allow_secret_outside)

    def _emit_copy_or_move(
        prog_name: str, srcs: list[str], dest_raw: str, base_cwd: Path | None, *, is_recursive: bool = False, is_symlink: bool = False
    ) -> None:
        _emit_copy_or_move_target(
            prog_name, srcs, dest_raw, base_cwd, repo_root, cur_shell_vars,
            _emit, _emit_concrete, out, is_recursive=is_recursive, is_symlink=is_symlink, quoted_vals=cur_quoted_vals,
        )

    prev_pipe_is_capture = False
    for info in iter_parsed_shell_segments(cmd, cwd=cwd, repo_root=repo_root, folded_map=_folded_map):
        if raw_segments_sink is not None and _depth == 0:
            raw_segments_sink.append(info)
        if info.get("empty"):
            prev_pipe_is_capture = False
            continue
        out_start = len(out)
        seg = str(info["seg"])
        seg_clean_hd = str(info["seg_clean"])
        sep_after = str(info["sep_after"])
        seg_cwd = info["cwd"] if isinstance(info.get("cwd"), Path) else None
        cur_cwd_unknown = bool(info.get("cwd_unknown"))
        tokens = list(info["tokens"])  # type: ignore[arg-type]
        prog = str(info["prog"])
        rest = list(info["rest"])  # type: ignore[arg-type]
        cur_shell_vars = dict(info["env_vars"])  # type: ignore[arg-type]
        cur_quoted_vals = set(info["quoted_vals"])  # type: ignore[arg-type]
        seg_hd_ids = list(info["hd_ids"])  # type: ignore[arg-type]
        hd_by_idx: dict[str, dict[str, str]] = info["hd_by_idx"]  # type: ignore[assignment]
        hs_texts = list(info["hs_texts"])  # type: ignore[arg-type]
        redir_matches = list(info["redir_matches"])  # type: ignore[arg-type]
        input_redirs = list(info["input_redirs"])  # type: ignore[arg-type]
        fmap: dict[str, str] = info["folded_map"]  # type: ignore[assignment]

        for sub_cmd in info["cmd_substs"]:  # type: ignore[attr-defined]
            out.extend(extract_shell_write_targets(str(sub_cmd), cwd=seg_cwd, repo_root=repo_root, _depth=_depth + 1, _folded_map=fmap))

        if info.get("is_assign_only"):
            prev_pipe_is_capture = False
            if segment_sink is not None and _depth == 0:
                sink_a_toks = [_unfold_literals(t, fmap) for t in tokens] if fmap else tokens
                segment_sink.append({
                    "seg": seg, "seg_clean": seg, "sep_after": sep_after, "cwd": seg_cwd, "tokens": sink_a_toks,
                    "writes": out[out_start:], "env_vars": dict(cur_shell_vars), "is_meta": True, "had_false": False,
                    "scope_depth": info["scope_depth"], "brace_depth": info["brace_depth"],
                    "enters": info["enters"], "exits": info["exits"],
                })
            continue

        # 1. Output redirections
        for _m, target in redir_matches:
            raw_redir_word = _unfold_small_literals(_m.group(1) or "", fmap) if fmap else (_m.group(1) or "")
            redir_quoted = _word_suppresses_bracket_glob(raw_redir_word)
            if _m.group(0).lstrip().startswith(">&"):
                m_fdv = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", target)
                if m_fdv and (m_fdv.group(1) not in cur_shell_vars or re.fullmatch(r"\d+|-", cur_shell_vars[m_fdv.group(1)].strip())):
                    continue
            for exp_t in _expand_shell_vars_rich(target, cur_shell_vars):
                if not exp_t:
                    continue
                exp_tilde = _expand_tilde(exp_t)
                if "__DYNAMIC__" not in exp_tilde and SCRATCH_TARGET_RE.match(exp_tilde) and not _not_scratch_target(exp_tilde, cwd=seg_cwd, repo_root=repo_root):
                    continue
                if "__DYNAMIC__" not in exp_tilde and _is_output_capture_redirect(seg_clean_hd, tokens, exp_tilde):
                    continue
                _emit("update", exp_t, seg_cwd, allow_secret_outside=True, quoted=redir_quoted)

        # 2. Shell stdin payloads (`sh <<EOF` / `bash <<< "..."`)
        if prog in SHELL_PROGS:
            stdin_payloads: list[str] = list(hs_texts)
            for hd_id in seg_hd_ids:
                hd = hd_by_idx.get(hd_id)
                if hd and HEREDOC_INTERPRETER_RE.match(hd["opener"]):
                    stdin_payloads.append(hd["body"])
            for sp_body in stdin_payloads:
                if len(sp_body) <= MAX_SHELL_PARSE_BYTES:
                    out.extend(extract_shell_write_targets(sp_body, cwd=seg_cwd, repo_root=repo_root, _depth=_depth + 1))

        if info.get("is_cd_op"):
            prev_pipe_is_capture = False
            if segment_sink is not None and _depth == 0:
                segment_sink.append({
                    "seg": seg, "seg_clean": seg_clean_hd, "sep_after": sep_after, "cwd": seg_cwd, "tokens": tokens,
                    "writes": out[out_start:], "env_vars": dict(cur_shell_vars), "is_meta": True, "had_false": False,
                    "scope_depth": info["scope_depth"], "brace_depth": info["brace_depth"],
                    "enters": info["enters"], "exits": info["exits"],
                })
            continue

        # 3. Nested shell scripts (`bash -c`, `eval`, `docker exec`, `find -exec`)
        for nested in _extract_nested_shell_scripts(tokens, folded_map=fmap):
            out.extend(extract_shell_write_targets(nested, cwd=seg_cwd, repo_root=repo_root, _depth=_depth + 1, _folded_map=fmap))

        # 4. Direct everyday command write targets
        if tokens:
            _extract_command_write_ops(
                prog, tokens, rest, seg_cwd, repo_root, input_redirs, seg_hd_ids, hd_by_idx,
                _emit, _emit_copy_or_move, out, capture_pipe_src=prev_pipe_is_capture,
            )
        if sep_after == "|":
            prev_pipe_is_capture = (
                (_effective_capture_prog(tokens) in CAPTURE_ONLY_PROGS)
                or (prev_pipe_is_capture and prog in ("tee", "cat", "tail", "head", "sed", "awk", "grep", "tr", "cut", "sort", "uniq"))
            )
        else:
            prev_pipe_is_capture = False

        if segment_sink is not None and _depth == 0:
            sink_toks = [_unfold_literals(t, fmap) for t in tokens] if fmap else tokens
            segment_sink.append({
                "seg": seg, "seg_clean": seg_clean_hd, "sep_after": sep_after, "cwd": seg_cwd,
                "tokens": sink_toks, "writes": out[out_start:], "env_vars": dict(cur_shell_vars),
                "is_meta": False, "had_false": prog == "false",
                "scope_depth": info["scope_depth"], "brace_depth": info["brace_depth"],
                "enters": info["enters"], "exits": info["exits"],
            })

    return [
        (m_op, Path(tgt).name if ("$" in tgt and _is_secret_path(tgt)) else tgt)
        for m_op, tgt in out
        if not ("$" in tgt and not SCRATCH_TARGET_RE.match(tgt) and not _is_secret_path(tgt))
    ]


_STRICT_READONLY_PROGS = frozenset({
    "ls", "pwd", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "ag",
    "stat", "file", "which", "type", "dirname", "basename", "realpath", "readlink",
    "date", "uname", "whoami", "id", "echo", "printf", "true", "false", "test", "[",
    "tree", "du", "df", "diff", "cmp", "comm", "sort", "uniq", "cut", "tr", "jq",
    "cd", "pushd", "popd",
})
_STRICT_READONLY_GIT_SUBS = frozenset({
    "status", "diff", "log", "show", "branch", "tag", "rev-parse", "rev-list",
    "ls-files", "ls-tree", "merge-base", "check-ignore", "describe", "shortlog",
    "blame", "reflog", "remote",
})


def _is_strictly_readonly_tokens(toks: list[str]) -> bool:
    """True when a parsed, redirection-stripped command token list is guaranteed read-only."""
    if not toks:
        return True
    prog = Path(toks[0]).name
    rest = toks[1:]
    if prog in _STRICT_READONLY_PROGS:
        if prog in ("sort", "tree") and any(
            t in ("-o", "--output") or t.startswith("--output=") or (t.startswith("-") and not t.startswith("--") and "o" in t[1:])
            for t in rest
        ):
            return False
        if prog == "uniq" and len(_non_flag_args(rest)) >= 2:
            return False
        return True
    if prog == "git":
        sub = _git_subcommand(toks)
        if not sub or sub[0] not in _STRICT_READONLY_GIT_SUBS:
            return False
        if any(t == "--output" or t.startswith("--output=") for t in sub[1]):
            return False
        if sub[0] in ("branch", "tag") and any(
            t in ("-d", "-D", "-m", "-M", "-c", "-C", "-f", "--delete", "--move", "--copy", "--force")
            for t in sub[1]
        ):
            return False
        if sub[0] == "remote" and any(not t.startswith("-") for t in sub[1]):
            return False
        return True
    if prog == "find":
        return not any(t in ("-delete", "-exec", "-execdir", "-ok", "-okdir") or t.startswith(("-fprint", "-fls")) for t in rest)
    return False


def _is_strictly_readonly_shell_cmd(cmd: str) -> bool:
    """Single-source predicate shared by Guard & Stop: True only when every segment is guaranteed read-only."""
    if not cmd or not cmd.strip():
        return True
    if "<<" in cmd or "$(" in cmd or "`" in cmd or "<(" in cmd or ">(" in cmd:
        return False
    for raw_seg, _, _, _ in _split_segments_with_scopes(cmd):
        seg = _strip_subshell_parens(raw_seg)
        if not seg:
            continue
        if _extract_redir_matches(seg, regex=REDIRECT_RE):
            return False
        toks = _strip_shell_wrappers(_shlex_tokens(seg))
        if not _is_strictly_readonly_tokens(toks):
            return False
    return True
