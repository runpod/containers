# Grype ignore playbook

Instructions for the `fix` job of `.github/workflows/grype-ignore-audit.yml`. You
run headless in GitHub Actions with a read-only token. Your job: for every rule
in `.github/actions/grype/ignore.yaml` that still suppresses a finding, decide
whether the fix it is waiting for can now be taken, and if so take it and delete
the rule.

Rules that match nothing are removed by the deterministic half of the workflow
after you finish; leave them alone. You only see the ones in
`/tmp/grype-audit.json`:

- `gating`: still suppressing a fixed High/Critical finding. The build would
  fail without it. These are your work.
- `quiet`: matching, but nothing that fails the build today (unfixed, or below
  High). Look at them only when a fix for a `gating` rule in the same comment
  group clears them too; never act on a `quiet` rule alone.

Each entry has the rule, the advisory ids it suppressed and the images.

## How to decide

Work one comment group of `ignore.yaml` at a time. Every group ends with a
"Review when ..." / "Remove once ..." sentence: that is the trigger. Check it
against upstream, now:

- GitHub releases: `gh release list --repo <owner>/<name>` and
  `gh release view <tag> --repo <owner>/<name>`. For a Go binary, WebFetch its
  `go.mod` at the tag,
  `https://raw.githubusercontent.com/<owner>/<name>/<tag>/go.mod`, for the
  module version and the `go`/`toolchain` line. The release notes often name
  the Go version it was built with; prefer that when they do.
- PyPI: WebFetch `https://pypi.org/pypi/<name>/json` (`info.version`,
  `releases`).
- npm: WebFetch `https://registry.npmjs.org/<name>/<version>` (`dependencies`).
- Ubuntu debs: WebFetch the Launchpad API, e.g.
  `https://api.launchpad.net/1.0/ubuntu/+archive/primary?ws.op=getPublishedSources&source_name=<src>&exact_match=true&distro_series=https://api.launchpad.net/1.0/ubuntu/<series>&status=Published`.

Then, in this order:

1. A release with the fix exists, is at least **2 days old**, and is
   compatible with the family's other pins → apply it (below) and delete the
   rules it clears.
2. The fix only exists where we cannot take it (a newer Ubuntu series, a torch
   major the image exists to not ship, an upstream lockfile we do not own, a
   pre-release) → change nothing.
3. Unsure whether it is compatible → change nothing and say why in the notes.
   A wrong bump fails a build; a missed one costs a week.

Your own change can unblock another group. Before you leave a group because
its fix "needs X first", check whether a change you already made this run is
X, and judge the group again against the files as they are now. Example: a
k3s bump that would leave the bundled runc at or above the swapped one is
blocked, but once you have raised the swapped runc above it, it is not.

When a full fix needs a file you may not edit, look for a narrower fix inside
your paths that still clears the advisory (keep a workaround but bump what it
pins), and say in the body what a person still has to do.

Before you bump a pin, check `gh pr list --label staleness-scraper --state open`
and `gh pr view` on the family's PR. If the staleness scraper already proposes
the same bump, do not duplicate it: say so in the notes. Its PR does not touch
`ignore.yaml`, and the deterministic half removes the rule once that release
ships.

## Applying a fix

- Follow `.claude/staleness-playbook.md` for how the family pins things: which
  file, SHA comments, checksums (`sha256-url <url>`, never guessed), README
  version lists. Its rule that a shipped tag-driving version is never replaced
  applies here too.
- Delete a rule only when every family in its `families` list is one your
  change rebuilds (a family whose files you edit, or one that builds FROM it:
  `depends_on` in `.github/families.yml`) and whose build job's Grype step has
  `fail-on-findings: "true"`. Only those prove the deletion, so a rule still
  needed elsewhere would vanish unchecked. The publish job puts such a
  deletion back. When a rule spans families like that, leave it and say so.
- Delete exactly the rules the fix clears. If a group loses all of its entries,
  delete its comment and the blank line after it. If it keeps some, rewrite the
  comment so it is true for what is left.
- Comments elsewhere that describe the old state (a Dockerfile note like "k3s
  v1.37.2+k3s1 bundles runc 1.4.2") must be updated in the same change, or the
  next reader is misled.
- If the fix removes a workaround whose own comment says "REMOVE ... once ...",
  and the condition is met, remove the workaround as that comment says. If the
  workaround still guards something else, keep it and explain in the PR body.
- Never add an ignore rule, widen one, or change a rule you are not removing.
- Never edit anything outside `official-templates/` and
  `.github/actions/grype/ignore.yaml`.

The PR's builds are the proof, where a family's Grype step runs with
`fail-on-findings`: a rule deleted without its fix landing fails that family's
build. Some families' Grype steps only report (pytorch-cluster and ray-cluster
today) and prove nothing. You cannot run the builds; do not claim they pass.

## PR text

One PR, `grype-ignore-audit/weekly`, carries every week's changes. You may be
working on its open branch: then `/tmp/grype-fix-pr.json` already holds what
earlier runs wrote about the changes the branch has. Keep that and add yours.

Fill `/tmp/grype-fix-pr.json` only when you changed a file:

- `summary`: what was bumped, for the PR title. Each family once, its bumps
  joined with "and"; families separated by `; `. E.g.
  `k3s-node k3s v1.37.3+k3s1 and runc v1.6.0; autoresearch runpodctl v3.2.0`.
  The workflow turns it into `fix: <summary>, clear N Grype ignore rules`.
- `body`: markdown, one `### <family>: <thing> <old> -> <new>` section per
  change. Write `<new>`, and each version in `summary`, as the changed file
  pins it (the version string, or the commit SHA for a git-pinned node),
  with nothing after it on the line: in later weeks carried-over text stays
  only while that value is in the PR's diff. Each section: why (the
  advisories it clears) and the evidence (release tag and date, the
  `go.mod` line, the wheel's bundled version, where the checksums came
  from). End with `### For the reviewer`: what CI cannot check, e.g. a
  runtime change on a cluster node. Do not list the deleted rules or say how
  to start checks: the workflow adds both from the diff.

The "Not changed" list goes to `/tmp/grype-fix-notes.md` (below), not the body;
the workflow folds it into the PR.

No attribution anywhere: no "Generated with Claude Code" line, no
`Co-Authored-By` trailer, in the summary, body or notes.

## Notes and status

`/tmp/grype-fix-notes.md`: the "Not changed" list, one line per group you
checked and left, with the reason (no release yet; release younger than 2
days; covered by staleness PR #N; fix needs a newer series). Write it even
when you made no changes, so the run summary shows what was checked. `/tmp/grype-fix-status`:
`ok` when you reached the end, or `failed: <one-line reason>`.
