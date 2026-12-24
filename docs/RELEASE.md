# Release process

This repository releases its container images automatically using **semantic
versioning derived from [Conventional Commits](https://www.conventionalcommits.org/)**.
There is no manual version file to bump and no manual tagging: versions are
computed from git tags, images are built and pushed by CI, and a GitHub Release
+ git tag are created when a releasable change lands on `main`.

**Every template family has its own version.** `runpod/comfyui` and
`runpod/base` move independently, each with its own tag series
(`comfyui-v1.4.0`, `base-v1.3.2`), and a merge builds and releases only the
families it actually changed, plus the families that build FROM them.

A single **orchestrator** workflow (`release.yml`, "Build and Release") plans
which families a change affects, calls only the build workflows that cover
them (reused via `workflow_call`), and tags + releases each family once its
own build has succeeded.

- [TL;DR](#tldr)
- [Branches and environments](#branches-and-environments)
- [Versioning rules](#versioning-rules)
- [The release flow](#the-release-flow)
- [Image tags you will see](#image-tags-you-will-see)
- [How it works under the hood](#how-it-works-under-the-hood)
- [Maintenance procedures](#maintenance-procedures)
- [Repository requirements](#repository-requirements)
- [Troubleshooting](#troubleshooting)

---

## TL;DR

Work goes `feature → develop → main`. Nothing is released until it reaches
`main`.

1. Open a PR **into `develop`**. **The PR title must be a Conventional Commit**
   (e.g. `feat: add X`): we squash-merge into `develop`, so the title becomes
   the commit subject that the later release reads. For a breaking change use
   `feat!: …` in the title and preferably a `BREAKING CHANGE:` footer in the
   description.
2. CI builds **release-candidate** images for your PR, tagged `X.Y.Z-rc.<PR#>`,
   into the private `runpod/<repo>-dev` repos.
3. Squash-merge into `develop`. CI rebuilds everything that is not yet on
   `main` and publishes it as `X.Y.Z-dev.<PR#>`, still private. No tag, no
   release. Each push gives you the complete set that the next release will
   contain, not just the family you touched.
4. When the batch is ready, open `develop → main` and **merge it with a merge
   commit, not a squash**. For each family the batch touched, CI:
   - computes its next version from its own last tag and the commit types,
   - builds and pushes its public images `X.Y.Z`,
   - creates the tag `<family>-vX.Y.Z` and a GitHub Release whose notes list
     the commits that touched that family, each with its own description.
5. Untouched families are not rebuilt and keep their published version.
6. `ci:` / `chore:` / `docs:` changes release nothing of their own. They can
   still carry out work that an earlier run left unreleased, see below.

---

## Branches and environments

Changes go `feature → develop → main`. The target branch picks the
**env**, and the env picks the Docker Hub repos. Only what targets
`main` is prod; everything else is dev, so nothing that is not headed for
`main` can reach the public repos:

| Event                 | Env     | Repos                              | Tag suffix    | Tag + Release |
| --------------------- | ------- | ---------------------------------- | ------------- | ------------- |
| PR into `develop`, or any branch other than `main` | dev | `runpod/<repo>-dev` (private) | `-rc.<PR#>` | no |
| Push to `develop`     | dev     | `runpod/<repo>-dev` (private)      | `-dev.<PR#>`, or `-dev.<sha7>` for a direct push | no |
| PR into `main`        | prod    | `runpod/<repo>` (public)           | `-rc.<PR#>`   | no            |
| Push to `main`        | prod    | `runpod/<repo>` (public)           | none          | yes           |
| `workflow_dispatch`   | prod from `main`, else dev | as for the env | `-dev` | no |

A PR into `main` is rejected unless it comes from `develop`, `hotfix/*` or
`revert-*` (see [Repository requirements](#repository-requirements)).

- The dev repo of a family is its `image_repo` plus `-dev`
  (`runpod/ubuntu` → `runpod/ubuntu-dev`); `plan_families.py --image-repos
  --include-dev` lists both sets.
- The dev env logs in to Docker Hub through its own OIDC connection
  (`DOCKERHUB_DEV_OIDC_CONNECTIONID`). Smoke tests run on the same Runpod
  account as prod; their pods pull the private images with the registry
  Runpod registry credential named by the repo variable
  `TESTING_REGISTRY_AUTH_NAME`, resolved by name on the testing account.
- A family rebuilt in the same dev run is layered on its parent's `-dev`
  image (`runpod/base-dev:1.4.0-rc.12-…`). When the parent is **not** rebuilt,
  dev layers on the newest `-dev.<N>` in the parent's private repo, which is
  the state of `develop`: the last public release can predate fixes that
  `develop` already carries, and a build on it would be scanned against
  vulnerabilities we have already closed. Only `-dev.<N>` counts, so an open
  PR's `-rc.<N>` is never a parent. The newest is taken by version and then by
  `<N>`, not by push time: re-running an older develop commit republishes an
  older tag today, and push time would then pick up stale content. With no
  such tag yet it falls back to the public release. Prod always uses the
  public release.
- **Merge `feature → develop` with squash** (the PR title is the Conventional
  Commit, as before). **Merge `develop → main` with a merge commit, not
  squash**: the release bump and notes are computed from the individual
  commits, and a squash would fold every `feat:` into the release PR's title.
  Both are enforced, not a convention: the repository rulesets
  `develop: squash only` and `main: merge commit only` leave the merge button
  exactly one method on each branch (see
  [Repository requirements](#repository-requirements)).
- Releases are tagged on main's merge commits, which develop never contains.
  The dev env therefore takes a family's newest tag by version, not the
  newest reachable one, and a push to develop plans from
  `git diff origin/main...HEAD` — everything not on main yet. Merging main
  back into develop (after a hotfix, say) is fine but not required by CI.

---

## Versioning rules

A family's next version is **its own** latest tag plus a bump. The bump is the
highest Conventional Commit type among the commits that touched that family
and are not yet released. On a PR into `develop` that is the PR title, since
the squash makes it the commit; everywhere else it is read from the commits
themselves:

| Commit type                               | Example                          | Bump   | `1.0.7` becomes |
| ----------------------------------------- | -------------------------------- | ------ | --------------- |
| `feat:`                                   | `feat: add comfyui template`     | minor  | `1.1.0`         |
| `fix:` / `perf:`                          | `fix: correct cuda path`         | patch  | `1.0.8`         |
| `feat!:` / any type with `!` in the title, or a `BREAKING CHANGE:` footer | `feat!: drop ubuntu 20.04` | major  | `2.0.0`         |
| `ci:` / `build:` / `chore:` / `docs:` / `refactor:` / `test:` | `ci: speed up build` | none | no release |
| `Revert "…"` (GitHub's Revert button, `git revert`), whatever it reverts, a release included | `Revert "chore: release 2026-11-24 (#265)"` | patch | `1.0.8` |

Notes:

- **Source of truth is the family's git tag** `<family>-vX.Y.Z`, not any file.
  `RELEASE_VERSION` in `official-templates/shared/versions.hcl` is only a
  fallback default for local `docker buildx bake` runs; CI always overrides it.
- Each family has its own series, so versions drift apart: `base-v1.7.0` and
  `comfyui-v1.3.4` can be current at the same time. The bump level is also per
  family: one `develop → main` carrying a `fix:` for comfyui and a `feat:` for
  pytorch-cluster releases `comfyui-v1.4.1` and `pytorch-cluster-v1.3.0`,
  while every other family stays put.
- A family with **no tag yet** starts at exactly `1.0.0` on its first
  releasable change — the bump level is ignored, so a first `feat:` does not
  skip to `1.1.0`.
- A revert is always a patch, a revert of a revert too. To re-land a reverted
  feature, open a `feat: …` PR, don't press Revert on the revert: that ships
  the feature as a patch.
- **Breaking changes:** mark the PR title with `!` (`feat!: …`) and preferably
  add a `BREAKING CHANGE:` footer in the description. If the title has no `!`
  but the description has a proper `BREAKING CHANGE:` / `BREAKING-CHANGE:`
  footer (own line, with a colon), the release is still **major**.

---

## The release flow

```mermaid
flowchart TD
    A[Open PR into develop<br/>title = Conventional Commit] --> B[plan: families this PR touches<br/>+ everything building FROM them]
    B --> B2[RC images X.Y.Z-rc.PR# in runpod/*-dev]
    B2 --> B3{Squash-merge<br/>into develop}
    B3 --> B4[plan: everything not on main yet]
    B4 --> B5[dev images X.Y.Z-dev.PR# in runpod/*-dev<br/>no tag, no release]
    B5 --> C{Merge develop to main<br/>merge commit}
    C -->|feat/fix/breaking| D[plan: families changed since<br/>their own last release tag]
    D --> E[Build & push each planned family<br/>at its own X.Y.Z]
    E --> G{This family built<br/>and tested?}
    G -->|yes| H[tag family-vX.Y.Z<br/>+ GitHub Release]
    G -->|no| I[That family stays unreleased<br/>the others still go out]
    C -->|ci/chore/docs| F[No build, no release]
```

### Planning

`.github/families.yml` describes every family: the paths that feed it, the
families whose published image it builds FROM, the Docker Hub repo it
publishes to, and the workflow that builds it.
`.github/scripts/plan_families.py` turns that into the list of families to
build, in dependency order — a family is selected when one of its paths
changed, and everything that builds FROM a selected family comes along after
it.

### On a pull request

- Plans against the branch the PR targets, builds **release-candidate** images
  for the planned families, tagged `X.Y.Z-rc.<PR#>` — each family at its own
  `X.Y.Z`.
- `X.Y.Z` is the version the merge *would* produce. For a PR into `develop`
  that comes from the PR title, because the squash makes the title the commit:
  a `ci:`/`chore:` PR keeps the family's current version (e.g. `1.3.2-rc.42`),
  no phantom bump. For a PR into `main` the title never lands, so it is read
  from the commits the merge would bring in.
- No git tag or GitHub Release is created.
- The RC tag is reused on every push to the same PR (always the latest build).
- A PR into `develop` (or between two feature branches) publishes into
  `runpod/<repo>-dev`; only a PR into `main` reaches the public repos.

### On push to `develop`

- Plans from `git diff origin/main...HEAD`: **everything not yet on `main`**,
  not just what this push changed, so the private repos hold the set the next
  release will publish rather than one family at a time.
- Being in the plan is not enough to be built: a family whose unreleased
  commits are all `ci:`/`chore:`/`docs:` has `bump=none` and is skipped, the
  same rule as on `main`. A pipeline-only merge into `develop` therefore
  publishes no dev images at all, and the families it skipped keep whatever
  `-dev.<N>` they had.
- Published as `X.Y.Z-dev.<PR#>` into `runpod/<repo>-dev`, where `<PR#>` is
  the PR this push merged. The number names the state of `develop`, not the
  family that changed, so one number pulls a matching set.
- Never creates a tag or a GitHub Release. The version is computed the same
  way as for a release, so it previews what merging to `main` will produce.
- Superseded runs are cancelled rather than queued: a later push rebuilds
  everything the earlier one would have, and no tags are at stake.

#### While a `develop → main` PR is open

That PR's run plans the same families on the same commit, so the push to
`develop` builds nothing (its `plan` is empty) and Harness Unit Tests skip
too; Hadolint-PR skips on the release PR instead, since Hadolint-Push keeps
the Code Scanning results. SonarQube runs on both. This holds only when the
release PR's head is the pushed commit and that commit is **mergeable**: a PR
with a conflict gets no `pull_request` runs, so the push builds and tests as
usual, and so it does when GitHub has not confirmed both within ~35 seconds.
`scheduled-release.yml` reports the run for develop's head the same way: the
release PR's run when there is one, else the push run.

The release PR's run builds the public `-rc.<PR#>` images, then its
`promote-dev` job copies each family whose build and parents passed into
`runpod/<repo>-dev` under the name the push would have used,
`X.Y.Z-dev.<N>-…`, with the cosign signature and SBOM attestations (one per
platform for a multi-platform image such as `k3s-node`). Families
with `bump=none` are not copied, as on a push. The copies differ from a push
build in three ways:

- They are built from the PR's merge commit (`develop` merged into `main`),
  not the `develop` head. The trees match unless `main` carries something
  `develop` does not, such as a hotfix not merged back.
- A family not rebuilt in the run is layered on its **public** release, not
  the newest `-dev.<N>`, and a rebuilt parent is its public `-rc.<PR#>`.
- The `org.opencontainers.image.version` label reads `X.Y.Z-rc.<PR#>`.

`promote-dev` is not a required check: if it fails, the `-dev` repos lag one
batch until the next push after the release PR closes.

### On merge to `main` (release)

- Only happens when the merge brings in `feat`/`fix`/`perf`/breaking commits.
  Merge `develop → main` with a **merge commit**: history simplification
  prunes it from each family's path-scoped log and exposes the individual
  commits, which is what the bump and the notes are computed from. A squash
  would collapse them into the release PR's own title.
- Planning here does **not** use the push diff. Each family is compared
  against **its own last release tag**, so anything still unreleased is picked
  up — including changes from a run that failed, or from a queued run that
  GitHub dropped when a third push arrived.
- Each planned family is built, pushed at its own `X.Y.Z`, then tagged
  `<family>-vX.Y.Z` with a GitHub Release. A family is released only if its
  own `build-<family>` / `test-<family>` jobs succeeded (every matrix leg),
  and so did those of every family it builds FROM that was rebuilt in the
  same run: pytorch is held back when `test-base` fails, since its image sits
  on that untested base. Other families in the same workflow are not held
  back. A family left unreleased is planned again on the next push.
- The release body is built from the commits that touched **this family**
  (or what it builds FROM) since its previous tag: one `###` section per
  commit with its subject and the squash description that came with it, then a compare link against that
  family's previous tag. A release can carry several changes, so the newest
  squash description alone would describe the wrong one. GitHub's own note
  generation is not used either: it compares against the newest release in
  the repo, which for a per-family tag belongs to some other family.
- Pushes to `main` are **serialized** (workflow `concurrency`), so two merges
  landing close together can't race for the same version. Pushes to `develop`
  are not: they create no tags, so the newest run simply wins.

### Manual run (`workflow_dispatch`)

- Builds every family with a `-dev` suffix (e.g. `1.1.0-dev`) — into the
  public repos when run from `main`, into `runpod/<repo>-dev` from any other
  branch.
- Never creates a tag or release. Useful for testing pipeline changes, since
  pipeline-only edits do not trigger builds automatically (see below).

---

## Image tags you will see

For the version `1.1.0` as an example:

| Context            | Suffix        | Example tag                                  |
| ------------------ | ------------- | -------------------------------------------- |
| Release (`main`)   | none          | `runpod/base:1.1.0-ubuntu2404`               |
| PR into `main`     | `-rc.<PR#>`   | `runpod/base:1.1.0-rc.42-ubuntu2404`         |
| PR into `develop`  | `-rc.<PR#>`   | `runpod/base-dev:1.1.0-rc.42-ubuntu2404`     |
| Push to `develop`  | `-dev.<PR#>`  | `runpod/base-dev:1.1.0-dev.42-ubuntu2404` (PR #42 merged) |
| Direct push to `develop` | `-dev.<sha7>` | `runpod/base-dev:1.1.0-dev.1a2b3c4-ubuntu2404` |
| Manual dispatch    | `-dev`        | `runpod/base:1.1.0-dev-ubuntu2404` (from `main`; `runpod/base-dev` otherwise) |

Image repositories: one per template family, listed in `.github/families.yml`
(`python3 .github/scripts/plan_families.py --image-repos`).

---

## How it works under the hood

| File                                             | Role                                                                 |
| ------------------------------------------------ | -------------------------------------------------------------------- |
| `.github/families.yml`                           | The family graph: paths, `depends_on`, `image_repo`, `workflow`. Single source of truth for what exists and what feeds it. |
| `.github/scripts/plan_families.py`               | Turns a diff (or each family's last tag) into the families to build, in dependency order. Also answers which workflows to call and which repos we publish to. |
| `.github/workflows/release.yml`                  | **Orchestrator** ("Build and Release"). Owns all triggers, plans the families (`plan` job), calls only the build workflows it needs, and creates one `<family>-vX.Y.Z` tag + Release per family. |
| `.github/actions/compute-version/action.yml`     | For one family: its next version, suffix, `previous-version`, and the `should-build` / `should-release` flags, from its own tag series + the commit type. |
| `.github/workflows/base.yml`                     | **Reusable** (`workflow_call`). Covers base, pytorch, pytorch-cluster, ray-cluster, autoresearch, blender, burn, filebrowser; builds the ones in the plan. |
| `.github/workflows/sandbox.yml`                  | **Reusable**. Covers sandbox-ubuntu, sandbox-openclaw, sandbox-harbor, sandbox-browser. |
| `.github/workflows/rocm.yml`, `comfyui.yml`, `k3s-node.yml` | **Reusable**. One family each. |
| `.github/actions/prepull-base-images/action.yml` | Pulls each target's `BASE_IMAGE` with crane into an OCI layout and hands bake an override file, because BuildKit's own pull of multi-GB bases intermittently fails mid-layer. Resolves the same bake files as the build step, so the parent variables live on the **job**, not on either step. |
| `.github/workflows/branch-policy.yml`            | Fails a PR into `main` from anything but `develop`, `hotfix/*` or `revert-*`. No `paths:` filter, so it is the check to require. |
| `.github/actions/check-pr-source/action.yml`     | The rule itself: allowed source branches, the fork check, the proof that a `hotfix/*` branch really was cut off `main`, and Conventional subjects on `hotfix/*` / `revert-*` commits (`commit-subjects.sh`, tested by `check-pr-source.yml`). Called by `branch-policy.yml` and by the orchestrator's `pr-source-gate` job. |
| `.github/workflows/cleanup.yml`, `cleanup-closed-pr.yml` | Sweep aged-out `-rc.`/`-dev.` tags from the public and the `-dev` repos. |
| `.github/scripts/latest_dev_version.py`          | Newest `-dev.<N>` among the tag names on stdin (`crane ls`), ordered by version then `<N>`: what a dev build layers on when that family is not rebuilt in the same run. |
| `.github/actions/resolve-parent-image/action.yml` | Picks a parent image for the not-rebuilt case: the dev tag above, the public release on prod, and the public release as the dev fallback. |
| `.github/actions/release-pr-open/action.yml`     | On a push to `develop`: is a mergeable `develop → main` PR open? If so, the push's build plan is empty and Harness Unit Tests skip, because the PR's run covers the commit. |
| `.github/actions/family-build-result/action.yml` | One family's build/test result plus any parent rebuilt in the run that blocks it. Shared by the `release` and `promote-dev` gates. |
| `.github/scripts/release_notes.py`               | Builds a family's release body from the commits that touched it since its previous tag. |
| `.github/workflows/manual-release.yml`           | Break-glass: tags one family from an earlier run's commit when its release never happened. |
| `.github/workflows/release-plan.yml`             | Guards the graph: unit tests, plus a check that every template directory appears in it. |
| `official-templates/shared/versions.hcl`         | Declares the `RELEASE_VERSION` / `RELEASE_SUFFIX` bake variables (CI overrides them). |

Key behaviours:

- **One version per family.** Each build workflow runs `compute-version` for
  the families it covers, tags its images from that, and builds a family only
  when that family has something releasable. The orchestrator decides only
  *which* families are in play.
- **`compute-version`** finds the latest `<family>-vX.Y.Z` tag that is
  **reachable from HEAD** (skipping any tag on the current commit, to stay
  stable during the release step, and any tag not in HEAD's history, so
  re-running an older commit doesn't pick up a newer unrelated tag). On the
  **dev env** reachability is dropped and the highest tag of the series wins:
  releases are tagged on main's merge commits, which `develop` never contains,
  so the reachable rule would fall back to whatever predates the branch.
- **The bump covers everything unreleased.** On `main` it is the highest type
  among the commits between that tag and HEAD that touched the family's paths
  **or the paths of a family it builds FROM** — so a feature that arrived in a
  run which failed still ships as a minor, and a fix in base bumps and
  rebuilds pytorch, autoresearch and pytorch-cluster with it. On a PR the bump comes from the **PR title**,
  which is the subject the squash will produce. A major bump is `type!:` in
  the subject **or** a git-trailer `BREAKING CHANGE:` / `BREAKING-CHANGE:`
  footer in the body. Body lines like `* feat: …` from a squash are ignored.
- **A family with nothing releasable is skipped.** If its unreleased commits
  are all `chore:`/`ci:`/`docs:`, its bump is `none`, and it is neither built
  nor released — its published images keep their version instead of being
  overwritten.
- **Each family waits only on itself and what it builds FROM.** The `release`
  job is a matrix over the planned families; a leg publishes only if the
  family's own `build-`/`test-` jobs succeeded, and so did those of every
  family it builds FROM that was rebuilt in the same run. One failing scan no
  longer keeps unrelated families in the same workflow unreleased while their
  images are already pushed.
- **A dependent uses the published base when its base is not rebuilt.**
  pytorch layers onto the last released `runpod/base` unless base is in the
  same plan (`BASE_VERSION` / `PYTORCH_BASE_VERSION` in the bake files), so
  changing pytorch alone does not rebuild base.
- **Nothing is lost between runs.** On `main` the plan comes from each
  family's last release tag, not from the push diff, so a family whose build
  failed — or whose run was dropped from the queue — is planned again on the
  next push.
- **Where a PR's bump comes from depends on how it will be merged.** A PR into
  `develop` is squashed, so its title becomes the commit and the bump is read
  from the title. A PR into `main` is merged with a merge commit, so its title
  never lands: the bump is read from the commit range, exactly as the merge
  will read it. Without that, a `develop → main` PR titled `chore: release …`
  would publish public RC images at a version that is already released.
- **Pipeline-only changes don't build.** The orchestrator triggers only on
  `official-templates/**` and `container-template/**`, so a PR that only edits
  workflow/action files (a `ci:` change) does not trigger image builds — the
  image contents don't change, so an RC image would be misleading. Test such
  changes with `workflow_dispatch`.

---

## Maintenance procedures

### Cut a normal release

1. Ensure your PR **title** follows Conventional Commits (`feat:` / `fix:` / …)
   and that it targets `develop`.
2. Get the PR reviewed and green (RC images build + smoke test). The squash
   **description** becomes the release notes for the families this PR touches,
   and GitHub pre-fills it with the branch's commit list, so replace that with
   something a reader would want.
3. **Squash merge** into `develop`. CI publishes the whole outstanding batch
   as `X.Y.Z-dev.<PR#>` in the private repos. Nothing is released yet, so this
   is where you validate the set on a pod.
4. When the batch is ready, open `develop → main` and **merge it with a merge
   commit**. Its own title is not read for versioning, so `chore: release …`
   is fine. Usually the PR is already open: see
   [Scheduled release PR](#scheduled-release-pr). The release is fully
   automatic from here.
5. Verify: a `<family>-vX.Y.Z` tag and Release appear for each family the
   batch touched, and those families publish `X.Y.Z` images. Families nobody
   touched stay where they were.

### Scheduled release PR

`scheduled-release.yml` opens the `develop → main` PR every **Sunday and
Wednesday at 18:00 UTC** (GitHub may start it up to an hour late), so its rc
builds and checks finish overnight and the PR is ready to review on Monday and
Thursday morning. If a release PR is already open, it only refreshes the body;
the checks already follow every push to `develop`.

- **Cut-off:** whatever is on `develop` at 18:00 goes in. A later push to
  `develop` restarts the PR's rc builds, so merge late work after the release
  or expect the PR to be green later.
- **The body** lists the commits, and for each planned family its last release,
  bump and next version, read the same way `compute-version` reads them. It
  warns when `develop` no longer merges cleanly into `main` (merge `main` back
  after a hotfix) and when the last `release.yml` run on `develop` was not green.
- **Nothing to release:** when `develop` has no commits that `main` lacks, no
  PR is opened.
- **Merging stays manual.** Check the rc builds and tests on the PR, approve
  it, and **merge with a merge commit**. The PR is opened as the owner of
  `RELEASE_PAT`, who therefore cannot approve it: someone else has to.
- **Pause:** set the repository variable `SCHEDULED_RELEASE_ENABLED` to
  anything other than `true` (or delete it). Scheduled runs then skip.
- **Run by hand:** Actions → *Scheduled Release PR* → *Run workflow*.
  `dry_run` (the default) only writes the plan into the job summary;
  unticked, it opens or updates the PR just like the cron does.
- `schedule` only fires from the default branch (`main`), so changes to the
  workflow take effect after the next release.

### Ship a hotfix / patch

Through `develop`, like anything else, when the fix can wait for the next
batch: a PR titled `fix: …` bumps the patch version (e.g. `1.1.0` → `1.1.1`)
and releases when `develop` reaches `main`.

When it cannot wait:

1. Branch `hotfix/<thing>` **off `main`**, not off `develop`, so the release
   carries only the fix.
2. Commit the fix as `fix: …`. `main` only takes merge commits, so the bump
   and the notes are read from the hotfix branch's own commits, not from the
   PR title: every commit on it needs a Conventional subject, and `pr-source`
   fails on any that has none. One commit is simplest; squash locally before
   opening the PR if you made several.
3. Open it as a PR into `main`. It builds RC images into the **public** repos,
   since a PR into `main` is prod.
4. Merge it with a merge commit. Only the families the fix touched are
   rebuilt and released; the rest keep their versions.
5. Afterwards merge `main` back into `develop`. CI does not require it: the
   dev env reads a family's newest tag by version rather than a reachable one.
   Do it anyway so `develop` contains the fix and nobody reverts it by
   accident. `develop` only offers squash, which would cut the link to
   `main`'s history, so open a PR from `main` and have a repository admin merge
   it with a merge commit: admins can bypass `develop: squash only` on a pull
   request.

A hotfix and a batch waiting in `develop` converge cleanly. If the hotfix
takes `pytorch` to `1.4.1`, a later `develop → main` that also touched
`pytorch` continues from `1.4.1`, and families the hotfix did not touch are
not rebuilt by it at all.

### Ship a breaking change (major)

Mark it in the **PR title** with `!` after the type, and preferably also add a
footer in the PR description:

```
feat!: remove python 3.10 images

BREAKING CHANGE: python 3.10 images are no longer published
```

On squash-merge the title becomes the commit subject and the description
becomes the body, so both signals land in git.

If the title has no `!` but the description contains a footer on its own line
(`BREAKING CHANGE:` or `BREAKING-CHANGE:`, with a colon), the release is still
major. A mention of "BREAKING CHANGE" in prose that is not that footer does
not count. `feat:` / `fix:` lines listed in the squash body do not count
either.

### Test a change without releasing

- **On a PR:** RC images `X.Y.Z-rc.<PR#>` are built automatically. A PR into
  `develop` publishes them to `runpod/<repo>-dev`, so pulling them needs
  credentials for the private repos; only a PR into `main` puts them in the
  public ones, at the version that merge will release.
- **Pipeline changes:** trigger the orchestrator manually
  (Actions → *Build and Release* → **Run workflow**). It builds every family
  with `-dev` images and never releases. (The per-family workflows are reusable
  and can't be dispatched on their own.)

### Intentionally avoid a release

- Title the PR `ci:`, `chore:`, `docs:`, `refactor:`, `test:`, or `style:`.
  These produce no version bump and no release.

### Re-run / recover a failed release build

- **Usually: do nothing.** A family that failed keeps no tag, so the next push
  to `main` plans it again and releases it then.
- To get it out sooner, re-run the failed run from the Actions tab.
  `compute-version` is idempotent — it ignores a tag on the current commit, so
  it recomputes the same version — and only the families still missing a tag
  are affected.
- If the images were already pushed but the tag never appeared (e.g. the run
  was cancelled after the push), use *Manual Release (break-glass)* with the
  family, the tag and the original run ID. It checks that this family's jobs
  succeeded in that run and that its images are on Docker Hub, then creates
  the tag and Release without rebuilding.

### Add a new template

1. Add its directory under `official-templates/`, its build job in the right
   reusable workflow, and its entry in `.github/families.yml`. The *Release
   Plan* check fails if the graph and the directories disagree.
2. Wire it into the dev env, or it will publish to the **public** repo from a
   develop build. Every item is easy to miss and none of them fails loudly:
   - every tag in its `docker-bake.hcl` is `runpod/<name>${REPO_SUFFIX}:…`;
   - if it builds FROM another family, its `BASE_IMAGE` carries that parent's
     own `*_REPO_SUFFIX` variable, and the build job passes both the parent's
     version and suffix, keyed on `needs.build-<parent>.result == 'success'`;
   - the build job's `dockerhub-oidc` picks `DOCKERHUB_DEV_OIDC_CONNECTIONID`
     when `needs.versions.outputs.env == 'dev'`;
   - the smoke test passes `registry-auth-name`, or its pod cannot pull the
     private image;
   - a private `runpod/<name>-dev` repo exists on Docker Hub.
3. Decide how the family is watched for upstream releases. The weekly staleness
   scraper only looks at families named in `.claude/staleness-playbook.md`, so
   either add a section describing which pins it should track and how to verify
   each one, plus an entry in the `.github/workflows/staleness-scraper.yml`
   matrix, or add it to the playbook's "ignore the other two" sentence, with
   the reason. Skipping this does not fail anything; the family's pins simply
   stop being watched.
4. Do **not** create a seed tag: a family with no tag is released as `1.0.0`.

### Seed a family that already has published images

- Only needed when a family existed before it had its own tag series. Point
  the tag at the commit of its last release:
  ```bash
  git tag <family>-vX.Y.Z <commit-on-main>
  git push origin <family>-vX.Y.Z
  ```
  Without it the family would be treated as never released and go out as
  `1.0.0`.

### Force a specific version

- Create and push the desired tag for that family, e.g. to jump to `2.0.0`:
  ```bash
  git tag comfyui-v2.0.0 <commit-on-main>
  git push origin comfyui-v2.0.0
  ```
  Its subsequent releases are computed from this tag.

---

## Repository requirements

- **Secrets:** `DOCKERHUB_USERNAME`,
  `DOCKERHUB_OIDC_CONNECTIONID`, `DOCKERHUB_DEV_OIDC_CONNECTIONID`,
  `DOCKERHUB_CLEANUP_USERNAME`, `DOCKERHUB_CLEANUP_TOKEN`,
  `TESTING_RUNPOD_API_KEY`, `TESTING_RUNPOD_SSH_PRIVATE_KEY`.
  The cleanup workflows delete tags, which the OIDC connections cannot do.
  `DOCKERHUB_CLEANUP_TOKEN` is an organization access token (username: the org
  name, `runpod`) with **Tag Read** and **Tag Admin** on **All runpod
  repositories**, so new families are covered without a change. OATs only work
  on the `/v2/namespaces/{ns}/repositories/...` Hub API paths; the legacy
  `/v2/repositories/...` paths answer `403 token issued from organization
  access token is not allowed`.
  The staleness scraper needs no *GitHub* credential of its own: it runs on the
  workflow's own `GITHUB_TOKEN`, split across two jobs so the half that reads untrusted
  upstream text holds a read-only one. `research` runs the agent with
  `contents: read`, and the `Edit` rules it is given confine every tool of its
  that writes to `official-templates/` and three handover files. `publish`
  holds the write token, runs no model, and applies the agent's patch only if
  every path in it is under `official-templates/`. GitHub starts
  no workflow from an event that token creates, so the draft PRs the scraper
  opens arrive with **no checks** at all.
  Pushing to such a PR, or closing and reopening it, raises a real event and runs
  the full CI. Start it that way after reading the diff, rather than giving the
  job a long-lived token. Merging is gated on `shellcheck`, `sonarqube` and
  `build-result`, the checks `develop` requires, so a bump whose image build
  or smoke test failed cannot be merged. It does use
  `ANTHROPIC_API_KEY`, which is now the scraper's alone: the PR reviewer moved to
  `PR_REVIEW_ANTHROPIC_API_KEY`. Keep a spend limit on it, since this job runs
  unattended every week across every family.
  The weekly Grype ignore audit (`.github/workflows/grype-ignore-audit.yml`)
  shares that key and that split. It keeps one PR open,
  `grype-ignore-audit/weekly`: a deterministic half deletes the rules in
  `.github/actions/grype/ignore.yaml` that matched nothing, and an agent half
  (`.claude/grype-ignore-playbook.md`) applies fixes that have become
  available and deletes the rules they clear. Since it can carry model-written
  changes, it is a draft opened with `GITHUB_TOKEN`: its runs wait as
  "action required" until someone clicks "Approve and run workflows" on it,
  pushes to it, or closes and reopens it.
- **`RELEASE_PAT`:** `scheduled-release.yml` opens the release PR with this
  token. A PR opened with `GITHUB_TOKEN` would start no workflows: no rc
  builds, and the required `shellcheck`/`sonarqube` would sit on "Expected".
  Use a fine-grained PAT limited to this repository with **Contents: read** and
  **Pull requests: read and write**, nothing more. It needs no ruleset bypass,
  because it never merges. It expires: renew it before then, or the scheduled
  run fails with an authentication error and no PR is opened.
- **Variables:** `SCHEDULED_RELEASE_ENABLED` — `true` turns on the scheduled
  release PR; anything else pauses it.
  `TESTING_REGISTRY_AUTH_NAME` — name of the Runpod registry
  credential on the testing account (`TESTING_RUNPOD_API_KEY`) that can pull
  `runpod/*-dev`; today `runpod_dev_private_readonly`. Unset, dev smoke tests
  pull anonymously and fail with `unauthorized`; set to a name the account
  doesn't have, they fail before any pod is created
  (`registry auth '…' not found`).
- **Docker Hub:** the `runpod/<repo>-dev` repos exist and are **private**; the
  dev OIDC connection accepts PR refs and `refs/heads/develop` and can push to
  all of them. It also needs **read on the public `runpod/<repo>` repos** for
  the fallback case, where a parent has no `-dev.<N>` tag yet. Public repos
  pull anonymously, but once the job has logged in with the dev connection
  Docker Hub answers `401 access token has insufficient scopes` instead of
  falling back. Listing a private repo to find that tag goes through the
  registry with a token from the **dev OIDC connection**, which already has
  access since it pushes there; the `versions` jobs therefore need
  `id-token: write`. The Hub API and the cleanup token are not involved.
- **Permissions:** the orchestrator grants `id-token: write` (for Cosign
  signing in the reusable builds) and its `release` job uses `contents: write`
  to create tags and Releases. Ensure GitHub Actions is allowed to create
  releases and there is no tag protection rule blocking the `GITHUB_TOKEN` from
  pushing `v*` tags.
- **Required status checks:** builds run under the orchestrator, so checks
  appear as `Build and Release / <workflow> / <job>` (e.g.
  `Build and Release / base / build-base`). A family not in the plan reports
  as skipped, and the set fans out per family and CUDA version, so no single
  build job can be required. Require `build-result` instead: it waits on
  `pr-source-gate`, `plan` and every build job, and fails if any of them
  failed or was cancelled (skipped is fine). It runs with `if: always()`,
  even in a cancelled run, because GitHub counts a skipped required check as
  passed. `release.yml` has no `paths:`
  filter, so it starts on every PR and the check is never left "Expected";
  `plan` does the path gating, and a PR that touches no family builds nothing
  and passes in under a minute. Required on both branches: `shellcheck`,
  `sonarqube`, `build-result`; on `main` also `pr-source`. A new build job
  in `release.yml` must be added to `build-result`'s `needs`, or its failure
  will not block a merge.
- **Merge strategy:** **squash merge** into `develop` — the PR title is what
  drives the version, so keep it Conventional-Commit compliant. `develop` →
  `main` is a **merge commit** (see [Branches and environments](#branches-and-environments)).
  Enforced by two repository rulesets, which only narrow what the repository
  settings allow (keep both merge commits and squash enabled under
  Settings → General, or a branch is left with no method at all).
  `main: merge commit only` (`~DEFAULT_BRANCH`) allows merge commits and
  requires `pr-source` and `build-result`. `develop: squash only`
  (`refs/heads/develop`) allows squash and requires `build-result`; repository
  admins may bypass it on a pull request, for the merge of
  `main` back into `develop` after a hotfix. Rulesets on the same branch
  stack and the strictest value wins, so these two set no approvals of their
  own. A `revert-*` PR into `main` is merged with a merge commit too, so it
  cannot be retitled: its `Revert "…"` commit is read as a patch, and the
  revert is released.
- **Who may target `main`:** `branch-policy.yml` fails any PR into `main` whose
  source branch is not `develop`, `hotfix/*` or `revert-*` (GitHub's Revert
  button), or that comes from a fork. A branch that only *looks* like a hotfix
  is rejected too: anything other than `develop` must carry none of develop's
  unreleased commits, so renaming a feature branch to `hotfix/x` does not get
  the pending batch in. `branch-policy.yml` has no `paths:` filter, so it runs
  on every such PR and is the one to require. `release.yml` repeats the check
  in its `pr-source-gate` job (both call `.github/actions/check-pr-source`)
  and gates `plan` on it, so a rejected PR builds no images at all.
  `pr-source` is a required check on `main`, so such a PR cannot be merged.
  For a `hotfix/*` or `revert-*` PR it also fails on any commit whose subject
  has none of the types in [Versioning rules](#versioning-rules) or
  `Revert "` (`Fix cuda path`, `Hotfix: …`): merged with a merge commit, the
  PR is released from those subjects, and one without a type releases
  nothing. `develop` is not checked; its commits are squashed PR titles.
- **Branch protection:** the repository ruleset `protect develop and main`
  covers both branches: no deletion, no force-push, a pull request with one
  approving review, and `shellcheck` and `sonarqube`. The two merge-method
  rulesets add `build-result` on their branch, and `pr-source` on `main`.
  The organization ruleset
  `formal code review on main` also applies to `main`; it is owned by the org,
  so leave it alone.
- **Blacksmith sticky disks:** PR builds write a separate `/pr` cache lineage
  (`docker-setup`) so they cannot poison the keys used by main/release; pushes
  to develop write their own `/dev` lineage. Also
  enable Sticky Disk **Branch Protection** in the Blacksmith dashboard — that
  setting is not in git.

---

## Troubleshooting

| Symptom                                            | Cause / fix                                                                 |
| -------------------------------------------------- | --------------------------------------------------------------------------- |
| Merged a PR into `develop` but no release was created | Expected: `develop` never releases. It happens when `develop` reaches `main`. |
| Merged `develop → main` but no release was created | None of the commits in the batch was `feat`/`fix`/`perf`/breaking, or the merge was squashed so only the release PR's title counted. |
| RC image shows an unexpected version               | For a PR into `develop` the version comes from the PR title: check its Conventional Commit type. For a PR into `main` it comes from the commits the merge would bring in, so check the `versions` job log for the range it read. |
| A family did not get a new version                 | Either nothing under its `paths` changed since its last tag (expected), or its build failed — open the *Build and Release* run and check that family's job. It will be planned again on the next push. |
| Version didn't increment as expected               | Check that family's latest `<family>-vX.Y.Z` tag — the bump is relative to it, not to the image tags in Docker Hub, and not to another family's version. |
| Pipeline (`ci:`) PR didn't build images            | Expected: workflow-file-only changes don't trigger builds. Use `workflow_dispatch` to test. |
| No release despite a `feat`/`fix` merge to `main`  | The change may not touch any family's `paths` (check the `plan` job's log), or that family's build failed — its Release is skipped with a warning while the others go out. |
| A family released at a higher bump than the merge  | Expected: the bump covers everything the family still had unreleased, so an older `feat:` outranks today's `fix:`. |
| Dev smoke test fails with `CREATE_FAIL` / `unauthorized` | The pod could not pull the private `-dev` image: the `TESTING_REGISTRY_AUTH_NAME` variable is unset, or its credential cannot read `runpod/*-dev`. |
| A release merged from develop got a lower bump than expected | `develop → main` was squash-merged, so only the release PR's title counted. Use a merge commit. |
| PR checks are stuck "Expected"/pending             | A required check that does not run on this PR. Only require checks from workflows without a `paths:` filter (`build-result`, `pr-source`, `shellcheck`, `sonarqube`); never an individual build job, which is skipped when its family is not in the plan. |
| `build-result` is red but every build looks green  | Its log lists each dependency's result. Usually `pr-source-gate` failed (the PR into `main` comes from the wrong branch) or a run was cancelled; re-run the workflow. |
| Merge button offers only one method                | Expected: `develop` takes squash only, `main` merge commits only (rulesets `develop: squash only` / `main: merge commit only`). |
| PR into `main` fails on "does not follow the release process" | Its source branch is not `develop`, `hotfix/*` or `revert-*`. Retarget it to `develop`, or cut `hotfix/<name>` off `main` if it cannot wait. |
| Hotfix PR fails `pr-source` on "no Conventional Commit type" | A commit on the branch has a subject like `Fix cuda path` or `Hotfix: …`. Reword it to `fix: …` (or squash the branch into one `fix: …` commit) and force-push; a merge into `main` would otherwise release nothing. |
| A develop build pushed to the **public** repo      | That family's `docker-bake.hcl` is missing `${REPO_SUFFIX}` in a tag, or its job does not pass it. See *Add a new template*. |
| A dev build fails pulling its parent with `401 … insufficient scopes` | The parent has no `-dev.<N>` tag yet, so the build fell back to its last public release, and the dev OIDC connection has no read on the public repos. Grant it; this is not a suffix bug. |
| A dev build layered on an older parent than expected | It takes the newest `-dev.<N>`, which is the last push to `develop` that built that family. A change sitting in an open PR is deliberately not a parent. |
