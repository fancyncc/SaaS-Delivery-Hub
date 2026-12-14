"""Offline DOM extraction with source ranges; never executes or fetches content."""

from bisect import bisect_right
from dataclasses import dataclass, field
from html.parser import HTMLParser


@dataclass
class Element:
    tag: str
    attrs: dict
    start: int
    end: int
    path: str
    children: list = field(default_factory=list)


class DOM(HTMLParser):
    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.text = text
        self.offsets = [0]
        self.offsets.extend(i + 1 for i, char in enumerate(text) if char == "\n")
        self.root = Element("document", {}, 0, len(text), "")
        self.stack = [self.root]
        self.repaired = False

    def position(self):
        row, col = self.getpos()
        return self.offsets[row - 1] + col

    def handle_starttag(self, tag, attrs):
        if len(self.stack) > 64:
            raise ValueError("HTML nesting too deep")
        if tag in {"p", "li", "tr", "td", "th"} and self.stack[-1].tag == tag:
            self.stack[-1].end = self.position()
            self.stack.pop()
            self.repaired = True
        parent = self.stack[-1]
        ordinal = 1 + sum(isinstance(c, Element) and c.tag == tag for c in parent.children)
        node = Element(tag, dict(attrs), self.position(), len(self.text), f"{parent.path}/{tag}[{ordinal}]")
        parent.children.append(node)
        if tag not in {"br", "hr", "img", "input", "meta", "link", "source", "wbr", "area", "base", "embed", "param", "col"}:
            self.stack.append(node)
        else:
            node.end = self.position() + len(self.get_starttag_text())

    def handle_startendtag(self, tag, attrs):
        depth = len(self.stack)
        self.handle_starttag(tag, attrs)
        if len(self.stack) > depth:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                end = self.text.find(">", self.position())
                for node in self.stack[i:]:
                    node.end = end + 1 if end >= 0 else len(self.text)
                if i != len(self.stack) - 1:
                    self.repaired = True
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def descendants(node, tag):
    return [child for child in node.children if isinstance(child, Element) for child in
            ([child] if child.tag == tag else descendants(child, tag))]


def plain(node):
    if isinstance(node, str):
        return node
    if node.tag in {"script", "style", "template"}:
        return ""
    if node.tag == "br":
        return "\n"
    return "".join(plain(child) for child in node.children)


def parse_html(text, add, result):
    dom = DOM(text)
    dom.feed(text)
    dom.close()
    headings, anchors, references = [], {}, []

    def emit(node, kind, value=None, **options):
        value = plain(node).strip() if value is None else value
        location = {"chars": [node.start, node.end], "dom_path": node.path,
                    "lines": [bisect_right(dom.offsets, node.start), bisect_right(dom.offsets, max(node.start, node.end - 1))],
                    "text_basis": "rendered_dom"}
        identifier = add(kind, value, location,
            parent=options.pop("parent", headings[-1][1] if headings else None),
            heading=" / ".join(h[2] for h in headings), **options)
        if node.attrs.get("id"):
            anchors[node.attrs["id"]] = identifier
        for link in descendants(node, "a"):
            href = link.attrs.get("href") or ""
            if href.startswith("#"):
                references.append((identifier, href[1:]))
        return identifier

    def walk(node):
        if isinstance(node, str):
            return
        if node.tag in {"script", "style", "template", "head"}:
            return
        if node.tag.startswith("h") and node.tag[1:] in {"1", "2", "3", "4", "5", "6"}:
            depth = int(node.tag[1:])
            headings[:] = [h for h in headings if h[0] < depth]
            identifier = emit(node, "heading")
            headings.append((depth, identifier, plain(node).strip()))
        elif node.tag == "table":
            rows = descendants(node, "tr")
            header = []
            for rownum, row in enumerate(rows, 1):
                cells = [c for c in row.children if isinstance(c, Element) and c.tag in {"td", "th"}]
                if rownum == 1 and cells and all(c.tag == "th" for c in cells):
                    header = [plain(c).strip() for c in cells]
                for column, cell in enumerate(cells, 1):
                    emit(cell, "table_cell", context=header[column - 1] if rownum > 1 and column <= len(header) else f"列 {column}",
                         record=f"html:{node.start}:row:{rownum}")
                    result.nodes[-1].location.update(table=node.path, row=rownum, column=column,
                        rowspan=cell.attrs.get("rowspan", "1"), colspan=cell.attrs.get("colspan", "1"))
            if any(c.attrs.get("rowspan") or c.attrs.get("colspan") for row in rows for c in row.children if isinstance(c, Element)):
                result.warnings.append("HTML 合并单元格保留跨度，列关系需核对")
        elif node.tag in {"pre", "p", "li", "figcaption", "nav"}:
            kind = {"pre": "code", "li": "list_item", "figcaption": "caption", "nav": "navigation"}.get(node.tag, "paragraph")
            if node.tag == 'li':
                value = ''.join(plain(c) for c in node.children if isinstance(c, str) or c.tag not in {'ul', 'ol'}).strip()
                emit(node, kind, value)
                for child in node.children:
                    if isinstance(child, Element) and child.tag in {'ul', 'ol'}:
                        walk(child)
            else:
                emit(node, kind)
        else:
            loose = [c for c in node.children if isinstance(c, str) and c.strip()]
            if loose:
                emit(node, "paragraph", "".join(loose).strip())
            for child in node.children:
                walk(child)

    walk(dom.root)
    by_id = {n.id: n for n in result.nodes}
    for origin, target in references:
        if target in anchors and origin != anchors[target]:
            anchor = anchors[target]
            targets = [n.id for n in result.nodes if n.parent == anchor and n.kind not in {'heading', 'navigation'}] if by_id[anchor].kind == 'heading' else [anchor]
            for identifier in targets or [f'missing:anchor:{anchor}']:
                by_id[origin].relations.append({"kind": "explicit_reference", "target": identifier})
    if dom.repaired or len(dom.stack) > 1:
        result.parse_status = "partial"
        result.warnings.append("HTML 标签不完整，已保留可恢复的 DOM 与原文范围")
