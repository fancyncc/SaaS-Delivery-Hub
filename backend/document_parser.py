"""Format-aware, non-generative parsing. Original slices and locations are retained."""

import csv
import json
import math
import re
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from xml.etree import ElementTree as ET

from fastapi import HTTPException

from backend.document_formats import parse_pdf, parse_pptx, parse_xlsx, validate_binary
from backend.document_profiles import SUPPORTED, finish_parse

MAX_BYTES = 2 * 1024 * 1024
PDF_MAX_BYTES = 10 * 1024 * 1024
OFFICE_MAX_BYTES = 5 * 1024 * 1024
MAX_TEXT = 150000


def max_bytes(suffix: str) -> int:
    return PDF_MAX_BYTES if suffix == ".pdf" else OFFICE_MAX_BYTES if suffix in {".pptx", ".xlsx"} else MAX_BYTES


@dataclass
class Node:
    id: str
    kind: str
    text: str
    location: dict
    parent: str | None = None
    heading: str = ""
    record: str | None = None
    context: str = ""
    section_path: list[str] = field(default_factory=list)
    source_spans: list[dict] = field(default_factory=list)
    relations: list[dict] = field(default_factory=list)
    index_context: str = ""


@dataclass
class Parsed:
    format: str
    nodes: list[Node] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    ocr_pages: int = 0
    parser_name: str = ""
    parser_version: str = ""
    parse_status: str = "structured"
    quality: dict = field(default_factory=dict)

    def dump(self):
        return asdict(self)


def validate_filename(filename):
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED:
        raise HTTPException(415, "支持 PDF、PPTX、XLSX、DOCX、Markdown、TXT、CSV、JSON、HTML、Python、TypeScript、LOG、JSONL；旧版 Office 请转换格式")
    return suffix


