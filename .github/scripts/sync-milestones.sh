#!/usr/bin/env bash
# Sync repository milestones from a YAML file.
#
# Usage:   .github/scripts/sync-milestones.sh [config-file]
# Env:     GITHUB_REPOSITORY  owner/name (set automatically in Actions; otherwise
#                             the repo of the current directory is used)
#          PRUNE=true         also delete milestones that are NOT in the config
#                             (issues and PRs in them are kept, just un-milestoned)
#          DRY_RUN=true       print what would happen without changing anything
#
# Requires: gh (authenticated), yq (mikefarah v4) and jq.
# Both yq and jq are preinstalled on GitHub-hosted ubuntu runners.

set -euo pipefail

CONFIG="${1:-.github/milestones.yml}"
PRUNE="${PRUNE:-false}"
DRY_RUN="${DRY_RUN:-false}"

for tool in gh yq jq; do
  command -v "$tool" >/dev/null || { echo "::error::'$tool' is required but not installed"; exit 1; }
done
[[ -f "$CONFIG" ]] || { echo "::error::Config file not found: $CONFIG"; exit 1; }

REPO="${GITHUB_REPOSITORY:-$(gh repo view --json nameWithOwner --jq .nameWithOwner)}"
echo "Syncing milestones from $CONFIG to $REPO (prune=$PRUNE, dry-run=$DRY_RUN)"

rows=$(yq -o=json '.' "$CONFIG" | jq -c '(.milestones // [])[]')
# existing milestones (open and closed), one {number,title} object per line
existing=$(gh api "repos/$REPO/milestones?state=all&per_page=100" --paginate | jq -c '.[] | {number, title}')

declare -a wanted=()
errors=0

while IFS= read -r row; do
  [[ -z "$row" ]] && continue
  title=$(jq -r '.title // ""' <<<"$row")
  state=$(jq -r '.state // ""' <<<"$row")
  # due: "" = not set in config, "null" = clear it, otherwise the value
  due=$(jq -r 'if has("due_on") then (.due_on // "null") else "" end' <<<"$row")

  if [[ -z "${title// }" ]]; then
    echo "::error::Entry without a title: $row"; errors=$((errors + 1)); continue
  fi
  if [[ -n "$state" && "$state" != "open" && "$state" != "closed" ]]; then
    echo "::error::Invalid state '$state' for '$title' (expected open or closed)"; errors=$((errors + 1)); continue
  fi
  if [[ -n "$due" && "$due" != "null" ]]; then
    if ! [[ "$due" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}(T[0-9:.]+Z)?$ ]]; then
      echo "::error::Invalid due_on '$due' for '$title' (use \"YYYY-MM-DD\" or a UTC timestamp)"; errors=$((errors + 1)); continue
    fi
    [[ ${#due} -eq 10 ]] && due="${due}T23:59:59Z"
  fi
  if (( ${#wanted[@]} > 0 )) && printf '%s\n' "${wanted[@]}" | grep -Fxiq -- "$title"; then
    echo "::error::Duplicate milestone '$title'"; errors=$((errors + 1)); continue
  fi
  wanted+=("$title")

  # Only fields present in the config are sent; others stay untouched on update.
  body=$(jq -c --arg due "$due" '
    with_entries(select(.key | IN("title", "description", "state", "due_on")))
    | (if has("description") then .description |= (. // "") else . end)
    | (if has("state") and .state == null then del(.state) else . end)
    | (if $due != "" and $due != "null" then .due_on = $due else . end)
  ' <<<"$row")

  number=$(jq -r --arg t "$title" 'select((.title | ascii_downcase) == ($t | ascii_downcase)) | .number' <<<"$existing" | head -n 1 || true)

  if [[ -n "$number" ]]; then
    if [[ "$DRY_RUN" == "true" ]]; then
      echo "[dry-run] update #$number: $body"
    else
      gh api -X PATCH "repos/$REPO/milestones/$number" --input - <<<"$body" >/dev/null
      echo "updated: $title (#$number)"
    fi
  else
    create_body=$(jq -c 'with_entries(select(.value != null))' <<<"$body")
    if [[ "$DRY_RUN" == "true" ]]; then
      echo "[dry-run] create: $create_body"
    else
      gh api -X POST "repos/$REPO/milestones" --input - <<<"$create_body" >/dev/null
      echo "created: $title"
    fi
  fi
done <<<"$rows"

if (( errors > 0 )); then
  echo "::error::$errors invalid entr$([[ $errors -eq 1 ]] && echo y || echo ies) in $CONFIG"
  exit 1
fi

if [[ "$PRUNE" == "true" ]]; then
  while IFS= read -r item; do
    [[ -z "$item" ]] && continue
    number=$(jq -r '.number' <<<"$item")
    title=$(jq -r '.title' <<<"$item")
    if (( ${#wanted[@]} == 0 )) || ! printf '%s\n' "${wanted[@]}" | grep -Fxiq -- "$title"; then
      if [[ "$DRY_RUN" == "true" ]]; then
        echo "[dry-run] delete #$number: $title"
      else
        gh api -X DELETE "repos/$REPO/milestones/$number" >/dev/null
        echo "deleted: $title (#$number)"
      fi
    fi
  done <<<"$existing"
fi

echo "Done: ${#wanted[@]} milestones in config."