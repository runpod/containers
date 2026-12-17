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
    grype_ignore_audit.py prune-file --audit AUDIT.json FILE   # in place
    grype_ignore_audit.py check-fix ...    # deletions no build would re-check
    grype_ignore_audit.py pr-text ...      # title and body of the weekly PR
    grype_ignore_audit.py agent-text BODY  # the agent's part of an earlier body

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


def gating_families(workflows: Path = Path(__file__).resolve().parents[1] / "workflows") -> set[str]:
    """Families whose build job's Grype step fails the build (`fail-on-findings`).

    Only those prove a deletion: a report-only step passes whatever it finds.
    Read from the `build-<family>` jobs, so a workflow change is picked up.
    """
    gating = set()
    for f in sorted(workflows.glob("*.yml")):
        for job_id, job in ((yaml.safe_load(f.read_text()) or {}).get("jobs") or {}).items():
            if not str(job_id).startswith("build-"):
                continue
            for step in job.get("steps") or []:
                if str(step.get("uses", "")).endswith("actions/grype") and \
                        str((step.get("with") or {}).get("fail-on-findings", "")).lower() == "true":
                    gating.add(job_id.removeprefix("build-"))
    return gating


def unproven(before: str, after: str, audit: dict, rebuilt: set[str]) -> dict[str, str]:
    """Rules deleted between `before` and `after` that no build would re-check,
    by key, with the reason.

    A PR proves a fix's deletion only through the Grype step of the families
    it rebuilds, and only where that step fails the build: pass `rebuilt`
    already narrowed to `gating_families()`. A rule that also matched images
    of another family would be dropped there with nothing scanning it, so it
    must stay. A deleted rule
    the audit never listed is refused too, unless the audit found it unused:
    those go anyway, and an earlier week's commit on the open branch may have
    deleted one that has since gone unused.
    """
    kept = {rule_key(e.rule) for g in parse_ignore(after) for e in g.entries}
    gone = [e.rule for g in parse_ignore(before) for e in g.entries if rule_key(e.rule) not in kept]
    if not audit.get("complete"):
        return {rule_key(r): f"{rule_label(r)}: the audit was incomplete, so which families need it is unknown"
                for r in gone}
    seen = {it["key"]: it for kind in ("gating", "quiet", "unused") for it in audit.get(kind, [])}
    bad = {}
    for rule in gone:
        k = rule_key(rule)
        item = seen.get(k)
        if item is None:
            bad[k] = f"{rule_label(rule)}: not in the audit's in-use rules"
        elif not set(item["families"]) <= rebuilt:
            others = ", ".join(sorted(set(item["families"]) - rebuilt))
            bad[k] = f"{rule_label(rule)}: also matches {others}, which this change does not rebuild"
    return bad


def unproven_removals(before: str, after: str, audit: dict, rebuilt: set[str]) -> list[str]:
    return list(unproven(before, after, audit, rebuilt).values())


def added_rules(before: str, after: str) -> list[str]:
    """Rules in `after` that `before` does not have, as labels.

    A widened rule is a new key too (location, version are part of it). Either
    would let a build pass that should fail, so the deletion it comes with
    would look proven when it is not.
    """
    had = {rule_key(e.rule) for g in parse_ignore(before) for e in g.entries}
    return [rule_label(e.rule) for g in parse_ignore(after) for e in g.entries if rule_key(e.rule) not in had]


def restore_unproven(before: str, after: str, audit: dict, rebuilt: set[str]) -> tuple[str, list[str]]:
    """`after`, with every deletion `unproven` refuses put back.

    An earlier week's deletion on the open branch can stop being provable (the
    rule matches again somewhere the branch does not gate). Restoring an
    ignore rule never breaks a build, so it goes back instead of stalling the
    PR. Only the groups that get a rule back are rebuilt, from `before` minus
    their provable deletions; every other group keeps its text from `after`,
    so the agent's rewording elsewhere stays. Groups only `after` has (rules a
    person added on the branch) are kept, at the end.
    """
    bad = unproven(before, after, audit, rebuilt)
    if not bad:
        return after, []
    b_lines = before.splitlines(keepends=True)
    a_lines = after.splitlines(keepends=True)
    b_groups, a_groups = parse_ignore(before), parse_ignore(after)
    a_group = {rule_key(e.rule): g for g in a_groups for e in g.entries}
    b_keys = {rule_key(e.rule) for g in b_groups for e in g.entries}
    blocks = []
    for g in b_groups:
        keys = [rule_key(e.rule) for e in g.entries]
        if any(k in bad for k in keys):
            gone = [e for e in g.entries if rule_key(e.rule) not in a_group and rule_key(e.rule) not in bad]
            skip = {n for e in gone for n in range(e.start, e.end)}
            blocks.append("".join(b_lines[n] for n in range(g.comment_start, g.entries[-1].end) if n not in skip))
        elif (ag := next((a_group[k] for k in keys if k in a_group), None)) is not None:
            blocks.append("".join(a_lines[ag.comment_start:ag.entries[-1].end]))
    for ag in a_groups:
        if not any(rule_key(e.rule) in b_keys for e in ag.entries):
            blocks.append("".join(a_lines[ag.comment_start:ag.entries[-1].end]))
    header = "".join(a_lines[:a_groups[0].comment_start]) if a_groups else after.rstrip("\n").replace("ignore: []", "ignore:") + "\n"
    out = header + "\n".join(blocks)
    parse_ignore(out)
    return out, list(bad.values())


