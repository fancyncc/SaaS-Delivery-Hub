"""Bounded original-text parents and object/paragraph groups, without generation."""

import json
import re
from collections import defaultdict
from dataclasses import asdict

from backend.chunk_identity import ATOM_TOKENS, PARENT_TOKENS, stable_keys, text_hash
from backend.config import get_settings
from backend.document_parser import Node

FIELD = re.compile(r"^[\w\u4e00-\u9fff ]{1,40}\s*[:：]", re.M)


def stabilize_nodes(nodes, previous):
    original = [value for value in previous if not value.get("derived") and value["kind"] not in
                {"context", "table_record", "json_record", "paragraph_group"}]
    original.sort(key=lambda n: n.get("source_ordinal", int(n["id"]) if n["id"].isdigit() else len(previous)))
    def key(n):
        return n["kind"], n.get("heading", ""), n.get("context", ""), n["text"]
    keys = stable_keys([asdict(n) for n in nodes], original, key=key, identifier=lambda n: n["id"])
    from backend.chunk_matching import match_chunks

    # Keep existing edit alignment, then recover moved nodes/renamed sections
    # using unchanged text anchors. Parser ordinals are never persistent IDs.
    keys = match_chunks([
        {"body": n.context + "\n" + n.text, "heading": n.heading,
         "payload": {"kind": n.kind, "node_id": value}}
        for n, value in zip(nodes, keys, strict=True)], [
        {"id": n["id"], "body": n.get("context", "") + "\n" + n["text"], "heading": n.get("heading", ""),
         "payload": {"kind": n["kind"], "node_id": n["id"]}} for n in original])
    remap = {node.id: value for node, value in zip(nodes, keys, strict=True)}
    for node in nodes:
        node.id, node.parent = remap[node.id], remap.get(node.parent, node.parent)
        node.relations = [{**r, "target": remap.get(r.get("target"), r.get("target"))} for r in node.relations]
        if node.kind == "json_value":
            node.record = node.parent


async def pack_json(nodes, count):
    """Pack a bounded object, retaining leaf paths and source node IDs.

    Arrays stay record-oriented. Large objects fall back to their bounded child
    objects and then to leaf values. Governed leaf values are the only inputs.
    """
    children = defaultdict(list)
    for node in nodes:
        children[node.parent].append(node)
    packed, skipped = {}, set()

    def leaves(node):
        if node.kind == "json_value":
            return [node]
        return [leaf for child in children[node.id] for leaf in leaves(child)]

    def value(node):
        if node.kind == "json_value":
            try:
                return json.loads(node.text)
            except ValueError:
                return node.text
        if node.kind == "array":
            return [value(child) for child in children[node.id]]
        return {json.loads(child.location["path"][len(node.location["path"]) + 1:-1]): value(child)
                for child in children[node.id]}

    def has_array(node):
        return any(child.kind == "array" or has_array(child) for child in children[node.id])

    for node in nodes:
        if node.kind != "object":
            continue
        members = leaves(node)
        if not members or any(member.id in skipped for member in members):
            continue
        # A wrapper such as {"SKU-204": {...}} supplies the object's path,
        # not another record. Index its child so explicit IDs remain scoped
        # and unrelated documents do not all acquire the root "$" fact path.
        if not any(child.kind == "json_value" for child in children[node.id]):
            continue
        # Do not swallow collections of independent records into one object.
        identifiers = [member for member in members if re.search(
            r'\["(?:id|identifier|编号|标识)"\]$', member.location["path"], re.I)]
        if has_array(node) or len(identifiers) > 1:
            continue
        object_value = value(node)
        text = json.dumps(object_value, ensure_ascii=False, separators=(",", ":"))
        if (await count([node.location["path"] + "\n" + text]))[0] > ATOM_TOKENS:
            # Wide flat records are bounded field groups. Nested objects retain
            # their own paths and are handled by later iterations.
            if any(child.kind != 'json_value' for child in children[node.id]):
                continue
            groups, pending = [], []
            for member in members:
                candidate = [*pending, member]
                rendered = '\n'.join(n.location['path'] + '\n' + n.text for n in candidate)
                if pending and (await count([rendered]))[0] > 300:
                    groups.append(pending)
                    pending = []
                pending.append(member)
            if pending:
                groups.append(pending)
            identity = identifiers[0] if len(identifiers) == 1 else None
            identity_group = next((g for g in groups if identity in g), None) if identity else None
            identity_target = 'fields-' + identity_group[0].id if identity_group else None
            for group in groups:
                identifier = 'fields-' + group[0].id
                packed[group[0].id] = Node(identifier, 'json_record',
                    '\n'.join(n.location['path'] + '\n' + n.text for n in group),
                    {**node.location, 'source_nodes': [n.id for n in group],
                     'field_paths': [n.location['path'] for n in group], 'field_group': True},
                    parent=node.id, heading=node.heading, record=identifier,
                    source_spans=[s for n in group for s in n.source_spans],
                    relations=([{'kind': 'object_identity', 'target': identity_target}]
                               if identity_target and identifier != identity_target else []))
            skipped.update(n.id for n in members)
            continue
        packed[members[0].id] = Node(
            "json-" + node.id, "json_record", text,
            {**node.location, "source_nodes": [n.id for n in members],
             "field_paths": [n.location["path"] for n in members]},
            parent=node.id, heading=node.heading, record=node.id, context=node.location["path"],
            section_path=node.section_path, source_spans=[span for n in members for span in n.source_spans],
            relations=[r for n in members for r in n.relations],
        )
        skipped.update(n.id for n in members)
    return packed, skipped


