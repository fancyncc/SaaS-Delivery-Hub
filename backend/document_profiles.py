"""Versioned deterministic parser profiles, independent of model identity."""

from pathlib import Path

VERSIONS = {"md": 2, "txt": 1, "csv": 3, "json": 2, "pdf": 2, "docx": 2,
            "pptx": 1, "xlsx": 2, "html": 1, "py": 1, "ts": 1, "log": 1, "jsonl": 1}
ALIASES = {"htm": "html"}
SUPPORTED = {"." + name for name in (*VERSIONS, *ALIASES)}


def profile(filename):
    suffix = Path(filename).suffix.lower().lstrip(".") or "md"
    suffix = ALIASES.get(suffix, suffix)
    return f"{suffix}:{VERSIONS.get(suffix, 0)}:node-2"


def profile_expression(filename):
    from sqlalchemy import case

    return case(*[(filename.ilike("%." + ext), profile("document." + ext))
                  for ext in (*VERSIONS, *ALIASES)], else_=profile("document.md"))


def finish_parse(result, filename):
    """Normalize locations without rewriting source evidence or inventing pages."""
    result.parser_name = ALIASES.get(result.format, result.format)
    result.parser_version = profile(filename)
    for node in result.nodes:
        node.section_path = node.heading.split(" / ") if node.heading else []
        if not node.source_spans:
            node.source_spans = [{**node.location, "basis": node.location.get("text_basis", "source"), "line_base": 1}]
    identifiers = {n.id for n in result.nodes}
    result.quality = {**result.quality, 'parser_profile': result.parser_version, 'status': result.parse_status,
        'nodes': len(result.nodes), 'warning_count': len(result.warnings), 'ocr_pages': result.ocr_pages,
        'missing_relation_targets': sum(r.get('target') not in identifiers for n in result.nodes for r in n.relations),
        'failure_buckets': (['syntax_or_event_fallback'] if result.parse_status == 'fallback' else [])
            + (['partial_structure'] if result.parse_status == 'partial' else [])
            + (['ocr_review'] if result.ocr_pages else [])
            + (['layout_review'] if any(n.location.get('text_basis') == 'pdfium-layout' for n in result.nodes) else [])}
    return result
