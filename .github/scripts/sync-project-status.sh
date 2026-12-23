#!/usr/bin/env bash
# Reconcile a GitHub Project's existing Status field against native planning statuses.
#
# Env: GH_TOKEN, GITHUB_REPOSITORY (owner/name), PROJECT_ID (GraphQL node ID)
# Requires: gh, jq
set -euo pipefail

for name in GH_TOKEN GITHUB_REPOSITORY PROJECT_ID; do
  if [[ -z "${!name:-}" ]]; then
    echo "::error::Missing required environment variable: $name" >&2
    exit 1
  fi
done
for tool in gh jq; do
  command -v "$tool" >/dev/null || { echo "::error::Missing tool: $tool" >&2; exit 1; }
done

# The REST API supplies the native names and their display order.
# Preserve additional options, since removing one can clear existing item values.
NATIVE_JSON=$(gh api --method GET "/repos/$GITHUB_REPOSITORY/planning-statuses")
printf '%s' "$NATIVE_JSON" | jq -e 'type == "array" and length > 0 and all(.[]; (.name | type) == "string")' >/dev/null

FIELD_JSON=$(gh api graphql \
  -f query='
    query($projectId: ID!) {
      node(id: $projectId) {
        ... on ProjectV2 {
          fields(first: 100) {
            nodes {
              ... on ProjectV2SingleSelectField {
                id
                name
                options { id name color description }
              }
            }
          }
        }
      }
    }
  ' \
  -F projectId="$PROJECT_ID")

STATUS_FIELD=$(jq -ce '[.data.node.fields.nodes[] | select(.name == "Status" and .options != null)] | if length == 1 then .[0] else error("Expected exactly one single-select Status field") end' <<< "$FIELD_JSON")
FIELD_ID=$(jq -r '.id' <<< "$STATUS_FIELD")
EXISTING=$(jq -c '.options' <<< "$STATUS_FIELD")

# GitHub's built-in options remain authoritative. "Closed" is an optional
# Project-specific extension for PRs that were closed without being merged.
# All existing options (including their IDs/colors/descriptions) are retained.
OPTIONS=$(jq -cn \
  --argjson native "$NATIVE_JSON" \
  --argjson existing "$EXISTING" '
  def color($n):
    ({"Draft":"GRAY", "Backlog":"GRAY", "Todo":"BLUE",
      "In progress":"YELLOW", "In review":"PURPLE", "Done":"GREEN",
      "Not planned":"RED", "Duplicate":"GRAY", "Closed":"RED"}[$n] // "GRAY");
  def unique_names:
    reduce .[] as $name ([];
      if any(.[]; ascii_downcase == ($name | ascii_downcase))
      then . else . + [$name] end);
  (["Draft"] + ($native | map(.name)) + ["Closed"] + ($existing | map(.name)) | unique_names) as $names
  | [$names[] | . as $name
      | ($existing | map(select((.name | ascii_downcase) == ($name | ascii_downcase))) | first) as $old
      | if $old then
          {id:$old.id, name:$name, color:$old.color, description:($old.description // "")}
        else
          {name:$name, color:color($name), description:""}
        end]
')

# No-op when names, order, colors and descriptions already match. Avoid
# writing the same field repeatedly and perturbing GitHub's option IDs.
if jq -ne --argjson before "$EXISTING" --argjson after "$OPTIONS" '
  ($before | map({name,color,description:(.description // "")})) ==
  ($after | map({name,color,description:(.description // "")}))
' >/dev/null; then
  echo "Status options already synchronized."
  exit 0
fi

# Pass a structured GraphQL variables payload to avoid fragile shell quoting.
REQUEST=$(jq -cn --arg fieldId "$FIELD_ID" --argjson options "$OPTIONS" '{
  query: "mutation($fieldId: ID!, $options: [ProjectV2SingleSelectFieldOptionInput!]!) { updateProjectV2Field(input: {fieldId: $fieldId, singleSelectOptions: $options}) { projectV2Field { ... on ProjectV2SingleSelectField { id options { id name } } } } }",
  variables: {fieldId:$fieldId, options:$options}
}')
RESULT=$(gh api graphql --input - <<< "$REQUEST")
jq -e '.data.updateProjectV2Field.projectV2Field.id != null' <<< "$RESULT" >/dev/null

echo "Synchronized $(jq 'length' <<< "$OPTIONS") Status options:"
jq -r '.[].name | "  - " + .' <<< "$OPTIONS"