# --- targets ---------------------------------------------------------------


SUMMARY_RE = re.compile(r"<!-- grype-ignore-audit:summary (.*?) -->")
FIXES_RE = re.compile(r"<!-- grype-ignore-audit:fixes -->\n(.*?)\n<!-- grype-ignore-audit:fixes-end -->", re.S)


FAMILY_HEADING_RE = re.compile(r"^### ([\w.-]+):", re.M)


def landed(version: str, added: str | None) -> bool:
    """Whether `version` is in the PR's added lines (`None`: not checked).
    Tolerates trailing punctuation and a leading `v` on one side only
    (`v1.6.0` vs `ARG ...=1.6.0`)."""
    if added is None:
        return True
    version = version.rstrip(".,;:)")
    return version in added or version.removeprefix("v") in added


def current_text(
    summary: str, fixes: str, rebuilt: list[str], added: str | None = None, carried: str = "",
) -> tuple[str, str]:
    """The agent's summary and body, without the parts the PR no longer carries.

    Text carries over from earlier weeks, and develop can take the same bump
    first (the staleness scraper), so the diff may no longer have it. Matched
    from the playbook's format: summary parts `<family> <thing> <version>`
    (bumps joined by " and ", families by "; "), body sections
    `### <family>: <thing> <old> -> <new>`. A part is kept while its family is
    rebuilt and, if it was already in `carried` (the previous PR body), while
    its new version is among the diff's added lines (`added`). This run's own
    text is not version-checked: the agent just made that change, and a pin
    can be written differently (a commit SHA). Sections that name no family
    (`### For the reviewer`, prose before the first heading) stay while any
    family section does. With nothing rebuilt, no agent text is kept; a body
    carried over whole with no family sections goes once no summary part
    survives.
    """
    keep = set(rebuilt)
    if not keep:
        return "", ""
    old = agent_text(carried) if carried else {"summary": "", "body": ""}
    old_bumps = {f"{p.partition(' ')[0]} {b}" for p in old["summary"].split("; ") for b in p.partition(" ")[2].split(" and ")}
    old_headings = {line.strip() for line in old["body"].splitlines() if line.startswith("### ")}

    parts_out = []
    for part in summary.split("; "):
        family, _, bumps = part.partition(" ")
        if family not in keep:
            continue
        bumps = " and ".join(b for b in bumps.split(" and ")
                             if b and (f"{family} {b}" not in old_bumps or landed(b.split()[-1], added)))
        if bumps:
            parts_out.append(f"{family} {bumps}")
    summary = "; ".join(parts_out)

    def kept_section(p: str) -> bool:
        m = FAMILY_HEADING_RE.match(p)
        if m is None:
            return True
        heading = p.splitlines()[0].strip()
        new_version = re.match(r"^### .*->\s*(\S+)", heading)
        return m.group(1) in keep and (heading not in old_headings or new_version is None
                                       or landed(new_version.group(1), added))

    starts = [m.start() for m in re.finditer(r"^### ", fixes, re.M)]
    parts = [fixes[:starts[0]]] + [fixes[a:b] for a, b in zip(starts, starts[1:] + [len(fixes)])] if starts \
        else [fixes]
    family_parts = [p for p in parts[1:] if FAMILY_HEADING_RE.match(p)]
    if family_parts and not any(kept_section(p) for p in family_parts):
        return "", ""
    if not family_parts and not summary and old["body"] and fixes.strip() == old["body"].strip():
        return "", ""
    return summary, "".join(p for p in parts if kept_section(p)).strip()


