#!/usr/bin/env bash
# Create an organization-owned GitHub Project and attach organization Issue Fields.
#
# Env:     GH_TOKEN             token with permission to create and update Projects
#          ORGANIZATION         organization login that owns the Project and Issue Fields
#          PROJECT_TITLE_INPUT  optional title (defaults to the repository name)
#          GITHUB_REPOSITORY    repository in owner/name format (set by GitHub Actions)
#          RUNNER_TEMP          temporary directory (set by GitHub Actions)
#          GITHUB_STEP_SUMMARY  workflow step summary path (set by GitHub Actions)
#
# Requires: gh (authenticated) and jq.

set -euo pipefail

if [[ -z "${GH_TOKEN:-}" ]]; then
  echo "::error::Missing GH_PROJECTS_TOKEN secret."
  exit 1
fi

for tool in gh jq; do
  command -v "$tool" >/dev/null || { echo "::error::'$tool' is required but not installed"; exit 1; }
done

# -------------------------------------------------
# Resolve repository and project information
# -------------------------------------------------

REPOSITORY_OWNER="${GITHUB_REPOSITORY%%/*}"
REPOSITORY_NAME="${GITHUB_REPOSITORY#*/}"

PROJECT_TITLE="${PROJECT_TITLE_INPUT:-$REPOSITORY_NAME}"

echo "Repository: $GITHUB_REPOSITORY"
echo "Project title: $PROJECT_TITLE"

# -------------------------------------------------
# Retrieve organization and repository node IDs
# -------------------------------------------------

IDS_JSON=$(gh api graphql \
  -f query='
    query(
      $orgLogin: String!,
      $repoOwner: String!,
      $repoName: String!
    ) {
      organization(login: $orgLogin) {
        id
      }
      repository(owner: $repoOwner, name: $repoName) {
        id
      }
    }
  ' \
  -F orgLogin="$ORGANIZATION" \
  -F repoOwner="$REPOSITORY_OWNER" \
  -F repoName="$REPOSITORY_NAME")

ORGANIZATION_ID=$(jq -er '.data.organization.id' <<< "$IDS_JSON")
REPOSITORY_ID=$(jq -er '.data.repository.id' <<< "$IDS_JSON")

echo "Organization ID: $ORGANIZATION_ID"
echo "Repository ID: $REPOSITORY_ID"

# -------------------------------------------------
# Fetch organization Issue Fields
# -------------------------------------------------

FIELDS_FILE="$RUNNER_TEMP/issue-fields.json"
FIELD_IDS_FILE="$RUNNER_TEMP/issue-field-ids.txt"

gh api \
  --method GET \
  --paginate \
  --slurp \
  "/orgs/${ORGANIZATION}/issue-fields" \
  -F per_page=100 \
  > "$FIELDS_FILE"

jq -er '.[][] | .node_id' "$FIELDS_FILE" > "$FIELD_IDS_FILE"

FIELD_COUNT=$(wc -l < "$FIELD_IDS_FILE" | tr -d ' ')

if [[ "$FIELD_COUNT" -eq 0 ]]; then
  echo "::error::No organization Issue Fields were found."
  exit 1
fi

echo "Found $FIELD_COUNT organization Issue Fields."

# -------------------------------------------------
# Create the organization-owned Project
# -------------------------------------------------

PROJECT_JSON=$(gh api graphql \
  -f query='
    mutation(
      $ownerId: ID!,
      $repositoryId: ID!,
      $title: String!
    ) {
      createProjectV2(
        input: {
          ownerId: $ownerId
          repositoryId: $repositoryId
          title: $title
        }
      ) {
        projectV2 {
          id
          title
          url
        }
      }
    }
  ' \
  -F ownerId="$ORGANIZATION_ID" \
  -F repositoryId="$REPOSITORY_ID" \
  -F title="$PROJECT_TITLE")

PROJECT_ID=$(jq -er '.data.createProjectV2.projectV2.id' <<< "$PROJECT_JSON")
PROJECT_URL=$(jq -er '.data.createProjectV2.projectV2.url' <<< "$PROJECT_JSON")

echo "Created Project: $PROJECT_URL"

# -------------------------------------------------
# Attach organization Issue Fields to the Project
# -------------------------------------------------

while IFS= read -r FIELD_ID; do
  FIELD_NAME=$(gh api graphql \
    -f query='
      mutation(
        $projectId: ID!,
        $issueFieldId: ID!
      ) {
        createProjectV2IssueField(
          input: {
            projectId: $projectId
            issueFieldId: $issueFieldId
          }
        ) {
          projectV2Field {
            ... on ProjectV2Field {
              id
              name
            }
          }
        }
      }
    ' \
    -F projectId="$PROJECT_ID" \
    -F issueFieldId="$FIELD_ID" \
    --jq '.data.createProjectV2IssueField.projectV2Field.name')

  echo "Attached Issue Field: $FIELD_NAME"
done < "$FIELD_IDS_FILE"

# -------------------------------------------------
# Synchronize the default Status field
# -------------------------------------------------

PROJECT_ID="$PROJECT_ID" bash .github/scripts/sync-project-status.sh

# -------------------------------------------------
# Report the result
# -------------------------------------------------

{
  echo "## GitHub Project created successfully"
  echo
  echo "- **Repository:** $GITHUB_REPOSITORY"
  echo "- **Project:** [$PROJECT_TITLE]($PROJECT_URL)"
  echo "- **Issue Fields attached:** $FIELD_COUNT"
  echo "- **Status:** synchronized with repository planning statuses"
} >> "$GITHUB_STEP_SUMMARY"
