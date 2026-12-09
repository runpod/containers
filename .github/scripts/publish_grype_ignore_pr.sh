#!/usr/bin/env bash
# Opens, updates or closes one PR into develop. The write half of
# .github/workflows/grype-ignore-audit.yml, used for both of its PRs.
#
# No model runs here. What the earlier jobs produced is data: a patch is
# refused unless every path it touches starts with one of ALLOWED_PATHS, and the
# body reaches `gh` through a file. Which branch, whether a PR exists and
# whether to request a review come from the repository's own state.
#
# Two ways to say what the PR should contain:
#   REPLACE_FILE + REPLACE_WITH  the prune PR. The branch is rebuilt from develop
#                 every run, with REPLACE_FILE set to REPLACE_WITH, so it always
#                 says what this week's audit found: a rule that matches again
#                 comes back, and a PR with nothing left to prune is closed.
#   PATCH         the fix PR. Applied on top of the open branch, since the agent
#                 worked on top of it. With AUDIT_JSON set, a deleted ignore rule
#                 that also matches a family the change does not rebuild is
#                 refused: no Grype step would re-check that deletion.
#
# Env:
#   GH_TOKEN      job token: lookups, labels, editing and closing
#   PR_TOKEN      optional; opens the PR and pushes every update to it, so its
#                 checks run each time. Only for PRs no model wrote: without it
#                 the PR (opened with GITHUB_TOKEN) gets its checks once a
#                 person pushes to it, or closes and reopens it, after reading
#                 the diff.
#   BRANCH, LABEL, PR_JSON ({"title", "body"}), ALLOWED_PATHS (space-separated
#   path prefixes), PR_REVIEWER (optional), DRAFT ("true" opens a draft)
set -euo pipefail

: "${GH_TOKEN:?}" "${BRANCH:?}" "${LABEL:?}" "${PR_JSON:?}" "${ALLOWED_PATHS:?}"
PATCH="${PATCH:-}"
REPLACE_FILE="${REPLACE_FILE:-}"
REPLACE_WITH="${REPLACE_WITH:-}"
AUDIT_JSON="${AUDIT_JSON:-}"
PR_TOKEN="${PR_TOKEN:-}"
PR_REVIEWER="${PR_REVIEWER:-}"
DRAFT="${DRAFT:-false}"
IGNORE_FILE=.github/actions/grype/ignore.yaml
BASE="${BASE:-develop}"

# A push made with GITHUB_TOKEN starts no workflow, so with PR_TOKEN set every
# push uses it instead. The empty value drops checkout's header first.
push() {
  if [ -n "$PR_TOKEN" ]; then
    git -c "http.https://github.com/.extraheader=" \
      -c "http.https://github.com/.extraheader=AUTHORIZATION: basic $(printf 'x-access-token:%s' "$PR_TOKEN" | base64 -w0)" \
      push --quiet origin "$@"
  else
    git push --quiet origin "$@"
  fi
}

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

if [ -n "$REPLACE_FILE" ]; then
  : "${REPLACE_WITH:?REPLACE_WITH is required with REPLACE_FILE}"
  wanted="$REPLACE_FILE"
else
  : "${PATCH:?PATCH or REPLACE_FILE is required}"
  if [ ! -s "$PATCH" ]; then
    echo "::notice::${BRANCH}: empty patch, nothing to publish"
    exit 0
  fi
  wanted="$(git apply --numstat "$PATCH" | cut -f3)"
fi
stray="$(printf '%s\n' "$wanted" | outside_allowed)"
if [ -n "$stray" ]; then
  echo "::error::${BRANCH}: changes paths outside '${ALLOWED_PATHS}', refused:"
  printf '%s\n' "$stray" | sed 's/^/  /'
  exit 1
fi

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
gh label create "$LABEL" --color ededed \
  --description "Opened by the weekly Grype ignore audit" >/dev/null 2>&1 || true

# --head is a prefix match; filter on the exact ref.
number="$(gh pr list --head "$BRANCH" --state open --json number,headRefName \
  --jq 'map(select(.headRefName == env.BRANCH))[0] | select(.) | .number')"
if [ -n "$number" ] && ! gh pr view "$number" --json labels --jq '.labels[].name' | grep -qx "$LABEL"; then
  echo "::warning::${BRANCH}: #${number} is open without the ${LABEL} label; leaving it alone"
  exit 0
fi

