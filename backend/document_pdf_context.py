"""Conservative cross-page context using explicit visible labels and geometry."""

import re
from collections import defaultdict


def link_pdf_context(result):
    repeated = defaultdict(list)
    notes = {}
    for node in result.nodes:
        page = node.location.get("page")
        box = node.location.get("bbox")
        if box and len(node.text) <= 100 and (box[1] < 45 or box[3] > 750):
            repeated[node.text.strip()].append(node)
        if node.kind == "footnote":
            marker = re.match(r"^\[?(\d+)[\].、)\s]", node.text)
            if marker:
                notes[page, marker[1]] = node.id
    for members in repeated.values():
        if len({n.location['page'] for n in members}) >= 3:
            for node in members:
                node.kind = "page_furniture"
    for node in result.nodes:
        if node.kind in {"footnote", "page_furniture"}:
            continue
        for marker in re.findall(r"\[(\d+)\]", node.text):
            target = notes.get((node.location.get("page"), marker))
            if target:
                node.relations.append({"kind": "footnote", "target": target})
    # A continuation label is required; matching geometry alone is insufficient.
    previous, active = None, None
    for node in result.nodes:
        if node.kind == "caption" and re.match(r"^(?:表|Table)\s*\d", node.text, re.I):
            label = re.match(r"^(?:表|Table)\s*\d+", node.text, re.I)[0]
            continuation = bool(re.search(r"续表|续|continued", node.text, re.I))
            if continuation and previous and previous[0] == label and node.heading == previous[3] and node.location.get("page") == previous[2] + 1:
                node.location['table_context'] = previous[1]
                active = previous[1], node.location.get('page'), node.id
            else:
                previous = label, node.id, node.location.get("page"), node.heading
                active = node.id, node.location.get('page'), node.id
        elif node.kind == "table_cell" and active and node.location.get("page") == active[1]:
            node.location['table_context'] = active[0]
            node.relations.append({'kind': 'caption', 'target': active[2]})
        elif node.kind not in {'page_furniture', 'table_cell'}:
            active = None
