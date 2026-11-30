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

    def test_no_warnings_when_endpoints_found(self):
        meta = self.recs()[0]
        self.assertEqual(meta["warnings"], [])
        self.assertGreater(meta["springImports"]["org.springframework.web.bind.annotation"], 0)


CONTROLLER_SRC = """package app;
import org.springframework.stereotype.Controller;
import org.springframework.web.bind.annotation.*;
@Controller
public class Ctl {
    %s
    public String page() { return "page"; }
}
"""


@unittest.skipUnless(shutil.which("java"), "needs a JDK")
class SpringWarningsTest(unittest.TestCase):
    """The Spring pass warns (stderr + meta "warnings") when Spring code is imported but endpoints are missing."""

    def extract(self, src_files, stand_ins=False):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src")
            if stand_ins:  # the fixture's stand-in Spring annotations, i.e. a classpath where they resolve
                shutil.copytree(os.path.join(HERE, "spring", "src", "org"), os.path.join(src, "org"))
            for rel, text in src_files.items():
                os.makedirs(os.path.dirname(os.path.join(src, rel)), exist_ok=True)
                with open(os.path.join(src, rel), "w") as f:
                    f.write(text)
            spring = os.path.join(d, "spring.jsonl")
            p = subprocess.run(["java", EXTRACTOR, "--repo", "t", "--root", d, "--src", "src",
                                "--out", os.path.join(d, "java.jsonl"), "--spring-out", spring],
                               check=True, capture_output=True, text=True)
            with open(spring) as f:
                return json.loads(f.readline()), p.stderr

    def test_annotations_do_not_resolve(self):
        meta, stderr = self.extract({"app/Ctl.java": CONTROLLER_SRC % '@GetMapping("/page")'})
        self.assertEqual(meta["endpoints"], 0)
        self.assertEqual(len(meta["warnings"]), 1, meta["warnings"])  # the 0-endpoint warning would repeat it
        self.assertIn("do not resolve", meta["warnings"][0])
        self.assertIn("org.springframework.web.bind.annotation.RequestMapping", meta["warnings"][0])
        self.assertIn("org.springframework.stereotype.Controller", meta["warnings"][0])
        self.assertIn("warning: spring: Spring annotations do not resolve", stderr)

    def test_resolved_but_no_endpoints(self):
        meta, stderr = self.extract({"app/Ctl.java": CONTROLLER_SRC % ""}, stand_ins=True)
        self.assertEqual(len(meta["warnings"]), 1, meta["warnings"])
        self.assertIn("0 endpoints found although 1 file(s) import org.springframework.stereotype.*", meta["warnings"][0])
        self.assertIn("warning: spring: 0 endpoints", stderr)

    def test_no_spring_imports_no_warning(self):
        meta, stderr = self.extract({"app/Plain.java": "package app;\npublic class Plain {}\n"})
        self.assertEqual((meta["endpoints"], meta["warnings"], meta["springImports"]), (0, [], {}))
        self.assertNotIn("warning: spring", stderr)


if __name__ == "__main__":
    unittest.main()
