#!/usr/bin/env bash
# Opens or updates one PR from a patch. The write half of
# .github/workflows/grype-ignore-audit.yml, used for both of its PRs: the
# deterministic prune and the agent's fixes.
#
# No model runs here. The patch and the title/body are data: the patch is
# refused unless every path it touches starts with one of ALLOWED_PATHS, and the
# body reaches `gh` through a file. Which branch, whether a PR exists and
# whether to request a review come from the repository's own state.
#
# Env:
#   GH_TOKEN      job token: lookups, labels, editing an existing PR
#   PR_TOKEN      optional; opens the PR so its checks run. Only for PRs no
#                 model wrote: without it the PR (opened with GITHUB_TOKEN)
#                 gets its checks once a person pushes to it, or closes and
#                 reopens it, after reading the diff.
#   BRANCH        head branch, e.g. grype-ignore-audit/prune
#   LABEL         label marking PRs this workflow owns
#   PATCH         git diff against develop (or against BRANCH when it was open)
#   PR_JSON       {"title": ..., "body": ...}
#   ALLOWED_PATHS space-separated path prefixes the patch may touch
#   PR_REVIEWER   optional reviewer, requested once
#   DRAFT         "true" opens a draft
set -euo pipefail

: "${GH_TOKEN:?}" "${BRANCH:?}" "${LABEL:?}" "${PATCH:?}" "${PR_JSON:?}" "${ALLOWED_PATHS:?}"
PR_TOKEN="${PR_TOKEN:-}"
PR_REVIEWER="${PR_REVIEWER:-}"
DRAFT="${DRAFT:-false}"

if [ ! -s "$PATCH" ]; then
  echo "::notice::${BRANCH}: empty patch, nothing to publish"
  exit 0
fi

# Prints every line of stdin that is not under one of ALLOWED_PATHS.
outside_allowed() {
  local path prefix ok
  while IFS= read -r path; do
    [ -n "$path" ] || continue
    ok=0
    for prefix in $ALLOWED_PATHS; do
      case "$path" in "$prefix"*) ok=1 ;; esac
    done
    [ "$ok" = 1 ] || printf '%s\n' "$path"
  done
}

stray="$(git apply --numstat "$PATCH" | cut -f3 | outside_allowed)"
if [ -n "$stray" ]; then
  echo "::error::${BRANCH}: patch touches paths outside '${ALLOWED_PATHS}', refused:"
  printf '%s\n' "$stray" | sed 's/^/  /'
  exit 1
fi

title="$(jq -r '.title // empty' "$PR_JSON")"
body="$(mktemp)"
jq -r '.body // empty' "$PR_JSON" > "$body"
if [ -z "$title" ] || [ ! -s "$body" ]; then
  echo "::error::${BRANCH}: no usable PR title or body"
  exit 1
fi

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
gh label create "$LABEL" --color ededed \
  --description "Opened by the weekly Grype ignore audit" >/dev/null 2>&1 || true

# --head is a prefix match; filter on the exact ref.
number="$(gh pr list --head "$BRANCH" --state open \
  --json number,headRefName,labels \
  --jq 'map(select(.headRefName == env.BRANCH))[0] | select(.) | .number')"

if [ -n "$number" ]; then
  if ! gh pr view "$number" --json labels --jq '.labels[].name' | grep -qx "$LABEL"; then
    echo "::warning::${BRANCH}: #${number} is open without the ${LABEL} label; leaving it alone"
    exit 0
  fi
  git fetch --quiet origin "$BRANCH"
  git checkout --force --quiet -B "$BRANCH" FETCH_HEAD
  # Keep it mergeable without force-pushing over anyone's commits.
  if ! git merge --quiet --no-edit origin/develop; then
    git merge --abort || true
    echo "::error::${BRANCH}: #${number} conflicts with develop; resolve it by hand"
    exit 1
  fi
else
  # A closed PR leaves its branch behind with unrelated history; drop it.
  if git ls-remote --exit-code --heads origin "$BRANCH" >/dev/null 2>&1; then
    git push --quiet origin --delete "$BRANCH"
  fi
  git checkout --force --quiet -B "$BRANCH" origin/develop
fi

if ! git apply --3way --index "$PATCH"; then
  echo "::error::${BRANCH}: the patch does not apply"
  exit 1
fi

# Re-check what actually landed, renames split, before anything is pushed.
applied="$(git diff --cached --name-only --no-renames | outside_allowed)"
if [ -n "$applied" ]; then
  echo "::error::${BRANCH}: applying the patch reached outside '${ALLOWED_PATHS}':"
  printf '%s\n' "$applied" | sed 's/^/  /'
  exit 1
fi

if git diff --cached --quiet; then
  echo "::notice::${BRANCH}: already carries these changes"
  [ -z "$number" ] || git push --quiet origin "$BRANCH"
  exit 0
fi

git commit --quiet -m "$title"
git push --quiet origin "$BRANCH"

if [ -n "$number" ]; then
  gh pr edit "$number" --title "$title" --body-file "$body" >/dev/null
  echo "::notice::${BRANCH}: updated #${number}"
else
  draft=()
  [ "$DRAFT" = "true" ] && draft=(--draft)
  if [ -z "$PR_TOKEN" ]; then
    echo "::notice::opened with GITHUB_TOKEN: no checks run until someone pushes, or closes and reopens it"
  fi
  url="$(GH_TOKEN="${PR_TOKEN:-$GH_TOKEN}" gh pr create "${draft[@]}" --base develop \
    --head "$BRANCH" --title "$title" --body-file "$body")"
  number="${url##*/}"
  gh pr edit "$number" --add-label "$LABEL" >/dev/null
  echo "::notice::${BRANCH}: opened ${url}"
  if [ -n "$PR_REVIEWER" ]; then
    gh pr edit "$number" --add-reviewer "$PR_REVIEWER" >/dev/null ||
      echo "::warning::could not request a review from ${PR_REVIEWER} on #${number}"
  fi
fi
