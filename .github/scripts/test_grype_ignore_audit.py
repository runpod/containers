#!/usr/bin/env python3
"""Unit tests for grype_ignore_audit.py:

    python3 .github/scripts/test_grype_ignore_audit.py
"""

import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import yaml  # noqa: E402

import grype_ignore_audit  # noqa: E402
from grype_ignore_audit import (  # noqa: E402
    added_rules,
    agent_text,
    classify,
    current_text,
    family_built,
    gating_families,
    load_results,
    parse_ignore,
    pr_text,
    prune,
    release_tags,
    restore_unproven,
    rule_key,
    sbom_artifacts,
    tally,
    unproven_removals,
)

REPO_IGNORE = Path(__file__).resolve().parents[1] / "actions" / "grype" / "ignore.yaml"

SAMPLE = """\
# header

ignore:
  # one rule
  - vulnerability: CVE-1
    package:
      name: tar
      type: deb

  # two rules, one scoped
  - vulnerability: GO-1
    package:
      name: golang.org/x/net
      type: go-module
      location: /usr/local/bin/runpodctl
  - vulnerability: GO-2
    package:
      name: golang.org/x/net
      type: go-module
      location: "/usr/{bin/a,lib/*/b.so*}"

  # last group, no vulnerability
  - package:
      name: openssl
      version: "1.1.1k"
      type: binary
      location: "/opt/openssl/**"
"""

RULES = (yaml.safe_load(SAMPLE))["ignore"]
CVE1, GO1, GO2, OPENSSL = (rule_key(r) for r in RULES)


def echo(rule):
    """A rule as Grype echoes it in appliedIgnoreRules: empty fields filled in."""
    pkg = {"name": "", "language": "", "type": "", **rule.get("package", {})}
    return {"namespace": "", **rule, "package": pkg}


def match(rule, severity="High", state="fixed", vid="X"):
    return {
        "vulnerability": {"id": vid, "severity": severity, "fix": {"state": state}},
        "appliedIgnoreRules": [echo(rule), {"namespace": "", "fix-state": "not-fixed"}],
    }


failures = 0


def check(name, got, want):
    global failures
    if got != want:
        failures += 1
        print(f"FAIL {name}\n  got:  {got!r}\n  want: {want!r}")
    else:
        print(f"ok   {name}")


# rule_key: the YAML entry and Grype's echo of it must compare equal.
for r in RULES:
    check(f"echo matches yaml: {r.get('vulnerability', 'pkg')}", rule_key(echo(r)), rule_key(r))
check("version is part of the key",
      rule_key({"package": {"name": "a", "version": "1"}}) == rule_key({"package": {"name": "a"}}),
      False)
check("location is part of the key", GO1 == rule_key({**RULES[1], "package": {**RULES[1]["package"], "location": "/x"}}), False)

# parse_ignore: groups and spans.
groups = parse_ignore(SAMPLE)
check("group count", len(groups), 3)
check("entries per group", [len(g.entries) for g in groups], [1, 2, 1])

# The real file has to parse, and pruning nothing has to be a no-op.
real = REPO_IGNORE.read_text()
check("repo ignore.yaml parses", len(parse_ignore(real)) > 0, True)
check("prune nothing is identity", prune(real, set()), real)

# prune: one entry of a two-entry group keeps the comment.
out = prune(SAMPLE, {GO1})
check("partial group keeps comment", "# two rules, one scoped" in out, True)
check("partial group drops the entry", "runpodctl" in out, False)
check("partial group keeps the sibling", [rule_key(r) for r in yaml.safe_load(out)["ignore"]],
      [CVE1, GO2, OPENSSL])

# prune: a whole group goes with its comment and one blank line.
out = prune(SAMPLE, {GO1, GO2})
check("whole group drops comment", "# two rules" in out, False)
check("no double blank lines", "\n\n\n" in out, False)
check("whole group rules", [rule_key(r) for r in yaml.safe_load(out)["ignore"]], [CVE1, OPENSSL])

# prune: the last group (no blank line after it) leaves no trailing blank line.
out = prune(SAMPLE, {OPENSSL})
check("last group gone", "openssl" in out, False)
check("file ends with one newline", out.endswith("\n") and not out.endswith("\n\n"), True)

# prune: everything.
out = prune(SAMPLE, {CVE1, GO1, GO2, OPENSSL})
check("all gone parses", yaml.safe_load(out)["ignore"], None)

