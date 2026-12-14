"""Source-only Python/TypeScript syntax parsing; no import or execution."""

import ast
from bisect import bisect_right
from itertools import accumulate


def parse_code(text, language, filename, add, result):
    lines = text.splitlines(keepends=True)
    offsets = [0]
    offsets.extend(accumulate(map(len, lines)))

    def emit(start, end, scope="", signature="", parent=None, signature_id=None, kind="code"):
        value = text[start:end]
        if not value:
            return None
        location = {"chars": [start, end], "lines": [bisect_right(offsets, start), bisect_right(offsets, max(start, end - 1))],
                    "language": language, "path": filename, "symbol": scope, "signature": signature}
        identifier = add(kind, value, location, parent=parent, heading=scope,
                         index_context="\n".join(x for x in (filename, scope, signature) if x))
        if signature_id and identifier != signature_id:
            result.nodes[-1].relations.append({"kind": "signature", "target": signature_id})
        return identifier

    def fallback():
        result.parse_status = "fallback"
        result.warnings.append(f"{language} 语法解析失败，降级为原始行窗口；不保证语法块完整")
        for start in range(0, len(lines), 20):
            emit(offsets[start], offsets[min(len(lines), start + 20)])

    if language == "python":
        try:
            tree = ast.parse(text, filename=filename)
        except (SyntaxError, ValueError, RecursionError):
            fallback()
            return

        def walk(statements, start, end, scope="", parent=None, signature="", signature_id=None):
            cursor = start
            for node in statements:
                first = min([node.lineno, *(d.lineno for d in getattr(node, "decorator_list", []))]) - 1
                left, right = offsets[first], offsets[node.end_lineno]
                if right <= cursor:
                    continue
                left = max(cursor, left)
                emit(cursor, left, scope, signature, parent, signature_id)
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    name = (scope + "." if scope else "") + node.name
                    first_body = min([node.body[0].lineno, *(d.lineno for d in getattr(node.body[0], "decorator_list", []))])
                    body_start = offsets[first_body - 1] if first_body > node.lineno else right
                    header = text[left:body_start].rstrip()
                    anchor = emit(left, body_start, name, header, parent, signature_id, kind="code_signature")
                    if body_start < right:
                        walk(node.body, body_start, right, name, anchor, header, anchor)
                else:
                    emit(left, right, scope, signature, parent, signature_id)
                cursor = right
            emit(cursor, end, scope, signature, parent, signature_id)

        walk(tree.body, 0, len(text))
        return
    try:
        import tree_sitter_typescript
        from tree_sitter import Language, Parser
    except ImportError:
        raise ImportError("TypeScript parser unavailable") from None
    raw = text.encode("utf-8")
    byte_offsets = [0, *accumulate(len(c.encode('utf-8')) for c in text)]
    char_offsets = {offset: i for i, offset in enumerate(byte_offsets)}
    tree = Parser(Language(tree_sitter_typescript.language_typescript())).parse(raw)
    if tree.root_node.has_error:
        fallback()
        return

    def char(byte):
        return char_offsets[byte]

    def walk_ts(nodes, start, end, scope="", parent=None, signature="", signature_id=None):
        cursor = start
        for original in nodes:
            node = original
            if node.type == "export_statement":
                node = next((c for c in node.named_children if c.type in {"class_declaration", "function_declaration", "lexical_declaration"}), node)
            if node.type == "lexical_declaration" and len(node.named_children) == 1:
                decl = node.named_children[0]
                value = decl.child_by_field_name("value")
                if value and value.type == "arrow_function":
                    node = value
                    name_node = decl.child_by_field_name("name")
                else:
                    name_node = node.child_by_field_name("name")
            else:
                name_node = node.child_by_field_name("name")
            left, right = char(original.start_byte), char(original.end_byte)
            emit(cursor, left, scope, signature, parent, signature_id)
            body = node.child_by_field_name("body")
            is_symbol = node.type in {"class_declaration", "abstract_class_declaration", "function_declaration", "method_definition", "arrow_function", "function_expression"}
            if is_symbol and body and body.type in {"statement_block", "class_body"}:
                name = raw[name_node.start_byte:name_node.end_byte].decode() if name_node else "<anonymous>"
                name = (scope + "." if scope else "") + name
                body_start = char(body.start_byte) + 1
                header = text[left:body_start].rstrip()
                anchor = emit(left, body_start, name, header, parent, signature_id, kind="code_signature")
                walk_ts(body.named_children, body_start, char(body.end_byte) - 1, name, anchor, header, anchor)
                emit(char(body.end_byte) - 1, right, name, header, anchor, anchor)
            else:
                emit(left, right, scope, signature, parent, signature_id)
            cursor = right
        emit(cursor, end, scope, signature, parent, signature_id)

    walk_ts(tree.root_node.named_children, 0, len(text))
