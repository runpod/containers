#!/usr/bin/env bash
# Opens, updates or closes the one weekly PR of
# .github/workflows/grype-ignore-audit.yml. No model runs here.
#
# The PR is built on its open branch brought up to BASE (or fresh
# from BASE), in this order:
#   1. the agent's PATCH, if it made one: refused unless every path it touches
#      starts with one of ALLOWED_PATHS, and if it adds or widens an ignore
#      rule (that would make its own fix look proven);
#   2. the audit's unused rules removed from ignore.yaml, by rule, so the agent's
#      edits to the same file stay;
#   3. deletions no rebuilt family's Grype step would re-check put back (an
#      earlier week's deletion can stop being provable when its rule matches
#      again; restoring an ignore rule never breaks a build, so the PR keeps
#      publishing instead of stalling);
#   4. this run's changes re-checked for paths, and the whole diff against
#      BASE through check-fix as a final assertion.
# Title and body come from `grype_ignore_audit.py pr-text`, from that whole
# diff, and reach `gh` through a file. A branch with nothing left to change is
# closed; one that conflicts with BASE is closed and started over from BASE,
# unless a person committed changes to it.
#
# GITHUB_TOKEN may not push a new commit that changes workflow files, and a
# merge commit with BASE usually does. So the branch is rebased onto BASE
# (its commits only touch the allowed paths), or squashed onto it when the
# rebase conflicts, and force-pushed with a lease.
# A branch with people's commits is never rewritten: BASE is merged only
# locally for the checks, and the push carries this run's change alone.
#
# The PR can carry model-written changes, so it is a draft opened with
# GITHUB_TOKEN: its runs wait until a person approves them, pushes to it, or
# closes and reopens it, after reading the diff (docs/RELEASE.md).
#
# Env:
#   GH_TOKEN, BRANCH, LABEL, AUDIT_JSON (from `report`), RUN_URL
#   PATCH, AGENT_JSON ({summary, body}), NOTES  optional; the agent's output
#   PR_REVIEWER  optional
#   BASE         default develop
#   PUBLISH_FRESH  set by the script itself when it starts over
set -euo pipefail

: "${GH_TOKEN:?}" "${BRANCH:?}" "${LABEL:?}" "${AUDIT_JSON:?}" "${RUN_URL:?}"
PATCH="${PATCH:-}"
AGENT_JSON="${AGENT_JSON:-}"
NOTES="${NOTES:-}"
PR_REVIEWER="${PR_REVIEWER:-}"
BASE="${BASE:-develop}"
IGNORE_FILE=.github/actions/grype/ignore.yaml
ALLOWED_PATHS="official-templates/ ${IGNORE_FILE}"
audit_py=.github/scripts/grype_ignore_audit.py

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

has_patch=false
if [ -n "$PATCH" ] && [ -s "$PATCH" ]; then
  has_patch=true
  stray="$(git apply --numstat "$PATCH" | cut -f3 | outside_allowed)"
  if [ -n "$stray" ]; then
    echo "::error::${BRANCH}: the agent's patch changes paths outside '${ALLOWED_PATHS}', refused:"
    printf '%s\n' "$stray" | sed 's/^/  /'
    exit 1
  fi
fi

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
gh label create "$LABEL" --color ededed \
  --description "Opened by the weekly Grype ignore audit" >/dev/null 2>&1 || true

# Closes the open PR and runs again from BASE, since everything on the branch
# can be redone. Commits that change files and are not ours (empty ones only
# start the checks) are a person's work: then the branch is left to them.
people_commits() {
  git log --no-merges --format='%h %an' "origin/${BASE}..${tip}" -- . |
    grep -v ' github-actions\[bot\]$' || true
}
restart() {
  local why="$1" others
  others="$(people_commits)"
  if [ -n "$others" ]; then
    echo "::error::${BRANCH}: #${number} ${why}, and has commits from people; resolve it by hand:"
    printf '%s\n' "$others" | sed 's/^/  /'
    exit 1
  fi
  echo "::warning::${BRANCH}: #${number} ${why}; closing it and starting over from ${BASE}"
  gh pr comment "$number" --body "This branch ${why}, most likely because a change in \`${BASE}\` touched the same lines. Closing it; the run below starts a new PR from \`${BASE}\` and redoes what still applies: ${RUN_URL}" >/dev/null
  gh pr close "$number" --delete-branch >/dev/null
  # Run this script as BASE has it, not as the branch's older copy.
  git checkout --force --quiet --detach "origin/${BASE}"
  exec env PUBLISH_FRESH=1 "$0"
}

number=""
if [ -z "${PUBLISH_FRESH:-}" ]; then
  # --head is a prefix match; filter on the exact ref.
  number="$(gh pr list --head "$BRANCH" --state open --json number,headRefName \
    --jq 'map(select(.headRefName == env.BRANCH))[0] | select(.) | .number')"
fi
if [ -n "$number" ] && ! gh pr view "$number" --json labels --jq '.labels[].name' | grep -qx "$LABEL"; then
  echo "::warning::${BRANCH}: #${number} is open without the ${LABEL} label; leaving it alone"
  exit 0
fi