def pr_text(
    before: str, after: str, audit: dict, rebuilt: list[str], agent: dict,
    previous_body: str, notes: str, run_url: str, branch: str, gating: set[str] | None = None,
    added: str | None = None,
) -> dict:
    """Title and body for the weekly PR, from its whole diff against develop.

    The rule table and the title come from the diff, so they stay true as weekly
    commits pile up. The agent's own text (`summary`, `body`) is kept from the
    previous body when this run's agent changed nothing.
    """
    kept = {rule_key(e.rule) for g in parse_ignore(after) for e in g.entries}
    gone = [e.rule for g in parse_ignore(before) for e in g.entries if rule_key(e.rule) not in kept]
    unused = {it["key"] for it in audit.get("unused", [])}
    used = {it["key"]: it for kind in ("gating", "quiet") for it in audit.get(kind, [])}

    summary = (agent.get("summary") or "").strip()
    fixes = (agent.get("body") or "").strip()
    if not fixes and (m := FIXES_RE.search(previous_body)):
        fixes = m.group(1).strip()
        if m := SUMMARY_RE.search(previous_body):
            summary = m.group(1).strip()
    summary, fixes = current_text(summary, fixes, rebuilt, added, previous_body)

    n = len(gone)
    rules = f"{n} Grype ignore rule{'s' if n != 1 else ''}"
    if rebuilt:
        what = summary or ", ".join(rebuilt)
        title = f"fix: {what}, clear {rules}" if n else f"fix: {what}"
    else:
        title = f"chore: drop {n} unused Grype ignore rule{'s' if n != 1 else ''}"

    proving = [f for f in rebuilt if gating is None or f in gating]
    report_only = [f for f in rebuilt if f not in proving]
    n_unused = sum(1 for r in gone if rule_key(r) in unused)
    n_fixed = n - n_unused
    out = []
    if rebuilt:
        line = f"Takes upstream fixes for {', '.join(rebuilt)}"
        if n_fixed:
            line += f" and removes the {n_fixed} Grype ignore rule{'s' if n_fixed != 1 else ''} they make unnecessary"
        if n_unused:
            line += f", plus {n_unused} that no longer match{'es' if n_unused == 1 else ''} anything"
        out.append(line + ".")
    else:
        out.append(f"Removes {n} Grype ignore rule{'s' if n != 1 else ''} that no longer "
                   f"match{'es' if n == 1 else ''} anything. No image changes.")
    out.append("")
    if fixes:
        out += [f"<!-- grype-ignore-audit:summary {summary} -->", "## Fixes",
                "<!-- grype-ignore-audit:fixes -->", fixes, "<!-- grype-ignore-audit:fixes-end -->", ""]
    if gone:
        out += ["## Ignore rules removed", "", "| Rule | Why it can go |", "|---|---|"]
        for rule in gone:
            k = rule_key(rule)
            if k in unused:
                why = "matched nothing in any scanned image"
            elif k in used:
                why = f"cleared by the fix above (matched {', '.join(used[k]['families'])})"
            else:
                why = "removed on this branch"
            out.append(f"| `{rule_label(rule)}` | {why} |")
        out.append("")
    out += ["## Before merging", ""]
    start = (f"- [ ] Start the checks: \"Approve and run workflows\" on this PR, push to `{branch}`, "
             "or close and reopen it. It was opened with `GITHUB_TOKEN`, so its runs wait for a person.")
    if rebuilt:
        out += ["- [ ] Read the diff. The changes under `official-templates/` were written by an AI agent.",
                start,
                f"- [ ] The builds of {', '.join(rebuilt)} pass. "
                + ("Their Grype step fails if a removed rule is still needed."
                   if not report_only else
                   f"The Grype step of {', '.join(proving) or 'none of them'} fails if a removed rule is still "
                   f"needed; {', '.join(report_only)} only report, so rules that match only there were kept."),
                "- [ ] Anything listed under \"For the reviewer\" above is checked."]
    else:
        out += [start,
                "- [ ] Only `ignore.yaml` changes, so no image is rebuilt: the audit run below is the evidence."]
    out.append("")
    if notes.strip():
        out += ["<details><summary>Checked this week and left unchanged</summary>", "", notes.strip(), "",
                "</details>", ""]
    out += ["---",
            f"Opened by the weekly [Grype ignore audit]({run_url}). Each Monday adds new fixes as commits "
            "here, and the PR closes itself once nothing is left to change."]
    return {"title": title, "body": "\n".join(out) + "\n"}


def agent_text(body: str) -> dict:
    """The agent's {summary, body} as an earlier run left them in the PR body."""
    fixes = FIXES_RE.search(body)
    summary = SUMMARY_RE.search(body)
    return {"summary": summary.group(1).strip() if summary and fixes else "",
            "body": fixes.group(1).strip() if fixes else ""}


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


