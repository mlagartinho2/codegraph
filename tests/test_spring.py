"""Spring pass (endpoints, repositories, binders) on a fixture with stand-in annotations: python3 -m unittest discover tests"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
EXTRACTOR = os.path.join(HERE, "..", "extractor-java", "GraphExtractor.java")


@unittest.skipUnless(shutil.which("java"), "needs a JDK")
class SpringEndpointsTest(unittest.TestCase):
    def test_endpoints(self):
        recs = self.recs()
        self.assertEqual(recs[0]["extractor"], "spring")
        nodes = {r["id"]: r for r in recs if r["type"] == "node"}
        api = {i for i in nodes if "/api/" in i}
        edges = {(r["from"], r["to"]) for r in recs if r["type"] == "edge" and (r["from"] in api or r["kind"] == "MANAGES")}
        # interface mapping + interface class prefix; constant-built path with no method attribute
        self.assertEqual(api, {"spring:endpoint:GET /api/items/{}", "spring:endpoint:ANY /api/c/any"})
        self.assertEqual(nodes["spring:endpoint:GET /api/items/{}"]["props"],
                         {"httpMethod": "GET", "path": "/api/items/{id}"})
        self.assertEqual(edges, {("spring:endpoint:GET /api/items/{}", "java:method:app.ItemController#get(int)"),
                                 ("spring:endpoint:ANY /api/c/any", "java:method:app.ItemController#any()"),
                                 # @ModelAttribute method runs before every handler; the parameter annotation doesn't count
                                 ("spring:endpoint:GET /api/items/{}", "java:method:app.ItemController#load()"),
                                 ("spring:endpoint:ANY /api/c/any", "java:method:app.ItemController#load()"),
                                 # no initItemBinder: a @RestController renders no view and no argument binds "item"
                                 # through a generic @NoRepositoryBean base; the bases themselves are skipped
                                 ("java:type:app.ItemRepository", "java:type:app.Item"),
                                 ("java:type:app.LegacyItemRepository", "java:type:app.Item")})  # @RepositoryDefinition

    def test_init_binders(self):
        binders = {(r["from"].split(" ", 1)[1], r["to"].split("#")[1]): r["evidence"] for r in self.recs()
                   if r["type"] == "edge" and r["props"].get("role") == "init-binder"}
        self.assertEqual(binders, {
            ("/page", "initForm()"): "heuristic",       # model entry from @ModelAttribute form()
            ("/page", "initItem()"): "heuristic",       # put("item") in the helper fill()
            ("/page/save", "initForm()"): "heuristic",
            ("/page/save", "initItem()"): "resolved",   # Item item argument
            ("/page/dyn", "initForm()"): "heuristic",   # unknown model name: any named binder may apply
            ("/page/dyn", "initItem()"): "heuristic",
            ("/page/dyn", "initNobody()"): "heuristic",
            ("/cart", "initCart()"): "heuristic",       # @SessionAttributes("cart")
        })

    def recs(self):
        if not hasattr(SpringEndpointsTest, "_recs"):
            with tempfile.TemporaryDirectory() as d:
                spring = os.path.join(d, "spring.jsonl")
                subprocess.run(["java", EXTRACTOR, "--repo", "t", "--root", os.path.join(HERE, "spring"), "--src", "src",
                                "--out", os.path.join(d, "java.jsonl"), "--spring-out", spring],
                               check=True, capture_output=True)
                with open(spring) as f:
                    SpringEndpointsTest._recs = [json.loads(line) for line in f]
        return SpringEndpointsTest._recs

    def test_repositories(self):
        recs = self.recs()
        for r in recs:
            if r["type"] == "edge" and r["kind"] == "MANAGES":
                self.assertEqual(r["props"], {"idType": "java.lang.Long"})


if __name__ == "__main__":
    unittest.main()
