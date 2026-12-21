"""Tests for the optional single-page web reader.

The fixture is deliberately tiny and self-contained: it is the smallest
leanblueprint HTML output that exercises headings, theorem wrappers, a proof
wrapper, internal links, and the dependency graph embedded by
``dep_graph_document.html``.
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from leanblueprint.webview import (
    BuildError,
    build_data,
    build_webapp,
    extract_dot,
    main,
    scan_paper,
)


DOT = (
    "digraph dep_graph {\n"
    '  "def-a" [label="def-a", shape=box];\n'
    '  "thm-b" [label="thm-b", shape=ellipse];\n'
    '  "lem-c" [label="lem-c", shape=ellipse];\n'
    '  "def-a" -> "thm-b";\n'
    '  "thm-b" -> "lem-c";\n'
    "}\n"
)

INDEX_HTML = """<!doctype html>
<html><body>
<div class="main-text">
  <div class="titlepage">
    <h1>A tiny blueprint</h1>
    <p class="authors"><span class="author">Ada and Bob</span></p>
  </div>
  <h1>1. Introduction</h1>
  <div class="definition_thmwrapper theorem-style-definition" id="def-a">
    <div class="definition_thmheading">
      <span class="definition_thmcaption">Definition</span>
      <span class="definition_thmlabel">1</span>
    </div>
    <div class="definition_thmcontent"><p>A useful <a href="index.html#thm-b">theorem</a>.</p></div>
  </div>
  <div class="theorem_thmwrapper theorem-style-theorem" id="thm-b">
    <div class="theorem_thmheading">
      <span class="theorem_thmcaption">Theorem</span>
      <span class="theorem_thmlabel">1</span>
    </div>
    <div class="theorem_thmcontent"><p>The answer is \\(x=1\\).</p></div>
  </div>
  <div class="proof_wrapper" id="proof-b">
    <div class="proof_heading"><span class="proof_caption">Proof</span></div>
    <div class="proof_content"><p>It follows from <a href="index.html#def-a">Definition 1</a>.</p> \\uses{def-a}</div>
  </div>
  <h2>1.1 A subsection</h2>
  <div class="lemma_thmwrapper theorem-style-lemma" id="lem-c">
    <div class="lemma_thmheading">
      <span class="lemma_thmcaption">Lemma</span>
      <span class="lemma_thmlabel">1</span>
    </div>
    <div class="lemma_thmcontent"><p>A consequence.</p></div>
  </div>
