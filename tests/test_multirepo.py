"""Several repos in one database: python3 -m unittest discover tests

svc-a and svc-b both define com.shared.Config (same fully qualified name, different code); both call
com.lib.Lib#help(), which the lib repo defines. Node ids carry no repo name, so the calls must reach lib's
node, and neither service may overwrite the other's Config.
"""
import argparse
import json
import os
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import codegraph  # noqa: E402

CONFIG = "java:type:com.shared.Config"
GET = "java:method:com.shared.Config#get()"
HELP = "java:method:com.lib.Lib#help()"
RUN = "java:method:com.a.Main#run()"
EXEC = "java:method:com.b.Job#exec()"


def type_node(fqn, file):
    return {"id": "java:type:" + fqn, "kind": "Class", "name": fqn.rsplit(".", 1)[1], "fqn": fqn, "file": file, "line": 1}


def method_node(fqn, file, line):
    owner, name = fqn.split("#")
    return {"id": "java:method:" + fqn, "kind": "Method", "name": name.split("(")[0], "fqn": fqn, "file": file,
            "line": line}


def calls(fr, to, file, line):
    return {"from": fr, "to": to, "kind": "CALLS", "file": file, "line": line}


def contains(fr, to):
    return {"from": fr, "to": to, "kind": "CONTAINS"}


REPOS = {
    "svc-a": ([type_node("com.shared.Config", "a/Config.java"), method_node("com.shared.Config#get()", "a/Config.java", 3),
               type_node("com.a.Main", "a/Main.java"), method_node("com.a.Main#run()", "a/Main.java", 5)],
              [contains(CONFIG, GET), contains("java:type:com.a.Main", RUN),
               calls(RUN, GET, "a/Main.java", 6), calls(RUN, HELP, "a/Main.java", 7)]),
    "svc-b": ([type_node("com.shared.Config", "b/Config.java"), method_node("com.shared.Config#get()", "b/Config.java", 9),
               type_node("com.b.Job", "b/Job.java"), method_node("com.b.Job#exec()", "b/Job.java", 2)],
              [contains(CONFIG, GET), contains("java:type:com.b.Job", EXEC),
               calls(EXEC, GET, "b/Job.java", 3), calls(EXEC, HELP, "b/Job.java", 4)]),
    "lib": ([type_node("com.lib.Lib", "Lib.java"), method_node("com.lib.Lib#help()", "Lib.java", 4)],
            [contains("java:type:com.lib.Lib", HELP)]),
}


def ns(**kw):
    return argparse.Namespace(**({"depth": 1, "limit": 50, "include_external": False, "kind": None, "repo": None} | kw))


class MultiRepoTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = codegraph.connect(os.path.join(self.dir.name, "t.db"))

    def tearDown(self):
        self.db.close()
        self.dir.cleanup()

    def load(self, repo, nodes=None, edges=None):
        nodes, edges = REPOS[repo] if nodes is None else (nodes, edges)
        path = os.path.join(self.dir.name, repo + ".jsonl")
        with open(path, "w") as f:
            f.write(json.dumps({"type": "meta", "repo": repo, "extractor": "java-javac"}) + "\n")
            for n in nodes:
                f.write(json.dumps({"type": "node", **n}) + "\n")
            for e in edges:
                f.write(json.dumps({"type": "edge", **e}) + "\n")
        codegraph.cmd_load(self.db, argparse.Namespace(file=path, root=None))

    def rows(self, node_id):
        return {(r["repo"], r["external"]) for r in self.db.execute("SELECT repo, external FROM nodes WHERE id=?", (node_id,))}

    def check_merged_graph(self):
        # the same class in two repos: both kept
        self.assertEqual(self.rows(CONFIG), {("svc-a", 0), ("svc-b", 0)})
        # the library method: real in lib, a stub in each service that calls it; the stubs don't shadow it
        self.assertEqual(self.rows(HELP), {("lib", 0), ("svc-a", 1), ("svc-b", 1)})
        res = codegraph.cmd_callers(self.db, ns(ref="Lib#help"))
        self.assertEqual(res["target"], {"id": HELP, "kind": "Method", "name": "help", "repo": "lib",
                                         "file": "Lib.java", "line": 4})
        self.assertEqual({(d["node"]["id"], d["node"]["repo"]) for d in res["results"]}, {(RUN, "svc-a"), (EXEC, "svc-b")})
        self.assertEqual(res["warnings"], [])
        self.assertNotIn("definitions", res)
        found = codegraph.cmd_find(self.db, ns(query="help", include_external=True))["results"]
        self.assertEqual([(r["id"], r["repo"]) for r in found], [(HELP, "lib")])
        # callees reach the library's real node, so it is not hidden as external
        res = codegraph.cmd_callees(self.db, ns(ref=RUN))
        self.assertEqual({(d["node"]["id"], d["node"]["repo"]) for d in res["results"]}, {(GET, "svc-a"), (HELP, "lib")})

    def test_load_order_does_not_matter(self):
        for order in (("svc-a", "svc-b", "lib"), ("lib", "svc-a", "svc-b"), ("svc-a", "lib", "svc-b")):
            with self.subTest(order=order):
                self.db.execute("DELETE FROM nodes")
                self.db.execute("DELETE FROM edges")
                for repo in order:
                    self.load(repo)
                self.check_merged_graph()

    def test_reload_and_removal(self):
        for repo in ("svc-a", "svc-b", "lib"):
            self.load(repo)
        self.load("svc-a")  # reloading one repo leaves the others' nodes alone
        self.check_merged_graph()
        self.load("lib", [], [])  # the library drops the method: the services' calls fall back to their stubs
        res = codegraph.cmd_callers(self.db, ns(ref=HELP))
        self.assertTrue(res["target"].get("external"))
        self.assertEqual({d["node"]["id"] for d in res["results"]}, {RUN, EXEC})

    def test_duplicate_definitions(self):
        for repo in ("svc-a", "svc-b", "lib"):
            self.load(repo)
        warning = codegraph.duplicate_warning(CONFIG, ["svc-a", "svc-b"])
        self.assertIn("defined in 2 repos (svc-a, svc-b)", warning)
        # find-symbol lists every definition with its repo
        res = codegraph.cmd_find(self.db, ns(query="Config", kind="Class"))
        self.assertEqual([(r["id"], r["repo"], r["file"]) for r in res["results"]],
                         [(CONFIG, "svc-a", "a/Config.java"), (CONFIG, "svc-b", "b/Config.java")])
        self.assertEqual(res["warnings"], [warning])
        # Config#get matches on fqn and is duplicated too
        self.assertEqual(codegraph.cmd_find(self.db, ns(query="Config"))["warnings"],
                         [warning, codegraph.duplicate_warning(GET, ["svc-a", "svc-b"])])
        res = codegraph.cmd_find(self.db, ns(query="Config", repo="svc-b", kind="Class"))
        self.assertEqual([(r["id"], r["repo"]) for r in res["results"]], [(CONFIG, "svc-b")])
        self.assertNotIn("warnings", res)
        # one id, so the name resolves; callers merge both repos and say so
        res = codegraph.cmd_callers(self.db, ns(ref="Config#get"))
        self.assertEqual({(d["node"]["id"], d["node"]["repo"]) for d in res["results"]}, {(RUN, "svc-a"), (EXEC, "svc-b")})
        self.assertEqual([d["repo"] for d in res["definitions"]], ["svc-a", "svc-b"])
        self.assertEqual(res["warnings"], [codegraph.duplicate_warning(GET, ["svc-a", "svc-b"])])
        # type callers too
        self.assertEqual({d["node"]["id"] for d in codegraph.cmd_callers(self.db, ns(ref="Config"))["results"]},
                         {RUN, EXEC})
        # node and source show the definition of the repo asked for
        self.assertEqual(codegraph.cmd_node(self.db, ns(ref=CONFIG, repo="svc-b", limit=20))["file"], "b/Config.java")
        self.assertEqual(codegraph.cmd_node(self.db, ns(ref=CONFIG, limit=20))["file"], "a/Config.java")

    def test_repo_filters(self):
        for repo in ("svc-a", "svc-b", "lib"):
            self.load(repo)
        res = codegraph.cmd_callers(self.db, ns(ref=GET, repo="svc-b"))
        self.assertEqual([d["node"]["id"] for d in res["results"]], [EXEC])
        self.assertEqual(res["target"]["repo"], "svc-b")
        # the target may live in another repo than the callers asked for
        res = codegraph.cmd_callers(self.db, ns(ref=HELP, repo="svc-a"))
        self.assertEqual([d["node"]["id"] for d in res["results"]], [RUN])
        self.assertEqual({d["node"]["id"] for d in codegraph.cmd_callers(self.db, ns(ref="Config", repo="svc-a"))["results"]},
                         {RUN})
        self.assertEqual({d["node"]["id"] for d in codegraph.cmd_callees(self.db, ns(ref=EXEC, repo="svc-b"))["results"]},
                         {GET, HELP})
        self.assertEqual(codegraph.cmd_callees(self.db, ns(ref=EXEC, repo="svc-a"))["results"], [])
        self.assertEqual([r["id"] for r in codegraph.cmd_find(self.db, ns(query="help", repo="svc-a"))["results"]], [])

    def test_resolve_prefers_repo_on_name_clash(self):
        self.load("svc-a")
        self.load("svc-b", [type_node("com.b.Config", "b/Config.java")], [])  # another class named Config
        node, err = codegraph.resolve(self.db, "Config")
        self.assertEqual(err["error"], "ambiguous")
        self.assertEqual({c["repo"] for c in err["candidates"]}, {"svc-a", "svc-b"})
        self.assertEqual(codegraph.resolve(self.db, "Config", "svc-b"), ("java:type:com.b.Config", None))

    def test_type_over_constructors_in_several_repos(self):
        ctor = {"id": "java:method:com.shared.Config#<init>()", "kind": "Constructor", "name": "Config",
                "fqn": "com.shared.Config#<init>"}
        for repo in ("svc-a", "svc-b"):
            self.load(repo, [type_node("com.shared.Config", repo + "/Config.java"), ctor], [])
        self.assertEqual(codegraph.resolve(self.db, "Config"), (CONFIG, None))

    def test_migrates_id_keyed_nodes(self):
        path = os.path.join(self.dir.name, "v2.db")
        old = sqlite3.connect(path)
        old.executescript("""
            CREATE TABLE runs  (repo TEXT, commit_sha TEXT, root TEXT, extractor TEXT,
                                loaded_at TEXT DEFAULT CURRENT_TIMESTAMP, meta JSON, PRIMARY KEY (repo, extractor));
            CREATE TABLE files (repo TEXT, path TEXT, sha256 TEXT, extractor TEXT, PRIMARY KEY (repo, path));
            CREATE TABLE nodes (id TEXT PRIMARY KEY, repo TEXT, kind TEXT, name TEXT, fqn TEXT, file TEXT, line INT,
                                end_line INT, framework TEXT, external INT DEFAULT 0, props JSON, extractor TEXT);
            CREATE TABLE edges (repo TEXT, from_id TEXT, to_id TEXT, kind TEXT, file TEXT, line INT,
                                evidence TEXT, props JSON, extractor TEXT);
            CREATE INDEX nodes_name ON nodes(name COLLATE NOCASE);
            INSERT INTO runs(repo, extractor, meta) VALUES ('svc-a', 'java-javac', '{}');
            INSERT INTO nodes(id, repo, kind, name, fqn, props, extractor)
                VALUES ('java:type:com.shared.Config', 'svc-a', 'Class', 'Config', 'com.shared.Config', '{}', 'java-javac');
        """)
        old.commit()
        old.close()
        self.db.close()
        self.db = codegraph.connect(path)
        pk = sorted((r[5], r[1]) for r in self.db.execute("PRAGMA table_info(nodes)") if r[5])
        self.assertEqual([c for _, c in pk], ["repo", "id"])
        self.assertEqual(self.rows(CONFIG), {("svc-a", 0)})
        self.load("svc-b")
        self.assertEqual(self.rows(CONFIG), {("svc-a", 0), ("svc-b", 0)})


if __name__ == "__main__":
    unittest.main()
