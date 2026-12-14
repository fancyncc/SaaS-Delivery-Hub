"""Build the pinned CC BY 4.0 OpenProject development corpus, without model calls."""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.evaluation_artifacts import canonical, digest
from backend.evaluation_evidence import normalized, table_position
from scripts.openproject_questions import NO_ANSWERS, QUESTIONS

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "backend/resources/config/openproject_sources.json"
DEFAULT_OUTPUT = ROOT / "backend/evaluations/retrieval/openproject"


def section_bounds(text, title):
    headings = list(re.finditer(r"(?m)^(#{1,6}) (.+)$", text))
    selected = [i for i, h in enumerate(headings) if h[2].strip().startswith(title)]
    if len(selected) != 1:
        raise ValueError("Ambiguous or missing section: " + title)
    index = selected[0]
    first = headings[index]
    end = next((h.start() for h in headings[index + 1:] if len(h[1]) <= len(first[1])), len(text))
    return first.start(), end


def evidence_atom(text, section, selector):
    low, high = section_bounds(text, section)
    match, fragments = selector if isinstance(selector, tuple) else (selector, [selector])
    found = [m.start() + low for m in re.finditer(re.escape(match), text[low:high])]
    if len(found) != 1:
        raise ValueError(f"Selector must occur once in {section}: {match!r} ({len(found)})")
    start = found[0]
    first_line = text.count("\n", 0, start) + 1
    span = {"lines": [first_line, first_line + match.count("\n")], "quote": match,
            "fragments": fragments}
    line = text.splitlines()[first_line - 1]
    if line.lstrip().startswith("|"):
        position, rendered = table_position(text, first_line)
        span.update(position)
        # Store the full row so row/column associations remain independently reviewable.
        span["quote"] = line
        span["fragments"] = fragments if isinstance(selector, tuple) else [match]
        if not all(normalized(part) in normalized(rendered + "\n" + line) for part in fragments):
            raise ValueError("Table fragments do not match labelled source row: " + match)
    elif not all(normalized(part) in normalized(match) for part in fragments):
        raise ValueError("Fragments differ from the source quote")
    return {"id": digest(canonical(span))[:24], "alternatives": [span]}


def build_cases(raw_sources, registry):
    sources = {s["upstream_path"]: s for s in registry}
    cases = []
    for number, (chapter, section, domain, kind, zh, en, selectors) in enumerate(QUESTIONS, 1):
        path = chapter + "/README.md"
        source = sources[path]
        text = raw_sources[path].decode("utf-8")
        atoms = [evidence_atom(text, section, selector) for selector in selectors]
        for language, question in (("zh", zh), ("en", en)):
            group = f"op-{number:03}"
            cases.append({"id": group + "-" + language, "question": question, "question_group": group,
                "source_family": "opf-pm2-guide-3.1", "document_group": "opf-pm2-guide-3.1",
                "document": source["document"], "source_sha256": source["sha256"],
                "format": "md", "language": language, "domain": domain, "kind": kind,
                "split": "development", "section": section, "evidence_atoms": atoms,
                "necessary_facts": [a["alternatives"][0]["quote"] for a in atoms],
                "protected_conditions": [], "source_keys": [],
                "reference_answer": "\n".join("; ".join(a["alternatives"][0]["fragments"]) for a in atoms),
                "reference_answer_language": "en", "review_status": "agent_draft"})
    source = sources["README.md"]
    for number, (zh, en) in enumerate(NO_ANSWERS, 1):
        group = f"op-na-{number:03}"
        for language, question in (("zh", zh), ("en", en)):
            cases.append({"id": group + "-" + language, "question": question, "question_group": group,
                "source_family": "opf-pm2-guide-3.1", "document_group": "opf-pm2-guide-3.1",
                "document": source["document"], "source_sha256": source["sha256"],
                "format": "md", "language": language, "domain": "customer_specific_unknown",
                "kind": "no_answer", "split": "development", "evidence_atoms": [],
                "necessary_facts": [], "protected_conditions": [], "source_keys": [],
                "noanswer_scope": "entire_frozen_corpus",
                "reference_answer": "The guide does not disclose customer Alpha's project-specific facts.",
                "reference_answer_language": "en", "review_status": "agent_draft"})
    return cases