</div>
</body></html>
"""

DEP_HTML = """<!doctype html>
<html><body><div id="graph"></div>
<script>d3.select('#graph').renderDot(`%s`);</script>
</body></html>
""" % DOT

VENDOR = ("d3.min.js", "hpcc.min.js", "d3-graphviz.js", "graphvizlib.wasm", "expatlib.wasm")


class WebviewTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.web = self.root / "web"
        (self.web / "js").mkdir(parents=True)
        (self.web / "index.html").write_text(INDEX_HTML, encoding="utf-8")
        (self.web / "dep_graph_document.html").write_text(DEP_HTML, encoding="utf-8")
        for name in VENDOR:
            (self.web / "js" / name).write_text("stub " + name, encoding="utf-8")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_build_data_from_html_and_dot(self) -> None:
        data = build_data(self.web)
        self.assertEqual(
            {k: data["counts"][k] for k in ("items", "graph_nodes", "edges", "proofs")},
            {"items": 3, "graph_nodes": 3, "edges": 2, "proofs": 1},
        )
        self.assertEqual(data["meta"]["title"], "A tiny blueprint")
        self.assertEqual(data["meta"]["authors"], "Ada and Bob")
        self.assertEqual(extract_dot(DEP_HTML), DOT)
        self.assertEqual(data["graph"]["dot"], DOT)
        self.assertEqual(data["graph"]["labels"], ["def-a", "thm-b", "lem-c"])
        self.assertEqual([item["label"] for item in data["items"]],
                         ["def-a", "thm-b", "lem-c"])
        self.assertEqual([item["kind"] for item in data["items"]],
                         ["definition", "theorem", "lemma"])
        self.assertEqual([item["order"] for item in data["items"]], [1, 2, 3])
        self.assertEqual(data["edges"], [
            {"source": "def-a", "target": "thm-b"},
            {"source": "thm-b", "target": "lem-c"},
        ])
        self.assertEqual([g["title"] for g in data["groups"]],
                         ["Introduction", "A subsection"])
        self.assertEqual(data["groups"][0]["items"], ["def-a", "thm-b"])
        self.assertEqual(data["groups"][1]["items"], ["lem-c"])

    def test_links_and_proof_are_sanitized(self) -> None:
        data = build_data(self.web)
        definition, theorem, lemma = data["items"]
        self.assertIn('href="#thm-b"', definition["statement_html"])
        self.assertNotIn("index.html#", definition["statement_html"])
        self.assertNotIn(" id=", definition["statement_html"])
        self.assertIsNotNone(theorem["proof_html"])
        self.assertIn('href="#def-a"', theorem["proof_html"])
        self.assertNotIn("\\uses", theorem["proof_html"])
        self.assertIsNone(lemma["proof_html"])
        self.assertEqual(lemma["upstream"], ["thm-b"])
        self.assertEqual(theorem["downstream"], ["lem-c"])
        self.assertTrue(all(item["in_graph"] for item in data["items"]))

    def test_keypath_and_validation(self) -> None:
        data = build_data(self.web, keypath=["lem-c"])
        self.assertEqual(data["critical_path"], ["def-a", "thm-b", "lem-c"])
        self.assertEqual(data["meta"]["keypath_roots"], ["lem-c"])
        self.assertEqual(build_data(self.web, keypath=["thm-b"])["critical_path"],
                         ["def-a", "thm-b"])
        with self.assertRaisesRegex(BuildError, "not in blueprint index"):
            build_data(self.web, keypath=["does-not-exist"])

    def test_paper_locations_are_optional(self) -> None:
        data = build_data(self.web)
        self.assertTrue(all(item["paper"] is None for item in data["items"]))
        paper = self.root / "paper.tex"
        paper.write_text(
            "\\section{Introduction}\n"
            "\\label{def-a}\n"
            "\\subsection{The theorem}\n"
            "\\label{thm-b}\n"
            "\\label{thm-b}\n",
            encoding="utf-8",
        )
        locations, _groups = scan_paper(paper, "utf-8")
        self.assertEqual([entry["line"] for entry in locations["thm-b"]], [4, 5])
        located = build_data(self.web, paper=paper, paper_encoding="utf-8")
        def_a, thm_b, lem_c = located["items"]
        self.assertFalse(def_a["paper"]["missing"])
        self.assertEqual(def_a["paper"]["locations"][0]["line"], 2)
        self.assertEqual(len(thm_b["paper"]["locations"]), 2)
        self.assertIn("paper.tex:4, 5", thm_b["paper"]["short_location"])
        self.assertTrue(lem_c["paper"]["missing"])
        self.assertEqual(located["counts"]["missing_paper_labels"], 1)
        self.assertIn("paper.tex", located["items"][0]["search_text"])

    def test_build_webapp_writes_and_rebuilds(self) -> None:
        data = build_data(self.web)
        out = self.root / "webapp"
        build_webapp(data, web_dir=self.web, out_dir=out)
        for name in ("index.html", "app.js", "style.css", "data.json", ".leanblueprint-webview"):
            self.assertTrue((out / name).is_file(), name)
        for name in VENDOR:
            self.assertEqual((out / "vendor" / name).read_text(encoding="utf-8"),
                             "stub " + name)
        self.assertEqual(json.loads((out / "data.json").read_text(encoding="utf-8"))["counts"],
                         data["counts"])
        html = (out / "index.html").read_text(encoding="utf-8")
        self.assertIn("A tiny blueprint", html)
        self.assertIn("Ada and Bob", html)
        self.assertIn("__BLUEPRINT_VIEWER__", (out / "app.js").read_text(encoding="utf-8"))
        # Rebuilding replaces a previous generated directory.
        build_webapp(data, web_dir=self.web, out_dir=out)
        self.assertTrue((out / "data.json").is_file())
        # Refuse to delete an unrelated non-empty directory.
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        (unrelated / "keep.txt").write_text("do not remove", encoding="utf-8")
        with self.assertRaisesRegex(BuildError, "Refusing to replace"):
            build_webapp(data, web_dir=self.web, out_dir=unrelated)
        self.assertEqual((unrelated / "keep.txt").read_text(encoding="utf-8"), "do not remove")

    def test_main_cli(self) -> None:
        out = self.root / "cli-webapp"
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = main([
                "--web-dir", str(self.web), "--out", str(out),
                "--keypath", "lem-c", "--title", "Overridden title",
            ])
        self.assertEqual(code, 0)
        self.assertIn("3 items", stream.getvalue())
        data = json.loads((out / "data.json").read_text(encoding="utf-8"))
        self.assertEqual(data["meta"]["title"], "Overridden title")
        self.assertEqual(data["critical_path"], ["def-a", "thm-b", "lem-c"])

    def test_missing_web_dir_is_a_build_error(self) -> None:
        with self.assertRaisesRegex(BuildError, "Missing"):
            build_data(self.root / "nowhere")


if __name__ == "__main__":
    unittest.main()
