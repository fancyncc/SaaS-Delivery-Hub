"""Project frozen source evidence onto any splitter's located retrieval results.

This measures evidence retrieval, not semantic correctness of generated answers.
Tables require their row identity as well as the labelled column/value pairs.
"""

import html
import re


def normalized(text):
    text = html.unescape(re.sub(r"<br\s*/?>", " ", text, flags=re.I))
    text = re.sub(r"\\([&_*])", r"\1", text)
    return re.sub(r"\s+", " ", re.sub(r"[|*`_]", " ", text)).strip()


def contains_fragment(text, fragment):
    value = normalized(fragment)
    return bool(value) and bool(re.search(r"(?<!\w)" + re.escape(value) + r"(?!\w)", text))


def table_position(text, line):
    lines = text.splitlines()
    start = end = line - 1
    while start and lines[start - 1].lstrip().startswith("|"):
        start -= 1
    while end + 1 < len(lines) and lines[end + 1].lstrip().startswith("|"):
        end += 1

    def cells(value):
        return [c.strip() for c in value.strip().strip("|").split("|")]

    headers, values = cells(lines[start]), cells(lines[line - 1])
    rendered = "\n".join(f"{header}\n{value}" for header, value in zip(headers, values, strict=True))
    return {"table_lines": [start + 1, end + 1], "record": line - start - 1}, rendered


def locations(location):
    yield location
    for key in ("segments", "positions"):
        for position in location.get(key, []):
            yield from locations(position)


def covers_position(position, span):
    if "table_lines" in position:
        # Broad table bounds alone cannot attribute a value to the right row.
        return (position["table_lines"] == span.get("table_lines")
                and position.get("record") == span.get("record"))
    bounds = position.get("lines")
    return (isinstance(bounds, list) and len(bounds) == 2
            and bounds[0] <= span["lines"][0] <= span["lines"][1] <= bounds[1])


def table_fragments_present(text, span):
    """Raw Markdown and labelled row renderings must receive the same credit."""
    if "table_lines" not in span or not span.get("quote"):
        return False
    for number, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("|") and normalized(line) == normalized(span["quote"]):
            try:
                position, rendered = table_position(text, number)
            except ValueError:
                continue
            lines = text.splitlines()
            header = position["table_lines"][0]
            if header >= len(lines) or not re.fullmatch(r"[\s|:\-]+", lines[header]):
                continue
            if all(contains_fragment(normalized(rendered), fragment) for fragment in span["fragments"]):
                return True
    return False


def covered_evidence(case, hits, snapshot):
    covered = set()
    for hit in hits:
        source = snapshot["documents"].get(hit.get("document_id"))
        if (not source or source["document"] != case["document"]
                or source["sha256"] != case["source_sha256"]):
            continue
        positions = list(locations(hit.get("location", {})))
        for ref in hit.get("source_chunk_ids", []):
            unit = snapshot["units"].get(ref)
            if unit and unit["document_id"] == hit["document_id"]:
                positions.extend(locations(unit.get("location", {})))
        text = normalized(hit["text"])
        for i, atom in enumerate(case["evidence_atoms"]):
            if any((all(contains_fragment(text, fragment) for fragment in span["fragments"])
                    or table_fragments_present(hit["text"], span))
                   and any(covers_position(position, span) for position in positions)
                   for span in atom["alternatives"]):
                covered.add(i)
    return covered


def evidence_ranking(case, hits, snapshot, k=10):
    """Any complete necessary atom is a hit; all-atoms recall is separate."""
    if not case["evidence_atoms"]:
        return {"status": "not_applicable", "reason": "noanswer", "k": k}
    ranked, seen = [], set()
    for hit in hits:
        if hit["id"] not in seen:
            ranked.append(hit)
            seen.add(hit["id"])
    ranked = ranked[:k]
    gains = [covered_evidence(case, [hit], snapshot) for hit in ranked]
    found = set().union(*gains) if gains else set()
    first = next((i for i, evidence in enumerate(gains, 1) if evidence), None)
    return {"status": "measured", "label_basis": "frozen_source_atoms", "k": k,
            "hit_at_k": int(first is not None), "mrr": 1 / first if first else 0,
            "evidence_recall_at_k": len(found) / len(case["evidence_atoms"]),
            "complete_evidence_at_k": int(len(found) == len(case["evidence_atoms"]))}