if [ -n "$number" ]; then
  git fetch --quiet origin "$BRANCH"
  git checkout --force --quiet -B "$BRANCH" FETCH_HEAD
  # Keep it mergeable without force-pushing over anyone's commits. The prune
  # PR overwrites REPLACE_FILE right after, so develop's side of it is fine.
  strategy=()
  [ -n "$REPLACE_FILE" ] && strategy=(-X theirs)
  if ! git merge --quiet --no-edit "${strategy[@]}" "origin/${BASE}"; then
    git merge --abort || true
    echo "::error::${BRANCH}: #${number} conflicts with develop; resolve it by hand"
    exit 1
  fi
else
  # A closed PR leaves its branch behind with unrelated history; drop it.
  if git ls-remote --exit-code --heads origin "$BRANCH" >/dev/null 2>&1; then
    push --delete "$BRANCH"
  fi
  git checkout --force --quiet -B "$BRANCH" "origin/${BASE}"
fi

if [ -n "$REPLACE_FILE" ]; then
  # The branch only ever differs from develop in this file, so writing this
  # week's version makes the whole PR exactly this week's finding.
  cp "$REPLACE_WITH" "$REPLACE_FILE"
  git add -- "$REPLACE_FILE"
elif ! git apply --3way --index "$PATCH"; then
  echo "::error::${BRANCH}: the patch does not apply"
  exit 1
fi

# Re-check the PR as a whole against develop, renames split, before pushing.
applied="$(git diff --cached --name-only --no-renames "origin/${BASE}" | outside_allowed)"
if [ -n "$applied" ]; then
  echo "::error::${BRANCH}: the PR would change paths outside '${ALLOWED_PATHS}':"
  printf '%s\n' "$applied" | sed 's/^/  /'
  exit 1
fi

if [ -n "$AUDIT_JSON" ]; then
  before="$(mktemp)"
  git show "origin/${BASE}:${IGNORE_FILE}" > "$before"
  rebuilt="$(git diff --cached --name-only --no-renames "origin/${BASE}" |
    python3 .github/scripts/plan_families.py --changed-files - 2>/dev/null)"
  if ! python3 .github/scripts/grype_ignore_audit.py check-fix --before "$before" \
      --after "$IGNORE_FILE" --audit "$AUDIT_JSON" --rebuilt "$rebuilt"; then
    echo "::error::${BRANCH}: deletes ignore rules no rebuilt family re-checks; not published"
    exit 1
  fi
fi

if git diff --cached --quiet "origin/${BASE}"; then
  if [ -n "$number" ]; then
    gh pr comment "$number" --body "The latest audit found nothing left to change here; closing." >/dev/null
    gh pr close "$number" --delete-branch >/dev/null
    echo "::notice::${BRANCH}: #${number} closed, nothing left to change"
  else
    echo "::notice::${BRANCH}: nothing to change"
  fi
  exit 0
fi

title="$(jq -r '.title // empty' "$PR_JSON")"
body="$(mktemp)"
jq -r '.body // empty' "$PR_JSON" > "$body"
if [ -z "$title" ] || [ ! -s "$body" ]; then
  echo "::error::${BRANCH}: no usable PR title or body"
  exit 1
fi

if git diff --cached --quiet; then
  echo "::notice::${BRANCH}: already carries these changes"
else
  git commit --quiet -m "$title"
fi
push "$BRANCH"

if [ -n "$number" ]; then
  gh pr edit "$number" --title "$title" --body-file "$body" >/dev/null
  echo "::notice::${BRANCH}: updated #${number}"
  exit 0
fi

draft=()
[ "$DRAFT" = "true" ] && draft=(--draft)
if [ -z "$PR_TOKEN" ]; then
  echo "::notice::opened with GITHUB_TOKEN: no checks run until someone pushes, or closes and reopens it"
fi
url="$(GH_TOKEN="${PR_TOKEN:-$GH_TOKEN}" gh pr create "${draft[@]}" --base "$BASE" \
  --head "$BRANCH" --title "$title" --body-file "$body")"
number="${url##*/}"
gh pr edit "$number" --add-label "$LABEL" >/dev/null
echo "::notice::${BRANCH}: opened ${url}"
if [ -n "$PR_REVIEWER" ]; then
  gh pr edit "$number" --add-reviewer "$PR_REVIEWER" >/dev/null ||
    echo "::warning::could not request a review from ${PR_REVIEWER} on #${number}"
fi
