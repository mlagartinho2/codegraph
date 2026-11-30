"""Index tests/fixture with the Java extractor and score tests/fixture/bench.json: python3 -m unittest discover tests"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import codegraph  # noqa: E402


@unittest.skipUnless(shutil.which("java"), "needs a JDK")
class FixtureBenchTest(unittest.TestCase):
    def test_bench(self):
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "fixture.jsonl")
            subprocess.run(["java", os.path.join(HERE, "..", "extractor-java", "GraphExtractor.java"), "--repo", "fixture",
                            "--root", os.path.join(HERE, "fixture"), "--src", "src/main/java", "--out", out],
                           check=True, capture_output=True)
            db = codegraph.connect(os.path.join(d, "t.db"))
            codegraph.cmd_load(db, argparse.Namespace(file=out, root=None))
            res = codegraph.cmd_bench(db, argparse.Namespace(file=os.path.join(HERE, "fixture", "bench.json")))
            db.close()
        self.assertEqual(res["passed"], res["total"], [c for c in res["cases"] if not c["pass"]])


if __name__ == "__main__":
    unittest.main()
