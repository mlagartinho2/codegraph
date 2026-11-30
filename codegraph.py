#!/usr/bin/env python3
"""Code graph store and agent tools. Standard library only (Python 3.9+).

    codegraph.py load graph.jsonl                 # load an extractor's output (replaces that repo + extractor)
    codegraph.py find-symbol OwnerController      # search by name
    codegraph.py callers  <id-or-name> [--depth 2]
    codegraph.py callees  <id-or-name> [--depth 2]
    codegraph.py source   <id-or-name>
    codegraph.py node     <id-or-name>            # one node and a summary of its edges
    codegraph.py stats
    codegraph.py bench bench.json                 # score the graph against hand-checked answers

Every command prints JSON. The database defaults to ./codegraph.db (override with --db or
CODEGRAPH_DB).
"""
import argparse
import json
import os
import sqlite3
import sys
from collections import deque

RUNS = """
CREATE TABLE IF NOT EXISTS runs  (repo TEXT, commit_sha TEXT, root TEXT, extractor TEXT,
                                  loaded_at TEXT DEFAULT CURRENT_TIMESTAMP, meta JSON,
                                  PRIMARY KEY (repo, extractor));
"""
# extractor is the last column so databases migrated with ALTER TABLE ADD COLUMN match new ones
SCHEMA = RUNS + """
CREATE TABLE IF NOT EXISTS files (repo TEXT, path TEXT, sha256 TEXT, extractor TEXT, PRIMARY KEY (repo, path));
CREATE TABLE IF NOT EXISTS nodes (id TEXT PRIMARY KEY, repo TEXT, kind TEXT, name TEXT, fqn TEXT,
                                  file TEXT, line INT, end_line INT, framework TEXT,
                                  external INT DEFAULT 0, props JSON, extractor TEXT);
CREATE TABLE IF NOT EXISTS edges (repo TEXT, from_id TEXT, to_id TEXT, kind TEXT, file TEXT, line INT,
                                  evidence TEXT, props JSON, extractor TEXT);
CREATE INDEX IF NOT EXISTS edges_from ON edges(from_id, kind);
CREATE INDEX IF NOT EXISTS edges_to   ON edges(to_id, kind);
CREATE INDEX IF NOT EXISTS nodes_name ON nodes(name COLLATE NOCASE);
"""

PREFIX_KIND = {"java:type:": "Type", "java:method:": "Method", "java:field:": "Field",
               "java:package:": "Package", "java:unresolved:": "Unresolved"}


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    migrate(db)
    db.executescript(SCHEMA)
    return db


def migrate(db):
    """Databases from before per-extractor loading: tag every row with its repo's extractor."""
    cols = {r[1] for r in db.execute("PRAGMA table_info(nodes)")}
    if not cols or "extractor" in cols:
        return
    with db:
        for t in ("nodes", "edges", "files"):
            db.execute(f"ALTER TABLE {t} ADD COLUMN extractor TEXT")
            db.execute(f"UPDATE {t} SET extractor=(SELECT extractor FROM runs WHERE runs.repo={t}.repo)")
        db.execute("ALTER TABLE runs RENAME TO runs_v1")
        db.execute(RUNS)
        db.execute("INSERT INTO runs SELECT * FROM runs_v1")
        db.execute("DROP TABLE runs_v1")


def out(obj, pretty):
    print(json.dumps(obj, indent=2 if pretty else None, ensure_ascii=False))


# --------------------------------------------------------------------------------------------
# load
# --------------------------------------------------------------------------------------------