# tally + classify.
results = [
    ("base", "img-a", {"ignoredMatches": [match(RULES[0])]}),
    ("k3s-node", "img-b", {"ignoredMatches": [match(RULES[1], severity="Medium")]}),
    ("autoresearch", "img-c", {"ignoredMatches": [match(RULES[1], state="not-fixed")]}),
]
usage = tally(results, {CVE1, GO1, GO2, OPENSSL})
check("gating counted", (usage[CVE1].matches, usage[CVE1].gating), (1, 1))
check("medium and unfixed are not gating", (usage[GO1].matches, usage[GO1].gating), (2, 0))
check("families recorded", sorted(usage[GO1].families), ["autoresearch", "k3s-node"])
check("fix-state rule ignored", sorted(k for k, u in usage.items() if u.matches), sorted([CVE1, GO1]))

baseline = [RULES[0], RULES[1], RULES[3]]  # GO2 is develop-only
classes = classify(RULES, baseline, usage)
check("classes", {k: [i["key"] for i in v] for k, v in classes.items()},
      {"gating": [CVE1], "quiet": [GO1], "unused": [OPENSSL], "unreleased": [GO2]})

# load_results: a planned family with no result directory is "missing", so a
# partial set of scans can never look complete.
with tempfile.TemporaryDirectory() as tmp:
    d = Path(tmp) / "grype-audit-base"
    d.mkdir()
    (d / "status").write_text("ok\n")
    (d / "0.json").write_text('{"source": {"name": "runpod/base:x"}, "ignoredMatches": []}')
    res, status = load_results(Path(tmp), ["base", "pytorch"])
    check("missing family reported", status, {"base": "ok", "pytorch": "missing"})
    check("result named by its source", [(f, n) for f, n, _ in res], [("base", "runpod/base:x")])
    (Path(tmp) / "grype-ignore-report").mkdir()
    _, status = load_results(Path(tmp), ["base"])
    check("other artifacts are not families", sorted(status), ["base"])

# unproven_removals: a fix may only delete rules whose every family it rebuilds.
audit = {"complete": True, **classes}
check("deleting a rule matched only in a rebuilt family is fine",
      unproven_removals(SAMPLE, prune(SAMPLE, {CVE1}), audit, {"base"}), [])
check("deleting a rule another family still needs is refused",
      len(unproven_removals(SAMPLE, prune(SAMPLE, {GO1}), audit, {"k3s-node"})), 1)
check("rebuilding every family it matched is fine",
      unproven_removals(SAMPLE, prune(SAMPLE, {GO1}), audit, {"k3s-node", "autoresearch"}), [])
check("deleting a rule the audit found unused is fine",
      unproven_removals(SAMPLE, prune(SAMPLE, {OPENSSL}), audit, {"base"}), [])
check("deleting a develop-only rule the audit has not judged is refused",
      len(unproven_removals(SAMPLE, prune(SAMPLE, {GO2}), audit, {"base"})), 1)
check("an incomplete audit refuses every deletion",
      len(unproven_removals(SAMPLE, prune(SAMPLE, {CVE1}), {**audit, "complete": False}, {"base"})), 1)
check("an incomplete audit still allows deleting nothing",
      unproven_removals(SAMPLE, SAMPLE, {**audit, "complete": False}, {"base"}), [])

# restore_unproven: a deletion that can no longer be proven goes back, so the
# PR keeps publishing; provable deletions stay.
after = prune(SAMPLE, {CVE1, GO1})  # GO1 also matches autoresearch, not rebuilt
text_back, restored = restore_unproven(SAMPLE, after, audit, {"base", "k3s-node"})
check("unprovable deletion restored", [rule_key(r) for r in yaml.safe_load(text_back)["ignore"]],
      [GO1, GO2, OPENSSL])
check("restore says what it put back", len(restored), 1)
check("restored file passes check-fix", unproven_removals(SAMPLE, text_back, audit, {"base", "k3s-node"}), [])
other = prune(SAMPLE, {GO1}).replace("# one rule", "# reworded elsewhere")
text_back, _ = restore_unproven(SAMPLE, other, audit, {"k3s-node"})
check("restore keeps the agent's text in other groups", "# reworded elsewhere" in text_back, True)
check("restore puts the rule back in its group", [rule_key(r) for r in yaml.safe_load(text_back)["ignore"]],
      [CVE1, GO1, GO2, OPENSSL])