tip=""
merged=""
if [ -n "$number" ]; then
  git fetch --quiet origin "$BRANCH"
  git checkout --force --quiet -B "$BRANCH" FETCH_HEAD
  tip="$(git rev-parse HEAD)"
  # Every check below sees what lands in BASE. A conflict (usually the
  # staleness scraper bumping the same pin) would otherwise stop every later
  # week, prune half included.
  if [ -z "$(people_commits)" ]; then
    if ! git rebase --quiet "origin/${BASE}"; then
      git rebase --abort || true
      # Replaying commit by commit can conflict where the net change does
      # not (two weeks moved the same pin, BASE took the second value). The
      # fix job merged that net change, so its patch expects it: squash it
      # onto BASE before giving up on the branch.
      git checkout --force --quiet -B "$BRANCH" "origin/${BASE}"
      if ! git merge --squash --quiet "$tip"; then
        restart "conflicts with \`${BASE}\`"
      fi
      git diff --cached --quiet ||
        git commit --quiet -m "chore: carry the earlier weeks' changes onto ${BASE}"
    fi
  else
    if ! git merge --quiet --no-edit "origin/${BASE}"; then
      git merge --abort || true
      restart "conflicts with \`${BASE}\`"
    fi
    merged="$(git rev-parse HEAD)"
  fi
fi
if [ -z "$number" ]; then
  # A closed PR leaves its branch behind with unrelated history; drop it.
  if git ls-remote --exit-code --heads origin "$BRANCH" >/dev/null 2>&1; then
    git push --quiet origin --delete "$BRANCH"
  fi
  git checkout --force --quiet -B "$BRANCH" "origin/${BASE}"
fi

# A patch that no longer applies (develop moved between the jobs) is dropped,
# with its text, so the prune half still goes out; next week's agent redoes it.
if [ "$has_patch" = true ] && ! git apply --3way --index "$PATCH"; then
  echo "::warning::${BRANCH}: the agent's patch does not apply; publishing without it"
  git reset --quiet --hard HEAD
  AGENT_JSON=""
elif [ "$has_patch" = true ]; then
  # Checked against the branch before the patch, so rules a person added on
  # the branch are theirs to keep.
  pre_patch="$(mktemp)"
  git show "HEAD:${IGNORE_FILE}" > "$pre_patch"
  if ! python3 "$audit_py" check-added --before "$pre_patch" --after "$IGNORE_FILE"; then
    echo "::error::${BRANCH}: the agent's patch adds or widens ignore rules, refused"
    exit 1
  fi
fi
python3 "$audit_py" prune-file --audit "$AUDIT_JSON" "$IGNORE_FILE"
git add -- "$IGNORE_FILE"

# Re-check what this run changes, renames split, before pushing. Not the whole
# branch: a reviewer's own commits may touch other paths.
applied="$(git diff --cached --name-only --no-renames HEAD | outside_allowed)"
if [ -n "$applied" ]; then
  echo "::error::${BRANCH}: the PR would change paths outside '${ALLOWED_PATHS}':"
  printf '%s\n' "$applied" | sed 's/^/  /'
  exit 1
fi

before="$(mktemp)"
git show "origin/${BASE}:${IGNORE_FILE}" > "$before"
rebuilt="$(git diff --cached --name-only --no-renames "origin/${BASE}" |
  python3 .github/scripts/plan_families.py --changed-files -)"
python3 "$audit_py" restore --before "$before" --audit "$AUDIT_JSON" --rebuilt "$rebuilt" "$IGNORE_FILE"
git add -- "$IGNORE_FILE"
if ! python3 "$audit_py" check-fix --before "$before" \
    --after "$IGNORE_FILE" --audit "$AUDIT_JSON" --rebuilt "$rebuilt"; then
  echo "::error::${BRANCH}: deletes ignore rules no rebuilt family re-checks; not published"
  exit 1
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

previous="$(mktemp)"
[ -z "$number" ] || gh pr view "$number" --json body --jq .body > "$previous"
text="$(mktemp)"
diff="$(mktemp)"
git diff --cached --no-renames "origin/${BASE}" -- official-templates/ > "$diff"
python3 "$audit_py" pr-text --before "$before" --after "$IGNORE_FILE" \
  --audit "$AUDIT_JSON" --rebuilt "$rebuilt" --diff "$diff" \
  ${AGENT_JSON:+--agent "$AGENT_JSON"} ${NOTES:+--notes "$NOTES"} --previous-body "$previous" \
  --run-url "$RUN_URL" --branch "$BRANCH" > "$text"
title="$(jq -r .title "$text")"
body="$(mktemp)"
# No attribution footer, even if the agent adds one.
jq -r .body "$text" | grep -viE 'generated with \[?claude code|^co-authored-by: .*claude' > "$body" || true

if git diff --cached --quiet; then
  echo "::notice::${BRANCH}: already carries these changes"
else
  git commit --quiet -m "$title"
fi
if [ -n "$merged" ]; then
  # People's branch: this run's change on top of it as it was, not the merge.
  change="$(mktemp)"
  git diff --binary "$merged" HEAD > "$change"
  git checkout --force --quiet -B "$BRANCH" "$tip"
  if [ -s "$change" ] && ! { git apply --3way --index "$change" && git commit --quiet -m "$title"; }; then
    restart "cannot take this week's change without merging \`${BASE}\`"
  fi
  git push --quiet origin "$BRANCH"
elif [ -n "$tip" ]; then
  # Fails, rather than overwrites, if someone pushed since the fetch.
  git push --quiet --force-with-lease="${BRANCH}:${tip}" origin "$BRANCH"
else
  git push --quiet origin "$BRANCH"
fi

if [ -n "$number" ]; then
  gh pr edit "$number" --title "$title" --body-file "$body" >/dev/null
  echo "::notice::${BRANCH}: updated #${number}"
  exit 0
fi

url="$(gh pr create --draft --base "$BASE" --head "$BRANCH" --label "$LABEL" \
  --title "$title" --body-file "$body")"
number="${url##*/}"
echo "::notice::${BRANCH}: opened ${url} (draft; its checks wait for a person to approve them)"
if [ -n "$PR_REVIEWER" ]; then
  gh pr edit "$number" --add-reviewer "$PR_REVIEWER" >/dev/null ||
    echo "::warning::could not request a review from ${PR_REVIEWER} on #${number}"
fi
