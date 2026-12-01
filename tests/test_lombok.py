"""Lombok support on tests/lombok (@Data, @Getter/@Setter, @Builder, @RequiredArgsConstructor, @Slf4j, a lombok.config):
python3 -m unittest discover tests. Needs a Lombok jar: LOMBOK_JAR, or the newest one in ~/.m2."""
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
EXTRACTOR = os.path.join(HERE, "..", "extractor-java", "GraphExtractor.java")
CODEGRAPH = os.path.join(HERE, "..", "codegraph.py")
FIXTURE = os.path.join(HERE, "lombok")


def find_lombok():
    if os.environ.get("LOMBOK_JAR"):
        return os.environ["LOMBOK_JAR"] if os.path.isfile(os.environ["LOMBOK_JAR"]) else None
    jars = glob.glob(os.path.expanduser("~/.m2/repository/org/projectlombok/lombok/*/lombok-*.jar"))
    jars = [j for j in jars if re.fullmatch(r"lombok-[\d.]+\.jar", os.path.basename(j))]
    version = lambda j: [int(x) for x in re.findall(r"\d+", os.path.basename(j))]
    return max(jars, key=version) if jars else None


LOMBOK = find_lombok()


def extract(*args, cwd=None):
    """Runs the extractor on the fixture; returns (records, stderr)."""
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "out.jsonl")
        p = subprocess.run(["java", EXTRACTOR, "--repo", "shop", "--root", FIXTURE, "--src", "src", "--out", out, *args],
                           check=True, capture_output=True, text=True, cwd=cwd)
        with open(out) as f:
            return [json.loads(line) for line in f], p.stderr


def nodes(recs):
    return {r["id"]: r for r in recs if r["type"] == "node"}


@unittest.skipUnless(shutil.which("java"), "needs a JDK")
@unittest.skipUnless(LOMBOK, "needs a Lombok jar (LOMBOK_JAR or ~/.m2/repository/org/projectlombok/lombok)")
class LombokTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_before = set(glob.glob(os.path.join(tempfile.gettempdir(), "codegraph-javac*")))
        cls.cwd = tempfile.mkdtemp()
        cls.recs, cls.stderr = extract("--lombok-jar", LOMBOK, cwd=cls.cwd)
        cls.meta, cls.nodes = cls.recs[0], nodes(cls.recs)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.cwd)

    def test_meta(self):
        lombok = self.meta["lombok"]
        self.assertTrue(lombok["ran"])
        self.assertRegex(lombok["version"], r"^1\.\d+\.\d+")
        self.assertEqual((lombok["jar"], lombok["imports"]), (os.path.abspath(LOMBOK), 4))
        self.assertEqual(lombok["generatedMembers"], 27)
        self.assertEqual((self.meta["compilerErrors"], self.meta["unresolvedCalls"], self.meta["warnings"]), (0, 0, []))
        self.assertNotIn("warning: lombok", self.stderr)

    def test_generated_members_point_at_their_annotation(self):
        expected = {  # id -> (line, generatedBy), checked against tests/lombok/src
            "java:method:shop.Customer#getName()": (5, "@Data"),  # Lombok points it at the field; the annotation wins
            "java:method:shop.Customer#isActive()": (5, "@Data"),
            "java:method:shop.Customer#setActive(boolean)": (5, "@Data"),
            "java:method:shop.Customer#<init>(java.lang.String)": (5, "@Data"),  # required args: the final id
            "java:method:shop.Customer#equals(java.lang.Object)": (5, "@Data"),
            "java:method:shop.Address#getStreet()": (7, "@Getter"),
            "java:method:shop.Address#getCity()": (10, "@Getter"),
            "java:method:shop.Address#setCity(java.lang.String)": (10, "@Setter"),
            "java:method:shop.Order#builder()": (5, "@Builder"),
            "java:method:shop.Order#<init>(java.lang.String,int,shop.Address)": (5, "@Builder"),
            "java:type:shop.Order.OrderBuilder": (5, "@Builder"),
            "java:method:shop.Order.OrderBuilder#quantity(int)": (5, "@Builder"),
            "java:method:shop.Order.OrderBuilder#build()": (5, "@Builder"),
            "java:method:shop.OrderService#<init>(shop.Customers)": (7, "@RequiredArgsConstructor"),
            "java:field:shop.OrderService#LOG": (6, "@Slf4j"),  # LOG, not log: lombok.config is honoured
        }
        got = {i: (self.nodes[i]["line"], self.nodes[i]["props"].get("generatedBy")) for i in expected if i in self.nodes}
        self.assertEqual(got, expected)
        for i in expected:
            self.assertEqual(self.nodes[i]["props"]["generated"], "lombok", i)
            self.assertEqual(self.nodes[i]["endLine"], self.nodes[i]["line"], i)
        self.assertEqual(self.nodes["java:method:shop.Address#setCity(java.lang.String)"]["props"]["signature"],
                         "void setCity(String city)")
        self.assertNotIn("java:field:shop.OrderService#log", self.nodes)

    def test_written_members_are_not_generated(self):
        for i in ("java:type:shop.Customer", "java:method:shop.Customer#label()", "java:field:shop.Customer#name",
                  "java:method:shop.OrderService#place(java.lang.String,shop.Address)",
                  "java:method:shop.Address#<init>()"):  # javac's default constructor, not Lombok's
            self.assertNotIn("generated", self.nodes[i].get("props", {}), i)

    def test_calls_to_generated_members_resolve(self):
        calls = {r["to"]: r["evidence"] for r in self.recs if r["type"] == "edge" and r["kind"] == "CALLS"
                 and r["from"] == "java:method:shop.OrderService#place(java.lang.String,shop.Address)"}
        self.assertEqual(calls, {i: "resolved" for i in (
            "java:method:shop.Customers#find(java.lang.String)",
            "java:method:shop.Customer#getName()", "java:method:shop.Customer#setActive(boolean)",
            "java:method:shop.Customer#getId()", "java:method:shop.Order#builder()",
            "java:method:shop.Order.OrderBuilder#id(java.lang.String)", "java:method:shop.Order.OrderBuilder#quantity(int)",
            "java:method:shop.Order.OrderBuilder#shipTo(shop.Address)", "java:method:shop.Order.OrderBuilder#build()",
            "java:method:org.slf4j.Logger#info(java.lang.String,java.lang.Object)")})
        reads = {r["to"] for r in self.recs if r["type"] == "edge" and r["kind"] == "READS"
                 and r["from"] == "java:method:shop.OrderService#place(java.lang.String,shop.Address)"}
        self.assertIn("java:field:shop.OrderService#LOG", reads)
        main = {r["to"] for r in self.recs if r["type"] == "edge" and r["kind"] == "CALLS"
                and r["from"] == "java:method:shop.App#main(java.lang.String[])"}
        self.assertLessEqual({"java:method:shop.Customer#<init>(java.lang.String)",
                              "java:method:shop.OrderService#<init>(shop.Customers)"}, main)

    def test_no_files_written(self):
        self.assertEqual(sorted(os.listdir(self.cwd)), [])
        for d, _, files in os.walk(FIXTURE):
            self.assertEqual([f for f in files if f.endswith(".class")], [], d)
        self.assertEqual(set(glob.glob(os.path.join(tempfile.gettempdir(), "codegraph-javac*"))), self.temp_before)

    def test_source_shows_the_annotation(self):
        with tempfile.TemporaryDirectory() as d:
            out, db = os.path.join(d, "out.jsonl"), os.path.join(d, "g.db")
            with open(out, "w") as f:
                f.writelines(json.dumps(r) + "\n" for r in self.recs)
            cg = lambda *a: json.loads(subprocess.run([sys.executable, CODEGRAPH, "--db", db, *a], check=True,
                                                      capture_output=True, text=True).stdout)
            cg("load", out)
            res = cg("source", "shop.Customer#getName")
            self.assertEqual((res["startLine"], res["endLine"], res["code"].strip()), (5, 5, "5  @Data"))
            self.assertIn("Generated by Lombok from @Data at line 5", res["note"])
            self.assertEqual(res["node"]["generated"], "lombok")
            self.assertNotIn("note", cg("source", "shop.Customer#label"))
            callers = cg("callers", "shop.Customer#getName")["results"]
            self.assertIn("java:method:shop.OrderService#place(java.lang.String,shop.Address)",
                          {c["node"]["id"] for c in callers})

    def test_detected_on_the_classpath(self):
        recs, _ = extract("--cp", os.pathsep.join(["/nowhere/lombok-mapstruct-binding-0.2.0.jar", LOMBOK]))
        self.assertTrue(recs[0]["lombok"]["ran"])
        self.assertEqual(recs[1:], self.recs[1:])

    def test_no_processors(self):
        recs, stderr = extract("--cp", LOMBOK, "--no-processors")
        self.assertFalse(recs[0]["lombok"]["ran"])
        self.assertNotIn("java:method:shop.Customer#getName()", nodes(recs))
        self.assertIn("--no-processors is set", recs[0]["warnings"][0])
        self.assertIn("warning: lombok:", stderr)


