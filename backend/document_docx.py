"""OOXML hierarchy, grids and explicit note references without page inference."""

import io
import re
import zipfile
from xml.etree import ElementTree as ET

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def parse_docx(raw, add, result):
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        def xml(name):
            if name not in archive.namelist():
                return None
            value = archive.read(name)
            if len(value) > 4 * 1024 * 1024 or b"<!DOCTYPE" in value or b"<!ENTITY" in value:
                raise ValueError("invalid document XML")
            return ET.fromstring(value)

        root = xml("word/document.xml")
        styles_root = xml("word/styles.xml")
        notes = [(kind, xml(f"word/{kind}s.xml")) for kind in ("footnote", "endnote")]
        furniture = any(re.match(r"word/(?:header|footer)\d*\.xml$", n) for n in archive.namelist())
    if root is None or root.find(W + "body") is None:
        raise ValueError("missing body")
    if furniture:
        result.warnings.append("DOCX 页眉页脚不作为正文索引；页码仅在有绑定渲染产物时可用")
    if any(e.tag.endswith(("}drawing", "}pict", "}object", "}oMath", "}oMathPara")) for e in root.iter()):
        result.warnings.append("图片、嵌入对象及公式仅保留可提取文字；未执行渲染或 OCR")
        result.parse_status = "partial"
    styles = {s.get(W + "styleId"): s for s in styles_root if s is not None} if styles_root is not None else {}

    def heading_depth(element):
        props = element.find(W + "pPr")
        visited = set()
        for _ in range(32):
            if props is None:
                return None
            outline = props.find(W + "outlineLvl")
            if outline is not None:
                value = int(outline.get(W + "val", "9"))
                return value + 1 if value < 9 else None
            style = props.find(W + "pStyle")
            key = style.get(W + "val") if style is not None else None
            if not key or key in visited:
                return None
            visited.add(key)
            match = re.search(r"(?:Heading|标题)\s*(\d+)", key, re.I)
            if match:
                return int(match[1])
            definition = styles.get(key)
            if definition is None:
                return None
            props = definition.find(W + "pPr")
            inherited = definition.find(W + "basedOn")
            if inherited is not None and (props is None or props.find(W + "outlineLvl") is None):
                props = ET.Element(W + "pPr")
                ET.SubElement(props, W + "pStyle", {W + "val": inherited.get(W + "val", "")})
        return None

    def text(element):
        # Nested tables have their own cells and must not also appear here.
        return "".join((e.text or "") if e.tag == W + "t" else "\t" if e.tag == W + "tab"
                       else "\n" if e.tag in {W + "br", W + "cr"} else "" for e in element.iter())

    references, anchors, headings = [], {}, []

    def emit(element, kind, value, location, **kw):
        identifier = add(kind, value, location, parent=kw.pop("parent", headings[-1][1] if headings else None),
                         heading=kw.pop("heading", " / ".join(h[2] for h in headings)), **kw)
        for e in element.iter():
            if e.tag in {W + "footnoteReference", W + "endnoteReference"}:
                references.append((identifier, e.tag.split("}")[-1].replace("Reference", ""), e.get(W + "id")))
        return identifier

    def table(element, path, block):
        xml_rows = element.findall(W + "tr")
        headers, merged = {}, {}
        for rownum, row in enumerate(xml_rows, 1):
            header = row.find(f"{W}trPr/{W}tblHeader") is not None
            before = row.find(f"{W}trPr/{W}gridBefore")
            column = int(before.get(W + "val", "0")) + 1 if before is not None else 1
            for cellnum, cell in enumerate(row.findall(W + "tc"), 1):
                span = cell.find(f"{W}tcPr/{W}gridSpan")
                width = max(1, int(span.get(W + "val", "1"))) if span is not None else 1
                vertical = cell.find(f"{W}tcPr/{W}vMerge")
                continuation = vertical is not None and vertical.get(W + "val", "continue") != "restart"
                location = {"block": block, "table_path": path, "row": rownum, "column": column,
                            "colspan": width, "vmerge": "continue" if continuation else "restart" if vertical is not None else "none"}
                if continuation and column in merged:
                    location["merged_from"] = merged[column]
                value = "\n".join(text(p) for p in cell.findall(W + "p"))
                if header:
                    for col in range(column, column + width):
                        headers[col] = value
                    column += width
                    continue
                identifier = emit(cell, "table_cell", value, location,
                    context=headers.get(column, f"列 {column}"), record=f"{path}:row:{rownum}")
                if header:
                    for col in range(column, column + width):
                        headers[col] = value
                    result.nodes[-1].location["table_header"] = True
                if continuation and column in merged:
                    result.nodes[-1].relations.append({"kind": "merged_cell", "target": merged[column]})
                elif vertical is not None:
                    for col in range(column, column + width):
                        merged[col] = identifier
                else:
                    for col in range(column, column + width):
                        merged.pop(col, None)
                for nestednum, nested in enumerate(cell.findall(W + "tbl"), 1):
                    table(nested, f"{path}/r{rownum}/c{cellnum}/t{nestednum}", block)
                column += width
        if not headers:
            result.warnings.append(f"表格 {path} 未声明表头，使用列序号")

    previous_num, list_start = None, 0
    for block, element in enumerate(root.find(W + "body")):
        if element.tag == W + "tbl":
            table(element, f"table:{block}", block)
            previous_num = None
        elif element.tag == W + "p":
            value = text(element)
            level = heading_depth(element)
            if level:
                headings[:] = [h for h in headings if h[0] < level]
                identifier = emit(element, "heading", value, {"block": block}, heading=value)
                headings.append((level, identifier, value))
            elif value.strip() or any(e.tag.endswith("Reference") for e in element.iter()):
                number = element.find(f"{W}pPr/{W}numPr/{W}numId")
                key = number.get(W + "val") if number is not None else None
                if key != previous_num:
                    list_start = block
                previous_num = key
                style = element.find(f"{W}pPr/{W}pStyle")
                caption = style is not None and re.search(r"Caption|题注", style.get(W + "val", ""), re.I)
                location = {"block": block}
                if key is not None:
                    depth = element.find(f"{W}pPr/{W}numPr/{W}ilvl")
                    location.update(list_scope=f"docx:{list_start}:{key}", list_level=int(depth.get(W + "val", "0")) if depth is not None else 0)
                emit(element, "caption" if caption else "list_item" if key is not None else "paragraph", value, location)
    # Notes retain their OOXML IDs. Missing notes are explicit unresolved targets
    # so retrieval cannot silently return a rule stripped of its qualification.
    for kind, note_root in notes:
        if note_root is None:
            continue
        for note in note_root:
            note_id = note.get(W + "id", "")
            if note.get(W + "type") in {"separator", "continuationSeparator"}:
                continue
            identifier = emit(note, "footnote", text(note), {"xml_part": f"word/{kind}s.xml", "note_id": note_id}, parent=None, heading="")
            anchors[kind, note_id] = identifier
    by_id = {n.id: n for n in result.nodes}
    for identifier, kind, note_id in references:
        by_id[identifier].relations.append({"kind": "footnote", "target": anchors.get((kind, note_id), f"missing:{kind}:{note_id}")})
        if (kind, note_id) not in anchors:
            result.parse_status = "partial"
            result.warnings.append(f"缺少 {kind} {note_id}，相关正文需核对原件")
    captions = {n.location['block']: n for n in result.nodes if n.kind == 'caption' and 'block' in n.location}
    for node in result.nodes:
        if node.kind == 'table_cell':
            block = node.location['block']
            caption = captions.get(block - 1) or captions.get(block + 1)
            if caption:
                node.relations.append({'kind': 'caption', 'target': caption.id})
    result.warnings = list(dict.fromkeys(result.warnings))