check("nothing to restore is identity", restore_unproven(SAMPLE, after, audit, {"base", "k3s-node", "autoresearch"}),
      (after, []))

check("restore keeps a rule a person added on the branch",
      GO1 in [rule_key(r) for r in yaml.safe_load(restore_unproven(
          SAMPLE, prune(SAMPLE, {CVE1}) + "\n  # added by hand\n  - vulnerability: GO-1\n    package:\n"
          "      name: golang.org/x/net\n      type: go-module\n", audit, set())[0])["ignore"]], True)

# added_rules: a patch may not add or widen a rule, or its own deletion would look proven.
check("no additions", added_rules(SAMPLE, prune(SAMPLE, {CVE1})), [])
widened = SAMPLE.replace("      location: /usr/local/bin/runpodctl\n", "")
check("dropping a location widens the rule", len(added_rules(SAMPLE, widened)), 1)
check("a new rule is an addition",
      len(added_rules(SAMPLE, SAMPLE + "  - vulnerability: CVE-9\n    package:\n      name: tar\n      type: deb\n")), 1)


# current_text: carried-over agent text loses families the PR no longer rebuilds.
body = ("### k3s-node: k3s v1.37.2 -> v1.37.3\nwhy\n\n### autoresearch: runpodctl 3.1 -> 3.2\nwhy\n\n"
        "### For the reviewer\ncheck a node")
summ, fx = current_text("k3s-node k3s v1.37.3; autoresearch runpodctl v3.2.0", body, ["k3s-node"])
check("summary keeps rebuilt families only", summ, "k3s-node k3s v1.37.3")
check("body drops the family no longer rebuilt", "autoresearch" in fx, False)
check("body keeps the rebuilt family and the reviewer notes",
      ("### k3s-node:" in fx, "### For the reviewer" in fx), (True, True))
check("nothing rebuilt drops all agent text", current_text("k3s-node k3s v1.37.3", body, []), ("", ""))
check("all families rebuilt is identity",
      current_text("k3s-node k3s v1.37.3", body, ["k3s-node", "autoresearch"]), ("k3s-node k3s v1.37.3", body))


# current_text with the diff: a bump carried over from the previous body goes
# once the diff no longer has it, even while its family is still rebuilt.
two = ("### k3s-node: k3s v1.37.2+k3s1 -> v1.37.3+k3s1\nwhy\n\n### k3s-node: runc v1.4.4 -> v1.6.0\nwhy\n\n"
       "### For the reviewer\ncheck a node")
two_summary = "k3s-node k3s v1.37.3+k3s1 and runc v1.6.0"


def previous(summary, body):
    return (f"<!-- grype-ignore-audit:summary {summary} -->\n## Fixes\n<!-- grype-ignore-audit:fixes -->\n"
            f"{body}\n<!-- grype-ignore-audit:fixes-end -->\n")


prev = previous(two_summary, two)
summ, fx = current_text(two_summary, two, ["k3s-node"], 'default = "v1.37.3+k3s1"', prev)
check("carried summary drops a bump the diff lost", summ, "k3s-node k3s v1.37.3+k3s1")
check("carried body drops a section the diff lost", ("runc" in fx, "k3s v1.37.2+k3s1 ->" in fx), (False, True))
check("a version without its v prefix in the diff counts",
      current_text("k3s-node runc v1.6.0", two, ["k3s-node"], "ARG RUNC_VERSION=1.6.0", prev)[0], "k3s-node runc v1.6.0")
check("no carried bump left drops all agent text",
      current_text("k3s-node runc v1.6.0", two, ["k3s-node"], "unrelated", prev), ("", ""))
fresh = "### comfyui: ComfyUI-Manager 3.30 -> 3.31.\nwhy"
check("this run's text is not version-checked (pin written as a commit SHA)",
      current_text("comfyui ComfyUI-Manager 3.31", fresh, ["comfyui"], "+ git checkout 0123abcd", prev),
      ("comfyui ComfyUI-Manager 3.31", fresh))
check("new text next to carried text keeps, carried text the diff lost goes",
      current_text(two_summary + "; comfyui ComfyUI-Manager 3.31", two + "\n\n" + fresh, ["k3s-node", "comfyui"],
                   'default = "v1.37.3+k3s1"', prev)[0], "k3s-node k3s v1.37.3+k3s1; comfyui ComfyUI-Manager 3.31")
