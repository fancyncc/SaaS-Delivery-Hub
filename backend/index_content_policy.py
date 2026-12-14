"""Non-generative index projection. Originals remain in their business store."""
from __future__ import annotations

import csv
import io
import re
from collections import Counter
from dataclasses import dataclass

from backend.retrieval_source_policy import fingerprint

REDACTED = "[REDACTED]"
CREDENTIAL_KEYS = r"(?:api[_-]?(?:key|token)|access[_-]?token|refresh[_-]?token|client[_-]?secret|password|passwd|aws_secret_access_key|aws_session_token|secret_access_key)"
CREDENTIAL_FIELD = re.compile(r"(?i)^" + CREDENTIAL_KEYS + r"$")
CREDENTIAL_PREFIX = r"(?:['\"]?\b" + CREDENTIAL_KEYS + r"\b['\"]?)\s*[:=]\s*"
PRIVATE_KEY = re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----")
PATTERNS = (
    ("authorization", re.compile(r"(?i)(\bauthorization\s*[:=]\s*['\"]?(?:bearer|basic)\s+)([^\s'\"`<>]+)")),
    ("credential", re.compile(r'(?i)(' + CREDENTIAL_PREFIX + r'")((?:\\.|[^"\\])*)(?=")')),
    ("credential", re.compile(r"(?i)(" + CREDENTIAL_PREFIX + r"')((?:\\.|[^'\\])*)(?=')")),
    ("credential", re.compile(r"(?i)(" + CREDENTIAL_PREFIX + r"['\"]?)([^\s'\"`,;<>]+)")),
    ("provider_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("cloud_key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
)
PLACEHOLDERS = {"string", "null", "none", "example", "redacted", "true", "false", "[redacted]"}


@dataclass(frozen=True)
class PreparedText:
    text: str
    state: str
    reason: str
    redactions: dict[str, int]

    @property
    def allowed(self):
        return self.state == "allowed"

    @property
    def digest(self):
        return fingerprint(self.text)


def prepare_text(text: str) -> PreparedText:
    if PRIVATE_KEY.search(text):
        return PreparedText("", "blocked", "PRIVATE_KEY_FOUND", {})
    # Personnel datasets need an explicit business process, not blind indexing.
    if (re.search(r"姓名|身份证号|证件号码|\b(?:employee_name|full_name|name|ssn)\b", text, re.I)
            and re.search(r"工资|薪资|银行卡|身份证号|\b(?:salary|bank_account|ssn)\b", text, re.I)
            and re.search(r"\d{4,}", text)):
        return PreparedText("", "review_required", "SENSITIVE_PERSONNEL_RECORDS", {})
    counts: Counter[str] = Counter()
    text, table_count, ambiguous = redact_credential_columns(text)
    if ambiguous:
        return PreparedText("", "review_required", "UNPARSED_CREDENTIAL_TABLE", {})
    if table_count:
        counts["credential_column"] = table_count
    for name, pattern in PATTERNS:
        def replace(match, name=name):
            value = match[2] if match.lastindex else match[0]
            if not value or value.casefold() in PLACEHOLDERS:
                return match[0]
            counts[name] += 1
            return match[1] + REDACTED if match.lastindex else REDACTED
        text = pattern.sub(replace, text)
    return PreparedText(text, "allowed", "", dict(counts))


def redact_credential_columns(text):
    lines, count = text.splitlines(keepends=True), 0
    for index, line in enumerate(lines):
        delimiter = next((d for d in ("\t", ",", "|") if d in line), None)
        if not delimiter:
            continue
        try:
            header = next(csv.reader([line], delimiter=delimiter))
        except csv.Error:
            continue
        columns = [i for i, key in enumerate(header) if CREDENTIAL_FIELD.fullmatch(key.strip())]
        if not columns:
            continue
        for row_index in range(index + 1, len(lines)):
            row_line = lines[row_index]
            if not row_line.strip():
                break
            try:
                row = next(csv.reader([row_line], delimiter=delimiter))
            except csv.Error:
                return text, count, True
            if len(row) != len(header):
                return text, count, True
            if all(re.fullmatch(r"[\s:|-]*", value) for value in row):
                continue
            changed = False
            for column in columns:
                value = row[column].strip()
                if value and value.casefold() not in PLACEHOLDERS:
                    row[column], count, changed = REDACTED, count + 1, True
            if changed:
                stream = io.StringIO()
                csv.writer(stream, delimiter=delimiter, lineterminator="\n" if row_line.endswith("\n") else "").writerow(row)
                lines[row_index] = stream.getvalue()
    return "".join(lines), count, False


def prepare_query(text: str) -> str:
    from fastapi import HTTPException
    result = prepare_text(text)
    if not result.allowed:
        raise HTTPException(422, {"code": "QUERY_CONTENT_BLOCKED", "reason": result.reason})
    return result.text


def prepare_value(value):
    """Govern nested parser metadata as well as body text, before tokenization."""
    if isinstance(value, str):
        return prepare_text(value).text
    if isinstance(value, list):
        return [prepare_value(item) for item in value]
    if isinstance(value, dict):
        return {prepare_text(str(key)).text: prepare_value(item) for key, item in value.items()}
    return value


def projection(title, body):
    decision = prepare_text(title + "\n" + body)
    return decision, prepare_text(title).text if decision.allowed else "", prepare_text(body).text if decision.allowed else ""


def prepare_nodes(nodes):
    """Parser fields carry credential labels separately from their cell values."""
    credential_records = {n.get('record') for n in nodes if n.get('kind') == 'table_cell'
                          and n.get('location', {}).get('column') == 1
                          and CREDENTIAL_FIELD.fullmatch(n.get('text', '').strip())}
    credential_records.discard(None)
    output, count = [], 0
    for node in nodes:
        safe = prepare_value(node)
        labels = [node.get("context", "").strip()]
        path = str(node.get("location", {}).get("path", "")) or node.get("context", "")
        parts = re.findall(r'\["([^"\n]+)"\]', path)
        if parts:
            labels.append(parts[-1])
        vertical_credential = (node.get('record') in credential_records and node.get('location', {}).get('column', 1) > 1)
        if (vertical_credential or any(CREDENTIAL_FIELD.fullmatch(label) for label in labels)) and node.get("text", "").strip().casefold() not in PLACEHOLDERS:
            safe["text"] = REDACTED
            count += 1
        if any(CREDENTIAL_FIELD.fullmatch(k) for k in node.get('location', {}).get('entity_keys', [])):
            for location in [safe.get('location', {}), *safe.get('source_spans', [])]:
                location.pop('entity_id', None)
                location.pop('entity_keys', None)
        output.append(safe)
    return output, count