def prepare(output, source_dir=None):
    if output.exists():
        raise FileExistsError("Use a new output directory; frozen corpora are not overwritten")
    lock = json.loads(LOCK.read_bytes())
    raw_sources, registry = {}, []
    import httpx

    with httpx.Client(timeout=45, follow_redirects=True, trust_env=False) as client:
        for entry in lock["files"]:
            if source_dir:
                raw = (source_dir / entry["path"]).read_bytes()
            else:
                response = client.get(entry["url"])
                response.raise_for_status()
                raw = response.content
            if digest(raw) != entry["sha256"]:
                raise ValueError("Pinned source checksum mismatch: " + entry["path"])
            raw_sources[entry["path"]] = raw
            name = entry["path"].split("/")[0] if "/" in entry["path"] else "guide"
            registry.append({"document": f"sources/{name}.md", "upstream_path": entry["path"],
                "sha256": entry["sha256"], "revision": lock["revision"], "license": lock["license"],
                "source": entry["url"], "source_kind": "public_project_management_guide"})
    cases = build_cases(raw_sources, registry)
    case_bytes = b"".join(canonical(case) + b"\n" for case in cases)
    # Validate all selectors and hashes before creating any output.
    output.mkdir(parents=True)
    (output / "sources").mkdir()
    for source in registry:
        (output / source["document"]).write_bytes(raw_sources[source["upstream_path"]])
    (output / "cases.jsonl").write_bytes(case_bytes)
    metadata = {"schema": 1, "name": "openproject-pm2-development-v1",
        "repository": lock["repository"], "revision": lock["revision"], "license": lock["license"],
        "cases_sha256": digest(case_bytes), "seed_sha256": digest(Path(__file__).with_name("openproject_questions.py").read_bytes()),
        "index_all_sources": True, "independent_review_completed": False,
        "validation_previously_exposed": True, "customer_documents": False,
        "question_count": len(cases), "independent_question_groups": len(cases) // 2,
        "source_family_count": 1, "scope": "development; one English methodology, bilingual queries",
        "sources": registry}
    (output / "sources.json").write_bytes(canonical(metadata) + b"\n")
    review = {"cases_sha256": digest(case_bytes), "approved": False,
        "validation_previously_exposed": True,
        "cases": [{"id": case["id"], "approved": False, "reviewer_kind": None,
                   "reviewer_id": None, "notes": ""} for case in cases]}
    (output / "review.template.json").write_text(json.dumps(review, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (output / "NOTICE.md").write_text(
        "# OpenProject PM² evaluation sources\n\n"
        "Source: European Commission PM² Project Management Methodology Guide 3.1 (December 2023), "
        "as reproduced/adapted by OpenProject.\n\n"
        f"Upstream: https://github.com/opf/openproject/tree/{lock['revision']}/docs/project-management-guide\n\n"
        "The upstream guide declares CC BY 4.0: https://creativecommons.org/licenses/by/4.0/. "
        "See sources/guide.md for the original reuse notice. Raw Markdown bytes are unchanged; "
        "files are renamed locally. Images are not included and image-only facts are out of scope. "
        "No endorsement by the European Union or OpenProject is implied.\n\n"
        "Bilingual questions and evidence annotations are agent-authored additions awaiting independent review. "
        "Translation pairs are one question group. This exposed development set does not authorize release.\n",
        encoding="utf-8")
    return metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--source-dir", type=Path, help="Offline cache in the original upstream layout")
    args = parser.parse_args()
    metadata = prepare(args.output, args.source_dir)
    print(json.dumps({k: metadata[k] for k in ("question_count", "independent_question_groups", "revision")}))


if __name__ == "__main__":
    main()