def cmd_load(db, a):
    meta, nodes, edges, files = None, [], [], []
    with open(a.file, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except json.JSONDecodeError as e:
                sys.exit(f"{a.file}:{n}: invalid JSON: {e}")
            t = r.get("type")
            if t == "meta":
                meta = r
            elif t == "node":
                nodes.append(r)
            elif t == "edge":
                edges.append(r)
            elif t == "file":
                files.append(r)
    if not meta or not meta.get("repo") or not meta.get("extractor"):
        sys.exit("The first record must be a meta record with a repo and an extractor name")
    repo, ext = meta["repo"], meta["extractor"]
    root = a.root or meta.get("root")

    with db:
        # only this extractor's data: a framework pack reloads without wiping the Java graph
        for t in ("nodes", "edges", "files"):
            db.execute(f"DELETE FROM {t} WHERE repo=? AND extractor=?", (repo, ext))
        db.execute("INSERT OR REPLACE INTO runs(repo, commit_sha, root, extractor, meta) VALUES (?,?,?,?,?)",
                   (repo, meta.get("commit"), root, ext, json.dumps(meta)))
        db.executemany("INSERT OR REPLACE INTO files VALUES (?,?,?,?)",
                       [(repo, f["path"], f.get("sha256"), ext) for f in files])
        db.executemany(
            "INSERT OR REPLACE INTO nodes(id, repo, kind, name, fqn, file, line, end_line, framework, external, props,"
            " extractor) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [(n["id"], repo, n.get("kind"), n.get("name"), n.get("fqn"), n.get("file"), n.get("line"),
              n.get("endLine"), n.get("framework"), 1 if n.get("external") else 0,
              json.dumps(n.get("props") or {}), ext) for n in nodes])
        db.executemany(
            "INSERT INTO edges VALUES (?,?,?,?,?,?,?,?,?)",
            [(repo, e["from"], e["to"], e["kind"], e.get("file"), e.get("line"), e.get("evidence", "resolved"),
              json.dumps(e.get("props") or {}), ext) for e in edges])
        # stub nodes for every edge end defined nowhere (library code, or a node another load just removed)
        missing = [r[0] for r in db.execute(
            "SELECT e FROM (SELECT from_id AS e FROM edges UNION SELECT to_id FROM edges)"
            " WHERE e NOT IN (SELECT id FROM nodes)")]
        db.executemany(
            "INSERT INTO nodes(id, repo, kind, name, fqn, external, props, extractor) VALUES (?,?,?,?,?,1,'{}',?)",
            [(i, repo, *stub(i), ext) for i in missing])

    return {"loaded": repo, "extractor": ext, "commit": meta.get("commit"), "root": root,
            "nodes": len(nodes), "edges": len(edges),
            "externalStubs": len(missing), "files": len(files),
            "compilerErrors": meta.get("compilerErrors"), "unresolvedCalls": meta.get("unresolvedCalls"),
            "warnings": meta.get("warnings") or []}


def stub(node_id):
    for p, kind in PREFIX_KIND.items():
        if node_id.startswith(p):
            fqn = node_id[len(p):]
            name = fqn.split("#", 1)[1].split("(", 1)[0] if "#" in fqn else fqn.rsplit(".", 1)[-1]
            if kind == "Type" and fqn.startswith("?"):
                name = fqn[1:]
            return kind, name, fqn
    return "External", node_id, node_id


# --------------------------------------------------------------------------------------------
# lookup helpers
# --------------------------------------------------------------------------------------------

def node_row(db, node_id):
    return db.execute("SELECT * FROM nodes WHERE id=?", (node_id,)).fetchone()


def summary(row):
    if row is None:
        return None
    props = json.loads(row["props"] or "{}")
    s = {"id": row["id"], "kind": row["kind"], "name": row["name"]}
    if row["file"]:
        s["file"], s["line"] = row["file"], row["line"]
    if props.get("signature"):
        s["signature"] = props["signature"]
    if row["external"]:
        s["external"] = True
    return s


def search(db, q, kind=None, include_external=False, limit=20):
    """Ranked: exact name, name prefix, name contains, fqn contains."""
    ql = q.lower()
    where = "" if include_external else " AND external=0"
    if kind:
        where += " AND kind = :kind"
    rows = db.execute(
        "SELECT *, CASE WHEN lower(name)=:q THEN 0 WHEN lower(name) LIKE :q || '%' THEN 1"
        " WHEN lower(name) LIKE '%' || :q || '%' THEN 2 ELSE 3 END AS rank"
        " FROM nodes WHERE (lower(name) LIKE '%' || :q || '%' OR lower(fqn) LIKE '%' || :q || '%')" + where +
        " ORDER BY rank, kind, fqn",
        {"q": ql, "kind": kind}).fetchall()
    return rows