async def pack_paragraphs(nodes, count):
    """Coalesce short adjacent prose without crossing a page or structural parent."""
    output, pending = [], []

    def flush():
        if len(pending) == 1:
            output.append(pending[0])
        elif pending:
            first = pending[0]
            output.append(Node("prose-" + text_hash("\n".join(n.id for n in pending))[:24],
                "paragraph_group", "\n\n".join(n.text for n in pending),
                {**first.location, "source_nodes": [n.id for n in pending],
                 "segments": [n.location.copy() for n in pending]},
                parent=first.parent, heading=first.heading, section_path=first.section_path,
                source_spans=[span for n in pending for span in n.source_spans],
                relations=[r for n in pending for r in n.relations]))
        pending.clear()

    for node in nodes:
        eligible = (node.kind == "paragraph" and bool(node.location.get("context_id"))
                    and not FIELD.search(node.text) and (await count([node.text]))[0] <= 120)
        if not eligible:
            flush()
            output.append(node)
            continue
        if pending:
            first = pending[0]
            if (first.location.get("context_id") != node.location.get("context_id")
                    or first.location.get("page") != node.location.get("page")
                    or len("\n\n".join(n.text for n in [*pending, node])) > get_settings().chunk_size):
                flush()
        pending.append(node)
    flush()
    return output


async def parent_contexts(nodes, count):
    """Only consecutive prose in one structural scope can share a parent.

    Lists, tables, explicitly labelled objects and unknown HTML are barriers.
    A PDF section may span pages; child positions always remain page-specific.
    """
    output, parents, pending = [], [], []

    async def flush():
        if not pending:
            return
        text = "\n\n".join(n.text for n in pending)
        key = "context-" + text_hash("\n".join(n.id for n in pending))[:24]
        if len(pending) > 1:
            parents.append(Node(key, "context", text,
                                {"source_nodes": [n.id for n in pending],
                                 "positions": [n.location.copy() for n in pending]},
                                parent=pending[0].parent, heading=pending[0].heading))
            for node in pending:
                node.location = {**node.location, "context_id": key}
        output.extend(pending)
        pending.clear()

    for node in nodes:
        entity = node.location.get("entity_id")
        eligible = node.kind == "paragraph" and not FIELD.search(node.text)
        scope = (node.kind, node.parent, node.heading, node.location.get("slide"), node.location.get("sheet"), entity)
        if not eligible:
            await flush()
            output.append(node)
            continue
        if pending:
            first = pending[0]
            old_scope = (first.kind, first.parent, first.heading, first.location.get("slide"), first.location.get("sheet"),
                         first.location.get("entity_id"))
            joined = "\n\n".join(n.text for n in [*pending, node])
            if scope != old_scope or (await count([joined]))[0] > PARENT_TOKENS:
                await flush()
        pending.append(node)
    await flush()
    # Entity rows and trace events may be interleaved. Explicit identities join
    # them only inside bounded parents; each child remains independently cited.
    from backend.document_log import trace_scope

    groups = {}
    for node in output:
        trace = trace_scope(node) if node.kind == 'log_event' else None
        entity = node.location.get('entity_id')
        if trace:
            key, stamp = ('log', *trace[0]), trace[1]
        elif entity and node.kind in {'table_record', 'table_cell'}:
            key, stamp = ('entity', node.parent, node.heading, node.location.get('sheet'), entity), None
        else:
            continue
        group, first_stamp = groups.get(key, ([], stamp))
        expired = stamp is not None and first_stamp is not None and not 0 <= (stamp - first_stamp).total_seconds() <= 300
        if group and (expired or len(group) >= 100 or (await count(['\n\n'.join(n.text for n in [*group, node])]))[0] > PARENT_TOKENS):
            await save_explicit_parent(group, parents)
            group, first_stamp = [], stamp
        group.append(node)
        groups[key] = group, first_stamp
    for group, _ in groups.values():
        await save_explicit_parent(group, parents)
    return output, parents


async def save_explicit_parent(group, parents):
    if len(group) < 2:
        return
    key = 'context-' + text_hash('\n'.join(n.id for n in group))[:24]
    parents.append(Node(key, 'context', '\n\n'.join(n.text for n in group),
        {'source_nodes': [n.id for n in group], 'positions': [n.location.copy() for n in group]},
        source_spans=[s for n in group for s in n.source_spans]))
    for node in group:
        node.location = {**node.location, 'context_id': key}
