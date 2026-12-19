#!/usr/bin/env bash

_is_python311() {
  local cand="$1"
  [[ -n "$cand" && -x "$cand" ]] && "$cand" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null
}

_find_python311() {
  local cand
  if [[ -n "${RUNWELD_PYTHON:-}" ]]; then
    cand="$RUNWELD_PYTHON"
    if [[ ! -x "$cand" ]]; then
      cand=$(command -v "$RUNWELD_PYTHON" 2>/dev/null || true)
    fi
    if _is_python311 "$cand"; then
      printf '%s\n' "$cand"
      return 0
    fi
    echo "RUNWELD_PYTHON=${RUNWELD_PYTHON} is not a runnable Python 3.11+ interpreter" >&2
    return 1
  fi

  local name
  for name in python3 python3.15 python3.14 python3.13 python3.12 python3.11; do
    cand=$(command -v "$name" 2>/dev/null || true)
    if _is_python311 "$cand"; then
      printf '%s\n' "$cand"
      return 0
    fi
  done

  local prev_nullglob=0
  shopt -q nullglob && prev_nullglob=1 || shopt -s nullglob
  local candidates=(
    /opt/homebrew/bin/python3.15
    /opt/homebrew/bin/python3.14
    /opt/homebrew/bin/python3.13
    /opt/homebrew/bin/python3.12
    /opt/homebrew/bin/python3.11
    /opt/homebrew/bin/python3
    /opt/homebrew/opt/python@3.*/libexec/bin/python3
    /opt/homebrew/opt/python@3.*/bin/python3.*
    /usr/local/bin/python3.15
    /usr/local/bin/python3.14
    /usr/local/bin/python3.13
    /usr/local/bin/python3.12
    /usr/local/bin/python3.11
    /usr/local/bin/python3
    /usr/local/opt/python@3.*/libexec/bin/python3
    /usr/local/opt/python@3.*/bin/python3.*
    "$HOME/.local/bin/python3.15"
    "$HOME/.local/bin/python3.14"
    "$HOME/.local/bin/python3.13"
    "$HOME/.local/bin/python3.12"
    "$HOME/.local/bin/python3.11"
    "$HOME/.local/bin/python3"
    "$HOME/.local/share/uv/python"/cpython-3.*/bin/python3.*
  )
  (( prev_nullglob )) || shopt -u nullglob

  for cand in "${candidates[@]}"; do
    case "$(basename "$cand")" in
      python3|python3.[0-9]|python3.[0-9][0-9]) ;;
      *) continue ;;
    esac
    if _is_python311 "$cand"; then
      printf '%s\n' "$cand"
      return 0
    fi
  done

  echo 'Runweld requires Python 3.11 or later (checked python3, python3.15..3.11, Homebrew, or set RUNWELD_PYTHON)' >&2
  return 1
}

install_runweld() (
  set -euo pipefail
  py=$(_find_python311)

  upstream=https://github.com/bmox0/runweld.git
  tag=
  revision=${RUNWELD_REF:-}
  if [[ -z "$revision" ]]; then
    if release=$(curl -fsL -H 'Accept: application/vnd.github+json' https://api.github.com/repos/bmox0/runweld/releases/latest); then
      tag=$("$py" -c '
import json, re, sys
try:
    release = json.load(sys.stdin)
    tag = release["tag_name"]
    if release["draft"] is not False or release["prerelease"] is not False or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
        sys.exit(1)
except (KeyError, TypeError, ValueError):
    sys.exit(1)
print(tag)
' <<< "$release") || tag=
    elif redirect=$(curl -fsS -o /dev/null -w '%{redirect_url}' https://github.com/bmox0/runweld/releases/latest) &&
      [[ "$redirect" =~ ^https://github\.com/bmox0/runweld/releases/tag/(v[0-9]+\.[0-9]+\.[0-9]+)$ ]]; then
      tag=${BASH_REMATCH[1]}
    fi
    if [[ -z "$tag" ]]; then
      echo 'Runweld could not resolve the latest stable release. Retry or set RUNWELD_REF to an explicit source.' >&2
      exit 1
    fi
    ref="refs/tags/$tag"
    # GitHub's target_commitish can describe a branch or be unused for an existing tag.
    if ! refs=$(git ls-remote --exit-code -- "$upstream" "$ref" "$ref^{}"); then
      echo "Runweld could not find the published tag $tag." >&2
      exit 1
    fi
    revision=$(awk -v ref="$ref" '$2 == ref {tag = $1} $2 == ref "^{}" {peeled = $1} END {print (peeled ? peeled : tag)}' <<< "$refs")
    if [[ ! "$revision" =~ ^[0-9a-f]{40}$ ]]; then
      echo "Runweld could not resolve the published tag $tag to a Git commit." >&2
      exit 1
    fi
  fi

  runweld_checkout=$(mktemp -d)
  trap 'rm -rf -- "$runweld_checkout"' EXIT
  git -C "$runweld_checkout" init --quiet
  git -C "$runweld_checkout" fetch --quiet --depth 1 --no-tags -- "$upstream" "$revision"
  fetched=$(git -C "$runweld_checkout" rev-parse --verify 'FETCH_HEAD^{commit}')
  if [[ "$revision" =~ ^[0-9a-f]{40}$ && "$fetched" != "$revision" ]]; then
    echo "Runweld fetched $fetched instead of the selected ${tag:+published }commit $revision${tag:+ ($tag)}." >&2
    exit 1
  fi
  git -C "$runweld_checkout" -c core.autocrlf=false checkout --quiet --detach "$fetched"
  if [[ -n "$tag" && "$(cat "$runweld_checkout/VERSION")" != "${tag#v}" ]]; then
    echo "Runweld VERSION does not match the published tag $tag at $fetched." >&2
    exit 1
  fi
  "$py" -B "$runweld_checkout/scripts/install-runweld" "$@"
)

install_runweld "$@"