def resolve(db, ref):
    """Accepts a node id, or a name/fqn that matches exactly one project symbol."""
    if node_row(db, ref):
        return ref, None
    rows = search(db, ref.split("(")[0])
    best = [r for r in rows if r["rank"] == rows[0]["rank"]] if rows else []
    # 'Class#method' style: match on fqn suffix
    if "#" in ref or "." in ref:
        exact = [r for r in rows if r["fqn"] and (r["fqn"] == ref or r["fqn"].endswith("." + ref)
                                                  or r["id"].endswith(ref))]
        if exact:
            best = exact
    # a class name also matches its constructors (same name): the type is what was meant
    types = [r for r in best if r["kind"] in TYPE_KINDS]
    if len(types) == 1 and all(r["kind"] == "Constructor" and r["fqn"] == types[0]["fqn"] + "#<init>"
                               for r in best if r is not types[0]):
        best = types
    if len(best) == 1:
        return best[0]["id"], None
    return None, {"error": "ambiguous" if best else "not found", "query": ref,
                  "candidates": [summary(r) for r in best[:15]]}


HTTP_VERBS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "ANY")


def spring_warnings(db, repos=None):
    """Warnings the Spring pass recorded in its meta record (e.g. annotations that did not resolve), for the
    given repos (all when None), prefixed with the repo so an agent knows whose endpoints may be missing."""
    res = []
    for r in db.execute("SELECT repo, meta FROM runs WHERE extractor='spring' ORDER BY repo"):
        if repos is None or r["repo"] in repos:
            res += [f"spring pass for repo {r['repo']}: {w}" for w in json.loads(r["meta"] or "{}").get("warnings") or []]
    return res


def is_endpoint_query(q, kind):
    """find-symbol asks for endpoints: --kind Endpoint, a path, or 'VERB /path'."""
    q = q.strip()
    return (kind or "").lower() == "endpoint" or q.startswith("/") or q.split(" ", 1)[0].upper() in HTTP_VERBS and " /" in q


def edge_dict(e, node, via="direct"):
    props = json.loads(e["props"] or "{}")
    d = {"node": summary(node) or {"id": e["from_id"]}, "evidence": e["evidence"],
         "file": e["file"], "line": e["line"]}
    if props.get("count", 1) > 1:
        d["count"] = props["count"]
    if via != "direct":
        d["via"] = via
    if props.get("via"):
        d["callStyle"] = props["via"]
    if props.get("receivers"):
        d["receivers"] = props["receivers"]
    return d


def supertypes_of_method(db, mid):
    """Methods that `mid` overrides, transitively (a call to any of them may dispatch to mid)."""
    seen, todo = set(), [mid]
    while todo:
        m = todo.pop()
        for r in db.execute("SELECT to_id FROM edges WHERE from_id=? AND kind='OVERRIDES'", (m,)):
            if r[0] not in seen:
                seen.add(r[0])
                todo.append(r[0])
    return seen


def overriders_of(db, mid):
    return [r[0] for r in db.execute("SELECT from_id FROM edges WHERE to_id=? AND kind='OVERRIDES'", (mid,))]


def type_family(db, type_fqn):
    """The type plus its supertypes and subtypes known to the graph (fqn strings)."""
    tid = "java:type:" + type_fqn
    fam, todo = {tid}, [tid]
    while todo:
        t = todo.pop()
        for r in db.execute("SELECT to_id FROM edges WHERE from_id=? AND kind IN ('EXTENDS','IMPLEMENTS')"
                            " UNION SELECT from_id FROM edges WHERE to_id=? AND kind IN ('EXTENDS','IMPLEMENTS')",
                            (t, t)):
            if r[0] not in fam:
                fam.add(r[0])
                todo.append(r[0])
    return {f[len("java:type:"):] for f in fam}


