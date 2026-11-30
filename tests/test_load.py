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

    def load(self, extractor, nodes, edges):
        path = os.path.join(self.dir.name, extractor + ".jsonl")
        with open(path, "w") as f:
            f.write(json.dumps({"type": "meta", "repo": "r", "extractor": extractor}) + "\n")
            for n in nodes:
                f.write(json.dumps({"type": "node", "id": n, "kind": "Method", "name": n}) + "\n")
            for fr, to in edges:
                f.write(json.dumps({"type": "edge", "from": fr, "to": to, "kind": "CALLS"}) + "\n")
        codegraph.cmd_load(self.db, argparse.Namespace(file=path, root=None))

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
