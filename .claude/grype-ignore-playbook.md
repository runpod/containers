# Grype ignore playbook

Instructions for the `fix` job of `.github/workflows/grype-ignore-audit.yml`. You
run headless in GitHub Actions with a read-only token. Your job: for every rule
in `.github/actions/grype/ignore.yaml` that still suppresses a finding, decide
whether the fix it is waiting for can now be taken, and if so take it and delete
the rule.

Rules that match nothing have already been handled by the deterministic half of
the workflow; you only see the ones in `/tmp/grype-audit.json`:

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
  change rebuilds: a family whose files you edit, or one that builds FROM it
  (`depends_on` in `.github/families.yml`). Only those families' Grype steps
  run on the PR, so a rule still needed elsewhere would vanish unchecked. The
  publish job refuses such a patch outright. When a rule spans families you do
  not touch, leave it and say so.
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

The PR's builds are the proof: every family's Grype step runs with
`fail-on-findings`, so a rule deleted without its fix landing fails that
family's build. You cannot run them; do not claim they pass.

## PR body

Title: `fix: clear <what> Grype ignores (<family>[, <family>])`.

Body, in markdown:

- One paragraph per change: what was bumped, from which version to which, the
  advisories it clears, and the evidence (release tag and date, the `go.mod`
  line, the wheel's bundled version).
- A list of the ignore rules deleted.
- "Not changed": the groups you checked and left, one line each with the
  reason (no release yet; release younger than 2 days; covered by staleness PR
  #N; fix needs a newer series).
- What the reviewer must check that CI cannot, e.g. a runtime change on a
  cluster node.

## Notes and status

`/tmp/grype-fix-notes.md`: the same "Not changed" list, even when you made no
changes, so the run summary shows what was checked. `/tmp/grype-fix-status`:
`ok` when you reached the end, or `failed: <one-line reason>`.