def unresolved_matches(db, mid):
    """Unresolved calls whose receiver type and name fit method `mid` (heuristic)."""
    row = node_row(db, mid)
    if not row or row["kind"] not in ("Method", "Constructor") or "#" not in (row["fqn"] or ""):
        return [], 0
    owner, name = row["fqn"].split("#", 1)
    name = name.split("(")[0]
    params = json.loads(row["props"] or "{}").get("params")
    argc = len(params) if params is not None else None
    family = type_family(db, owner)
    hits, unknown_receiver = [], 0
    for u in db.execute("SELECT id FROM nodes WHERE kind='Unresolved' AND name=?", (name,)):
        rest = u["id"][len("java:unresolved:"):]
        receiver, tail = rest.rsplit("#", 1)
        n_args = tail.split("/")[1]
        if argc is not None and n_args.isdigit() and int(n_args) != argc:
            continue
        if receiver in family:
            hits.append(u["id"])
        elif receiver == "?":
            unknown_receiver += db.execute("SELECT count(*) FROM edges WHERE to_id=?", (u["id"],)).fetchone()[0]
    return hits, unknown_receiver


# --------------------------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------------------------

def cmd_find(db, a):
    rows = search(db, a.query, a.kind, a.include_external)
    results = []
    for r in rows[:a.limit]:
        d = summary(r)
        if r["kind"] == "Endpoint":
            handlers = [e[0] for e in db.execute(
                "SELECT to_id FROM edges WHERE from_id=? AND kind='HANDLED_BY' ORDER BY to_id", (r["id"],))]
            if handlers:
                d["handler"] = handlers[0]
            if len(handlers) > 1:  # e.g. GET /a/{x} and GET /a/{y} normalise to the same endpoint
                d["handlers"] = handlers
        results.append(d)
    res = {"query": a.query, "total": len(rows), "truncated": len(rows) > a.limit, "results": results}
    if is_endpoint_query(a.query, a.kind) or any(r["kind"] == "Endpoint" for r in rows):
        warnings = spring_warnings(db)
        if warnings:
            res["warnings"] = warnings
    return res


TYPE_KINDS = ("Class", "Interface", "Enum", "Record", "Annotation", "Type")


def type_callers(db, row, limit):
    """Methods outside a type that call it: its own methods, what they override, and inherited
    methods called through it (CALLS props.receivers)."""
    members = {r[0] for r in db.execute("SELECT to_id FROM edges WHERE from_id=? AND kind='CONTAINS'", (row["id"],))}
    targets = {m: "direct" for m in members}
    for m in members:
        for s in supertypes_of_method(db, m):
            targets.setdefault(s, "dispatch")
    rows = db.execute(
        "SELECT * FROM edges e WHERE kind='CALLS' AND (to_id IN (SELECT value FROM json_each(?))"
        " OR EXISTS (SELECT 1 FROM json_each(e.props, '$.receivers') WHERE value=?)) ORDER BY file, line",
        (json.dumps(list(targets)), row["fqn"])).fetchall()
    rows = [e for e in rows if e["from_id"] not in members]
    results = []
    for e in rows[:limit]:
        d = edge_dict(e, node_row(db, e["from_id"]), targets.get(e["to_id"], "inherited"))
        d["depth"], d["calls"] = 1, e["to_id"]
        results.append(d)
    return results, len(rows) > limit


def cmd_callers(db, a):
    start, err = resolve(db, a.ref)
    if err:
        return err
    results, warnings, seen = [], [], {start}
    queue, truncated, unknown_total = deque([(start, 1)]), False, 0
    if node_row(db, start)["kind"] in TYPE_KINDS:
        results, truncated = type_callers(db, node_row(db, start), a.limit)
        level1 = list(dict.fromkeys(d["node"]["id"] for d in results))
        seen |= set(level1)
        queue = deque((c, 2) for c in level1 if a.depth > 1)
    while queue:
        target, depth = queue.popleft()
        targets = [(target, "direct")] + [(s, "dispatch") for s in supertypes_of_method(db, target)]
        hits, unknown = unresolved_matches(db, target)
        unknown_total += unknown
        targets += [(h, "unresolved-match") for h in hits]
        for tid, via in targets:
            # HANDLED_BY / INVOKES: the endpoint is the "caller" of its handler and @ModelAttribute methods
            for e in db.execute("SELECT * FROM edges WHERE to_id=? AND kind IN ('CALLS', 'HANDLED_BY', 'INVOKES')"
                                " ORDER BY file, line", (tid,)):
                caller = e["from_id"]
                if len(results) >= a.limit:
                    truncated = True
                    break
                d = edge_dict(e, node_row(db, caller), via)
                d["depth"], d["calls"] = depth, tid
                if via == "unresolved-match":
                    d["evidence"] = "heuristic"
                results.append(d)
                if depth < a.depth and caller not in seen:
                    seen.add(caller)
                    queue.append((caller, depth + 1))
    if unknown_total:
        warnings.append(f"{unknown_total} unresolved call(s) to a method with this name have an unknown receiver "
                        "type and are not listed; results may be incomplete (index with the full classpath)")
    # callers can include HTTP endpoints; say so when the Spring pass of an involved repo may have missed some
    rows = [node_row(db, i) for i in {start} | {d["node"]["id"] for d in results}]
    warnings += spring_warnings(db, {r["repo"] for r in rows if r})
    return {"target": summary(node_row(db, start)), "depth": a.depth, "returned": len(results),
            "truncated": truncated, "results": results, "warnings": warnings}


