#!/usr/bin/env python3
"""Linear shell lexer, normalized Shell write-effect IR, Python AST & Node/Codex JS extractors.

Layer 2 module (imports only stdlib + `_harness_common`).
Single source of truth shared by `guard_check.py` (Rule 1 + Rules 2/3) and `claim_check.py` (Stop).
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
from typing import Callable

from _harness_common import (
    CAPTURE_ONLY_PROGS,
    CAPTURE_SUFFIXES,
    CONFIG_TXT_BASENAMES,
    CONTENT_WRITERS_RE,
    EPHEMERAL_ARTIFACT_BASENAME_RE,
    EPHEMERAL_CLEANUP_DIRS,
    EPHEMERAL_GLOB_SUFFIXES,
    HEREDOC_INTERPRETER_RE,
    INPUT_REDIRECT_RE,
    INTERPRETER_PROGS_RE,
    MAX_SHELL_PARSE_BYTES,
    REDIRECT_RE,
    SCRATCH_TARGET_RE,
    SHELL_PROGS,
    _HEREDOC_OPENER_RE,
    _SHELL_WORD_ATOM_PAT,
    _expand_tilde,
    _find_managed_root_for_path,
    _is_ephemeral_or_ignored_path,
    _is_safe_env_template,
    _is_secret_path,
    _norm_repo_rel,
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


# ---- JS / Node / Codex Code Mode extractors ------------------------------------------------

def _extract_balanced_arg(text: str, start_idx: int) -> str | None:
    n = len(text)
    while start_idx < n and text[start_idx].isspace():
        start_idx += 1
    if start_idx >= n:
        return None
    ch0 = text[start_idx]
    if ch0 == "{":
        depth, quote, esc = 0, None, False
        for i in range(start_idx, n):
            c = text[i]
            if quote:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == quote:
                    quote = None
            elif c in ("'", '"', "`"):
                quote = c
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return text[start_idx : i + 1]
        return None
    if ch0 in ('"', "'", "`"):
        esc = False
        for i in range(start_idx + 1, n):
            c = text[i]
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == ch0:
                return text[start_idx : i + 1]
    return None


def _extract_balanced_call_arg(text: str, start_idx: int) -> str | None:
    n, depth, quote, esc = len(text), 1, None, False
    for i in range(start_idx, n):
        c = text[i]
        if quote:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == quote:
                quote = None
        elif c in ('"', "'", "`"):
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start_idx:i].strip()
    return None


def _split_js_args(arg_expr: str) -> list[str]:
    args: list[str] = []
    cur: list[str] = []
    quote, esc, depth = None, False, 0
    for c in arg_expr:
        if quote:
            cur.append(c)
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == quote:
                quote = None
        elif c in ('"', "'", "`"):
            quote = c
            cur.append(c)
        elif c in "([{":
            depth += 1
            cur.append(c)
        elif c in ")]}":
            depth = max(0, depth - 1)
            cur.append(c)
        elif c == "," and depth == 0:
            args.append("".join(cur).strip())
            cur = []
        else:
            cur.append(c)
    tail = "".join(cur).strip()
    if tail:
        args.append(tail)
    return args


def _eval_js_lit(expr: str, js_vars: dict[str, str]) -> str | None:
    s = expr.strip()
    if not s:
        return None
    if s[0] in ('"', "'", "`"):
        lit = _extract_balanced_arg(s, 0)
        if not lit or len(lit) != len(s):
            return None
        if s[0] == "`":
            body = lit[1:-1]
            if "${" not in body:
                return body
            ok = True

            def _sub_tpl(m: re.Match[str]) -> str:
                nonlocal ok
                v = js_vars.get(m.group(1).strip())
                if v is None:
                    ok = False
                    return ""
                return v

            rendered = re.sub(r"\$\{([^}]+)\}", _sub_tpl, body)
            return rendered if ok else None
        if s[0] == '"':
            try:
                return json.loads(lit)
            except json.JSONDecodeError:
                return lit[1:-1]
        return lit[1:-1]
    return js_vars.get(s) if re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_$]*", s) else None


_NODE_FS_WRITE_NAMES = frozenset({
    "writeFileSync", "writeFile", "appendFileSync", "appendFile", "createWriteStream",
    "unlinkSync", "unlink", "rmSync", "rm", "rmdirSync", "rmdir", "truncateSync", "truncate",
})
_NODE_FS_TWO_ARG_NAMES = frozenset({
    "renameSync", "rename", "copyFileSync", "copyFile", "cpSync", "cp", "symlinkSync", "symlink",
})
_NODE_CP_EXEC_NAMES = frozenset({
    "execSync", "exec", "spawnSync", "spawn", "execFileSync", "execFile",
})
_NODE_API_CALL_RE = re.compile(
    r"(?:\b[A-Za-z_$][A-Za-z0-9_$]*\s*\.\s*|\b)("
    + "|".join(sorted(_NODE_FS_WRITE_NAMES | _NODE_FS_TWO_ARG_NAMES | _NODE_CP_EXEC_NAMES, key=len, reverse=True))
    + r")\s*\("
)
_JS_ASSIGN_RE = re.compile(
    r"(?:(?:\b(?:const|let|var)\s+)|(?<![.\w$!<>:=]))([A-Za-z_$][A-Za-z0-9_$]*)\s*=(?![=>])"
)


_JS_REGEX_PREV_KWS = frozenset({
    "return", "case", "in", "of", "typeof", "void", "delete", "throw", "new", "yield", "await", "else", "do",
})


def _js_quote_mask(code: str) -> str:
    """Replace JS string/template/regex/comment contents with spaces (1:1 length) so regex scans ignore literals."""
    out: list[str] = []
    i, n = 0, len(code)
    q: str | None = None
    last_sig, last_word = "", ""
    while i < n:
        c = code[i]
        if q:
            out.append(" ")
            if c == "\\" and i + 1 < n:
                out.append(" ")
                i += 2
                continue
            if c == q:
                q = None
                last_sig, last_word = "lit", ""
            i += 1
        elif c in ('"', "'", "`"):
            q = c
            out.append(" ")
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
        elif c == "/" and (not last_sig or last_sig in "=([,:;!&|?{}~^+-*%\n" or last_word in _JS_REGEX_PREV_KWS):
            j, in_cls, closed = i + 1, False, False
            while j < n:
                rc = code[j]
                if rc == "\n":
                    break
                if rc == "\\" and j + 1 < n:
                    j += 2
                    continue
                if rc == "[":
                    in_cls = True
                elif rc == "]":
                    in_cls = False
                elif rc == "/" and not in_cls:
                    j += 1
                    while j < n and code[j].isalpha():
                        j += 1
                    closed = True
                    break
                j += 1
            if closed:
                out.append(" " * (j - i))
                i = j
                last_sig, last_word = "lit", ""
                continue
            out.append(c)
            last_sig, last_word = c, ""
            i += 1
        else:
            out.append(c)
            if c.isalnum() or c in ("_", "$"):
                last_word = (last_word + c) if last_sig == "id" else c
                last_sig = "id"
            elif c == "\n":
                last_sig, last_word = "\n", ""
            elif not c.isspace():
                last_sig, last_word = c, ""
            i += 1
    return "".join(out)


def extract_node_script_info(
    code: str, cwd: Path | None = None, repo_root: Path | None = None
) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    """Single-pass sequential Node.js write/exec scanner (dynamic or reassigned-unknown targets fail closed)."""
    js_vars: dict[str, str] = {}
    writes: list[tuple[str, str]] = []
    cmds: list[str] = []
    dels: list[str] = []
    masked = _js_quote_mask(code)

    def _emit_js(mode: str, raw_p: str | None, src_for_dir: str | None = None) -> None:
        if raw_p is None:
            writes.append((mode, "<inline-script-write>"))
            return
        d_exp = _expand_tilde(raw_p)
        abs_d = Path(d_exp) if Path(d_exp).is_absolute() else ((cwd / d_exp) if cwd is not None else Path(d_exp))
        if src_for_dir and (d_exp.endswith("/") or _safe_is_dir(abs_d)):
            abs_d = abs_d / Path(src_for_dir).name
        if mode == "delete":
            dels.append(d_exp)
        if _not_scratch_target(str(abs_d), cwd=cwd, repo_root=repo_root) or _is_secret_path(str(abs_d)):
            writes.append((mode, str(abs_d) if cwd is not None else d_exp))

    events: list[tuple[int, str, re.Match[str]]] = []
    for m_a in _JS_ASSIGN_RE.finditer(masked):
        events.append((m_a.start(), "assign", m_a))
    for m_c in _NODE_API_CALL_RE.finditer(masked):
        events.append((m_c.start(), "call", m_c))
    events.sort(key=lambda item: item[0])

    for _pos, kind, m in events:
        if kind == "assign":
            vname = m.group(1)
            rhs_raw = _extract_balanced_arg(code, m.end())
            if rhs_raw is None:
                m_id = re.match(r"\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:[;\n,]|$)", code[m.end() :])
                rhs_raw = m_id.group(1) if m_id else None
            val = _eval_js_lit(rhs_raw, js_vars) if rhs_raw else None
            if val is not None:
                js_vars[vname] = val
            else:
                js_vars.pop(vname, None)
            continue
        fn_tok = m.group(1)
        arg_raw = _extract_balanced_call_arg(code, m.end())
        if arg_raw is None:
            continue
        arg_list = _split_js_args(arg_raw)
        if fn_tok in _NODE_CP_EXEC_NAMES and arg_list:
            first = _eval_js_lit(arg_list[0], js_vars)
            if first:
                cmds.append(first)
            else:
                writes.append(("update", "<inline-script-write>"))
        elif fn_tok in _NODE_FS_TWO_ARG_NAMES and len(arg_list) >= 2:
            src_v = _eval_js_lit(arg_list[0], js_vars)
            dst_v = _eval_js_lit(arg_list[1], js_vars)
            if fn_tok in ("renameSync", "rename") and src_v:
                _emit_js("delete", src_v)
            if fn_tok in ("symlinkSync", "symlink") and src_v and _is_secret_path(src_v):
                writes.append(("update", src_v))
            _emit_js("update", dst_v, src_for_dir=src_v)
        elif fn_tok in _NODE_FS_WRITE_NAMES and arg_list:
            op_m = "delete" if fn_tok in ("unlinkSync", "unlink", "rmSync", "rm", "rmdirSync", "rmdir") else "update"
            _emit_js(op_m, _eval_js_lit(arg_list[0], js_vars))
    return writes, cmds, dels


def _extract_js_string_field(
    obj_raw: str,
    keys: tuple[str, ...],
    js_vars: dict[str, str] | None = None,
) -> str | None:
    key_pat = "|".join(re.escape(k) for k in keys)
    m = re.search(rf"""(?:["']?(?:{key_pat})["']?)\s*:\s*""", obj_raw)
    if not m:
        m_sh = re.search(rf"(?<![.\w$])({key_pat})\s*(?=[,}}])", _js_quote_mask(obj_raw))
        return (js_vars or {}).get(m_sh.group(1)) if m_sh else None
    pos, n = m.end(), len(obj_raw)
    quote: str | None = None
    esc, depth, end = False, 0, pos
    while end < n:
        c = obj_raw[end]
        if quote:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == quote:
                quote = None
        elif c in ('"', "'", "`"):
            quote = c
        elif c in "{[(":
            depth += 1
        elif c in "}])":
            if depth == 0:
                break
            depth -= 1
        elif c == "," and depth == 0:
            break
        end += 1
    rhs = obj_raw[pos:end].strip()
    if not rhs:
        return None
    val = _eval_js_lit(rhs, js_vars or {})
    if val is not None:
        return val
    if rhs.startswith("`") and "${" in rhs:
        return None
    lit = _extract_balanced_arg(obj_raw, m.end())
    if not lit or len(lit) < 2:
        return None
    if lit[0] == '"':
        try:
            return json.loads(lit)
        except json.JSONDecodeError:
            return lit[1:-1]
    return lit[1:-1]


_CODEX_CALL_PAT = re.compile(
    r"""\btools(?:\.(exec_command|apply_patch|write_stdin)|\[\s*(['"`])(exec_command|apply_patch|write_stdin)\2\s*\]|\[\s*([^\]]+)\s*\])\s*\("""
)


def _extract_codex_exec_calls(raw_code: object) -> list[tuple[str, object]]:
    if not isinstance(raw_code, str):
        return []
    masked_c = _js_quote_mask(raw_code)
    js_vars: dict[str, str] = {}
    js_objs: dict[str, str] = {}
    calls: list[tuple[str, object]] = []

    alias_map: dict[str, str] = {}
    for m_d in re.finditer(r"\{\s*([^}]+)\s*\}\s*=\s*tools\b", masked_c):
        for seg_p in m_d.group(1).split(","):
            seg_p = seg_p.strip()
            orig, alias = (seg_p.partition(":")[0].strip(), seg_p.partition(":")[2].strip()) if ":" in seg_p else (seg_p, seg_p)
            if orig in ("exec_command", "apply_patch", "write_stdin"):
                alias_map[alias] = orig
    for m_a in re.finditer(r"\b(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*tools\.(exec_command|apply_patch|write_stdin)\b", masked_c):
        alias_map[m_a.group(1)] = m_a.group(2)

    def _emit_codex_call(sub_name: str, arg_expr: str) -> None:
        eff_arg = js_objs.get(arg_expr, arg_expr)
        if eff_arg.startswith("{"):
            try:
                parsed_obj = json.loads(eff_arg)
                if sub_name == "write_stdin":
                    ch = str(parsed_obj.get("chars") or "").strip()
                    if ch:
                        sid = str(parsed_obj.get("session_id") or "")
                        calls.append(("exec_command", {"cmd": ch, **({"session_id": sid} if sid else {})}))
                else:
                    calls.append((sub_name, parsed_obj))
                return
            except json.JSONDecodeError:
                pass
            wd = _extract_js_string_field(eff_arg, ("workdir", "cwd", "Cwd"), js_vars)
            sid = _extract_js_string_field(eff_arg, ("session_id",), js_vars)
            if sub_name == "exec_command":
                val = _extract_js_string_field(eff_arg, ("cmd", "command"), js_vars)
                if val is not None:
                    obj: dict[str, str] = {"cmd": val}
                    if wd:
                        obj["workdir"] = wd
                    if sid:
                        obj["session_id"] = sid
                    calls.append(("exec_command", obj))
                else:
                    calls.append(("exec_command", {"cmd": "echo x > $CODEX_DYNAMIC_CMD"}))
            elif sub_name == "write_stdin":
                val = _extract_js_string_field(eff_arg, ("chars",), js_vars)
                if val and val.strip():
                    obj = {"cmd": val.strip()}
                    if sid:
                        obj["session_id"] = sid
                    calls.append(("exec_command", obj))
            elif sub_name == "apply_patch":
                val = _extract_js_string_field(eff_arg, ("patch", "input"), js_vars)
                if val is not None:
                    calls.append(("apply_patch", {"patch": val}))
                else:
                    calls.append(("exec_command", {"cmd": "echo x > $CODEX_DYNAMIC_PATCH"}))
        else:
            eval_arg = _eval_js_lit(eff_arg, js_vars)
            if eval_arg is not None:
                if sub_name == "apply_patch":
                    calls.append(("apply_patch", eval_arg))
                elif sub_name == "exec_command":
                    calls.append(("exec_command", {"cmd": eval_arg}))
                elif sub_name == "write_stdin" and eval_arg.strip():
                    calls.append(("exec_command", {"cmd": eval_arg.strip()}))
            else:
                calls.append(("exec_command", {"cmd": "echo x > $CODEX_DYNAMIC_ARG"}))

    events: list[tuple[int, str, object]] = [(m_v.start(), "assign", m_v) for m_v in _JS_ASSIGN_RE.finditer(masked_c)]
    if "tools" in masked_c:
        for m in _CODEX_CALL_PAT.finditer(raw_code):
            if masked_c[m.start()] != " ":
                events.append((m.start(), "call", m))
        for alias_n, orig_sub in alias_map.items():
            for ma in re.finditer(rf"(?<!\.)\b{re.escape(alias_n)}\s*\(", masked_c):
                events.append((ma.start(), "alias", (orig_sub, ma)))
    events.sort(key=lambda item: item[0])

    for _pos, kind, payload in events:
        if kind == "assign":
            m_v = payload
            assert isinstance(m_v, re.Match)
            vname = m_v.group(1)
            val_raw = _extract_balanced_arg(raw_code, m_v.end())
            if val_raw is None:
                m_id = re.match(r"\s*([A-Za-z_$][A-Za-z0-9_$]*)\s*(?:[;\n,]|$)", raw_code[m_v.end() :])
                val_raw = m_id.group(1) if m_id else None
            if val_raw and val_raw.startswith("{"):
                js_objs[vname] = val_raw
                js_vars.pop(vname, None)
            else:
                lit_v = _eval_js_lit(val_raw, js_vars) if val_raw else None
                if lit_v is not None:
                    js_vars[vname] = lit_v
                    js_objs.pop(vname, None)
                else:
                    js_vars.pop(vname, None)
                    js_objs.pop(vname, None)
        elif kind == "call":
            m = payload
            assert isinstance(m, re.Match)
            sub_name = m.group(1) or m.group(3)
            dyn_key = m.group(4)
            if not sub_name and dyn_key:
                eval_k = _eval_js_lit(dyn_key, js_vars)
                if eval_k in ("exec_command", "apply_patch", "write_stdin"):
                    sub_name = eval_k
                else:
                    calls.append(("exec_command", {"cmd": "echo x > $CODEX_DYNAMIC_TOOL"}))
                    continue
            if not sub_name:
                continue
            arg_expr = _extract_balanced_call_arg(raw_code, m.end())
            if arg_expr:
                _emit_codex_call(sub_name, arg_expr)
        else:
            orig_sub, ma = payload  # type: ignore[misc]
            arg_expr = _extract_balanced_call_arg(raw_code, ma.end())
            if arg_expr:
                _emit_codex_call(orig_sub, arg_expr)

    if "tools" in masked_c and not calls and re.search(r"\b(?:exec_command|apply_patch|write_stdin)\b", masked_c):
        calls.append(("exec_command", {"cmd": "echo x > $CODEX_DYNAMIC_EXEC"}))
    if not calls and re.search(r"\beval\s*\(\s*load\s*\(", raw_code):
        if "*** Begin Patch" in raw_code:
            calls.append(("apply_patch", raw_code))
        for m_ev in re.finditer(r"\beval\s*\(\s*load\s*\([^)]*\)\s*\)\s*\(", raw_code):
            arg_raw = _extract_balanced_arg(raw_code, m_ev.end())
            if not arg_raw:
                continue
            inner = ""
            if arg_raw.startswith('"'):
                try:
                    inner = json.loads(arg_raw)
                except json.JSONDecodeError:
                    inner = arg_raw[1:-1]
            elif arg_raw.startswith(("'", "`")):
                inner = arg_raw[1:-1]
            elif arg_raw.startswith("{"):
                inner = _extract_js_string_field(arg_raw, ("cmd", "command", "patch", "input"), js_vars) or ""
            if inner:
                calls.append(("apply_patch", inner) if "*** Begin Patch" in inner else ("exec_command", {"cmd": inner}))
    return calls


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


def _strip_shell_wrappers(tokens: list[str]) -> list[str]:
    """Strip shell keywords, `VAR=val` prefixes, and command wrappers using the declarative `_WRAPPER_SPEC` table."""
    toks = list(tokens)
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok in ("if", "then", "elif", "else", "do", "while", "until", "!", "done", "fi"):
            i += 1
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tok):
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
    return toks[i:]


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


_SAFE_METADATA_ARG_RE = re.compile(r"^(?:-[A-Za-z0-9-]+|\+[A-Za-z0-9_%:T . -]+)$")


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


def _eval_cmdsubst_for_var(inner: str, shell_vars: dict[str, str]) -> str:
    """Resolve safe/literal command substitutions inside variable RHS while preserving opaque `__DYNAMIC__` for arbitrary commands."""
    s = inner.strip()
    if not s:
        return "__DYNAMIC__"
    uq_s = _strip_quoted_text(s)
    if any(ch in uq_s for ch in (";", "&", "\n", ">", "<")) or "||" in uq_s:
        return "__DYNAMIC__"
    # Allow multi-stage safe metadata pipes like `git describe --tags | tr / - | cut -c1-20`
    if "|" in uq_s:
        stages: list[str] = []
        last = 0
        for idx_p, ch_p in enumerate(uq_s):
            if ch_p == "|":
                stages.append(s[last:idx_p].strip())
                last = idx_p + 1
        stages.append(s[last:].strip())
        if len(stages) >= 2 and _eval_cmdsubst_for_var(stages[0], shell_vars) == "__SAFE_TOKEN__":
            ok_filters = True
            for st_s in stages[1:]:
                st_toks = _shlex_tokens(st_s)
                if not st_toks or Path(st_toks[0]).name not in ("tr", "sed", "cut", "head", "tail", "rev") or "$" in st_s or "`" in st_s:
                    ok_filters = False
                    break
            if ok_filters:
                return "__SAFE_TOKEN__"
        return "__DYNAMIC__"
    if s == "pwd" and "PWD" in shell_vars:
        return shell_vars["PWD"]
    if re.fullmatch(r"git\s+rev-parse\s+--show-toplevel", s) and "GIT_TOPLEVEL" in shell_vars:
        return shell_vars["GIT_TOPLEVEL"]
    mk_toks = _shlex_tokens(s)
    if not mk_toks:
        return "__DYNAMIC__"
    p0 = Path(mk_toks[0]).name
    if p0 == "git" and len(mk_toks) >= 2 and "$" not in s and "`" not in s:
        sub_g = mk_toks[1]
        if (
            re.fullmatch(r"git\s+(?:rev-parse\s+(?:(?:--short(?:=\d+)?|--abbrev-ref)\s+)?HEAD|branch\s+--show-current)", s)
            or (sub_g == "describe" and all(t.startswith("-") or re.fullmatch(r"[A-Za-z0-9_.*/-]+", t) for t in mk_toks[2:]))
            or (sub_g == "config" and not any(t in ("--unset", "--unset-all", "--add", "--replace-all", "--remove-section", "--rename-section") for t in mk_toks[2:]) and len(mk_toks) <= 5)
        ):
            return "__SAFE_TOKEN__"
    if p0 == "mktemp":
        mk_safe = True
        idx_m = 1
        while idx_m < len(mk_toks):
            mt = mk_toks[idx_m]
            if mt == "-p" and idx_m + 1 < len(mk_toks):
                if not SCRATCH_TARGET_RE.match(mk_toks[idx_m + 1]):
                    mk_safe = False
                idx_m += 2
                continue
            if mt.startswith("--tmpdir="):
                td = mt.split("=", 1)[1]
                if td and not SCRATCH_TARGET_RE.match(td):
                    mk_safe = False
            elif mt == "-t" and idx_m + 1 < len(mk_toks):
                idx_m += 2
                continue
            elif not mt.startswith("-") and "/" in mt and not SCRATCH_TARGET_RE.match(mt):
                mk_safe = False
            idx_m += 1
        return "/tmp/__mktemp__" if mk_safe else "__DYNAMIC__"
    if p0 == "basename" and len(mk_toks) == 2 and not mk_toks[1].startswith("-"):
        exp_b = _expand_shell_vars_rich(mk_toks[1], shell_vars)
        if exp_b and exp_b[0] and "$" not in exp_b[0] and "`" not in exp_b[0] and "__DYNAMIC__" not in exp_b[0]:
            bname = Path(_expand_tilde(exp_b[0])).name
            if bname and bname not in (".", ".."):
                return bname
        return "__DYNAMIC__"
    if p0 in ("echo", "printf") and "$" not in s and "`" not in s and len(s) <= 4096:
        lit_out = " ".join(a for a in mk_toks[1:] if a not in ("-n", "-e", "-E")) if p0 == "echo" else _format_printf_args(mk_toks[1:])
        if isinstance(lit_out, str) and lit_out.strip() and "\n" not in lit_out.strip():
            return lit_out.strip()
        return "__DYNAMIC__"
    if p0 == "date" and "$" not in s and "`" not in s:
        if all(_SAFE_METADATA_ARG_RE.fullmatch(arg) and ".." not in arg and "/" not in arg and not arg.startswith("+.") for arg in mk_toks[1:]):
            return "__SAFE_TOKEN__"
        return "__DYNAMIC__"
    if p0 in ("uuidgen", "whoami", "hostname", "uname", "id") and "$" not in s and "`" not in s:
        if all(_SAFE_METADATA_ARG_RE.fullmatch(arg) and ".." not in arg for arg in mk_toks[1:]):
            return "__SAFE_TOKEN__"
    return "__DYNAMIC__"


def _expand_var_rhs_with_subst(v: str, shell_vars: dict[str, str]) -> str:
    """Substitute each `$(...)`/backtick span inside a variable RHS individually so literal prefixes/suffixes (e.g. `/tmp/t-$(date +%s).log`) survive."""
    parts: list[str] = []
    lit_buf: list[str] = []
    i, n = 0, len(v)

    def _flush_lit() -> None:
        if not lit_buf:
            return
        chunk = "".join(lit_buf)
        lit_buf.clear()
        exp = _expand_shell_vars_rich(chunk, shell_vars)
        parts.append(exp[0] if exp else chunk)

    while i < n:
        ch = v[i]
        if ch == "$" and i + 1 < n and v[i + 1] == "(":
            j = _skip_cmd_subst(v, i)
            if j > i + 2 and v[j - 1] == ")":
                _flush_lit()
                parts.append(_eval_cmdsubst_for_var(v[i + 2 : j - 1], shell_vars))
                i = j
                continue
        if ch == "`":
            j = _skip_backtick_subst(v, i)
            if j > i + 1 and v[j - 1] == "`":
                _flush_lit()
                parts.append(_eval_cmdsubst_for_var(v[i + 1 : j - 1], shell_vars))
                i = j
                continue
        lit_buf.append(ch)
        i += 1
    _flush_lit()
    return _expand_tilde("".join(parts))


def _consume_var_assignments(
    raw_toks: list[str],
    shell_vars: dict[str, str],
    raw_seg: str = "",
) -> bool:
    """Record pure `VAR=val`, `export VAR=val`, `VAR=$(mktemp ...)`, and multi-var assignments."""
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
        if "$(" not in unq_v and "`" not in unq_v:
            toks_v = _shlex_tokens(raw_v) if (raw_seg and ("'" in raw_v or '"' in raw_v or "\\" in raw_v)) else [raw_v]
            val_s = toks_v[0] if toks_v else ""
            exp_vals = _expand_shell_vars_rich(val_s, shell_vars)
            shell_vars[k] = _expand_tilde(exp_vals[0]) if exp_vals else val_s
        else:
            shell_vars[k] = _expand_var_rhs_with_subst(unq_v, shell_vars)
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


def _expand_tokens_with_wordsplit(
    seg_no_redir: str,
    raw_toks: list[str],
    shell_vars: dict[str, str],
) -> list[str]:
    """Expand `$VAR` across tokens with POSIX single-quote preservation and unquoted word-splitting."""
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
    for tok in raw_toks:
        m_exact = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", tok)
        if m_exact and m_exact.group(1) in unquoted_vars and m_exact.group(1) in eff_vars:
            val = eff_vars[m_exact.group(1)]
            if any(ch.isspace() for ch in val):
                out.extend(_expand_tilde(p) for p in _shlex_tokens(val))
                continue
        if "$" in tok and not eff_vars:
            out.append(_expand_tilde(tok))
            continue
        for ev in _expand_shell_vars_rich(tok, eff_vars):
            out.append(_expand_tilde(ev))
    return out


def _format_printf_args(args: list[str]) -> str | None:
    """Format POSIX `printf` with cyclic format-string reuse across multiple operands."""
    if not args:
        return ""
    fmt = args[0].replace("\\n", "\n").replace("\\t", "\t")
    if len(args) == 1:
        return fmt
    if "%" not in fmt:
        return " ".join(args)
    specs = re.findall(r"%(?:%|[-+#0 ]*\d*(?:\.\d+)?([diuoxXfFeEgGcsp]))", fmt)
    conv_specs = [sp for sp in specs if sp]
    if not conv_specs:
        return fmt.replace("%%", "%")
    raw_vals = args[1:]
    out_parts: list[str] = []
    idx = 0
    while idx < len(raw_vals) or idx == 0:
        chunk: list[object] = []
        for sp in conv_specs:
            val_s = raw_vals[idx] if idx < len(raw_vals) else ("0" if sp in "diuoxXfFeEgG" else "")
            idx += 1
            try:
                chunk.append(int(val_s, 0) if sp in "diuoxX" else (float(val_s) if sp in "fFeEgG" else val_s))
            except ValueError:
                return None
        try:
            out_parts.append(fmt % tuple(chunk))
        except (TypeError, ValueError):
            return None
        if idx >= len(raw_vals):
            break
    return "".join(out_parts)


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
        staged_only = any(t in ("--staged", "-S") for t in sub_args) and not any(t in ("--worktree", "-W") for t in sub_args)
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
            if not after_dd and tok.startswith("-"):
                idx += 1
                continue
            pos_rs.append(tok)
            idx += 1
        if not staged_only and not has_non_head_src:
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
    prog = Path(toks[0]).name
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
        for root_s, _dirs, fnames in os.walk(dir_path):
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


# ---- Python AST write/subprocess/delete extractor (no symbolic loop/comprehension VM) ------

def _eval_py_path_expr(node: ast.AST, env: dict[str, str | None]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for p in node.values:
            if isinstance(p, ast.Constant) and isinstance(p.value, str):
                parts.append(p.value)
            elif isinstance(p, ast.FormattedValue):
                parts.append(_eval_py_path_expr(p.value, env) or "__DYN__")
        return "".join(parts)
    if isinstance(node, ast.BinOp):
        lv, rv = _eval_py_path_expr(node.left, env), _eval_py_path_expr(node.right, env)
        if lv is None or rv is None:
            return None
        if isinstance(node.op, ast.Add):
            return lv + rv
        if isinstance(node.op, ast.Div):
            return posixpath.join(lv.replace("\\", "/"), rv.replace("\\", "/"))
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "sys" and node.attr == "executable":
        return "python3"
    if isinstance(node, ast.Call):
        fn = node.func
        fname = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
        if fname in ("Path", "PurePath", "PurePosixPath", "PosixPath", "str") or (fname == "join" and isinstance(fn, ast.Attribute)):
            vals = [_eval_py_path_expr(a, env) for a in node.args]
            if not vals or any(v is None for v in vals):
                return None
            acc = ""
            for v in vals:
                assert v is not None
                acc = posixpath.join(acc, v.replace("\\", "/")) if acc else v.replace("\\", "/")
            return acc
        if fname in ("gettempdir", "mkdtemp", "mktemp"):
            return "/tmp"
        if fname == "expanduser":
            base = _eval_py_path_expr(node.args[0], env) if node.args else (_eval_py_path_expr(fn.value, env) if isinstance(fn, ast.Attribute) else None)
            return _expand_tilde(base) if base is not None else None
        if fname == "home" and isinstance(fn, ast.Attribute):
            return str(Path.home())
    return None


def _is_py_write_mode(mode_str: str | None) -> bool:
    return bool(mode_str and any(ch in mode_str for ch in ("w", "a", "x", "+")))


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
    return not SCRATCH_TARGET_RE.match(expanded)


def extract_python_ast_info(
    code: str,
    cwd: Path | None = None,
    repo_root: Path | None = None,
    shell_extractor: Callable[[str, Path | None], list[tuple[str, str]]] | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, Path | None]], list[str]] | None:
    """Concise Python stdlib AST extractor returning `(write_targets, subprocess_cmds, delete_targets)`."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return None
    env: dict[str, str | None] = {}
    env_secrets: dict[str, set[str]] = {}
    module_aliases: dict[str, str] = {}
    imported_ops: dict[str, str] = {}
    cur_py_cwd = cwd
    cwd_dynamic = False
    writes: list[tuple[str, str]] = []
    sub_cmds: list[tuple[str, Path | None]] = []
    del_targets: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                module_aliases[alias.asname or alias.name.split(".", 1)[0]] = alias.name.split(".", 1)[0]
        elif isinstance(node, ast.ImportFrom) and node.module in ("os", "shutil", "io", "codecs", "subprocess"):
            for alias in node.names:
                imported_ops[alias.asname or alias.name] = f"{node.module}.{alias.name}"

    def _emit_py(mode: str, raw_p: str | None, src_for_dir: str | None = None, *, arg_node: ast.AST | None = None) -> None:
        if raw_p is None:
            if isinstance(arg_node, ast.Name) and arg_node.id in env_secrets:
                for sec_p in sorted(env_secrets[arg_node.id]):
                    writes.append((mode, sec_p))
            writes.append((mode, "<inline-script-write>"))
            return
        p_exp = _expand_tilde(raw_p)
        if cwd_dynamic and not Path(p_exp).is_absolute() and not SCRATCH_TARGET_RE.match(p_exp):
            writes.append((mode, "<inline-script-write>"))
            return
        abs_p = Path(p_exp) if Path(p_exp).is_absolute() else ((cur_py_cwd / p_exp) if cur_py_cwd is not None else Path(p_exp))
        if src_for_dir and (p_exp.endswith("/") or _safe_is_dir(abs_p)):
            abs_p = abs_p / Path(src_for_dir).name
        if _not_scratch_target(str(abs_p), cwd=cur_py_cwd, repo_root=repo_root) or _is_secret_path(str(abs_p)):
            writes.append((mode, str(abs_p) if cur_py_cwd is not None else p_exp))

    def _check_call(call: ast.Call) -> None:
        nonlocal cur_py_cwd, cwd_dynamic
        fn = call.func
        attr = fn.attr if isinstance(fn, ast.Attribute) else ""
        name = fn.id if isinstance(fn, ast.Name) else ""
        raw_mod = fn.value.id if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) else ""
        mod_name = module_aliases.get(raw_mod, raw_mod)
        if name in imported_ops:
            mod_name, attr = imported_ops[name].split(".", 1)

        if name == "open" or (mod_name in ("io", "codecs") and attr == "open"):
            mode_val: str | None = _eval_py_path_expr(call.args[1], env) if len(call.args) >= 2 else "r"
            file_arg: ast.AST | None = call.args[0] if call.args else None
            for kw in call.keywords:
                if kw.arg == "mode":
                    mode_val = _eval_py_path_expr(kw.value, env)
                elif kw.arg in ("file", "filename"):
                    file_arg = kw.value
            if mode_val is None or _is_py_write_mode(mode_val):
                _emit_py("update", _eval_py_path_expr(file_arg, env) if file_arg is not None else None, arg_node=file_arg)
            return
        if mod_name == "os" and attr == "open":
            if not (len(call.args) >= 2 and isinstance(call.args[1], ast.Attribute) and call.args[1].attr == "O_RDONLY"):
                a0 = call.args[0] if call.args else None
                _emit_py("update", _eval_py_path_expr(a0, env) if a0 is not None else None, arg_node=a0)
            return
        if attr == "open" and isinstance(fn, ast.Attribute):
            mode_val = _eval_py_path_expr(call.args[0], env) if call.args else "r"
            for kw in call.keywords:
                if kw.arg == "mode":
                    mode_val = _eval_py_path_expr(kw.value, env)
            if mode_val is None or _is_py_write_mode(mode_val):
                _emit_py("update", _eval_py_path_expr(fn.value, env), arg_node=fn.value)
            return
        if mod_name == "os" and attr == "chdir":
            d_val = _eval_py_path_expr(call.args[0], env) if call.args else None
            if d_val is not None:
                dp = Path(_expand_tilde(d_val))
                cur_py_cwd = dp if (dp.is_absolute() or cur_py_cwd is None) else (cur_py_cwd / dp)
                cwd_dynamic = False
            else:
                cwd_dynamic = True
            return
        if name in ("exec", "eval", "compile", "__import__") or (name == "getattr" and len(call.args) >= 2):
            _emit_py("update", None)
            return
        if attr in ("write_text", "write_bytes", "unlink", "touch", "rmdir") and isinstance(fn, ast.Attribute) and mod_name not in ("os", "shutil"):
            op = "delete" if attr in ("unlink", "rmdir") else "update"
            lv = _eval_py_path_expr(fn.value, env)
            _emit_py(op, lv, arg_node=fn.value)
            if op == "delete" and lv:
                del_targets.append(lv)
            return
        if attr in ("remove", "unlink", "rmdir", "rmtree") and mod_name in ("os", "shutil", ""):
            a0 = call.args[0] if call.args else None
            lv = _eval_py_path_expr(a0, env) if a0 is not None else None
            _emit_py("delete", lv, arg_node=a0)
            if lv:
                del_targets.append(lv)
            return
        if attr in ("rename", "replace", "move", "copy", "copy2", "copyfile", "copytree"):
            if mod_name in ("os", "shutil") and len(call.args) >= 2:
                src_v, dst_v = _eval_py_path_expr(call.args[0], env), _eval_py_path_expr(call.args[1], env)
                if attr in ("rename", "replace", "move") and src_v:
                    _emit_py("delete", src_v, arg_node=call.args[0])
                _emit_py("update", dst_v, src_for_dir=src_v, arg_node=call.args[1])
            elif attr in ("rename", "replace") and len(call.args) == 1 and isinstance(fn, ast.Attribute):
                src_v, dst_v = _eval_py_path_expr(fn.value, env), _eval_py_path_expr(call.args[0], env)
                if src_v is not None:
                    _emit_py("delete", src_v, arg_node=fn.value)
                    _emit_py("update", dst_v, src_for_dir=src_v, arg_node=call.args[0])
            elif mod_name in ("os", "shutil"):
                _emit_py("update", None)
            return
        if (attr == "symlink" and mod_name == "os" and len(call.args) >= 2) or (attr == "symlink_to" and isinstance(fn, ast.Attribute) and call.args):
            src_v = _eval_py_path_expr(call.args[0], env)
            dst_node = call.args[1] if attr == "symlink" else fn.value
            dst_v = _eval_py_path_expr(dst_node, env)
            if src_v and _is_secret_path(src_v):
                writes.append(("update", src_v))
            _emit_py("update", dst_v, arg_node=dst_node)
            return
        if (mod_name == "os" and attr in ("system", "popen")) or (mod_name == "subprocess" and attr in ("run", "Popen", "call", "check_call", "check_output")):
            sub_cwd = cur_py_cwd
            cmd_arg: ast.AST | None = call.args[0] if call.args else None
            for kw in call.keywords:
                if kw.arg == "cwd":
                    cv = _eval_py_path_expr(kw.value, env)
                    if cv is None:
                        _emit_py("update", None)
                        return
                    cp = Path(_expand_tilde(cv))
                    sub_cwd = cp if (cp.is_absolute() or cur_py_cwd is None) else (cur_py_cwd / cp)
                elif kw.arg in ("args", "cmd") and cmd_arg is None:
                    cmd_arg = kw.value
            if cmd_arg is not None:
                cmd_val = _eval_py_path_expr(cmd_arg, env)
                if not cmd_val and isinstance(cmd_arg, (ast.List, ast.Tuple)):
                    parts = [_eval_py_path_expr(el, env) for el in cmd_arg.elts]
                    if parts and all(isinstance(x, str) for x in parts):
                        cmd_val = " ".join(shlex.quote(x) for x in parts if x is not None)
                if cmd_val:
                    sub_cmds.append((cmd_val, sub_cwd))
                    if shell_extractor is not None:
                        writes.extend(shell_extractor(cmd_val, sub_cwd))
                else:
                    _emit_py("update", None)

    def _bind_target(tgt: ast.AST, rhs_node: ast.AST | None) -> None:
        if isinstance(tgt, ast.Name):
            env[tgt.id] = _eval_py_path_expr(rhs_node, env) if rhs_node is not None else None
            env_secrets.pop(tgt.id, None)
            if env[tgt.id] is None and isinstance(rhs_node, ast.IfExp):
                secs = {v for br in (rhs_node.body, rhs_node.orelse) if (v := _eval_py_path_expr(br, env)) and _is_secret_path(v)}
                if secs:
                    env_secrets[tgt.id] = secs
        elif isinstance(tgt, (ast.Tuple, ast.List)):
            if isinstance(rhs_node, (ast.Tuple, ast.List)) and len(tgt.elts) == len(rhs_node.elts):
                for sub_t, sub_v in zip(tgt.elts, rhs_node.elts):
                    _bind_target(sub_t, sub_v)
            else:
                for sub in ast.walk(tgt):
                    if isinstance(sub, ast.Name):
                        env.pop(sub.id, None)
                        env_secrets.pop(sub.id, None)

    def _walk(node: ast.AST) -> None:
        nonlocal cur_py_cwd, cwd_dynamic
        if isinstance(node, ast.Assign):
            _walk(node.value)
            for tgt in node.targets:
                _bind_target(tgt, node.value)
            return
        if isinstance(node, ast.AnnAssign):
            if node.value is not None:
                _walk(node.value)
            _bind_target(node.target, node.value)
            return
        if isinstance(node, ast.AugAssign):
            _walk(node.value)
            if isinstance(node.target, ast.Name):
                env.pop(node.target.id, None)
                env_secrets.pop(node.target.id, None)
            return
        if isinstance(node, ast.ExceptHandler):
            if node.name:
                env.pop(node.name, None)
                env_secrets.pop(node.name, None)
            for s in node.body:
                _walk(s)
            return
        if isinstance(node, (ast.For, ast.AsyncFor)):
            _walk(node.iter)
            for tgt in ast.walk(node.target):
                if isinstance(tgt, ast.Name):
                    env.pop(tgt.id, None)
                    env_secrets.pop(tgt.id, None)
            if isinstance(node.target, ast.Name) and isinstance(node.iter, (ast.List, ast.Tuple, ast.Set)):
                secs = {v for el in node.iter.elts if (v := _eval_py_path_expr(el, env)) and _is_secret_path(v)}
                if secs:
                    env_secrets[node.target.id] = secs
            for s in (*node.body, *node.orelse):
                _walk(s)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                _walk(item.context_expr)
                if item.optional_vars is not None:
                    for tgt in ast.walk(item.optional_vars):
                        if isinstance(tgt, ast.Name):
                            env.pop(tgt.id, None)
                            env_secrets.pop(tgt.id, None)
            for s in node.body:
                _walk(s)
            return
        if isinstance(node, ast.If):
            _walk(node.test)
            saved_env, saved_sec, saved_cwd, saved_dyn = dict(env), {k: set(v) for k, v in env_secrets.items()}, cur_py_cwd, cwd_dynamic
            for s in node.body:
                _walk(s)
            body_env, body_sec, body_cwd, body_dyn = dict(env), {k: set(v) for k, v in env_secrets.items()}, cur_py_cwd, cwd_dynamic
            env.clear()
            env.update(saved_env)
            env_secrets.clear()
            env_secrets.update(saved_sec)
            cur_py_cwd, cwd_dynamic = saved_cwd, saved_dyn
            for s in node.orelse:
                _walk(s)
            for k in set(body_env) | set(env):
                bv, ev = body_env.get(k), env.get(k)
                if bv != ev:
                    secs = {x for x in (bv, ev) if x and _is_secret_path(x)} | body_sec.get(k, set()) | env_secrets.get(k, set())
                    env[k] = None
                    if secs:
                        env_secrets[k] = secs
            if body_cwd != cur_py_cwd or body_dyn or cwd_dynamic:
                cwd_dynamic = True
            return
        if isinstance(node, ast.Call):
            for ch in ast.iter_child_nodes(node):
                _walk(ch)
            _check_call(node)
            return
        for ch in ast.iter_child_nodes(node):
            _walk(ch)

    _walk(tree)
    return writes, sub_cmds, del_targets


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


def _is_interpreter_inline_segment(tokens: list[str]) -> bool:
    if not tokens:
        return False
    prog = Path(tokens[0]).name
    if not INTERPRETER_PROGS_RE.match(prog):
        return False
    rest = tokens[1:]
    if prog.startswith("python"):
        return any(t == "-c" or (t.startswith("-") and not t.startswith("--") and "c" in t[1:]) for t in rest)
    if prog == "node":
        return any(t in ("-e", "--eval", "-p", "--print") for t in rest)
    return any(t in ("-e", "-E", "-r") for t in rest)


def _extract_inline_script_targets(
    text: str, cwd: Path | None = None, repo_root: Path | None = None, is_python: bool = False, _depth: int = 0
) -> list[tuple[str, str]]:
    if len(text) > MAX_SHELL_PARSE_BYTES:
        return [("update", "<inline-script-write>")] if re.search(r"\b(?:open|write_text|writeFileSync|unlink|rmtree|subprocess|child_process)\b", text) else []
    if is_python:
        res = extract_python_ast_info(
            text, cwd=cwd, repo_root=repo_root,
            shell_extractor=lambda c, scwd: extract_shell_write_targets(c, cwd=scwd, repo_root=repo_root, _depth=_depth + 1),
        )
        if res is not None:
            return res[0]
    js_writes, js_cmds, _ = extract_node_script_info(text, cwd=cwd, repo_root=repo_root)
    out = list(js_writes)
    for jc in js_cmds:
        sub_w = extract_shell_write_targets(jc, cwd=cwd, repo_root=repo_root, _depth=_depth + 1)
        if sub_w:
            out.extend(sub_w)
            out.append(("update", "<inline-script-write>"))
    return out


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
) -> None:
    sub = _git_subcommand_with_cwd(tokens, seg_cwd)
    if not sub:
        return
    sub_name, sub_args, git_cwd = sub
    if sub_name == "rm":
        if "--cached" in sub_args:
            return
        for t in _non_flag_args(sub_args):
            emit_fn("delete", t, git_cwd, recurse_delete=True)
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
            for t in sub_args[sub_args.index("--") + 1 :]:
                emit_fn("update", t, git_cwd)
        elif not any(t in ("-b", "-B", "--orphan") for t in sub_args):
            pos_co = _non_flag_args(sub_args)
            if len(pos_co) >= 2:
                for t in pos_co[1:]:
                    emit_fn("update", t, git_cwd)
    elif sub_name in ("update-index", "read-tree", "update-ref", "commit-tree"):
        out.append(("update", "<inline-script-write>"))
    elif sub_name == "reset" and any(t in ("--hard", "--merge", "--keep") for t in sub_args):
        out.append(("update", "<inline-script-write>"))
    elif sub_name == "restore":
        pos_rs, idx_rs, after_dd = [], 0, False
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
            emit_fn("update", t, git_cwd)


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
) -> None:
    """Extract direct write targets for everyday shell commands (obscure tools are reconciled on disk by Stop Git OIDs)."""
    if prog == "tee":
        for t in _non_flag_args(rest):
            if t != "-" and not t.lower().endswith(CAPTURE_SUFFIXES):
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
                    out.append(("delete", "<inline-script-write>"))
                    break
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
    elif prog == "git":
        _extract_git_write_ops(tokens, seg_cwd, input_redirs, seg_hd_ids, hd_by_idx, emit_fn, emit_copy_fn, out)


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
    dest_is_dir_hint = dest_exp.endswith("/") or dest_exp in (".", "..") or len(srcs) > 1 or _safe_is_dir(dest_abs)

    expanded_srcs: list[str] = []
    for s_raw in srcs:
        for s_v in _expand_shell_vars_rich(s_raw, shell_vars):
            bi = _expand_tilde(s_v)
            src_quoted = (s_raw in qv) or (bi in qv)
            if _has_glob_meta(bi) and not _is_literal_bracket_route(bi, quoted=src_quoted):
                ms = _expand_shell_glob(bi, base_cwd)
                expanded_srcs.extend(ms if ms else [bi])
            else:
                expanded_srcs.append(bi)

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
    if is_symlink:
        for src in expanded_srcs:
            link_path = (dest_abs / Path(src).name) if dest_is_dir_hint else dest_abs
            sym_target = Path(_expand_tilde(src))
            res_t = sym_target if sym_target.is_absolute() else (link_path.parent / sym_target)
            if _is_secret_path(str(res_t)):
                out.append(("update", str(res_t)))
        emit_fn("update", dest_exp, base_cwd)
        return
    if dest_is_dir_hint:
        if _not_scratch_target(str(dest_abs), cwd=base_cwd, repo_root=repo_root):
            out.append(("update", str(dest_abs)))
        for src in expanded_srcs:
            src_abs = _resolve_with_cwd(src, base_cwd)
            if _safe_is_dir(src_abs) and (is_recursive or prog_name == "mv"):
                base_dst = dest_abs if (src in (".", "./") or src.endswith(("/.", "/"))) else (dest_abs / src_abs.name if _safe_is_dir(dest_abs) else dest_abs)
                children = _walk_dir_files(src_abs)
                if children is None:
                    out.append(("update", "<inline-script-write>"))
                else:
                    for ch in children:
                        emit_concrete_fn("update", str(base_dst / ch.relative_to(src_abs)), base_cwd)
            elif is_recursive and not _safe_is_file(src_abs):
                if _not_scratch_target(str(dest_abs), cwd=base_cwd, repo_root=repo_root):
                    out.append(("update", "<inline-script-write>"))
            else:
                src_name = Path(src).name
                if src_name and src_name not in (".", ".."):
                    emit_concrete_fn("update", str(dest_abs / src_name), base_cwd, allow_secret_outside=True)
        return
    if len(expanded_srcs) == 1:
        src_abs = _resolve_with_cwd(expanded_srcs[0], base_cwd)
        if _safe_is_dir(src_abs) and (is_recursive or prog_name == "mv"):
            children = _walk_dir_files(src_abs)
            if children is None:
                out.append(("update", "<inline-script-write>"))
            else:
                for ch in children:
                    emit_concrete_fn("update", str(dest_abs / ch.relative_to(src_abs)), base_cwd, allow_secret_outside=True)
            emit_concrete_fn("update", str(dest_abs), base_cwd, allow_secret_outside=True)
            return
        if is_recursive and not _safe_is_file(src_abs):
            emit_concrete_fn("update", str(dest_abs), base_cwd, allow_secret_outside=True)
            if _not_scratch_target(str(dest_abs), cwd=base_cwd, repo_root=repo_root):
                out.append(("update", "<inline-script-write>"))
            return
    emit_concrete_fn("update", str(dest_abs), base_cwd, allow_secret_outside=True)


def extract_shell_write_targets(
    cmd: str,
    cwd: Path | None = None,
    repo_root: Path | None = None,
    *,
    _depth: int = 0,
    segment_sink: list[dict[str, object]] | None = None,
    _folded_map: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Single-source Shell write-effect extractor shared by Guard & Stop (tricky/opaque writes are caught on disk by Stop Git OIDs)."""
    if _depth > 3 or not cmd or not cmd.strip():
        return []
    out: list[tuple[str, str]] = []
    marked, heredocs = _parse_heredocs(cmd)
    hd_by_idx = {hd["idx"]: hd for hd in heredocs}
    folded_map: dict[str, str] = dict(_folded_map) if _folded_map else {}
    cleaned_cmd, folded_map = _fold_large_shell_literals_with_map(marked, _out_map=folded_map)
    cur_cwd = cwd
    cwd_unknown = False
    dir_stack: list[tuple[Path | None, bool]] = []
    shell_vars: dict[str, str] = {"HOME": str(Path.home())}
    if cur_cwd is not None:
        shell_vars["PWD"] = str(cur_cwd)
    if repo_root is not None and _safe_exists(repo_root / ".git"):
        shell_vars["GIT_TOPLEVEL"] = str(repo_root)
    scope_stack: list[tuple[Path | None, bool, list[tuple[Path | None, bool]], dict[str, str]]] = []
    scratch_scripts: dict[str, str] = {}
    cur_quoted_vals: set[str] = set()

    def _emit_concrete(
        mode: str, raw_p: str, base_cwd: Path | None, *, recurse_delete: bool = False, allow_secret_outside: bool = False
    ) -> None:
        if not raw_p:
            return
        if cwd_unknown and not Path(_expand_tilde(raw_p)).is_absolute() and not SCRATCH_TARGET_RE.match(raw_p):
            out.append((mode, "<inline-script-write>"))
            return
        abs_p = _resolve_with_cwd(raw_p, base_cwd)
        if mode == "delete" and _is_ephemeral_or_ignored_path(abs_p, repo_root, is_delete=True):
            return
        if recurse_delete and _safe_is_dir(abs_p):
            if _is_ephemeral_or_ignored_path(abs_p, repo_root, is_delete=True):
                return
            children = _walk_dir_files(abs_p)
            if children is None:
                if _not_scratch_target(str(abs_p), cwd=base_cwd, repo_root=repo_root):
                    out.append((mode, "<inline-script-write>"))
            else:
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
        for cand in _expand_shell_vars_rich(raw_target, shell_vars):
            if not cand:
                continue
            if "__DYNAMIC__" in cand or ("$" in cand and not SCRATCH_TARGET_RE.match(cand)):
                if "__DYNAMIC__" not in cand and _is_secret_path(cand):
                    out.append((mode, cand))
                out.append((mode, "<inline-script-write>"))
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
                if matches is None:
                    out.append((mode, "<inline-script-write>"))
                elif matches:
                    for m_p in matches:
                        _emit_concrete(mode, m_p, base_cwd, recurse_delete=recurse_delete, allow_secret_outside=allow_secret_outside)
                else:
                    if mode == "delete":
                        low_item, base_it = item.lower(), Path(item.lower()).name
                        if not _is_secret_path(item) and not any(s in f"/{low_item}/" for s in ("/specs/", "/openspec/", "/changes/", "/.harness/")) and (
                            low_item.endswith(EPHEMERAL_GLOB_SUFFIXES) or base_it in EPHEMERAL_CLEANUP_DIRS or EPHEMERAL_ARTIFACT_BASENAME_RE.match(base_it)
                        ):
                            continue
                    out.append((mode, "<inline-script-write>"))
            else:
                _emit_concrete(mode, item, base_cwd, recurse_delete=recurse_delete, allow_secret_outside=allow_secret_outside)

    def _emit_copy_or_move(
        prog_name: str, srcs: list[str], dest_raw: str, base_cwd: Path | None, *, is_recursive: bool = False, is_symlink: bool = False
    ) -> None:
        _emit_copy_or_move_target(
            prog_name, srcs, dest_raw, base_cwd, repo_root, shell_vars,
            _emit, _emit_concrete, out, is_recursive=is_recursive, is_symlink=is_symlink, quoted_vals=cur_quoted_vals,
        )

    for seg, enters, exits, sep_after, scope_depth, brace_depth in _iter_shell_segments(cleaned_cmd, folded=True):
        for _ in range(enters):
            scope_stack.append((cur_cwd, cwd_unknown, list(dir_stack), dict(shell_vars)))
        has_env_cwd, saved_env_cwd, cur_quoted_vals, out_start = False, None, set(), len(out)
        try:
            if not seg:
                continue

            seg_hd_ids = re.findall(r"<<HEREDOC_(\d+)", seg) if "<<HEREDOC_" in seg else []
            seg_clean_hd = re.sub(r"<<HEREDOC_\d+", " ", seg) if seg_hd_ids else seg

            for sub_cmd in _extract_cmd_substitutions(seg_clean_hd):
                out.extend(extract_shell_write_targets(sub_cmd, cwd=cur_cwd, repo_root=repo_root, _depth=_depth + 1, _folded_map=folded_map))

            if not _extract_redir_matches(seg, regex=REDIRECT_RE):
                assign_toks = [_unfold_small_literals(t, folded_map) for t in _shlex_tokens(seg_clean_hd)] if folded_map else _shlex_tokens(seg_clean_hd)
                if _consume_var_assignments(assign_toks, shell_vars, raw_seg=seg):
                    if segment_sink is not None and _depth == 0:
                        sink_a_toks = [_unfold_literals(t, folded_map) for t in assign_toks] if folded_map else assign_toks
                        segment_sink.append({"seg": seg, "seg_clean": seg, "sep_after": sep_after, "cwd": cur_cwd, "tokens": sink_a_toks, "writes": out[out_start:], "env_vars": dict(shell_vars), "is_meta": True, "had_false": False, "scope_depth": scope_depth, "brace_depth": brace_depth, "enters": enters, "exits": exits})
                    continue

            if "$'" in seg_clean_hd:
                seg_clean_hd = _decode_ansi_c_quotes(seg_clean_hd)
            seg_clean_hd, hs_texts = _extract_herestring_texts(seg_clean_hd, shell_vars)
            if folded_map and hs_texts:
                hs_texts = [_unfold_literals(h, folded_map) for h in hs_texts]

            unquoted = _strip_quoted_text(seg_clean_hd)
            seg_no_redir = seg_clean_hd
            redir_matches = _extract_redir_matches(seg_clean_hd, regex=REDIRECT_RE, unquoted=unquoted, folded_map=folded_map)
            for m, _ in reversed(redir_matches):
                seg_no_redir = seg_no_redir[: m.start()] + " " + seg_no_redir[m.end() :]

            in_matches_pairs = _extract_redir_matches(seg_no_redir, regex=INPUT_REDIRECT_RE, folded_map=folded_map)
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
                if Path(rt).name == "env":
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
                    seg_env_vars[m_kv.group(1)] = _expand_var_rhs_with_subst(m_kv.group(2), seg_env_vars)

            cur_quoted_vals = _extract_quoted_bracket_vals(seg_no_redir, seg_env_vars, folded_map)
            pre_tokens = _strip_shell_wrappers(raw_seg_toks)
            if folded_map:
                pre_tokens = [_unfold_small_literals(t, folded_map) for t in pre_tokens]
            tokens = _expand_tokens_with_wordsplit(seg_no_redir, pre_tokens, seg_env_vars)
            prog = "." if (tokens and tokens[0] == ".") else (Path(tokens[0]).name if tokens else "")
            rest = tokens[1:] if tokens else []

            # 1. Output redirections
            for _m, target in redir_matches:
                raw_redir_word = _unfold_small_literals(_m.group(1) or "", folded_map) if folded_map else (_m.group(1) or "")
                redir_quoted = _word_suppresses_bracket_glob(raw_redir_word)
                if _m.group(0).lstrip().startswith(">&"):
                    m_fdv = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", target)
                    if m_fdv and (m_fdv.group(1) not in seg_env_vars or re.fullmatch(r"\d+|-", seg_env_vars[m_fdv.group(1)].strip())):
                        continue
                for exp_t in _expand_shell_vars_rich(target, seg_env_vars):
                    if not exp_t:
                        continue
                    exp_tilde = _expand_tilde(exp_t)
                    if "__DYNAMIC__" not in exp_tilde and SCRATCH_TARGET_RE.match(exp_tilde) and not _not_scratch_target(exp_tilde, cwd=seg_cwd, repo_root=repo_root):
                        if seg_hd_ids:
                            scratch_scripts[exp_tilde] = "\n".join(hd_by_idx[i]["body"] for i in seg_hd_ids if i in hd_by_idx)
                        continue
                    if "__DYNAMIC__" not in exp_tilde and _is_output_capture_redirect(seg_clean_hd, tokens, exp_tilde):
                        continue
                    _emit("update", exp_t, seg_cwd, allow_secret_outside=True, quoted=redir_quoted)

            # 2. Stdin payloads (heredocs & here-strings into shell/python/node)
            stdin_payloads: list[str] = list(hs_texts)
            for hd_id in seg_hd_ids:
                hd = hd_by_idx.get(hd_id)
                if hd and HEREDOC_INTERPRETER_RE.match(hd["opener"]):
                    stdin_payloads.append(hd["body"])
            for sp_body in stdin_payloads:
                if prog in SHELL_PROGS:
                    if len(sp_body) > MAX_SHELL_PARSE_BYTES:
                        if re.search(r"(?:>>?|\b(?:rm|mv|cp|sed|tee|patch|touch|unlink|git\s+(?:apply|am|rm|mv|checkout|restore))\b)", sp_body):
                            out.append(("update", "<inline-script-write>"))
                    else:
                        out.extend(extract_shell_write_targets(sp_body, cwd=seg_cwd, repo_root=repo_root, _depth=_depth + 1))
                elif prog.startswith("python") or prog == "node":
                    out.extend(_extract_inline_script_targets(sp_body, cwd=seg_cwd, repo_root=repo_root, is_python=prog.startswith("python"), _depth=_depth))

            # 3. CWD tracking (`cd`, `pushd`, `popd`)
            if prog in ("cd", "pushd"):
                if prog == "pushd":
                    dir_stack.append((cur_cwd, cwd_unknown))
                pos_cd = _non_flag_args(rest)
                if not pos_cd:
                    cur_cwd, cwd_unknown = Path.home(), False
                else:
                    d = pos_cd[0]
                    if d == "-" or "__DYNAMIC__" in d or "$" in d or "$(" in d or "`" in d or (_has_glob_meta(d) and not _is_literal_bracket_route(d, quoted=(d in cur_quoted_vals))):
                        cwd_unknown = True
                    else:
                        cur_cwd, cwd_unknown = _resolve_with_cwd(d, cur_cwd), False
                if cur_cwd is not None and not cwd_unknown:
                    shell_vars["PWD"] = str(cur_cwd)
                if segment_sink is not None and _depth == 0:
                    segment_sink.append({"seg": seg, "seg_clean": seg_clean_hd, "sep_after": sep_after, "cwd": cur_cwd, "tokens": tokens, "writes": out[out_start:], "env_vars": dict(seg_env_vars), "is_meta": True, "had_false": False, "scope_depth": scope_depth, "brace_depth": brace_depth, "enters": enters, "exits": exits})
                continue
            if prog == "popd":
                if dir_stack:
                    cur_cwd, cwd_unknown = dir_stack.pop()
                    if cur_cwd is not None and not cwd_unknown:
                        shell_vars["PWD"] = str(cur_cwd)
                else:
                    cwd_unknown = True
                if segment_sink is not None and _depth == 0:
                    segment_sink.append({"seg": seg, "seg_clean": seg_clean_hd, "sep_after": sep_after, "cwd": cur_cwd, "tokens": tokens, "writes": out[out_start:], "env_vars": dict(seg_env_vars), "is_meta": True, "had_false": False, "scope_depth": scope_depth, "brace_depth": brace_depth, "enters": enters, "exits": exits})
                continue

            # 4. Nested shell scripts (`bash -c`, `eval`, `docker exec`, `find -exec`)
            for nested in _extract_nested_shell_scripts(tokens, folded_map=folded_map):
                out.extend(extract_shell_write_targets(nested, cwd=seg_cwd, repo_root=repo_root, _depth=_depth + 1, _folded_map=folded_map))

            # 5. Direct command write targets
            if tokens:
                _extract_command_write_ops(prog, tokens, rest, seg_cwd, repo_root, input_redirs, seg_hd_ids, hd_by_idx, _emit, _emit_copy_or_move, out)

            # 6. Inline interpreter scripts (`python -c`, `node -e`)
            if _is_interpreter_inline_segment(tokens):
                code_str = seg_clean_hd
                if prog.startswith("python"):
                    for idx_c, tok in enumerate(rest):
                        if (tok == "-c" or (tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:])) and idx_c + 1 < len(rest):
                            code_str = rest[idx_c + 1]
                            break
                elif prog == "node":
                    for idx_e, tok in enumerate(rest):
                        if tok in ("-e", "--eval", "-p", "--print") and idx_e + 1 < len(rest):
                            code_str = rest[idx_e + 1]
                            break
                out.extend(_extract_inline_script_targets(_unfold_literals(code_str, folded_map), cwd=seg_cwd, repo_root=repo_root, is_python=prog.startswith("python"), _depth=_depth))
            elif scratch_scripts and (INTERPRETER_PROGS_RE.match(prog) or prog in SHELL_PROGS or prog in ("source", ".")):
                pos_sc = _non_flag_args(rest)
                sc_key = _expand_tilde(pos_sc[0]) if pos_sc else ""
                if sc_key in scratch_scripts:
                    sc_body = scratch_scripts[sc_key]
                    if prog in SHELL_PROGS or prog in ("source", "."):
                        out.extend(extract_shell_write_targets(sc_body, cwd=seg_cwd, repo_root=repo_root, _depth=_depth + 1))
                    else:
                        out.extend(_extract_inline_script_targets(sc_body, cwd=seg_cwd, repo_root=repo_root, is_python=prog.startswith("python"), _depth=_depth))

            if segment_sink is not None and _depth == 0:
                sink_toks = [_unfold_literals(t, folded_map) for t in tokens] if folded_map else tokens
                segment_sink.append({
                    "seg": seg, "seg_clean": seg_clean_hd, "sep_after": sep_after, "cwd": seg_cwd,
                    "tokens": sink_toks, "writes": out[out_start:], "env_vars": dict(seg_env_vars),
                    "is_meta": False, "had_false": prog == "false",
                    "scope_depth": scope_depth, "brace_depth": brace_depth, "enters": enters, "exits": exits,
                })
        finally:
            if has_env_cwd:
                cur_cwd = saved_env_cwd
            for _ in range(exits):
                if scope_stack:
                    cur_cwd, cwd_unknown, dir_stack, shell_vars = scope_stack.pop()

    normalized_out: list[tuple[str, str]] = []
    for m_op, tgt in out:
        if "$" in tgt and not SCRATCH_TARGET_RE.match(tgt):
            if _is_secret_path(tgt):
                normalized_out.append((m_op, Path(tgt).name))
            normalized_out.append((m_op, "<inline-script-write>"))
        else:
            normalized_out.append((m_op, tgt))
    return normalized_out