# Jobs per page when listing a run's jobs. Pages of 70+ jobs of a large build
# run get HTTP 502 from GitHub; 30 and below came back whole.
JOBS_PAGE_SIZE = 20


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
            # Not `gh run view --json jobs`, which asks for 100 jobs a page.
            out = subprocess.check_output(
                ["gh", "api", "--paginate", "--jq", ".jobs[] | {name, conclusion}",
                 f"repos/{self.repo}/actions/runs/{run}/jobs?per_page={JOBS_PAGE_SIZE}"],
                text=True,
            )
            self._jobs[run] = [json.loads(line) for line in out.splitlines() if line]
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

    rs = sub.add_parser("restore", help="put back deletions no rebuilt family's Grype step would re-check")
    rs.add_argument("--before", type=Path, required=True, help="ignore.yaml on develop")
    rs.add_argument("--audit", type=Path, required=True)
    rs.add_argument("--rebuilt", required=True, help="JSON array of the families the PR rebuilds")
    rs.add_argument("file", type=Path, help="ignore.yaml on the PR branch, rewritten in place")

    c = sub.add_parser("check-fix", help="refuse deletions no rebuilt family's Grype step would re-check")
    c.add_argument("--before", type=Path, required=True, help="ignore.yaml before the patch")
    c.add_argument("--after", type=Path, required=True, help="ignore.yaml after the patch")
    c.add_argument("--audit", type=Path, required=True, help="audit.json from `report`")
    c.add_argument("--rebuilt", required=True, help="JSON array of the families the patch rebuilds")

    ca = sub.add_parser("check-added", help="refuse ignore rules added or widened between two files")
    ca.add_argument("--before", type=Path, required=True)
    ca.add_argument("--after", type=Path, required=True)

    pf = sub.add_parser("prune-file", help="drop the audit's unused rules from an ignore file, in place")
    pf.add_argument("--audit", type=Path, required=True)
    pf.add_argument("file", type=Path)

    pt = sub.add_parser("pr-text", help="title and body of the weekly PR, as JSON")
    pt.add_argument("--before", type=Path, required=True, help="ignore.yaml on develop")
    pt.add_argument("--after", type=Path, required=True, help="ignore.yaml on the PR branch")
    pt.add_argument("--audit", type=Path, required=True)
    pt.add_argument("--rebuilt", required=True, help="JSON array of the families the PR rebuilds")
    pt.add_argument("--agent", type=Path, help="the agent's {summary, body}, if it ran")
    pt.add_argument("--previous-body", type=Path, help="the open PR's current body")
    pt.add_argument("--notes", type=Path, help="the agent's \"left unchanged\" notes")
    pt.add_argument("--run-url", required=True)
    pt.add_argument("--branch", required=True)
    pt.add_argument("--diff", type=Path, help="the PR's diff against develop: carried-over agent text must match it")

    at = sub.add_parser("agent-text", help="the agent's {summary, body} from an existing PR body")
    at.add_argument("body", type=Path)

    args = ap.parse_args()

    if args.cmd == "agent-text":
        json.dump(agent_text(args.body.read_text()), sys.stdout)
        print()
        return 0

    if args.cmd == "prune-file":
        audit = json.loads(args.audit.read_text())
        if not audit.get("complete"):
            print("audit incomplete: nothing pruned", file=sys.stderr)
            return 0
        drop = {it["key"] for it in audit.get("unused", [])}
        text = args.file.read_text()
        args.file.write_text(prune(text, drop))
        return 0

    if args.cmd == "pr-text":
        def read(p: Path | None) -> str:
            return p.read_text() if p and p.exists() else ""
        agent = json.loads(read(args.agent) or "{}")
        json.dump(pr_text(
            args.before.read_text(), args.after.read_text(), json.loads(args.audit.read_text()),
            json.loads(args.rebuilt), agent, read(args.previous_body), read(args.notes),
            args.run_url, args.branch, gating_families(),
            "\n".join(l[1:] for l in read(args.diff).splitlines() if l.startswith("+") and not l.startswith("+++"))
            if args.diff else None,
        ), sys.stdout)
        print()
        return 0

    if args.cmd == "restore":
        text, restored = restore_unproven(
            args.before.read_text(), args.file.read_text(),
            json.loads(args.audit.read_text()), set(json.loads(args.rebuilt)) & gating_families(),
        )
        args.file.write_text(text)
        for line in restored:
            print(f"::warning::restored {line}", file=sys.stderr)
        return 0

    if args.cmd == "check-added":
        added = added_rules(args.before.read_text(), args.after.read_text())
        for line in added:
            print(f"::error::adds or widens {line}", file=sys.stderr)
        return 1 if added else 0

    if args.cmd == "check-fix":
        bad = unproven_removals(
            args.before.read_text(), args.after.read_text(),
            json.loads(args.audit.read_text()), set(json.loads(args.rebuilt)) & gating_families(),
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
