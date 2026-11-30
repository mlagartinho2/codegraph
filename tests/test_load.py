"""Per-extractor loading: python3 -m unittest discover tests"""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import codegraph  # noqa: E402

A = "java:method:p.C#a()"
B = "java:method:p.C#b()"
LIB = "java:method:lib.L#x()"
EP = "spring:endpoint:GET /a"


class LoadTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = codegraph.connect(os.path.join(self.dir.name, "t.db"))

    def tearDown(self):
        self.db.close()
        self.dir.cleanup()

    def load(self, extractor, nodes, edges, meta=None):
        """nodes: ids (Methods) or node dicts; edges: (from, to) CALLS pairs or edge dicts."""
        path = os.path.join(self.dir.name, extractor + ".jsonl")
        with open(path, "w") as f:
            f.write(json.dumps({"type": "meta", "repo": "r", "extractor": extractor, **(meta or {})}) + "\n")
            for n in nodes:
                n = n if isinstance(n, dict) else {"id": n, "kind": "Method", "name": n}
                f.write(json.dumps({"type": "node", **n}) + "\n")
            for e in edges:
                e = e if isinstance(e, dict) else {"from": e[0], "to": e[1], "kind": "CALLS"}
                f.write(json.dumps({"type": "edge", **e}) + "\n")
        return codegraph.cmd_load(self.db, argparse.Namespace(file=path, root=None))

    @staticmethod
    def ns(**kw):
        return argparse.Namespace(**({"depth": 1, "limit": 50, "include_external": False, "kind": None, "repo": None} | kw))

    def ids(self, external):
        return {r[0] for r in self.db.execute("SELECT id FROM nodes WHERE external=?", (external,))}

    def test_reload_keeps_other_extractor(self):
        self.load("java-javac", [A, B], [(A, LIB)])
        self.load("spring", [EP], [(EP, A)])
        self.load("java-javac", [A, B], [(A, LIB)])
        self.assertEqual(self.ids(0), {A, B, EP})
        self.assertEqual(self.ids(1), {LIB})
        self.assertEqual(self.db.execute("SELECT count(*) FROM edges").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM runs").fetchone()[0], 2)

        self.load("spring", [], [])
        self.assertEqual(self.ids(0), {A, B})

    def test_removed_target_becomes_stub(self):
        self.load("java-javac", [A], [])
        self.load("spring", [EP], [(EP, A)])
        self.load("java-javac", [B], [])
        self.assertIn(A, self.ids(1))

    def test_spring_warnings_reach_stats_and_queries(self):
        warning = "Spring annotations do not resolve (...) but 3 file(s) import org.springframework.stereotype.*"
        self.load("java-javac", [A, B], [(A, B)])
        res = self.load("spring", [], [], meta={"endpoints": 0, "warnings": [warning]})
        self.assertEqual(res["warnings"], [warning])
        runs = {r["extractor"]: r for r in codegraph.cmd_stats(self.db, None)["runs"]}
        self.assertEqual(runs["spring"]["warnings"], [warning])
        self.assertEqual(runs["java-javac"]["warnings"], [])
        expected = ["spring pass for repo r: " + warning]
        for query, kind in (("owners", "Endpoint"), ("/owners", None), ("GET /owners", None)):
            self.assertEqual(codegraph.cmd_find(self.db, self.ns(query=query, kind=kind)).get("warnings"), expected, query)
        self.assertNotIn("warnings", codegraph.cmd_find(self.db, self.ns(query="b")))  # not an endpoint query
        # callers can list endpoints, so they carry the warning for the target's repo
        self.assertEqual(codegraph.cmd_callers(self.db, self.ns(ref=B))["warnings"], expected)

    def test_no_spring_warnings_when_clean(self):
        self.load("java-javac", [A, B], [(A, B)])
        self.load("spring", [{"id": EP, "kind": "Endpoint", "name": "GET /a"}], [(EP, A)], meta={"warnings": []})
        self.assertNotIn("warnings", codegraph.cmd_find(self.db, self.ns(query="/a", kind="Endpoint")))
        self.assertEqual(codegraph.cmd_callers(self.db, self.ns(ref=A))["warnings"], [])

    def test_type_name_beats_its_constructors(self):
        t = {"id": "java:type:p.Visit", "kind": "Class", "name": "Visit", "fqn": "p.Visit"}
        ctors = [{"id": f"java:method:p.Visit#<init>({a})", "kind": "Constructor", "name": "Visit", "fqn": "p.Visit#<init>"}
                 for a in ("", "int")]
        self.load("java-javac", [t] + ctors, [])
        self.assertEqual(codegraph.resolve(self.db, "Visit"), ("java:type:p.Visit", None))
        # the constructors stay reachable by id
        self.assertEqual(codegraph.resolve(self.db, ctors[1]["id"])[0], ctors[1]["id"])
        # a second Visit type (with its constructor) is a real ambiguity
        self.load("java-javac", [t] + ctors + [
            {"id": "java:type:q.Visit", "kind": "Class", "name": "Visit", "fqn": "q.Visit"},
            {"id": "java:method:q.Visit#<init>()", "kind": "Constructor", "name": "Visit", "fqn": "q.Visit#<init>"}], [])
        node, err = codegraph.resolve(self.db, "Visit")
        self.assertIsNone(node)
        self.assertEqual(err["error"], "ambiguous")

    def test_find_symbol_endpoint_handler(self):
        self.load("java-javac", [A, B], [])
        self.load("spring", [{"id": EP, "kind": "Endpoint", "name": "GET /a"}],
                  [{"from": EP, "to": A, "kind": "HANDLED_BY"}, {"from": EP, "to": B, "kind": "INVOKES"}])
        [ep] = codegraph.cmd_find(self.db, self.ns(query="/a", kind="Endpoint"))["results"]
        self.assertEqual(ep["handler"], A)
        self.assertNotIn("handlers", ep)
        [method] = codegraph.cmd_find(self.db, self.ns(query=A))["results"]
        self.assertNotIn("handler", method)

    def test_migrates_v1_database(self):
        path = os.path.join(self.dir.name, "v1.db")
        old = sqlite3.connect(path)
        old.executescript("""
            CREATE TABLE runs  (repo TEXT PRIMARY KEY, commit_sha TEXT, root TEXT, extractor TEXT,
                                loaded_at TEXT DEFAULT CURRENT_TIMESTAMP, meta JSON);
            CREATE TABLE files (repo TEXT, path TEXT, sha256 TEXT, PRIMARY KEY (repo, path));
            CREATE TABLE nodes (id TEXT PRIMARY KEY, repo TEXT, kind TEXT, name TEXT, fqn TEXT, file TEXT,
                                line INT, end_line INT, framework TEXT, external INT DEFAULT 0, props JSON);
            CREATE TABLE edges (repo TEXT, from_id TEXT, to_id TEXT, kind TEXT, file TEXT, line INT,
                                evidence TEXT, props JSON);
            INSERT INTO runs(repo, extractor, meta) VALUES ('r', 'java-javac', '{}');
            INSERT INTO nodes(id, repo, kind, name) VALUES ('java:method:p.C#a()', 'r', 'Method', 'a');
        """)
        old.commit()
        old.close()
        db = codegraph.connect(path)
        self.assertEqual(db.execute("SELECT extractor FROM nodes").fetchone()[0], "java-javac")
        db.execute("INSERT INTO runs(repo, extractor, meta) VALUES ('r', 'spring', '{}')")  # new PK allows it
        db.close()


if __name__ == "__main__":
    unittest.main()
