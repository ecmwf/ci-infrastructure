#!/usr/bin/env bash
# SPDX-FileCopyrightText: 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail -f
fail() { echo "::error title=mint-token::$*"; exit 1; }

names=(actions administration checks contents issues pull-requests)
levels=("" "" "" "" "" "")
for pair in $(tr ',' ' ' <<< "$PERMISSIONS"); do
  name="${pair%%:*}" level="${pair#*:}"
  [[ "$level" == read || "$level" == write ]] || fail "'$pair' is not name:read or name:write"
  known=false
  for i in "${!names[@]}"; do
    if [ "${names[$i]}" = "$name" ]; then levels[i]="$level"; known=true; fi
  done
  [ "$known" = true ] || fail "'$name' is not one of: ${names[*]}"
done
# No permission-* at all would give the token every permission of the App.
[ -n "$(printf '%s' "${levels[@]}")" ] || fail "permissions is empty"

repos=()
# Empty `repositories` with `owner` mints on the whole installation.
if [ "${REPOSITORIES//[[:space:]]/}" != "*" ]; then
  for repo in $(tr ',' ' ' <<< "$REPOSITORIES"); do
    case "$repo" in
      "$OWNER"/*) repo="${repo#"$OWNER"/}" ;;
      */*) fail "'$repo' is not a repository of $OWNER" ;;
    esac
    [[ "$repo" =~ ^[A-Za-z0-9_.-]+$ ]] || fail "'$repo' is not a repository name"
    repos+=("$repo")
  done
  [ "${#repos[@]}" -gt 0 ] || fail "repositories is empty"
fi

{
  for i in "${!names[@]}"; do echo "${names[$i]}=${levels[$i]}"; done
  echo "repositories=$(IFS=,; echo "${repos[*]-}")"
} >> "$GITHUB_OUTPUT"