def cmd_callees(db, a):
    start, err = resolve(db, a.ref)
    if err:
        return err
    results, seen, queue, truncated = [], {start}, deque([(start, 1)]), False
    while queue:
        src, depth = queue.popleft()
        for e in db.execute("SELECT * FROM edges WHERE from_id=? AND kind='CALLS' ORDER BY line", (src,)):
            if len(results) >= a.limit:
                truncated = True
                break
            callee = node_row(db, e["to_id"])
            d = edge_dict(e, callee)
            d["depth"], d["caller"] = depth, src
            impls = overriders_of(db, e["to_id"])
            if impls:
                d["possibleImplementations"] = impls  # runtime dispatch candidates
            results.append(d)
            if depth < a.depth:
                for nxt in [e["to_id"]] + impls:
                    row = node_row(db, nxt)
                    if nxt not in seen and row and not row["external"]:
                        seen.add(nxt)
                        queue.append((nxt, depth + 1))
    if not a.include_external:
        results = [r for r in results if not r["node"].get("external") or r["evidence"] == "heuristic"]
    return {"source": summary(node_row(db, start)), "depth": a.depth, "returned": len(results),
            "truncated": truncated, "results": results}


def cmd_source(db, a):
    nid, err = resolve(db, a.ref)
    if err:
        return err
    row = node_row(db, nid)
    if not row["file"]:
        return {"error": "no source: external or synthetic node", "node": summary(row)}
    run = db.execute("SELECT root FROM runs WHERE repo=?", (row["repo"],)).fetchone()
    path = os.path.join(a.root or (run["root"] if run else "."), row["file"])
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError as e:
        return {"error": f"cannot read source: {e}", "node": summary(row)}
    start = max(1, (row["line"] or 1) - a.context)
    end = min(len(lines), (row["end_line"] or row["line"] or 1) + a.context)
    truncated = end - start + 1 > a.max_lines
    if truncated:
        end = start + a.max_lines - 1
    return {"node": summary(row), "file": row["file"], "startLine": start, "endLine": end, "truncated": truncated,
            "code": "\n".join(f"{i:5d}  {lines[i - 1]}" for i in range(start, end + 1))}


def cmd_node(db, a):
    nid, err = resolve(db, a.ref)
    if err:
        return err
    row = node_row(db, nid)
    res = summary(row)
    res["props"] = json.loads(row["props"] or "{}")
    res["fqn"] = row["fqn"]
    for direction, col, other in (("out", "from_id", "to_id"), ("in", "to_id", "from_id")):
        groups = {}
        for e in db.execute(f"SELECT * FROM edges WHERE {col}=? ORDER BY kind, line", (nid,)):
            g = groups.setdefault(e["kind"], {"count": 0, "items": []})
            g["count"] += 1
            if len(g["items"]) < a.limit:
                item = {"id": e[other], "evidence": e["evidence"]}
                p = json.loads(e["props"] or "{}")
                for k in ("args", "param", "role"):
                    if k in p:
                        item[k] = p[k]
                g["items"].append(item)
        res[direction] = groups
    return res