def parse(filename: str, raw: bytes, *, csv_header: bool | None = None, csv_entity_key: str | None = None,
          csv_entity_keys: list[str] | None = None, xlsx_header_row: int | None = None) -> Parsed:
    from backend.document_options import validate_options

    options = validate_options(dict(csv_header=csv_header, csv_entity_key=csv_entity_key,
        csv_entity_keys=csv_entity_keys, xlsx_header_row=xlsx_header_row))
    entity_keys = options['csv_entity_keys']
    suffix = validate_filename(filename)
    if len(raw) > max_bytes(suffix):
        raise HTTPException(413, f"文件不能超过 {max_bytes(suffix) // (1024 * 1024)} MiB")
    validate_binary(suffix, raw)
    result = Parsed(suffix[1:])
    text_size = 0

    def add(kind, text, location, **kw):
        nonlocal text_size
        n = Node(str(len(result.nodes)), kind, text, location, **kw)
        result.nodes.append(n)
        text_size += len(n.text) + len(n.context)
        if len(result.nodes) > 10000 or text_size > MAX_TEXT:
            raise HTTPException(413, "提取内容超过 15 万字符或结构节点过多")
        return n.id

    try:
        if suffix == ".pdf":
            parse_pdf(raw, add, result)
        elif suffix == ".pptx":
            parse_pptx(raw, add, result)
        elif suffix == ".xlsx":
            parse_xlsx(raw, add, result, header_row=xlsx_header_row)
        elif suffix == ".docx":
            from backend.document_docx import parse_docx

            parse_docx(raw, add, result)
        else:
            try:
                if suffix == ".csv":
                    from backend.document_tables import decode_csv
                    text, encoding = decode_csv(raw)
                else:
                    text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise HTTPException(422, "文本编码无效，请使用 UTF-8") from None
            if len(text) > MAX_TEXT:
                raise HTTPException(413, "文本超过 15 万字符")
            if suffix in {".html", ".htm"}:
                from backend.document_html import parse_html

                parse_html(text, add, result)
            elif suffix in {".py", ".ts"}:
                from backend.document_code import parse_code

                parse_code(text, "python" if suffix == ".py" else "typescript", filename, add, result)
            elif suffix in {".log", ".jsonl"}:
                from backend.document_log import parse_log

                parse_log(text, add, result, jsonl=suffix == ".jsonl")
            elif suffix == ".csv":
                from backend.document_tables import parse_csv
                parse_csv(text, add, result, header=csv_header, entity_keys=entity_keys, encoding=encoding)
            elif suffix == ".json":

                def pairs(items):
                    d = {}
                    for k, v in items:
                        if k in d:
                            raise ValueError("duplicate JSON key")
                        d[k] = v
                    return d

                data = json.loads(
                    text,
                    object_pairs_hook=pairs,
                    parse_constant=lambda value: (_ for _ in ()).throw(
                        ValueError("non-finite JSON")
                    ),
                )

                def walk(value, path="$", parent=None, depth=0):
                    if depth > 64:
                        raise ValueError("JSON too deep")
                    if isinstance(value, float) and not math.isfinite(value):
                        raise ValueError("JSON numeric overflow")
                    if isinstance(value, (dict, list)):
                        identifier = add(
                            "object" if isinstance(value, dict) else "array",
                            "",
                            {"path": path},
                            parent=parent,
                            record=path,
                        )
                        for k, v in value.items() if isinstance(value, dict) else enumerate(value):
                            child = path + "[" + json.dumps(k, ensure_ascii=False) + "]"
                            walk(v, child, identifier, depth + 1)
                    else:
                        add(
                            "json_value",
                            json.dumps(value, ensure_ascii=False),
                            {"path": path},
                            parent=parent,
                            record=parent,
                            context=path,
                        )

                walk(data)
            elif suffix == ".md":
                from markdown_it import MarkdownIt

                tokens = MarkdownIt("commonmark").enable("table").parse(text)
                lines = text.splitlines(keepends=True)
                headings: list[tuple[int, str, str]] = []
                occupied: set[int] = set()
                list_scopes = []
                for i, t in enumerate(tokens):
                    if t.type in {"bullet_list_open", "ordered_list_open"}:
                        list_scopes.append(f"md:{t.map}")
                    elif t.type in {"bullet_list_close", "ordered_list_close"}:
                        list_scopes.pop()
                    if t.type == "heading_open" and t.map:
                        title = tokens[i + 1].content
                        depth = int(t.tag[1:])
                        headings = [h for h in headings if h[0] < depth]
                        identifier = add(
                            "heading",
                            title,
                            {"lines": [t.map[0] + 1, t.map[1]]},
                            parent=headings[-1][1] if headings else None,
                            heading=title,
                        )
                        headings.append((depth, identifier, title))
                        occupied.update(range(*t.map))
                    elif (
                        t.type
                        in {"paragraph_open", "fence", "code_block", "table_open", "html_block"}
                        and t.map
                    ):
                        start, end = t.map
                        if any(n in occupied for n in range(start, end)):
                            continue
                        occupied.update(range(start, end))
                        if t.type == "table_open":
                            headers = []
                            rownum = 0
                            col = 0
                            in_header = False
                            for part in tokens[i + 1 :]:
                                if part.type == "table_close":
                                    break
                                if part.type == "thead_open":
                                    in_header = True
                                if part.type == "thead_close":
                                    in_header = False
                                if part.type == "tr_open":
                                    rownum += 1
                                    col = 0
                                if part.type == "inline":
                                    col += 1
                                    if in_header:
                                        headers.append(part.content)
                                    else:
                                        add(
                                            "table_cell",
                                            part.content,
                                            {
                                                "table_lines": [start + 1, end],
                                                "record": rownum,
                                                "column": col,
                                            },
                                            record=f"table:{start}:row:{rownum}",
                                            context=headers[col - 1]
                                            if col <= len(headers)
                                            else f"列 {col}",
                                            parent=headings[-1][1] if headings else None,
                                            heading=" / ".join(h[2] for h in headings),
                                        )
                            continue
                        content = "".join(lines[start:end]).rstrip("\n")
                        language = t.info.strip().split()[0].lower() if t.type == 'fence' and t.info.strip() else ''
                        if (t.type == 'fence' and language in {'python', 'py', 'typescript', 'ts'}
                                and t.content == ''.join(lines[start + 1:end - 1])):
                            from backend.document_code import parse_code

                            offset = sum(map(len, lines[:start + 1]))
                            def code_add(kind, value, position, offset=offset, start=start, end=end, headings=headings, **kw):
                                position = {**position, 'chars': [v + offset for v in position['chars']],
                                            'lines': [v + start + 1 for v in position['lines']], 'fence_lines': [start + 1, end]}
                                kw['parent'] = kw.get('parent') or (headings[-1][1] if headings else None)
                                kw['heading'] = ' / '.join([*(h[2] for h in headings), kw.get('heading', '')]).rstrip(' /')
                                return add(kind, value, position, **kw)

                            parse_code(t.content, 'python' if language in {'python', 'py'} else 'typescript', filename, code_add, result)
                            continue
                        if t.type == 'html_block':
                            from backend.document_html import parse_html

                            offset = sum(map(len, lines[:start]))
                            def html_add(kind, value, position, offset=offset, start=start, end=end, headings=headings, **kw):
                                position = {**position, 'chars': [v + offset for v in position['chars']],
                                            'lines': [v + start for v in position['lines']], 'html_block_lines': [start + 1, end]}
                                kw['parent'] = kw.get('parent') or (headings[-1][1] if headings else None)
                                kw['heading'] = ' / '.join([*(h[2] for h in headings), kw.get('heading', '')]).rstrip(' /')
                                return add(kind, value, position, **kw)

                            parse_html(content, html_add, result)
                            continue
                        kind = {
                            "fence": "code",
                            "code_block": "code",
                            "table_open": "table",
                            "html_block": "unparsed_html",
                        }.get(t.type, "paragraph")
                        if t.type == "paragraph_open" and t.level > 0:
                            kind = "list_item"
                        if kind == "unparsed_html":
                            result.warnings.append("HTML 块仅保存源码，不执行或解释嵌入内容")
                        location: dict[str, list[int] | str] = {"lines": [start + 1, end]}
                        if kind == "list_item" and list_scopes:
                            location["list_scope"] = list_scopes[-1]
                        add(
                            kind,
                            content,
                            location,
                            parent=headings[-1][1] if headings else None,
                            heading=" / ".join(h[2] for h in headings),
                        )
                if any(c.type == "image" for t in tokens for c in (t.children or [])):
                    result.warnings.append("Markdown 图片仅保留替代文本和链接，不识别图像内容")
            else:
                heading = ""
                parent = None
                for m in re.finditer(r"\S[\s\S]*?(?=\n\s*\n|\Z)", text):
                    if (
                        len(m[0]) < 100
                        and "\n" not in m[0]
                        and re.match(
                            r"^(?:第[一二三四五六七八九十\d]+[章节]|\d+(?:\.\d+)*[、. ]\s*\D)", m[0]
                        )
                    ):
                        heading = m[0]
                        parent = add(
                            "heading", m[0], {"chars": [m.start(), m.end()]}, heading=heading
                        )
                    else:
                        add(
                            "paragraph",
                            m[0],
                            {"chars": [m.start(), m.end()]},
                            heading=heading,
                            parent=parent,
                        )
    except HTTPException:
        raise
    except ImportError:
        raise HTTPException(503, "文档解析依赖未安装") from None
    except (
        ValueError,
        KeyError,
        zipfile.BadZipFile,
        ET.ParseError,
        csv.Error,
        RecursionError,
        RuntimeError,
    ):
        raise HTTPException(422, "文件损坏或格式内容无效") from None
    except Exception:
        if suffix in {".pdf", ".pptx", ".xlsx"}:
            raise HTTPException(422, "文件损坏或格式内容无效") from None
        raise
    if not any(n.text.strip() for n in result.nodes):
        raise HTTPException(422, "文档没有可检索文字")
    result.warnings = list(dict.fromkeys(result.warnings))
    return finish_parse(result, filename)
