"""One-to-one identity matching, independent of position and current text hashes."""

from collections import defaultdict
from difflib import SequenceMatcher
from uuid import uuid4


def match_chunks(incoming, previous):
    """Rows contain body, heading and payload; previous rows also contain id.

    Exact scoped matches precede unique moved text. Duplicate occurrences consume
    different identities. Edits need an unambiguous pair of neighbouring anchors
    (or one existing structural node); similarity alone cannot assign identity.
    """
    result = [None] * len(incoming)
    used = set()

    def kind(row):
        return row.get("payload", {}).get("kind", "paragraph")

    def assign(ni, oi):
        result[ni] = previous[oi]["id"]
        used.add(oi)

    # Duplicate text in different headings remains separate. Within the same
    # heading repeated occurrences keep source order and never collapse.
    buckets = defaultdict(list)
    for oi, row in enumerate(previous):
        buckets[(kind(row), row.get("heading", ""), row["body"])].append(oi)
    for ni, row in enumerate(incoming):
        candidates = buckets[(kind(row), row.get("heading", ""), row["body"])]
        if candidates:
            assign(ni, candidates.pop(0))

    # A unique unchanged paragraph can move or acquire a renamed heading.
    old, new = defaultdict(list), defaultdict(list)
    for oi, row in enumerate(previous):
        if oi not in used:
            old[(kind(row), row["body"])].append(oi)
    for ni, row in enumerate(incoming):
        if result[ni] is None:
            new[(kind(row), row["body"])].append(ni)
    for key, candidates in new.items():
        if len(candidates) == len(old[key]) == 1:
            assign(candidates[0], old[key][0])

    # Edits must align between already matched identities, one-for-one. Require
    # both anchors or a stable parser node; split/merge regions get new IDs.
    anchors = {row["id"]: oi for oi, row in enumerate(previous)}
    matcher = SequenceMatcher(a=[r["id"] for r in previous],
        b=[value or ("new", i) for i, value in enumerate(result)], autojunk=False)
    for tag, a, b, c, d in matcher.get_opcodes():
        if tag != "replace" or b - a != 1 or d - c != 1 or a in used:
            continue
        before, after = previous[a], incoming[c]
        left = c > 0 and result[c - 1] in anchors and anchors[result[c - 1]] == a - 1
        right = d < len(result) and result[d] in anchors and anchors[result[d]] == b
        old_node = before.get("payload", {}).get("node_id")
        new_node = after.get("payload", {}).get("node_id")
        structural = old_node and old_node == new_node and before.get("heading") == after.get("heading")
        heading_edit = kind(before) == "heading" and (left or right)
        if kind(before) == kind(after) and ((left and right) or structural or heading_edit):
            assign(c, a)
    return [value or str(uuid4()) for value in result]