def cmd_stats(db, a):
    runs = [dict(r) | {"meta": json.loads(r["meta"])} for r in db.execute("SELECT * FROM runs")]
    return {
        "runs": [{k: r[k] for k in ("repo", "extractor", "commit_sha", "root", "loaded_at")} |
                 {"compilerErrors": r["meta"].get("compilerErrors"), "unresolvedCalls": r["meta"].get("unresolvedCalls"),
                  "warnings": r["meta"].get("warnings") or []}
                 for r in runs],
        "nodes": {r[0]: r[1] for r in db.execute(
            "SELECT kind || CASE WHEN external THEN ' (external)' ELSE '' END, count(*) FROM nodes GROUP BY 1 ORDER BY 2 DESC")},
        "edges": {r[0]: r[1] for r in db.execute(
            "SELECT kind || ' ' || evidence, count(*) FROM edges GROUP BY 1 ORDER BY 2 DESC")},
    }


def cmd_bench(db, a):
    """Each case: {"id", "question", "tool": "callers|callees|find-symbol", "args": {...},
                   "expect": [node ids], "exact": bool (also count unexpected results)}"""
    with open(a.file, encoding="utf-8") as f:
        cases = json.load(f)
    tools = {"callers": cmd_callers, "callees": cmd_callees, "find-symbol": cmd_find}
    report, passed = [], 0
    for c in cases:
        ns = argparse.Namespace(**({"depth": 1, "limit": 200, "include_external": True, "kind": None,
                                    "query": None, "ref": None} | c.get("args", {})))
        res = tools[c["tool"]](db, ns)
        got = {r["node"]["id"] if "node" in r else r["id"] for r in res.get("results", [])}
        expect = set(c["expect"])
        missed, extra = sorted(expect - got), sorted(got - expect) if c.get("exact") else []
        ok = not missed and not extra and "error" not in res
        passed += ok
        report.append({"id": c["id"], "question": c["question"], "pass": ok, "missed": missed,
                       "unexpected": extra, **({"error": res["error"]} if "error" in res else {})})
    return {"passed": passed, "total": len(cases), "cases": report}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--db", default=os.environ.get("CODEGRAPH_DB", "codegraph.db"))
    p.add_argument("--pretty", action="store_true", help="indent JSON output")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("load", help="load extractor JSONL")
    s.add_argument("file")
    s.add_argument("--root", help="repo checkout path, if different from the extractor's")
    s.set_defaults(fn=cmd_load)

    s = sub.add_parser("find-symbol", help="search symbols by name")
    s.add_argument("query")
    s.add_argument("--kind", help="Class, Interface, Method, Field, ...")
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--include-external", action="store_true")
    s.set_defaults(fn=cmd_find)

    for name, fn, helptext in (("callers", cmd_callers, "who calls this method, or uses this type (incl. dispatch, endpoints)"),
                               ("callees", cmd_callees, "what this method calls")):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("ref", help="node id, or a name/Class#method that matches one symbol")
        s.add_argument("--depth", type=int, default=1)
        s.add_argument("--limit", type=int, default=50)
        s.add_argument("--include-external", action="store_true", help="callees: include resolved library calls")
        s.set_defaults(fn=fn)

    s = sub.add_parser("source", help="source code of one symbol")
    s.add_argument("ref")
    s.add_argument("--context", type=int, default=0)
    s.add_argument("--max-lines", type=int, default=200)
    s.add_argument("--root")
    s.set_defaults(fn=cmd_source)

    s = sub.add_parser("node", help="one node with its incoming and outgoing edges")
    s.add_argument("ref")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(fn=cmd_node)

    s = sub.add_parser("stats", help="what is loaded")
    s.set_defaults(fn=cmd_stats)

    s = sub.add_parser("bench", help="score against hand-checked answers")
    s.add_argument("file")
    s.set_defaults(fn=cmd_bench)

    argv = sys.argv[1:]
    pretty = "--pretty" in argv  # accepted anywhere on the command line
    a = p.parse_args([x for x in argv if x != "--pretty"])
    a.pretty = a.pretty or pretty
    db = connect(a.db)
    res = a.fn(db, a)
    out(res, a.pretty)
    if isinstance(res, dict) and "error" in res:
        sys.exit(1)


if __name__ == "__main__":
    main()
