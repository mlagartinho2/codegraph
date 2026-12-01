#!/usr/bin/env python3
"""Explain how complete an indexed repo's graph is, and what to fix next.

    python3 scripts/diagnose.py                       # every repo in ./codegraph.db
    python3 scripts/diagnose.py --db ~/codegraph-data/codegraph.db --repo my-service
    python3 scripts/diagnose.py --package-depth 4     # finer package grouping
    python3 scripts/diagnose.py --json                # machine-readable

Reports, per repo: compiler errors by type (with the usual cause of each), whether Lombok ran,
extractor warnings, and unresolved call targets grouped by the package of their receiver type.
The output names packages but no source code, so it is safe to share outside the team.
Standard library only.
"""
import argparse
import collections
import json
import os
import sqlite3
import sys

HINTS = {
    "compiler.err.cant.resolve.location.args":
        "a method that is not in the source: generated code (Lombok, MapStruct) or a missing library",
    "compiler.err.cant.resolve.location":
        "a missing symbol: Lombok's @Slf4j log field, a generated class, or a missing library",
    "compiler.err.cant.resolve":
        "a missing class: often generated code (QueryDSL Q classes, OpenAPI models, JAXB); run mvn compile first",
    "compiler.err.doesnt.exist":
        "a missing package: incomplete classpath, a sibling module, or generated sources not built",
    "compiler.err.cant.apply.symbol":
        "no matching constructor or method: often a Lombok-generated constructor",
    "compiler.err.cant.apply.symbols":
        "no matching overload: usually a knock-on effect of another missing type",
    "compiler.err.prob.found.req":
        "incompatible types: usually a knock-on effect of a missing type",
    "compiler.err.cant.deref":
        "calling a method on a primitive: usually a knock-on effect",
    "compiler.err.already.defined":
        "a class defined twice: the same source root indexed twice, or generated sources duplicating src",
}


def load_runs(db, repo):
    q = "SELECT repo, extractor, commit_sha, loaded_at, meta FROM runs"
    args = ()
    if repo:
        q += " WHERE repo=?"
        args = (repo,)
    runs = collections.defaultdict(dict)
    for r in db.execute(q + " ORDER BY repo, extractor", args):
        runs[r[0]][r[1]] = {"commit": r[2], "loadedAt": r[3], "meta": json.loads(r[4] or "{}")}
    return runs


def unresolved(db, repo, depth):
    """Distinct unresolved targets and their call sites, grouped by receiver package."""
    cols = {r[1] for r in db.execute("PRAGMA table_info(nodes)")}
    where = "kind='Unresolved'" + (" AND repo=?" if "repo" in cols else "")
    targets = collections.Counter()
    for nid, props in db.execute(f"SELECT id, props FROM nodes WHERE {where}", (repo,) if "repo" in cols else ()):
        receiver = json.loads(props or "{}").get("receiver") or nid[len("java:unresolved:"):].rsplit("#", 1)[0]
        group = "(unknown receiver type)" if receiver in ("?", "") else ".".join(receiver.split(".")[:depth])
        targets[(group, nid)] += 0
    calls = collections.Counter()
    for to_id, props in db.execute("SELECT to_id, props FROM edges WHERE kind='CALLS' AND repo=?"
                                   " AND to_id LIKE 'java:unresolved:%'", (repo,)):
        calls[to_id] += json.loads(props or "{}").get("count", 1)
    groups = collections.defaultdict(lambda: {"targets": 0, "callSites": 0})
    for (group, nid) in targets:
        groups[group]["targets"] += 1
        groups[group]["callSites"] += calls.get(nid, 0)
    return dict(sorted(groups.items(), key=lambda kv: -kv[1]["callSites"]))


def diagnose(db, repo, depth):
    report = {}
    for name, extractors in load_runs(db, repo).items():
        r = {"extractors": {}, "warnings": [], "compilerErrors": None, "errorKinds": [], "lombok": None}
        for ext, run in extractors.items():
            m = run["meta"]
            r["extractors"][ext] = {"commit": (run["commit"] or "")[:10], "loadedAt": run["loadedAt"]}
            r["warnings"] += [f"{ext}: {w}" for w in m.get("warnings") or []]
            if "compilerErrors" in m:
                r["compilerErrors"] = m["compilerErrors"]
                r["unresolvedCalls"] = m.get("unresolvedCalls")
                r["classpathEntries"] = m.get("classpathEntries")
                r["files"] = m.get("files")
                kinds = sorted((m.get("compilerErrorKinds") or {}).items(), key=lambda kv: -kv[1])
                r["errorKinds"] = [{"count": v, "code": k, "likelyCause": HINTS.get(k, "")} for k, v in kinds]
            if "lombok" in m:
                r["lombok"] = m["lombok"]
            if "endpoints" in m or ext == "spring":
                r["spring"] = {k: m[k] for k in ("endpoints", "repositories") if k in m}
        r["unresolvedByPackage"] = unresolved(db, name, depth)
        report[name] = r
    return report