@unittest.skipUnless(shutil.which("java"), "needs a JDK")
class LombokMissingTest(unittest.TestCase):
    def test_warns_when_lombok_is_imported_but_missing(self):
        recs, stderr = extract()
        meta = recs[0]
        self.assertEqual(meta["lombok"], {"ran": False, "imports": 4})
        self.assertEqual(len(meta["warnings"]), 1)
        self.assertIn("4 file(s) import lombok.* but no Lombok jar was found", meta["warnings"][0])
        self.assertIn("--lombok-jar", meta["warnings"][0])
        self.assertIn("warning: lombok: 4 file(s) import lombok.*", stderr)
        self.assertNotIn("java:method:shop.Customer#getName()", nodes(recs))
        with tempfile.TemporaryDirectory() as d:  # stats lists it with the run
            out, db = os.path.join(d, "out.jsonl"), os.path.join(d, "g.db")
            with open(out, "w") as f:
                f.writelines(json.dumps(r) + "\n" for r in recs)
            subprocess.run([sys.executable, CODEGRAPH, "--db", db, "load", out], check=True, capture_output=True)
            stats = json.loads(subprocess.run([sys.executable, CODEGRAPH, "--db", db, "stats"], check=True,
                                              capture_output=True, text=True).stdout)
            self.assertEqual(stats["runs"][0]["warnings"], meta["warnings"])

    def test_no_lombok_no_warning(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "src", "p"))
            with open(os.path.join(d, "src", "p", "A.java"), "w") as f:
                f.write("package p;\npublic class A { int x() { return 1; } }\n")
            out = os.path.join(d, "out.jsonl")
            subprocess.run(["java", EXTRACTOR, "--repo", "t", "--root", d, "--src", "src", "--out", out],
                           check=True, capture_output=True)
            with open(out) as f:
                meta = json.loads(f.readline())
        self.assertEqual((meta["lombok"], meta["warnings"]), ({"ran": False, "imports": 0}, []))


if __name__ == "__main__":
    unittest.main()
