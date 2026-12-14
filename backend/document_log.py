"""Explicit uploaded log events and stacks; no runtime log collection."""

import json
import re
from datetime import datetime

STAMP = re.compile(r"^\[?(\d{4}[-/]\d\d[-/]\d\d[T ]\d\d:\d\d:\d\d(?:[.,]\d+)?(?:Z|[+-]\d\d:?\d\d)?)")
LEVEL = re.compile(r"\b(TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|CRITICAL)\b", re.I)
TRACE = re.compile(r"\b(trace_?id|trace|request_?id|request)\s*[=:]\s*[\"']?([\w.-]{1,128})", re.I)
SERVICE = re.compile(r"\b(?:service|service_name)\s*[=:]\s*[\"']?([\w.-]{1,128})", re.I)


def parse_log(text, add, result, *, jsonl=False):
    pending, first, offset, metadata = [], 0, 0, {}
    event_number = 0
    continuation = None

    def flush(end):
        nonlocal event_number
        if not pending:
            return
        event_number += 1
        value = "".join(pending)
        event_id = f"event:{event_number}"
        location = {"chars": [first, end], "lines": [text.count("\n", 0, first) + 1,
                    text.count("\n", 0, max(first, end - 1)) + 1], "event_id": event_id,
                    "has_stack": bool(re.search(r"Traceback|^\s+at\s|^\s+File\s|Caused by:", value, re.M)),
                    **metadata}
        add("log_event", value, location, record=event_id,
            index_context="\n".join(str(metadata.get(key, "")) for key in ("service", "trace_id", "request_id", "level")))
        if continuation:
            result.nodes[-1].location['continued_from'] = continuation
            result.nodes[-1].relations.append({'kind': 'log_continuation', 'target': continuation})
        pending.clear()

    malformed = False
    for line in text.splitlines(keepends=True):
        stamp, level = STAMP.match(line), LEVEL.search(line[:200])
        parsed = None
        if line.lstrip().startswith("{"):
            try:
                parsed = json.loads(line)
                if not isinstance(parsed, dict):
                    parsed = None
            except ValueError:
                malformed = malformed or jsonl
        new_event = bool(stamp or parsed is not None or (level and re.match(r'^\[?' + level[1] + r'\b', line, re.I)))
        unknown = not any(metadata.get(k) for k in ('timestamp', 'level', 'trace_id', 'request_id'))
        cap = 20 if unknown else 2000
        if pending and (new_event or len(pending) >= cap):
            truncated = len(pending) >= cap and not new_event and not unknown
            if truncated:
                result.warnings.append("日志事件超过 2000 行，已按原文续片保存，堆栈完整性未知")
                result.parse_status = "partial"
            flush(offset)
            continuation = result.nodes[-1].id if truncated else None
        if not pending:
            first = offset
            metadata = metadata.copy() if continuation else {}
            if stamp:
                metadata["timestamp"] = stamp[1]
            if level:
                metadata["level"] = level[1].upper()
            service = SERVICE.search(line)
            if service:
                metadata['service'] = service[1]
            for match in TRACE.finditer(line):
                key = "request_id" if match[1].lower().startswith("request") else "trace_id"
                metadata[key] = match[2]
            if parsed is not None:
                for key, aliases in {"timestamp": ("timestamp", "time", "@timestamp"),
                                     "level": ("level", "severity"), "service": ("service", "service_name"),
                                     "trace_id": ("trace_id", "traceId"), "request_id": ("request_id", "requestId")}.items():
                    value = next((parsed[a] for a in aliases if a in parsed), None)
                    if isinstance(value, (str, int)):
                        metadata[key] = str(value)[:200]
        pending.append(line)
        offset += len(line)
    flush(len(text))
    by_id = {n.id: n for n in result.nodes}
    for node in result.nodes:
        previous = node.location.get('continued_from')
        if previous in by_id:
            by_id[previous].relations.append({'kind': 'log_continuation', 'target': node.id})
    if not any(n.location.get("timestamp") or n.location.get("level") for n in result.nodes) or malformed:
        result.parse_status = "fallback"
        result.warnings.append("部分日志缺少可识别事件格式，按原始行范围保存；未推断时间或链路")


def trace_scope(node):
    """An explicit service, ID and timestamp are required to join events."""
    location = node.location
    identifier = location.get('trace_id') or location.get('request_id')
    if not identifier or not location.get('service') or not location.get('timestamp'):
        return None
    try:
        value = location['timestamp'].replace('/', '-').replace(',', '.').replace('Z', '+00:00')
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return (location['service'], 'trace' if location.get('trace_id') else 'request', identifier,
            stamp.isoformat()[:10], str(stamp.tzinfo)), stamp