def advice(r):
    tips = []
    kinds = {k["code"]: k["count"] for k in r["errorKinds"]}
    total = r.get("compilerErrors") or 0
    lombok = r.get("lombok") or {}
    if r.get("classpathEntries") == 0 and total:
        tips.append("No classpath was given: index with scripts/index-maven.sh so library calls resolve.")
    if isinstance(lombok, dict) and lombok and not lombok.get("ran"):
        tips.append("Sources use Lombok but it did not run: check that the Lombok jar is on the classpath.")
    if kinds.get("compiler.err.doesnt.exist", 0) + kinds.get("compiler.err.cant.resolve", 0) > total * 0.3:
        tips.append("Many missing packages or classes: run `mvn compile` in the project first so generated "
                    "sources (target/generated-sources) are indexed, and check sibling modules are on the classpath.")
    if kinds.get("compiler.err.already.defined"):
        tips.append("Classes defined twice: a source root may be indexed twice (src and generated copies).")
    unknown = r["unresolvedByPackage"].get("(unknown receiver type)", {}).get("callSites", 0)
    if unknown and r.get("unresolvedCalls") and unknown > r["unresolvedCalls"] * 0.5:
        tips.append("Most unresolved calls have an unknown receiver: they are knock-on effects of compiler "
                    "errors and should drop as the errors are fixed.")
    if total == 0 and not r["unresolvedByPackage"]:
        tips.append("Complete: no compiler errors and no unresolved calls.")
    return tips


def print_text(report):
    if not report:
        print("Nothing loaded. Index a repo first (scripts/index-maven.sh).")
        return
    for name, r in report.items():
        print(f"=== {name}")
        for ext, info in r["extractors"].items():
            print(f"  {ext:<12} commit {info['commit'] or '-':<10}  loaded {info['loadedAt']}")
        print(f"  files {r.get('files')}   classpath entries {r.get('classpathEntries')}   "
              f"compiler errors {r.get('compilerErrors')}   unresolved calls {r.get('unresolvedCalls')}")
        if r.get("lombok") is not None:
            lb = r["lombok"]
            print(f"  lombok: {'ran ' + str(lb.get('version') or '') if isinstance(lb, dict) and lb.get('ran') else lb}")
        if r.get("spring"):
            print(f"  spring: {r['spring']}")
        if r["errorKinds"]:
            print("\n  Compiler errors by type:")
            for k in r["errorKinds"]:
                print(f"    {k['count']:>6}  {k['code']}")
                if k["likelyCause"]:
                    print(f"            {k['likelyCause']}")
        if r["unresolvedByPackage"]:
            print("\n  Unresolved call targets by receiver package (targets / call sites):")
            for group, g in list(r["unresolvedByPackage"].items())[:20]:
                print(f"    {g['targets']:>5} / {g['callSites']:<6} {group}")
        if r["warnings"]:
            print("\n  Warnings:")
            for w in r["warnings"]:
                print(f"    - {w}")
        tips = advice(r)
        if tips:
            print("\n  Suggested next steps:")
            for t in tips:
                print(f"    - {t}")
        print()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=os.environ.get("CODEGRAPH_DB", "codegraph.db"))
    p.add_argument("--repo", help="only this repo")
    p.add_argument("--package-depth", type=int, default=3, help="package segments to group by (default 3)")
    p.add_argument("--json", action="store_true")
    a = p.parse_args()
    if not os.path.exists(a.db):
        sys.exit(f"Database not found: {a.db}")
    db = sqlite3.connect(a.db)
    report = diagnose(db, a.repo, a.package_depth)
    if a.json:
        for r in report.values():
            r["advice"] = advice(r)
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print_text(report)


if __name__ == "__main__":
    main()
