#!/usr/bin/env bash
# Sync repository labels from a YAML file (standalone labels + grouped labels).
#
# Usage:   .github/scripts/sync-labels.sh [config-file]
# Env:     GITHUB_REPOSITORY  owner/name (set automatically in Actions; otherwise
#                             the repo of the current directory is used)
#          PRUNE=true         also delete labels that are NOT in the expanded config
#          DRY_RUN=true       print what would happen without changing anything
#
# Requires: gh (authenticated), yq (mikefarah v4) and jq.
# Both yq and jq are preinstalled on GitHub-hosted ubuntu runners.

set -euo pipefail

CONFIG="${1:-.github/labels.yml}"
PRUNE="${PRUNE:-false}"
DRY_RUN="${DRY_RUN:-false}"
DEFAULT_COLOR="ededed"

for tool in gh yq jq; do
  command -v "$tool" >/dev/null || { echo "::error::'$tool' is required but not installed"; exit 1; }
done
[[ -f "$CONFIG" ]] || { echo "::error::Config file not found: $CONFIG"; exit 1; }

REPO="${GITHUB_REPOSITORY:-$(gh repo view --json nameWithOwner --jq .nameWithOwner)}"
echo "Syncing labels from $CONFIG to $REPO (prune=$PRUNE, dry-run=$DRY_RUN)"

# Expand the config into one JSON object per label:
#   - entries under `labels:` pass through unchanged
#   - each entry under a group's `labels:` becomes "<type><separator><name>"
#     and inherits the group's color unless it sets its own
# shellcheck disable=SC2016
EXPAND='
  (.labels // [])[],
  ((.groups // [])[] | . as $g
    | if ($g.type // "") == "" then error("a group is missing its \"type\"") else . end
    | ($g.labels // [])[]
    | if (.name // "") == "" then error("a label in group \"\($g.type)\" is missing its name") else . end
    | {
        name: "\($g.type)\($g.separator // ":")\(.name)",
        color: (.color // $g.color // ""),
        description: (.description // "")
      })
'
rows=$(yq -o=json '.' "$CONFIG" | jq -c "$EXPAND")

declare -a wanted=()
errors=0

while IFS= read -r row; do
  [[ -z "$row" ]] && continue
  name=$(jq -r '.name // ""' <<<"$row")
  color=$(jq -r '.color // ""' <<<"$row")
  desc=$(jq -r '.description // ""' <<<"$row")

  color="${color#\#}"
  color="${color:-$DEFAULT_COLOR}"

  if [[ -z "${name// }" ]]; then
    echo "::error::Entry without a name: $row"; errors=$((errors + 1)); continue
  fi
  if ! [[ "$color" =~ ^[0-9a-fA-F]{6}$ ]]; then
    echo "::error::Invalid color '$color' for label '$name' (expected 6 hex digits)"; errors=$((errors + 1)); continue
  fi
  if (( ${#desc} > 100 )); then
    echo "::error::Description of '$name' is ${#desc} characters (max 100)"; errors=$((errors + 1)); continue
  fi
  if (( ${#wanted[@]} > 0 )) && printf '%s\n' "${wanted[@]}" | grep -Fxiq -- "$name"; then
    echo "::error::Duplicate label '$name'"; errors=$((errors + 1)); continue
  fi

  wanted+=("$name")
  if [[ "$DRY_RUN" == "true" ]]; then
    echo "[dry-run] create/update: $name  #$color  $desc"
  else
    # --force updates color and description if the label already exists
    gh label create "$name" --color "$color" --description "$desc" --force --repo "$REPO" >/dev/null
    echo "ok: $name"
  fi
done <<<"$rows"

if (( errors > 0 )); then
  echo "::error::$errors invalid entr$([[ $errors -eq 1 ]] && echo y || echo ies) in $CONFIG"
  exit 1
fi

if [[ "$PRUNE" == "true" ]]; then
  while IFS= read -r existing; do
    [[ -z "$existing" ]] && continue
    # label names are case-insensitive on GitHub
    if ! printf '%s\n' "${wanted[@]}" | grep -Fxiq -- "$existing"; then
      if [[ "$DRY_RUN" == "true" ]]; then
        echo "[dry-run] delete: $existing"
      else
        gh label delete "$existing" --yes --repo "$REPO"
        echo "deleted: $existing"
      fi
    fi
  done < <(gh label list --limit 1000 --json name --jq '.[].name' --repo "$REPO")
fi

echo "Done: ${#wanted[@]} labels in config."