#!/usr/bin/env python3
"""Find Grype ignore rules that no longer suppress anything, and drop them.

The weekly half of .github/workflows/grype-ignore-audit.yml. Grype reports, for
every finding it ignored, each rule of ours that matched it
(`ignoredMatches[].appliedIgnoreRules`), so a rule that shows up in no scan
matched nothing: the package moved past the advisory, the
binary left the image, or the advisory was withdrawn.

    grype_ignore_audit.py targets                      # what to scan, as JSON
    grype_ignore_audit.py report --ignore FILE --baseline MAIN_FILE \\
        --results DIR --targets TARGETS.json \\
        [--pruned OUT] [--summary OUT.md] [--json OUT.json]

`targets` picks each family's latest release: the CycloneDX SBOMs attached to
the GitHub Release when it has them, otherwise the release's image tags on
Docker Hub. A family that develop has changed since that release (or that was
never released) is scanned from develop's own build instead: the SBOM artifacts
of the newest develop push that contains the change and built every image of
the family. The gate runs on develop builds, so a rule develop still needs
must show up there. Without such a build the family cannot be judged, and
nothing is pruned. `report` reads the Grype JSON under DIR (one sub-directory per
family, with a `status` file) and classifies every rule:

  gating      suppresses a fixed High/Critical finding: what the rule is for
  quiet       matches, but nothing that would fail the build today (unfixed,
              or below High); kept, since a rescore can bring it back
  unused      matches nothing; removed when it is also on main and every
              family was scanned
  unreleased  matches nothing, but is not on main yet, so the images it was
              written for have not been released; kept

A rule is only ever removed when every family's scan completed: one family
missing means a rule that only matters there would look unused.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import textwrap
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_FAMILIES = REPO_ROOT / ".github" / "families.yml"

# Same threshold as the grype action's `--fail-on high`.
GATING_SEVERITIES = {"High", "Critical"}

RULE_FIELDS = ("vulnerability", "namespace", "fix-state", "vex-status", "match-type")
PACKAGE_FIELDS = ("name", "version", "language", "type", "location", "upstream-name")


# --- rules -----------------------------------------------------------------


def rule_key(rule: dict) -> str:
    """Canonical form of a rule, equal for the YAML entry and Grype's echo of it.

    Grype echoes unset fields as "" (namespace, language), so empty values are
    dropped on both sides before comparing.
    """
    out = {k: rule[k] for k in RULE_FIELDS if rule.get(k)}
    pkg = {k: rule.get("package", {}).get(k) for k in PACKAGE_FIELDS}
    pkg = {k: v for k, v in pkg.items() if v}
    if pkg:
        out["package"] = pkg
    return json.dumps(out, sort_keys=True)


def rule_label(rule: dict) -> str:
    pkg = rule.get("package", {})
    parts = [rule.get("vulnerability") or "(any vulnerability)"]
    if pkg.get("name"):
        parts.append(f"{pkg['name']}" + (f" {pkg['version']}" if pkg.get("version") else ""))
    if pkg.get("type"):
        parts.append(f"[{pkg['type']}]")
    if pkg.get("location"):
        parts.append(f"at {pkg['location']}")
    return " ".join(parts)


@dataclass
class Entry:
    """One `- ...` item of the ignore list, with the lines it spans."""

    rule: dict
    start: int  # index of its `  - ` line
    end: int  # one past its last line


@dataclass
class Group:
    """A comment block and the entries under it, up to the next blank line."""

    comment_start: int
    entries: list[Entry] = field(default_factory=list)


ENTRY_RE = re.compile(r"^ {2}- ")
COMMENT_RE = re.compile(r"^ {2}#")


def parse_ignore(text: str) -> list[Group]:
    """Split ignore.yaml into commented groups of entries, keeping line spans.

    Relies on the file's layout: list items at two spaces, each group's comment
    directly above its first item, groups separated by a blank line. The result
    is checked against yaml.safe_load, so a layout this does not understand
    fails loudly instead of pruning the wrong lines.
    """
    lines = text.splitlines(keepends=True)
    groups: list[Group] = []
    current: Group | None = None
    i = 0
    while i < len(lines):
        line = lines[i]
        if COMMENT_RE.match(line):
            if current is None or current.entries:
                current = Group(comment_start=i)
                groups.append(current)
            i += 1
            continue
        if ENTRY_RE.match(line):
            if current is None:
                current = Group(comment_start=i)
                groups.append(current)
            j = i + 1
            while j < len(lines) and lines[j].startswith("    ") and lines[j].strip():
                j += 1
            item = yaml.safe_load(textwrap.dedent("".join(lines[i:j])))
            current.entries.append(Entry(rule=item[0], start=i, end=j))
            i = j
            continue
        if not line.strip():
            current = None
        i += 1

    parsed = (yaml.safe_load(text) or {}).get("ignore") or []
    found = [e.rule for g in groups for e in g.entries]
    if [rule_key(r) for r in found] != [rule_key(r) for r in parsed]:
        raise ValueError("ignore file layout not understood: line scan and YAML disagree")
    return groups


def prune(text: str, drop: set[str]) -> str:
    """Remove the entries whose rule_key is in `drop`.

    A group left with no entries loses its comment and the blank line after it.
    Nothing else in the file changes.
    """
    lines = text.splitlines(keepends=True)
    remove: set[int] = set()
    for group in parse_ignore(text):
        gone = [e for e in group.entries if rule_key(e.rule) in drop]
        for e in gone:
            remove.update(range(e.start, e.end))
        if gone and len(gone) == len(group.entries):
            last = group.entries[-1].end
            remove.update(range(group.comment_start, last))
            if last < len(lines) and not lines[last].strip():
                remove.add(last)
            elif group.comment_start > 0 and not lines[group.comment_start - 1].strip():
                remove.add(group.comment_start - 1)
    out = "".join(line for n, line in enumerate(lines) if n not in remove)
    if out.endswith("\n\n"):
        out = out.rstrip("\n") + "\n"
    return out


# --- results ---------------------------------------------------------------


@dataclass
class Usage:
    matches: int = 0
    gating: int = 0
    images: set[str] = field(default_factory=set)
    families: set[str] = field(default_factory=set)
    ids: set[str] = field(default_factory=set)


def tally(results: list[tuple[str, str, dict]], keys: set[str]) -> dict[str, Usage]:
    """How often each of our rules was applied across all Grype JSON results.

    Grype's own default rules (kernel headers) and the fix-state rules behind
    --only-fixed are in appliedIgnoreRules too; anything not in `keys` is
    skipped.
    """
    usage = {k: Usage() for k in keys}
    for family, image, doc in results:
        for match in doc.get("ignoredMatches") or []:
            vuln = match.get("vulnerability", {})
            gating = (
                vuln.get("severity") in GATING_SEVERITIES
                and (vuln.get("fix") or {}).get("state") == "fixed"
            )
            for applied in match.get("appliedIgnoreRules") or []:
                k = rule_key(applied)
                if k not in usage:
                    continue
                u = usage[k]
                u.matches += 1
                u.gating += int(gating)
                u.images.add(image)
                u.families.add(family)
                u.ids.add(vuln.get("id", ""))
    return usage


def load_results(
    results_dir: Path, expected: list[str] | None = None
) -> tuple[list[tuple[str, str, dict]], dict[str, str]]:
    """Every Grype JSON under results_dir as (family, image, doc), and each
    family's scan status.

    A family in `expected` that left no directory is "missing", which blocks
    pruning like a failed scan does.
    """
    results: list[tuple[str, str, dict]] = []
    status: dict[str, str] = dict.fromkeys(expected or [], "missing")
    for fam_dir in sorted(p for p in results_dir.glob("grype-audit-*") if p.is_dir()):
        family = fam_dir.name.removeprefix("grype-audit-")
        status_file = fam_dir / "status"
        status[family] = status_file.read_text().strip() if status_file.exists() else "missing"
        for f in sorted(fam_dir.glob("*.json")):
            doc = json.loads(f.read_text())
            name = (doc.get("source") or {}).get("name") or f.stem
            results.append((family, name, doc))
    return results, status


def classify(
    rules: list[dict], baseline: list[dict], usage: dict[str, Usage]
) -> dict[str, list[dict]]:
    on_main = {rule_key(r) for r in baseline}
    out: dict[str, list[dict]] = {"gating": [], "quiet": [], "unused": [], "unreleased": []}
    for rule in rules:
        k = rule_key(rule)
        u = usage[k]
        if u.gating:
            kind = "gating"
        elif u.matches:
            kind = "quiet"
        elif k in on_main:
            kind = "unused"
        else:
            kind = "unreleased"
        out[kind].append(
            {
                "key": k,
                "label": rule_label(rule),
                "rule": rule,
                "matches": u.matches,
                "gating": u.gating,
                "images": sorted(u.images),
                "families": sorted(u.families),
                "ids": sorted(u.ids),
            }
        )
    return out


def summary_md(classes: dict[str, list[dict]], status: dict[str, str], pruning: bool) -> str:
    md = ["## Grype ignore audit", ""]
    md.append("| family | scan |")
    md.append("|---|---|")
    md += [f"| {f} | {s} |" for f, s in sorted(status.items())]
    md.append("")
    titles = {
        "unused": "Unused: matched nothing in any scanned image (on main)",
        "unreleased": "Unused, but not on main yet (kept until released)",
        "quiet": "Matching, but nothing that would fail the build today (kept)",
        "gating": "Suppressing a fixed High/Critical finding (still needed)",
    }
    for kind in ("unused", "unreleased", "quiet", "gating"):
        items = classes[kind]
        md.append(f"### {titles[kind]}: {len(items)}")
        md.append("")
        for it in items:
            where = f" — {len(it['images'])} image(s)" if it["images"] else ""
            md.append(f"- `{it['label']}`{where}")
        md.append("")
    if classes["unused"] and not pruning:
        md.append("**Not pruning:** at least one family was not scanned completely, "
                  "so a rule that only matters there would look unused.")
        md.append("")
    return "\n".join(md)


# --- fix check -------------------------------------------------------------


def unproven_removals(
    before: str, after: str, audit: dict, rebuilt: set[str]
) -> list[str]:
    """Rules deleted between `before` and `after` that no build would re-check.

    A fix PR proves a deletion only through the Grype step of the families it
    rebuilds. A rule that also matched images of another family would be
    dropped there with nothing scanning it, so it must stay. A deleted rule
    the audit never listed is refused too, unless the audit found it unused:
    the prune PR deletes those anyway, and an earlier week's fix commit on the
    open branch may have deleted one that has since gone unused.
    """
    kept = {rule_key(e.rule) for g in parse_ignore(after) for e in g.entries}
    if not audit.get("complete"):
        gone = [rule_label(e.rule) for g in parse_ignore(before) for e in g.entries
                if rule_key(e.rule) not in kept]
        return [f"{label}: the audit was incomplete, so which families need it is unknown"
                for label in gone]
    seen = {it["key"]: it for kind in ("gating", "quiet", "unused") for it in audit.get(kind, [])}
    bad = []
    for g in parse_ignore(before):
        for e in g.entries:
            k = rule_key(e.rule)
            if k in kept:
                continue
            item = seen.get(k)
            if item is None:
                bad.append(f"{rule_label(e.rule)}: not in the audit's in-use rules")
            elif not set(item["families"]) <= rebuilt:
                others = ", ".join(sorted(set(item["families"]) - rebuilt))
                bad.append(f"{rule_label(e.rule)}: also matches {others}, which this change does not rebuild")
    return bad


# --- targets ---------------------------------------------------------------


def gh_json(*args: str):
    return json.loads(subprocess.check_output(["gh", *args], text=True))


def latest_release(family: str, releases: list[dict]) -> dict | None:
    pattern = re.compile(rf"^{re.escape(family)}-v\d+\.\d+\.\d+$")
    mine = [r for r in releases if pattern.match(r["tagName"]) and not r["isPrerelease"]]
    return max(mine, key=lambda r: r["publishedAt"]) if mine else None


def release_tags(names_and_dates: list[dict], version: str, released_at: str) -> list[dict]:
    """The image tags a release pushed, from a Docker Hub tag listing.

    Keeps `<version>-...` tags that are not rc builds or cosign artifacts and
    were pushed no earlier than a day before the release. The date check drops
    unrelated legacy tags that happen to start with the same version string
    (runpod/pytorch:2.2.0-py3.10-cuda12.1.1-devel-ubuntu22.04). One per digest.
    """
    cutoff = datetime.fromisoformat(released_at.replace("Z", "+00:00")) - timedelta(days=1)
    seen: dict[str, dict] = {}
    for t in names_and_dates:
        name = t["name"]
        if not name.startswith(f"{version}-") or "-rc." in name:
            continue
        if name.endswith((".sig", ".att", ".sbom")):
            continue
        pushed = t.get("tag_last_pushed") or t.get("last_updated")
        if not pushed or datetime.fromisoformat(pushed.replace("Z", "+00:00")) < cutoff:
            continue
        seen.setdefault(t.get("digest") or name, t)
    return sorted(seen.values(), key=lambda t: t["name"])


def hub_tags(repo: str, version: str) -> list[dict]:
    url = (
        f"https://hub.docker.com/v2/repositories/{repo}/tags?page_size=100&"
        + urllib.parse.urlencode({"name": f"{version}-"})
    )
    out: list[dict] = []
    while url:
        with urllib.request.urlopen(url, timeout=30) as resp:
            page = json.load(resp)
        out += page.get("results") or []
        url = page.get("next")
    return out


def family_built(jobs: list[dict], family: str) -> bool:
    """Every `build-<family>` job of a run succeeded (one per matrix shard).

    Jobs are named `<workflow> / build-<family>` or `... (<shard>)`; the anchor
    keeps build-pytorch from matching build-pytorch-cluster. A cancelled or
    failed shard means that run's SBOMs miss some of the family's images.
    """
    pattern = re.compile(rf"/ build-{re.escape(family)}( \(.*\))?$")
    mine = [j for j in jobs if pattern.search(j["name"])]
    return bool(mine) and all(j.get("conclusion") == "success" for j in mine)


def sbom_artifacts(artifacts: list[dict], family: str) -> list[str]:
    """`sbom-<family>` or its `sbom-<family>.<shard>` artifacts, unexpired."""
    return sorted(
        a["name"] for a in artifacts
        if not a.get("expired")
        and (a["name"] == f"sbom-{family}" or a["name"].startswith(f"sbom-{family}."))
    )


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], capture_output=True, text=True)


class DevelopBuilds:
    """Develop push runs of the build workflow, newest first, read lazily."""

    def __init__(self, repo: str, workflow: str = "release.yml", limit: int = 60):
        self.repo = repo
        self.runs = gh_json(
            "run", "list", "--workflow", workflow, "--branch", "develop", "--event", "push",
            "--limit", str(limit), "--json", "databaseId,headSha",
        )
        self._jobs: dict[int, list[dict]] = {}
        self._artifacts: dict[int, list[dict]] = {}

    def jobs(self, run: int) -> list[dict]:
        if run not in self._jobs:
            self._jobs[run] = gh_json("run", "view", str(run), "--json", "jobs")["jobs"]
        return self._jobs[run]

    def artifacts(self, run: int) -> list[dict]:
        if run not in self._artifacts:
            # --paginate with --jq prints one object per line across pages.
            out = subprocess.check_output(
                ["gh", "api", "--paginate", "--jq", ".artifacts[] | {name, expired}",
                 f"repos/{self.repo}/actions/runs/{run}/artifacts?per_page=100"],
                text=True,
            )
            self._artifacts[run] = [json.loads(line) for line in out.splitlines() if line]
        return self._artifacts[run]

    def find(self, family: str, since: str) -> dict | None:
        """The newest run that contains `since` and built all of `family`."""
        for r in self.runs:
            run = r["databaseId"]
            if git("merge-base", "--is-ancestor", since, r["headSha"]).returncode != 0:
                continue
            if not family_built(self.jobs(run), family):
                continue
            names = sbom_artifacts(self.artifacts(run), family)
            if names:
                return {"run": run, "artifacts": names}
        return None


def family_paths(family: str) -> list[str]:
    out = subprocess.check_output(
        [sys.executable, str(Path(__file__).with_name("plan_families.py")), "--paths", family],
        text=True,
    )
    return [line for line in out.splitlines() if line]


def targets(families_file: Path, develop: str = "origin/develop") -> list[dict]:
    graph = yaml.safe_load(families_file.read_text())["families"]
    releases = gh_json(
        "release", "list", "--limit", "1000",
        "--json", "tagName,publishedAt,isPrerelease",
    )
    repo = gh_json("repo", "view", "--json", "nameWithOwner")["nameWithOwner"]
    builds: DevelopBuilds | None = None
    out = []
    for family, spec in graph.items():
        entry = {"family": family, "release": None, "sboms": [], "images": [],
                 "dev_run": None, "dev_artifacts": [], "error": None}
        rel = latest_release(family, releases)
        if rel is not None:
            tag = rel["tagName"]
            version = tag.rsplit("-v", 1)[1]
            assets = gh_json("release", "view", tag, "--json", "assets")["assets"]
            entry["release"] = tag
            entry["sboms"] = sorted(a["name"] for a in assets if a["name"].endswith(".cdx.json"))
            if not entry["sboms"]:
                tags = release_tags(hub_tags(spec["image_repo"], version), version, rel["publishedAt"])
                entry["images"] = [f"{spec['image_repo']}:{t['name']}" for t in tags]

        paths = family_paths(family)
        # Like develop's own builds (origin/main...HEAD): only what develop
        # added since it forked from the release counts, so a hotfix not yet
        # merged back does not demand a develop build that never comes.
        changed = rel is None or git("diff", "--quiet", f"{rel['tagName']}...{develop}", "--", *paths).returncode != 0
        if changed:
            span = develop if rel is None else f"{rel['tagName']}..{develop}"
            since = git("log", "-1", "--format=%H", span, "--", *paths).stdout.strip()
            builds = builds or DevelopBuilds(repo)
            found = builds.find(family, since) if since else None
            if found:
                entry["dev_run"], entry["dev_artifacts"] = found["run"], found["artifacts"]
            else:
                entry["error"] = f"develop changed {family} at {since[:12]} and no develop build since covers all of it"

        how = [f"{len(entry['sboms'])} release SBOM(s)" if entry["sboms"] else f"{len(entry['images'])} image(s)"]
        if entry["dev_run"]:
            how.append(f"develop run {entry['dev_run']}")
        print(f"{family}: {entry['release'] or 'unreleased'}, {', '.join(how)} {entry['error'] or ''}".rstrip(),
              file=sys.stderr)
        out.append(entry)
    return out


# --- cli -------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    t = sub.add_parser("targets", help="print what to scan, one entry per family")
    t.add_argument("--families", type=Path, default=DEFAULT_FAMILIES)

    r = sub.add_parser("report", help="classify rules from Grype JSON results")
    r.add_argument("--ignore", type=Path, required=True, help="ignore.yaml being audited (develop)")
    r.add_argument("--baseline", type=Path, required=True, help="ignore.yaml on main")
    r.add_argument("--results", type=Path, required=True)
    r.add_argument("--targets", type=Path, help="output of `targets`: every family in it must have scanned ok")
    r.add_argument("--pruned", type=Path, help="write the ignore file without unused rules here")
    r.add_argument("--summary", type=Path, help="markdown summary")
    r.add_argument("--json", type=Path, help="full classification as JSON")

    c = sub.add_parser("check-fix", help="refuse deletions no rebuilt family's Grype step would re-check")
    c.add_argument("--before", type=Path, required=True, help="ignore.yaml before the patch")
    c.add_argument("--after", type=Path, required=True, help="ignore.yaml after the patch")
    c.add_argument("--audit", type=Path, required=True, help="audit.json from `report`")
    c.add_argument("--rebuilt", required=True, help="JSON array of the families the patch rebuilds")

    args = ap.parse_args()

    if args.cmd == "check-fix":
        bad = unproven_removals(
            args.before.read_text(), args.after.read_text(),
            json.loads(args.audit.read_text()), set(json.loads(args.rebuilt)),
        )
        for line in bad:
            print(f"::error::{line}", file=sys.stderr)
        return 1 if bad else 0

    if args.cmd == "targets":
        json.dump(targets(args.families), sys.stdout)
        print()
        return 0

    text = args.ignore.read_text()
    rules = [e.rule for g in parse_ignore(text) for e in g.entries]
    baseline = (yaml.safe_load(args.baseline.read_text()) or {}).get("ignore") or []
    expected = [t["family"] for t in json.loads(args.targets.read_text())] if args.targets else None
    results, status = load_results(args.results, expected)
    usage = tally(results, {rule_key(r) for r in rules})
    classes = classify(rules, baseline, usage)
    complete = bool(status) and all(s == "ok" for s in status.values())

    if args.summary:
        args.summary.write_text(summary_md(classes, status, complete))
    if args.json:
        args.json.write_text(json.dumps({"complete": complete, "status": status, **classes}, indent=2))
    if args.pruned:
        drop = {it["key"] for it in classes["unused"]} if complete else set()
        args.pruned.write_text(prune(text, drop))

    print(
        f"rules: {len(rules)}, gating {len(classes['gating'])}, quiet {len(classes['quiet'])}, "
        f"unused {len(classes['unused'])}, unreleased {len(classes['unreleased'])}; "
        f"scans complete: {complete}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
