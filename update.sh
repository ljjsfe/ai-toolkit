#!/usr/bin/env bash
# Pull the latest toolkit and reinstall everything, including external components.
#   ./update.sh [claude|codex|agy|both|all] [--replace-legacy] [--no-external] [--guard-mode warn|enforce] [--yes]   (default: all)
# Externals install their latest release. Before installing, this lists what each one changed
# since the last update (needs an authenticated `gh`) and asks to continue; --yes skips the
# question. Read release notes that change behaviour: a release can contradict a toolkit rule,
# which the toolkit then guards rather than pins. Vendored skills (toolkit/vendored.json) arrive
# with `git pull`; they change only when a maintainer runs scripts/vendor_sync.py --update.
{
  set -euo pipefail
  cd "$(dirname "$0")"
  TARGET="all"
  TARGET_SET=0
  YES=0
  NO_EXTERNAL=0
  ARGS=()
  while [ $# -gt 0 ]; do
    a="$1"
    case "$a" in
      claude|codex|agy|both|all)
        if [ "$TARGET_SET" -eq 1 ]; then
          echo "multiple targets specified: $TARGET and $a" >&2
          exit 2
        fi
        TARGET="$a"
        TARGET_SET=1
        ;;
      --yes) YES=1 ;;
      --no-external) NO_EXTERNAL=1; ARGS+=("$a") ;;
      --replace-legacy|--external) ARGS+=("$a") ;;
      --guard-mode=*)
        case "${a#*=}" in auto|warn|enforce) ARGS+=("$a") ;; *) echo "invalid --guard-mode: ${a#*=} (expected warn or enforce)" >&2; exit 2 ;; esac
        ;;
      --guard-mode)
        [ $# -ge 2 ] && [ -n "${2:-}" ] || { echo "missing value for --guard-mode (warn|enforce)" >&2; exit 2; }
        shift
        case "$1" in auto|warn|enforce) ARGS+=("--guard-mode" "$1") ;; *) echo "invalid --guard-mode: $1 (expected warn or enforce)" >&2; exit 2 ;; esac
        ;;
      -*) echo "unknown option: $a" >&2; exit 2 ;;
      *)
        sed -n '2,3p' "$0"
        exit 2
        ;;
    esac
    shift
  done
  if git rev-parse --abbrev-ref '@{u}' >/dev/null 2>&1; then
    git pull --ff-only
  else
    echo "no upstream branch configured; skipping git pull"
  fi
  STAMP="$HOME/.toolkit-last-update"
  SINCE="$(cat "$STAMP" 2>/dev/null || true)"
  if [ "$NO_EXTERNAL" -eq 0 ]; then
    echo "External components: changes since ${SINCE:-the last 30 days}"
    if ! python3 scripts/upstream_drift.py --externals ${SINCE:+--since "$SINCE"}; then
      echo "warning: could not list external changes (offline, unauthenticated, or rate-limited); read their release notes first" >&2
    fi
    if [ "$YES" -eq 0 ]; then
      if [ -t 0 ]; then
        read -r -p "Install these versions? [y/N] " reply
        case "$reply" in y|Y|yes) ;; *) echo "stopped; nothing installed"; exit 1 ;; esac
      else
        echo "no terminal to confirm on: rerun with --yes to install without the review prompt"
        exit 1
      fi
    fi
  fi
  ./install.sh "$TARGET" --apply ${ARGS[@]+"${ARGS[@]}"}
  if [ "$NO_EXTERNAL" -eq 0 ] && [ "$TARGET" = "all" ]; then
    date +%F > "$STAMP"
  fi
  exit 0
}