check("trailing punctuation on a carried version",
      current_text("k3s-node runc v1.6.0", "### k3s-node: runc v1.4.4 -> v1.6.0.\nwhy", ["k3s-node"], "v1.6.0",
                   previous("k3s-node runc v1.6.0", "### k3s-node: runc v1.4.4 -> v1.6.0.\nwhy"))[1],
      "### k3s-node: runc v1.4.4 -> v1.6.0.\nwhy")


# Carried text with no family sections, or prose before them, expires too.
prose = "Bumped k3s to v1.37.3+k3s1 for the stdlib CVEs."
check("carried prose-only body goes with its summary",
      current_text("k3s-node k3s v1.37.3+k3s1", prose, ["k3s-node"], "unrelated",
                   previous("k3s-node k3s v1.37.3+k3s1", prose)), ("", ""))
check("carried prose-only body stays while its summary does",
      current_text("k3s-node k3s v1.37.3+k3s1", prose, ["k3s-node"], "v1.37.3+k3s1",
                   previous("k3s-node k3s v1.37.3+k3s1", prose)), ("k3s-node k3s v1.37.3+k3s1", prose))
lead = "Intro line.\n\n" + two
check("prose before the sections goes with them",
      current_text(two_summary, lead, ["k3s-node"], "unrelated", previous(two_summary, lead)), ("", ""))
only_reviewer = "### For the reviewer\ncheck a node"
check("a carried body with only reviewer notes goes with its summary",
      current_text("k3s-node runc v1.6.0", only_reviewer, ["k3s-node"], "unrelated",
                   previous("k3s-node runc v1.6.0", only_reviewer)), ("", ""))
t = pr_text(SAMPLE, prune(SAMPLE, {OPENSSL}), audit, [], {}, previous(two_summary, two), "", "u", "b")
check("nothing rebuilt: no Fixes section under 'No image changes'",
      ("No image changes." in t["body"], "## Fixes" in t["body"], t["title"].startswith("chore:")), (True, False, True))

# gating_families: only build jobs whose Grype step fails the build prove a deletion.
g = gating_families()
check("report-only families do not prove", {"pytorch-cluster", "ray-cluster"} & g, set())
check("gating families found", {"base", "pytorch", "k3s-node", "comfyui"} <= g, True)

t = pr_text(SAMPLE, prune(SAMPLE, {CVE1}), audit, ["pytorch", "pytorch-cluster"],
            {"summary": "pytorch x 1", "body": "b"}, "", "", "https://run", "b", {"pytorch"})
check("checklist names report-only families", "pytorch-cluster only report" in t["body"], True)

# family_built / sbom_artifacts: develop runs count only when every shard of
# the family built, and build-pytorch is not build-pytorch-cluster.
jobs = [
    {"name": "base / build-pytorch (cu1281)", "conclusion": "success"},
    {"name": "base / build-pytorch (cu1300)", "conclusion": "success"},
    {"name": "base / build-pytorch-cluster", "conclusion": "cancelled"},
    {"name": "k3s-node / build-k3s-node", "conclusion": "success"},
    {"name": "base / build-burn (cuda1300)", "conclusion": "cancelled"},
    {"name": "base / build-burn (cuda1281)", "conclusion": "success"},
]
check("all shards built", family_built(jobs, "pytorch"), True)
check("prefix family not confused", family_built(jobs, "pytorch-cluster"), False)
check("unsharded family", family_built(jobs, "k3s-node"), True)
check("one cancelled shard", family_built(jobs, "burn"), False)
check("family not in the run", family_built(jobs, "vllm"), False)
arts = [
    {"name": "sbom-pytorch.cu1281", "expired": False},
    {"name": "sbom-pytorch-cluster.cu1281", "expired": False},
    {"name": "sbom-pytorch.cu1300", "expired": True},
    {"name": "sbom-k3s-node", "expired": False},
]
check("shard artifacts, expired dropped", sbom_artifacts(arts, "pytorch"), ["sbom-pytorch.cu1281"])
check("single artifact", sbom_artifacts(arts, "k3s-node"), ["sbom-k3s-node"])

