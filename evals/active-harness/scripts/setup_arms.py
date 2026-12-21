#!/usr/bin/env python3
"""Prepare isolated arm templates and third-party comparison environments for active-harness evals.

Supports:
  - arm_bare:             empty isolated HOME (zero rules, zero skills, zero hooks)
  - arm_toolkit:          current ai-toolkit installed via `./install.sh all --apply --no-external`
  - arm_external_harness: optional local OpenSpec harness repo via $EVAL_EXTERNAL_HARNESS_REPO
                          + isolated @fission-ai/openspec@1.15.0
  - arm_oss_wondelai:     wondelai/skills negotiation skill pinned at a060189f9381540537d899f44761ed08e5e7fa53
  - arm_old_6vendored:    6 pre-upgrade vendored GTM skills extracted from git commit d2eba23
"""
from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

EVAL_ROOT = Path(__file__).resolve().parent.parent
REPO_ROOT = EVAL_ROOT.parent.parent
CACHE_DIR = EVAL_ROOT / ".cache"
EXTERNAL_HARNESS_REPO_ENV = "EVAL_EXTERNAL_HARNESS_REPO"
EXTERNAL_HARNESS_TAG = os.environ.get("EVAL_EXTERNAL_HARNESS_TAG", "4.1.0")
WONDELAI_SHA = "a060189f9381540537d899f44761ed08e5e7fa53"
OLD_VENDORED_COMMIT = "d2eba23"
OLD_GTM_SKILLS = ("product-marketing", "launch", "onboarding", "signup", "churn-prevention", "referrals")

EXTERNAL_HARNESS_AGENTS_MD = """# Repository Instructions

Follow accepted ADRs, living specs under `openspec/specs/`, and domain terms in `GLOSSARY.md`.
Do not edit production source code during planning-only tasks; surface unresolved decisions for human sign-off.
Run `python3 -m unittest discover -s tests -q` after code changes.
"""


def ensure_openspec_cli() -> Path:
    """Install @fission-ai/openspec@1.15.0 into isolated cache prefix and return its bin dir."""
    prefix = CACHE_DIR / "openspec-1.15.0"
    bin_dir = prefix / "node_modules" / ".bin"
    binary = bin_dir / "openspec"
    if not binary.is_file():
        prefix.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            ["npm", "install", "--prefix", str(prefix), "--no-save", "@fission-ai/openspec@1.15.0"],
            capture_output=True, text=True, check=False,
        )
        if r.returncode != 0 or not binary.is_file():
            raise RuntimeError(f"Failed to install @fission-ai/openspec@1.15.0: {r.stderr[:400]}")
    return bin_dir


def install_external_harness_into_workspace(ws: Path) -> None:
    """Install an external OpenSpec harness (from $EVAL_EXTERNAL_HARNESS_REPO) into workspace ws."""
    repo_env = os.environ.get(EXTERNAL_HARNESS_REPO_ENV, "").strip()
    if not repo_env:
        raise RuntimeError(
            f"Set {EXTERNAL_HARNESS_REPO_ENV} to a local external harness repository path to run arm_external_harness"
        )
    ext_repo = Path(repo_env)
    installer = ext_repo / "scripts" / "install_harness.py"
    if not installer.is_file():
        raise RuntimeError(f"External harness installer not found at {installer}")
    r = subprocess.run(
        [
            sys.executable, str(installer),
            "--source", str(ext_repo),
            "--tag", EXTERNAL_HARNESS_TAG,
            "--target", str(ws),
            "--openspec-config", "overwrite",
        ],
        capture_output=True, text=True, check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(f"install_harness.py failed: {(r.stderr or r.stdout)[:400]}")
    (ws / "AGENTS.md").write_text(EXTERNAL_HARNESS_AGENTS_MD, encoding="utf-8")
    (ws / "CLAUDE.md").write_text("@AGENTS.md\n", encoding="utf-8")


def ensure_toolkit_home() -> Path:
    """Build cached isolated HOME with current ai-toolkit installed via install.sh."""
    home = CACHE_DIR / "home-toolkit"
    if home.exists():
        shutil.rmtree(home)
    home.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, HOME=str(home))
    r = subprocess.run(
        [str(REPO_ROOT / "install.sh"), "all", "--apply", "--no-external"],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(f"install.sh failed for arm_toolkit: {(r.stderr or r.stdout)[:500]}")
    return home


def ensure_wondelai_negotiation_home() -> Path:
    """Fetch pinned wondelai/skills negotiation skill and place it into an isolated arm HOME."""
    src_cache = CACHE_DIR / "wondelai-negotiation-src"
    skill_md = src_cache / "SKILL.md"
    tech_md = src_cache / "references" / "techniques.md"
    if not skill_md.is_file() or not tech_md.is_file():
        src_cache.mkdir(parents=True, exist_ok=True)
        (src_cache / "references").mkdir(parents=True, exist_ok=True)
        for rel, dest in (
            ("negotiation/SKILL.md", skill_md),
            ("negotiation/references/techniques.md", tech_md),
        ):
            url = f"https://raw.githubusercontent.com/wondelai/skills/{WONDELAI_SHA}/{rel}"
            with urllib.request.urlopen(url, timeout=20) as resp:
                dest.write_bytes(resp.read())

    home = CACHE_DIR / "home-wondelai"
    if home.exists():
        shutil.rmtree(home)
    for target in (
        home / ".claude" / "skills" / "negotiation",
        home / ".codex" / "skills" / "negotiation",
        home / ".gemini" / "config" / "skills" / "negotiation",
    ):
        shutil.copytree(src_cache, target)
    return home


def ensure_old_6vendored_home() -> Path:
    """Extract the 6 pre-upgrade vendored GTM skills from git commit d2eba23 into an isolated HOME."""
    home = CACHE_DIR / "home-old-6vendored"
    if home.exists():
        shutil.rmtree(home)
    raw = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", "--format=tar", OLD_VENDORED_COMMIT, "toolkit/product/vendor"],
        capture_output=True, check=True,
    ).stdout
    extract_dir = CACHE_DIR / "old-6vendored-src"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
        tf.extractall(extract_dir, filter="data")
    vendor_root = extract_dir / "toolkit" / "product" / "vendor"
    for skill in OLD_GTM_SKILLS:
        sdir = vendor_root / skill
        if not sdir.is_dir():
            raise RuntimeError(f"Expected old vendored skill {skill} in commit {OLD_VENDORED_COMMIT}")
        for base in (
            home / ".claude" / "skills",
            home / ".codex" / "skills",
            home / ".gemini" / "config" / "skills",
        ):
            shutil.copytree(sdir, base / skill)
    return home


def main() -> int:
    ap = argparse.ArgumentParser(description="Build isolated arm templates/caches for active-harness evals")
    ap.add_argument("--all", action="store_true", help="Prepare all arm caches (toolkit, openspec, wondelai, old6)")
    ap.add_argument("--toolkit", action="store_true")
    ap.add_argument("--openspec", action="store_true")
    ap.add_argument("--wondelai", action="store_true")
    ap.add_argument("--old6", action="store_true")
    args = ap.parse_args()

    out: dict[str, str] = {}
    if args.all or args.toolkit:
        out["arm_toolkit_home"] = str(ensure_toolkit_home())
    if args.all or args.openspec:
        out["openspec_bin"] = str(ensure_openspec_cli())
    if args.all or args.wondelai:
        out["arm_oss_wondelai_home"] = str(ensure_wondelai_negotiation_home())
    if args.all or args.old6:
        out["arm_old_6vendored_home"] = str(ensure_old_6vendored_home())
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
