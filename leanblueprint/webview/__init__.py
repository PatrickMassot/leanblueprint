#!/usr/bin/env python3
r"""Leanblueprint webview: a static single-page reader for compiled blueprint HTML.

The reader is an optional front-end for the HTML that ``leanblueprint web``
already produces.  It reads that generated site without modifying it and writes
a self-contained SPA beside it (``blueprint/webapp/`` by default)::

    leanblueprint webview
    leanblueprint webview --web-dir blueprint/web --out blueprint/webapp
    leanblueprint webview --paper paper/paper.tex --keypath thm-1,thm-2

Inputs (never modified):
    <web-dir>/index.html
    <web-dir>/dep_graph_document.html
    <web-dir>/js/{d3.min.js,hpcc.min.js,d3-graphviz.js,*.wasm}
    an optional paper source for label-to-line locations (--paper)

Output:
    <out>/index.html, app.js, style.css, data.json, vendor/...

Only the Python standard library is required.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import shutil
import sys
from collections import defaultdict
from html.parser import HTMLParser
from pathlib import Path

VENDOR_FILES = (
    "d3.min.js",
    "hpcc.min.js",
    "d3-graphviz.js",
    "graphvizlib.wasm",
    "expatlib.wasm",
)

GREEK_NAMES = {
    "alpha", "beta", "gamma", "delta", "epsilon", "varepsilon", "zeta", "eta",
    "theta", "vartheta", "iota", "kappa", "lambda", "mu", "nu", "xi", "pi",
    "varpi", "rho", "varrho", "sigma", "varsigma", "tau", "upsilon", "phi",
    "varphi", "chi", "psi", "omega", "Gamma", "Delta", "Theta", "Lambda", "Xi",
    "Pi", "Sigma", "Upsilon", "Phi", "Psi", "Omega",
}

ASSET_DIR = Path(__file__).resolve().parent / "assets"
GENERATED_MARKER = ".leanblueprint-webview"


class BuildError(RuntimeError):
    pass


class Text:
    __slots__ = ("data",)

    def __init__(self, data: str) -> None:
        self.data = data


class Element:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag: str, attrs: dict[str, str], children: list) -> None:
        self.tag = tag
        self.attrs = attrs
        self.children = children

    @property
    def classes(self) -> set[str]:
        return set((self.attrs.get("class") or "").split())

    def find_all(self, predicate) -> list["Element"]:
        found: list[Element] = []
        stack = list(reversed([c for c in self.children if isinstance(c, Element)]))
        while stack:
            node = stack.pop()
            if predicate(node):
                found.append(node)
            stack.extend(reversed([c for c in node.children if isinstance(c, Element)]))
        return found

    def find_first(self, predicate) -> "Element | None":
        for node in self.find_all(predicate):
            return node
        return None


VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
    "param", "source", "track", "wbr",
}
BLOCK_TAGS = {
    "address", "article", "aside", "blockquote", "br", "dd", "div", "dl", "dt",
    "figcaption", "figure", "footer", "h1", "h2", "h3", "h4", "h5", "h6", "header",
    "hr", "li", "main", "nav", "ol", "p", "pre", "section", "table", "td", "th",
    "tr", "ul",
}


class TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Element("#document", {}, [])
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = Element(tag, {key: (value or "") for key, value in attrs}, [])
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = Element(tag, {key: (value or "") for key, value in attrs}, [])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(Text(data))


def parse_html(text: str) -> Element:
    parser = TreeBuilder()
    parser.feed(text)
    parser.close()
    return parser.root


def normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\u00a0", " ")).strip()


def node_text(node, *, join_blocks: bool = False) -> str:
    parts: list[str] = []

    def walk(item) -> None:
        if isinstance(item, Text):
            parts.append(item.data)
            return
        for child in item.children:
            walk(child)
        if join_blocks and item.tag in BLOCK_TAGS:
            parts.append(" ")

    walk(node)
    return normalize_space("".join(parts))


def serialize(node) -> str:
    if isinstance(node, Text):
        return html.escape(node.data, quote=False)
    if node.tag in {"script", "style"}:
        return ""
    attrs = "".join(
        f' {key}="{html.escape(str(value), quote=True)}"' for key, value in node.attrs.items()
    )
    if node.tag in VOID_TAGS:
        return f"<{node.tag}{attrs}>"
    inner = "".join(serialize(child) for child in node.children)
    return f"<{node.tag}{attrs}>{inner}</{node.tag}>"


def path_attr(node: Element) -> dict[str, str]:
    return {"class": node.attrs.get("class", ""), "id": node.attrs.get("id", "")}


def sanitize_content(node: Element, labels: set[str]) -> str:
    """Keep semantics, rewrite internal references to hash links, drop ids.

    Element ids in plasTeX output are global (display math shares the namespace
    with labels); removing them prevents duplicate ids when statements appear
    in the list hover card and the detail panel at the same time.
    """

    def clean(item) -> str:
        if isinstance(item, Text):
            return html.escape(item.data, quote=False)
        if item.tag in {"script", "style", "svg", "use", "button"}:
            return ""
        attrs: dict[str, str] = {}
        for key, value in item.attrs.items():
            if key in {"id", "onclick"}:
                continue
            if item.tag == "a" and key == "href":
                target = None
                if value.startswith("index.html#"):
                    target = value[len("index.html#"):]
                elif value.startswith("#"):
                    target = value[1:]
                if target is not None:
                    if target not in labels:
                        raise BuildError(f"Reference to unknown blueprint label: {value!r}")
                    attrs["href"] = "#" + target
                    attrs["data-ref"] = target
                    continue
            attrs[key] = value
        attr_text = "".join(
            f' {key}="{html.escape(str(value), quote=True)}"' for key, value in attrs.items()
        )
        if item.tag in VOID_TAGS:
            return f"<{item.tag}{attr_text}>"
        inner = "".join(clean(child) for child in item.children)
        return f"<{item.tag}{attr_text}>{inner}</{item.tag}>"

    return clean(node).strip()


def strip_tex_to_plain(text: str) -> str:
    """Turn the raw TeX embedded in statement text into searchable plain text."""
    value = text.replace("\u00a0", " ")
    value = re.sub(r"\\[()\[\]]", " ", value)
    value = value.replace("$$", " ").replace("$", " ")

    def command(match: re.Match[str]) -> str:
        name = match.group(1)
        return f" {name} " if name in GREEK_NAMES else " "

    value = re.sub(r"\\([A-Za-z]+)\*?", command, value)
    value = value.replace("\\\\", " ")
    value = re.sub(r"\\[,;:! ]", " ", value)
    value = re.sub(r"[{}^_~&]", " ", value)
    value = value.replace("\\", " ")
    return re.sub(r"\s+", " ", value).strip()




def extract_dot(dep_html: str) -> str:
    found = re.findall(r"\.renderDot\(`(.*?)`\)", dep_html, re.S)
    if len(found) != 1:
        raise BuildError(f"Expected exactly one renderDot(`...`) in old dependency graph, got {len(found)}")
    return found[0]


def parse_dot(dot: str) -> tuple[list[dict], list[dict]]:
    node_re = re.compile(r'(?:^|[;\t\n])\s*(?:"([^"]+)"|([A-Za-z_][A-Za-z0-9_]*))\s*\[([^\]]*)\]')
    label_re = re.compile(r'(?:^|[,\s])label\s*=\s*(?:"((?:[^"\\]|\\.)*)"|([^,\s\]]+))')
    shape_re = re.compile(r'(?:^|[,\s])shape\s*=\s*([A-Za-z_]+)')
    nodes: list[dict] = []
    for match in node_re.finditer(dot):
        node_id = match.group(1) or match.group(2)
        attrs = match.group(3)
        shape_match = shape_re.search(attrs)
        if not shape_match:
            continue  # default graph/node/edge attribute statements
        label_match = label_re.search(attrs)
        if not label_match:
            raise BuildError(f"DOT node {node_id!r} has no label")
        label = (label_match.group(1) if label_match.group(1) is not None else label_match.group(2))
        label = label.replace('\\"', '"').replace("\\\\", "\\")
        nodes.append({"id": node_id, "label": label, "shape": shape_match.group(1)})

    edge_re = re.compile(
        r'(?:^|[;\t\n])\s*(?:"((?:[^"\\]|\\.)*)"|([A-Za-z_][A-Za-z0-9_]*))'
        r'\s*->\s*(?:"((?:[^"\\]|\\.)*)"|([A-Za-z_][A-Za-z0-9_]*))'
    )

    def unquote(value: str | None) -> str:
        return (value or "").replace('\\"', '"').replace("\\\\", "\\")

    edges: list[dict] = []
    for match in edge_re.finditer(dot):
        source = unquote(match.group(1) or match.group(2))
        target = unquote(match.group(3) or match.group(4))
        edges.append({"source": source, "target": target})
    labels = [node["label"] for node in nodes]
    if len(set(labels)) != len(labels):
        raise BuildError("Duplicate node labels in DOT")
    if len({node["id"] for node in nodes}) != len(nodes):
        raise BuildError("Duplicate node ids in DOT")
    seen_edges: set[tuple[str, str]] = set()
    for edge in edges:
        pair = (edge["source"], edge["target"])
        if pair in seen_edges:
            raise BuildError(f"Duplicate DOT edge {pair!r}")
        seen_edges.add(pair)
        if edge["source"] not in labels or edge["target"] not in labels:
            raise BuildError(f"DOT edge endpoint missing from nodes: {pair!r}")
    return nodes, edges


def commented_out(raw_line: str, index: int) -> bool:
    mark = None
    for pos, char in enumerate(raw_line):
        if char != "%":
            continue
        backslashes = 0
        cursor = pos - 1
        while cursor >= 0 and raw_line[cursor] == "\\":
            backslashes += 1
            cursor -= 1
        if backslashes % 2 == 0:
            mark = pos
            break
    return mark is not None and index > mark


def extract_balanced(text: str, open_pos: int) -> tuple[str, int]:
    if open_pos >= len(text) or text[open_pos] != "{":
        raise BuildError("Expected opening brace while parsing paper sectioning command")
    depth = 0
    cursor = open_pos
    while cursor < len(text):
        char = text[cursor]
        if char == "\\":
            cursor += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[open_pos + 1:cursor], cursor + 1
        cursor += 1
    raise BuildError("Unbalanced braces in paper sectioning command")


def parse_section_command(code: str, pos: int) -> tuple[str, bool, int] | None:
    cursor = pos
    while cursor < len(code) and code[cursor].isspace():
        cursor += 1
    starred = False
    if cursor < len(code) and code[cursor] == "*":
        starred = True
        cursor += 1
    while cursor < len(code) and code[cursor].isspace():
        cursor += 1
    if cursor < len(code) and code[cursor] == "[":
        end = code.find("]", cursor + 1)
        if end == -1:
            raise BuildError("Unclosed optional argument in sectioning command")
        cursor = end + 1
        while cursor < len(code) and code[cursor].isspace():
            cursor += 1
    if cursor >= len(code) or code[cursor] != "{":
        return None
    title, cursor = extract_balanced(code, cursor)
    return title, starred, cursor


def clean_section_title(raw: str, ref_numbers: dict[str, str]) -> str:
    def ref_repl(match: re.Match[str]) -> str:
        return ref_numbers.get(match.group(1), match.group(1))

    title = re.sub(r"\\ref\s*\{([^}]*)\}", ref_repl, raw)
    title = re.sub(r"\\(?:label|cite)\s*\{[^}]*\}", "", title)
    title = title.replace("~", " ")
    # Unwrap simple formatting commands such as \textbf{...} or \emph{...}.
    previous = None
    while previous != title:
        previous = title
        title = re.sub(r"\\[A-Za-z]+\*?\s*\{([^{}]*)\}", r"\1", title)
    title = re.sub(r"\\[A-Za-z]+\*?", "", title)
    title = title.replace("{", "").replace("}", "")
    return normalize_space(title)


def original_ref_numbers(lines: list[str]) -> dict[str, str]:
    """Numbers needed to resolve \\ref{thm-1} in section titles, from the paper."""
    numbers: dict[str, str] = {}
    counters: dict[str, int] = defaultdict(int)
    for line in lines:
        for match in re.finditer(r"\\begin\{(thm|lem|assum|rem)\}", line):
            env = match.group(1)
            counters[env] += 1
            label = re.search(r"\\label\s*\{([^}]*)\}", line[match.end():])
            if label:
                numbers[label.group(1).strip()] = str(counters[env])
    return numbers


def decode_text(raw: bytes, encoding: str = "auto") -> tuple[str, str]:
    """Decode source text and return (text, chosen encoding).

    ``auto`` tries UTF-8 (with or without BOM), then GB18030 (a superset of
    GBK), and finally Latin-1, so both UTF-8 and the GBK sources used by some
    legacy papers work without an explicit flag.
    """
    if encoding and encoding.lower() != "auto":
        return raw.decode(encoding, errors="replace"), encoding
    for candidate in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(candidate), candidate
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1", errors="replace"), "latin-1"


def read_paper(path: Path, encoding: str = "auto") -> str:
    return decode_text(path.read_bytes(), encoding)[0]


def scan_paper(path: Path, encoding: str = "auto") -> tuple[dict[str, list[dict]], dict[str, dict]]:
    lines = read_paper(path, encoding).splitlines()
    ref_numbers = original_ref_numbers(lines)
    locations: dict[str, list[dict]] = defaultdict(list)
    groups: dict[str, dict] = {}
    group_seq = 0
    section_counter = 0
    starred_counter = 0
    subsection_counter = 0
    appendix_mode = False
    current_section: dict | None = None
    current_subsection: dict | None = None

    def add_group(group: dict) -> None:
        groups[group["id"]] = group

    for line_no, raw_line in enumerate(lines, 1):
        # Sectioning commands are read from the uncommented part of the line.
        code_chars: list[str] = []
        in_comment = False
        backslashes = 0
        for char in raw_line:
            if char == "%" and not in_comment and backslashes % 2 == 0:
                in_comment = True
            if not in_comment:
                code_chars.append(char)
            if char == "\\":
                backslashes += 1
            else:
                backslashes = 0
        code = "".join(code_chars)
        for command in re.finditer(r"\\(appendix|section|subsection)(?![A-Za-z])", code):
            name = command.group(1)
            if name == "appendix":
                appendix_mode = True
                continue
            parsed = parse_section_command(code, command.end())
            if parsed is None:
                continue
            raw_title, starred, _ = parsed
            title = clean_section_title(raw_title, ref_numbers)
            if name == "section":
                group_seq += 1
                subsection_counter = 0
                current_subsection = None
                if appendix_mode and not starred:
                    key = "appendix"
                    number = "Appendix"
                    kind = "appendix"
                    section_counter = section_counter  # counters freeze in appendix
                elif starred:
                    starred_counter += 1
                    key = f"section-star-{starred_counter}"
                    number = ""
                    kind = "starred"
                else:
                    section_counter += 1
                    key = str(section_counter)
                    number = f"§{section_counter}"
                    kind = "section"
                current_section = {
                    "id": key, "kind": kind, "number": number, "title": title,
                    "parent_number": None, "parent_title": None, "order": group_seq,
                }
                add_group(current_section)
            else:
                if current_section is None:
                    raise BuildError(f"\\subsection before any \\section at paper line {line_no}")
                group_seq += 1
                if starred:
                    subsection_counter += 1
                    key = f"{current_section['id']}-star-{subsection_counter}"
                    number = ""
                else:
                    subsection_counter += 1
                    if current_section["kind"] == "appendix":
                        key = f"appendix.{subsection_counter}"
                        number = f"Appendix {subsection_counter}"
                    elif current_section["number"]:
                        key = f"{current_section['id']}.{subsection_counter}"
                        number = f"§{current_section['id']}.{subsection_counter}"
                    else:
                        key = f"{current_section['id']}.{subsection_counter}"
                        number = f"§{subsection_counter}"
                current_subsection = {
                    "id": key, "kind": "subsection", "number": number, "title": title,
                    "parent_number": current_section["number"] or None,
                    "parent_title": current_section["title"] or None,
                    "order": group_seq,
                }
                add_group(current_subsection)

        # Labels are scanned in the RAW line so commented-out labels are kept
        # (Lyap-3/4, thmp-4, ...), which is how the blueprint anchors them.
        for label_match in re.finditer(r"\\label\s*\{([^}]*)\}", raw_line):
            label = label_match.group(1).strip()
            if not label:
                continue
            group = current_subsection or current_section
            if group is None:
                group = {"id": "unsectioned", "kind": "plain", "number": "", "title": "",
                         "parent_number": None, "parent_title": None, "order": 0}
                add_group(group)
            if group["kind"] == "appendix":
                display = f"{group['number']}: {group['title']}"
                group_number = group["number"]
            elif group["number"]:
                display = f"{group['number']} {group['title']}".strip()
                group_number = group["number"]
            else:
                display = group["title"]
                group_number = ""
            locations[label].append({
                "line": line_no,
                "commented": commented_out(raw_line, label_match.start()),
                "group": group["id"],
                "group_number": group_number,
                "group_title": group["title"],
                "section_number": current_section["number"] if current_section else "",
                "section_title": current_section["title"] if current_section else "",
                "subsection_number": current_subsection["number"] if current_subsection else None,
                "subsection_title": current_subsection["title"] if current_subsection else None,
                "display": display,
            })
    return dict(locations), groups


def unique_in_order(values) -> list:
    seen = set()
    out = []
    for value in values:
        if value not in seen:
            seen.add(value)
            out.append(value)
    return out




_HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


def _heading_parts(text: str) -> tuple[str, str]:
    """Split a rendered section heading into ('§2.1', 'Problem statement')."""
    text = normalize_space(text)
    match = re.match(r"^(\d+(?:\.\d+)*)[.)]?\s+(.+)$", text)
    if match:
        return "§" + match.group(1), match.group(2).strip()
    if text.lower().startswith("appendix"):
        rest = text[len("appendix"):].lstrip(" :.-\u2014\u2013")
        return "Appendix", rest or text
    return "", text


def load_blueprint_items(index_path: Path) -> tuple[list[dict], dict[str, str], list[dict]]:
    """Parse the theorem-like wrappers in a leanblueprint web index.

    Returns ``(items, meta, groups)``.  Groups are the section headings of the
    generated HTML page, in reading order.  The function is generic: it reads
    whatever environments/headings the blueprint produced instead of assuming
    a fixed number or a fixed list of kinds.
    """
    try:
        source = index_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BuildError(f"Cannot read {index_path}: {exc}") from exc
    root = parse_html(source)
    main = root.find_first(lambda n: "main-text" in n.classes)
    if main is None:
        raise BuildError(
            f"Could not find .main-text in {index_path}; run `leanblueprint web` first"
        )
    title_node = root.find_first(lambda n: n.tag == "h1")
    authors_node = root.find_first(lambda n: "authors" in n.classes)
    paper_title = node_text(title_node) if title_node is not None else ""
    authors = node_text(authors_node) if authors_node is not None else ""

    items: list[dict] = []
    groups: list[dict] = [
        {"id": "group-0", "number": "", "title": "Uncategorized", "order": 0}
    ]
    current_group: dict = groups[0]
    group_seq = 0
    pending_proof: dict | None = None

    for node in main.find_all(lambda n: True):
        if node.tag in _HEADING_TAGS:
            text = normalize_space(node_text(node))
            if not text:
                continue
            group_seq += 1
            number, title = _heading_parts(text)
            current_group = {
                "id": f"group-{group_seq}", "number": number, "title": title,
                "order": group_seq,
            }
            groups.append(current_group)
            continue

        wrapper_kind = None
        for clazz in node.classes:
            match = re.fullmatch(r"(.+)_thmwrapper", clazz)
            if match:
                wrapper_kind = match.group(1)
                break
        if wrapper_kind is not None:
            label = (node.attrs.get("id") or "").strip()
            if not label:
                raise BuildError("Found a theorem wrapper without an id (label) in web index")

            def by_suffix(suffix: str):
                return node.find_first(lambda n: any(c.endswith(suffix) for c in n.classes))

            content = by_suffix("_thmcontent")
            caption = by_suffix("_thmcaption")
            number_node = by_suffix("_thmlabel")
            if content is None:
                raise BuildError(f"Incomplete theorem wrapper for {label!r}: no *_thmcontent")
            number_text = node_text(number_node) if number_node is not None else ""
            caption_text = normalize_space(node_text(caption)) if caption is not None else ""
            kind = wrapper_kind.replace("_", " ").strip() or "result"
            kind_label = caption_text or kind.title()
            order = len(items) + 1
            items.append({
                "label": label,
                "kind": kind,
                "kind_label": kind_label,
                "number": number_text,
                "order": order,
                "group": current_group["id"],
                "statement_html": "",
                "statement_plain": strip_tex_to_plain(node_text(content, join_blocks=True)),
                "proof_html": None,
                "_content": content,
                "_proof_node": None,
            })
            pending_proof = items[-1]
            continue

        if "proof_wrapper" in node.classes:
            if not items or pending_proof is None:
                raise BuildError("Found a proof_wrapper without a preceding theorem item")
            proof_content = node.find_first(lambda n: "proof_content" in n.classes)
            if proof_content is None:
                raise BuildError(f"Proof wrapper without proof_content near {items[-1]['label']!r}")
            if pending_proof["_proof_node"] is not None:
                raise BuildError(f"Multiple proofs for {pending_proof['label']!r}")
            pending_proof["_proof_node"] = proof_content
            pending_proof = None

    if not items:
        raise BuildError("No theorem-like wrappers with ids were found in the web index")
    labels = {item["label"] for item in items}
    if len(labels) != len(items):
        duplicates = sorted({i["label"] for i in items if sum(x["label"] == i["label"] for x in items) > 1})
        raise BuildError(f"Duplicate blueprint labels in web index: {duplicates}")

    for item in items:
        item["statement_html"] = sanitize_content(item.pop("_content"), labels)
        proof_node = item.pop("_proof_node")
        if proof_node is not None:
            proof_html = sanitize_content(proof_node, labels)
            proof_html = re.sub(r"\\uses\s*\{[^{}]*\}", "", proof_html).strip()
            if "\\uses" in proof_html:
                raise BuildError(f"Unstripped \\uses command in proof of {item['label']!r}")
            item["proof_html"] = proof_html

    used_groups = {item["group"] for item in items}
    groups = [group for group in groups if group["id"] in used_groups]
    return items, {"title": paper_title, "authors": authors}, groups


def _check_web_dir(web_dir: Path) -> tuple[Path, Path]:
    index_path = web_dir / "index.html"
    dep_path = web_dir / "dep_graph_document.html"
    for path in (index_path, dep_path):
        if not path.is_file():
            raise BuildError(
                f"Missing {path}. Run `leanblueprint web` first or pass --web-dir."
            )
    for name in VENDOR_FILES:
        if not (web_dir / "js" / name).is_file():
            raise BuildError(f"Missing vendor file {web_dir / 'js' / name}")
    return index_path, dep_path


def _collect_keypath(roots: list[str], labels: list[str], incoming: dict[str, list[str]]) -> list[str]:
    label_set = set(labels)
    clean_roots = unique_in_order([str(r).strip() for r in roots if str(r).strip()])
    for root in clean_roots:
        if root not in label_set:
            raise BuildError(f"--keypath label not in blueprint index: {root!r}")
    reached: set[str] = set()
    stack = list(clean_roots)
    while stack:
        label = stack.pop()
        if label in reached:
            continue
        reached.add(label)
        stack.extend(incoming.get(label, []))
    return [label for label in labels if label in reached]


def _paper_details(item: dict, locations: list[dict], paper_name: str) -> dict | None:
    if not locations:
        return {
            "missing": True,
            "locations": [],
            "short_location": "Not found in the paper source",
        }
    lines = ", ".join(str(loc["line"]) for loc in locations)
    first = locations[0]
    display = first.get("display") or first.get("group_title") or ""
    short = f"{paper_name}:{lines}" + (f" · {display}" if display else "")
    return {"missing": False, "locations": locations, "short_location": short}


def build_data(
    web_dir: Path,
    *,
    paper: Path | None = None,
    paper_encoding: str = "auto",
    keypath: list[str] | None = None,
    title: str | None = None,
    authors: str | None = None,
) -> dict:
    """Read a compiled leanblueprint site and return the reader data model."""
    web_dir = Path(web_dir)
    index_path, dep_path = _check_web_dir(web_dir)
    items, meta, groups = load_blueprint_items(index_path)
    if title:
        meta["title"] = title
    if authors:
        meta["authors"] = authors
    if not meta["title"]:
        meta["title"] = "Blueprint"
    if not meta["authors"]:
        meta["authors"] = ""

    labels = [item["label"] for item in items]
    order_rank = {label: i for i, label in enumerate(labels)}

    dot = extract_dot(dep_path.read_text(encoding="utf-8"))
    nodes, edges = parse_dot(dot)
    graph_labels = [node["label"] for node in nodes]
    graph_set = set(graph_labels)
    label_set = set(labels)
    if not graph_set <= label_set:
        raise BuildError(f"DOT labels absent from blueprint index: {sorted(graph_set - label_set)}")

    incoming: dict[str, list[str]] = defaultdict(list)
    outgoing: dict[str, list[str]] = defaultdict(list)
    for edge in edges:
        outgoing[edge["source"]].append(edge["target"])
        incoming[edge["target"]].append(edge["source"])
    for label in graph_labels:
        incoming.setdefault(label, [])
        outgoing.setdefault(label, [])

    for group in groups:
        group["items"] = [item["label"] for item in items if item["group"] == group["id"]]

    for item in items:
        item["in_graph"] = item["label"] in graph_set
        item["upstream"] = sorted(incoming.get(item["label"], []), key=order_rank.get)
        item["downstream"] = sorted(outgoing.get(item["label"], []), key=order_rank.get)
        item["uses"] = []
        item["paper"] = None

    paper_name: str | None = None
    used_encoding: str | None = None
    if paper is not None:
        paper = Path(paper)
        if not paper.is_file():
            raise BuildError(f"Paper source not found: {paper}")
        paper_name = paper.name
        used_encoding = paper_encoding
        locations, _ = scan_paper(paper, paper_encoding)
        for item in items:
            item["paper"] = _paper_details(item, locations.get(item["label"], []), paper_name)

    for item in items:
        parts = [item["label"], item["kind"], item.get("kind_label", ""), item["statement_plain"]]
        if item.get("paper"):
            parts.append(item["paper"]["short_location"])
        parts.extend(item.get("uses", []))
        item["search_text"] = normalize_space(" ".join(p for p in parts if p)).lower()

    critical_path = _collect_keypath(keypath or [], labels, incoming)

    proof_count = sum(item["proof_html"] is not None for item in items)
    counts = {
        "items": len(items),
        "graph_nodes": len(nodes),
        "edges": len(edges),
        "proofs": proof_count,
        "groups": len(groups),
        "in_graph": sum(item["in_graph"] for item in items),
        "missing_paper_labels": sum(
            1 for item in items if item.get("paper") and item["paper"].get("missing")
        ) if paper is not None else 0,
    }
    return {
        "meta": {
            "title": meta["title"],
            "authors": meta["authors"],
            "paper_file": paper_name,
            "paper_encoding": used_encoding,
            "keypath_roots": unique_in_order([r.strip() for r in (keypath or []) if r.strip()]),
            "counts": counts,
            "graph_dot_sha256": hashlib.sha256(dot.encode("utf-8")).hexdigest(),
            "index_sha256": hashlib.sha256(index_path.read_bytes()).hexdigest(),
        },
        "counts": counts,
        "groups": groups,
        "items": items,
        "edges": edges,
        "graph": {"dot": dot, "labels": graph_labels, "nodes": nodes},
        "critical_path": critical_path,
    }


def build_webapp(data: dict, *, web_dir: Path, out_dir: Path, assets_dir: Path | None = None) -> None:
    """Write the generated reader to ``out_dir`` (safe to run repeatedly)."""
    web_dir = Path(web_dir)
    out_dir = Path(out_dir)
    assets_dir = Path(assets_dir) if assets_dir is not None else ASSET_DIR
    if not assets_dir.is_dir():
        raise BuildError(f"Webview template directory not found: {assets_dir}")
    for name in ("index.html", "app.js", "style.css"):
        if not (assets_dir / name).is_file():
            raise BuildError(f"Missing webview template: {assets_dir / name}")

    if out_dir.exists():
        if not out_dir.is_dir():
            raise BuildError(f"Output path is not a directory: {out_dir}")
        contents = list(out_dir.iterdir())
        is_ours = (out_dir / "data.json").is_file() or (out_dir / GENERATED_MARKER).is_file()
        if contents and not is_ours:
            raise BuildError(
                f"Refusing to replace a non-webview directory: {out_dir} "
                "(it has no data.json / webview marker)"
            )
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    shutil.copytree(web_dir / "js", out_dir / "vendor")
    shutil.copyfile(assets_dir / "style.css", out_dir / "style.css")
    shutil.copyfile(assets_dir / "app.js", out_dir / "app.js")

    title = html.escape(str(data["meta"]["title"]), quote=True)
    authors = html.escape(str(data["meta"]["authors"]), quote=True)
    template = (assets_dir / "index.html").read_text(encoding="utf-8")
    page = template.replace("{{TITLE}}", title).replace("{{AUTHORS}}", authors)
    (out_dir / "index.html").write_text(page, encoding="utf-8")
    (out_dir / "data.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / GENERATED_MARKER).write_text("generated by leanblueprint webview\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="leanblueprint webview",
        description="Build a searchable single-page reader from leanblueprint web output.",
    )
    parser.add_argument("--web-dir", default="blueprint/web", help="compiled leanblueprint web output")
    parser.add_argument("--out", default="blueprint/webapp", help="output directory (generated)")
    parser.add_argument("--paper", default=None, help="optional original .tex file to locate labels")
    parser.add_argument("--paper-encoding", default="auto", help="paper source encoding (default: auto)")
    parser.add_argument("--keypath", action="append", default=[], help="root label(s) for critical-path highlight")
    parser.add_argument("--title", default=None, help="override title read from the web index")
    parser.add_argument("--authors", default=None, help="override authors read from the web index")
    args = parser.parse_args(argv)
    roots: list[str] = []
    for raw in args.keypath:
        roots.extend(part.strip() for part in str(raw).split(",") if part.strip())
    try:
        data = build_data(
            Path(args.web_dir), paper=Path(args.paper) if args.paper else None,
            paper_encoding=args.paper_encoding, keypath=roots,
            title=args.title, authors=args.authors,
        )
        build_webapp(data, web_dir=Path(args.web_dir), out_dir=Path(args.out))
    except BuildError as exc:
        print(f"webview build failed: {exc}", file=sys.stderr)
        return 1
    c = data["counts"]
    print(f"webview built: {args.out} | {c['items']} items | {c['graph_nodes']} graph nodes | {c['edges']} edges | {c['proofs']} proofs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