# release_tags: rc, cosign artifacts and old same-prefix tags are dropped;
# one tag per digest.
hub = [
    {"name": "2.2.0-cu1300-torch260-ubuntu2404", "digest": "d1", "tag_last_pushed": "2026-12-01T10:00:00Z"},
    {"name": "2.2.0-cu1300-torch260-ubuntu2404-alias", "digest": "d1", "tag_last_pushed": "2026-12-01T10:00:00Z"},
    {"name": "2.2.0-rc.265-cu1300-torch260-ubuntu2404", "digest": "d2", "tag_last_pushed": "2026-11-30T10:00:00Z"},
    {"name": "2.2.0-py3.10-cuda12.1.1-devel-ubuntu22.04", "digest": "d3", "tag_last_pushed": "2024-02-01T10:00:00Z"},
    {"name": "2.2.0-cu1320-torch291-ubuntu2404", "digest": "d4", "tag_last_pushed": "2026-11-30T23:00:00Z"},
    {"name": "2.2.1-cu1300-torch260-ubuntu2404", "digest": "d5", "tag_last_pushed": "2026-12-05T10:00:00Z"},
]
check("release tags", [t["name"] for t in release_tags(hub, "2.2.0", "2026-12-01T12:00:00Z")],
      ["2.2.0-cu1300-torch260-ubuntu2404", "2.2.0-cu1320-torch291-ubuntu2404"])

# pr_text: title and rule table come from the whole diff; the agent's text
# survives a week in which it changed nothing.
def text(after, rebuilt, agent=None, previous="", notes=""):
    return pr_text(SAMPLE, after, audit, rebuilt, agent or {}, previous, notes,
                   "https://run", "grype-ignore-audit/weekly")


t = text(prune(SAMPLE, {OPENSSL}), [])
check("prune only is a chore", t["title"], "chore: drop 1 unused Grype ignore rule")
check("prune only names why", "matched nothing in any scanned image" in t["body"], True)
check("prune only has no fixes section", "## Fixes" in t["body"], False)

agent = {"summary": "base tar 1.35", "body": "Bumped tar.\n\n### For the reviewer\nNothing."}
t = text(prune(SAMPLE, {OPENSSL, CVE1}), ["base"], agent)
check("fix is a fix", t["title"], "fix: base tar 1.35, clear 2 Grype ignore rules")
check("intro counts fixed and unused rules",
      t["body"].splitlines()[0],
      "Takes upstream fixes for base and removes the 1 Grype ignore rule they make unnecessary, "
      "plus 1 that no longer matches anything.")
check("fixed rule says what cleared it", "cleared by the fix above (matched base)" in t["body"], True)
check("checks note names the rebuilt family", "The builds of base pass" in t["body"], True)

again = text(prune(SAMPLE, {OPENSSL, CVE1}), ["base"], {}, previous=t["body"], notes="- tar: no release")
check("agent text kept from the previous body", again["title"], t["title"])
check("previous fixes kept", "Bumped tar." in again["body"], True)
check("notes in details", "<details><summary>Checked this week" in again["body"], True)
check("no attribution", "Claude Code" in again["body"], False)
check("agent text round-trips through the body", agent_text(t["body"]), agent)
check("no agent text in a prune-only body", agent_text(text(prune(SAMPLE, {OPENSSL}), [])["body"]),
      {"summary": "", "body": ""})
check("bump without deletions", text(SAMPLE, ["base"], agent)["title"], "fix: base tar 1.35")

# A run's jobs are paged in small pages: GitHub answers 502 for large ones.
pages = '{"name":"Build / build-base","conclusion":"success"}\n' \
        '{"name":"Build / build-pytorch (cu128)","conclusion":"failure"}\n'
with mock.patch.object(grype_ignore_audit, "gh_json", return_value=[]), \
        mock.patch.object(grype_ignore_audit.subprocess, "check_output", return_value=pages) as out:
    builds = grype_ignore_audit.DevelopBuilds("o/r")
    jobs = builds.jobs(7)
    builds.jobs(7)
argv = out.call_args.args[0]
check("jobs come from paginated gh api", argv[:3], ["gh", "api", "--paginate"])
check("jobs page size is small", f"runs/7/jobs?per_page={grype_ignore_audit.JOBS_PAGE_SIZE}" in argv[-1]
      and grype_ignore_audit.JOBS_PAGE_SIZE <= 30, True)
check("jobs are read once per run", out.call_count, 1)
check("paged jobs feed family_built", (family_built(jobs, "base"), family_built(jobs, "pytorch")),
      (True, False))

if failures:
    print(f"\n{failures} failure(s)")
    sys.exit(1)
print("\nall passed")
