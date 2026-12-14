"""Derive exact entity associations from parsed object identities, never loose mentions."""
import json
import re

from backend.retrieval_policy import object_identifiers


def explicit_type(text):
    try:
        value = json.loads(text[text.index("{"):])
    except (ValueError, TypeError):
        value = {}
    if isinstance(value, dict):
        for key in ("entity_type", "type", "实体类型", "对象类型"):
            if isinstance(value.get(key), str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", value[key]):
                return value[key]
    match = re.search(r"(?im)^\s*(?:entity_type|type|实体类型|对象类型)\s*[:：]\s*([A-Za-z][A-Za-z0-9_-]*)\s*$", text)
    return match[1] if match else ""


def annotate_entities(structures, source_id):
    by_id = {source_id + ":" + node["id"]: node for node in structures}
    # A separate exception/condition elsewhere in the policy prevents treating a
    # bare universal declaration as unconditional; uncertainty stays explicit.
    conditional = any(re.search(r"除非|除外|但|不适用|仅限|如果|附加条件|\b(?:unless|except|only if)\b", node.get("text", ""), re.I)
        for node in structures)
    for node in structures:
        anchors = [by_id[ref] for ref in node.get("identity_nodes", []) if ref in by_id]
        context = "\n".join(a.get("text", "") for a in anchors)
        ids = object_identifiers({**node, "identity_context": context})
        types = {explicit_type(t) for t in (node.get("text", ""), context)} - {""}
        declarations = []
        for match in re.finditer(r"(?:^|\n)\s*(?:适用范围\s*[:：]\s*)?适用于所有\s*([A-Za-z][A-Za-z0-9_-]*)(?:类型|类)?", node.get("text", "")):
            declarations.append({"entity_type": match[1], "unconditional": not conditional,
                "basis_node": source_id + ":" + node["id"]})
        node.update(entity_metadata_schema=1, entity_keys={key.casefold(): True for key in ids},
            entity_ids=list(ids), entity_type=next(iter(types)) if len(types) == 1 else "",
            applicability_declarations=declarations)
    declarations = [d for node in structures for d in node["applicability_declarations"]]
    if declarations and len({d["entity_type"].casefold() for d in declarations}) == 1 and not any(n["entity_ids"] for n in structures):
        for node in structures:
            node["applicability_declarations"] = declarations
    return structures
