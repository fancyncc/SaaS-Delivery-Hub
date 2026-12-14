"""Bounded automatic table detection; uncertain headers never discard the first row."""
import csv
import io
import json
import re
from collections import Counter
from itertools import accumulate, islice

from fastapi import HTTPException

LABELS = set("id uuid uid name value amount age city status date time type code title description email phone address quantity price total count company customer project order user employee department role category score notes 编号 名称 姓名 金额 年龄 城市 状态 日期 时间 类型 编码 标题 描述 邮箱 电话 地址 数量 单价 总额 公司 客户 项目 订单 用户 员工 部门 角色 分类 备注 地区 负责人".split())
IDENTIFIER = re.compile(r"^(?:(?:user|customer|project|order|product|employee|account|record|company|tenant|organization)[_ -]?)?(?:id|uuid|编号)$|^(?:用户|客户|项目|订单|产品|员工|账号|记录|公司|组织)编号$", re.I)
LABEL = re.compile(r"^[A-Za-z_\u4e00-\u9fff]{1,40}$")


def decode_csv(raw):
    if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
        encodings = ["utf-32"]
    elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ["utf-16"]
    elif b"\x00" in raw and len(raw) % 2 == 0:
        encodings = ["utf-16-le"] if raw[1::2].count(0) > raw[::2].count(0) else ["utf-16-be"]
    else:
        encodings = ["utf-8-sig", "gb18030", "cp1252"]
    for encoding in encodings:
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError:
            continue
        if not any(ord(c) < 32 and c not in "\r\n\t" for c in text):
            return text, encoding
    raise HTTPException(422, "CSV 文件编码或内容无法识别，请检查文件是否损坏")


def cell_type(value):
    value = str(value).strip()
    if not value:
        return "empty"
    if re.fullmatch(r"[-+]?\d+(?:[.,]\d+)?%?", value):
        return "number"
    if re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T].*)?", value):
        return "date"
    if re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
        return "email"
    return "text"


def is_header(rows):
    if not rows:
        return False, "empty"
    grid = [[str(v).strip() if v is not None else "" for v in r] for r in rows[:30]]
    # 垂直两列键值表（标签 | 值）：第一列是标签列而非表头。与 identity_contexts
    # 的判定保持一致——列 1 全为唯一标签且恰好一个 id/编号 锚点，则首行是键值对。
    if len(grid) >= 3 and all(len(r) == 2 for r in grid):
        labels = [r[0] for r in grid]
        if (all(LABEL.fullmatch(label) for label in labels)
                and len({label.casefold() for label in labels}) == len(labels)
                and sum(label.casefold() in {"id", "identifier", "编号", "标识"} for label in labels) == 1):
            return False, "vertical_key_value"
    first = [str(v).strip() if v is not None else "" for v in rows[0]]
    if not first or any(not v for v in first) or len(set(first)) != len(first) or any(cell_type(v) != "text" for v in first):
        return False, "data"
    known = sum(v.lower() in LABELS or bool(IDENTIFIER.fullmatch(v)) for v in first)
    following = rows[1:21]
    changes = sum(any(i < len(r) and cell_type(r[i]) not in {"empty", "text"} for r in following) for i in range(len(first)))
    if known >= max(1, (len(first) + 1) // 2) or changes >= max(1, (len(first) + 2) // 3):
        return True, "labels" if known else "column_types"
    return False, "uncertain" if following else "data"


def entity_columns(headers):
    ids = [h for h in headers if IDENTIFIER.fullmatch(h.strip()) and headers.count(h) == 1]
    scopes = [h for h in ids if re.fullmatch(r"(?:tenant|company|organization)[_ -]?(?:id|uuid)|(?:公司|组织)编号", h, re.I)]
    primary = [h for h in ids if h not in scopes]
    if len(primary) != 1:
        return []
    # A company label may disambiguate otherwise identical local IDs.
    partitions = scopes or [h for h in headers if h.lower() in {"company", "tenant", "organization", "公司", "组织"}]
    return [*partitions, primary[0]] if len(partitions) <= 2 else []


def dialect_for(text):
    directive = re.match(r"^sep=([,;\t|])\r?\n", text, re.I)
    if directive:
        return {"delimiter": directive[1]}, 1
    try:
        return {"dialect": csv.Sniffer().sniff(text[:65536], delimiters=",;\t|")}, 0
    except csv.Error:
        scores = []
        for delimiter in (",", ";", "\t", "|"):
            try:
                rows = list(islice(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True), 32))
                counts = Counter(len(r) for r in rows if r)
                width, count = max(counts.items(), key=lambda p: (p[1], p[0]), default=(1, 0))
                score = count / max(1, len(rows)) if width > 1 else 0
                scores.append((score, delimiter))
            except csv.Error:
                continue
        best = max(scores, key=lambda p: p[0], default=(0, ","))
        return {"delimiter": best[1]}, 0


def parse_csv(text, add, result, *, header=None, entity_keys=None, encoding="utf-8-sig"):
    dialect, skipped = dialect_for(text)
    lines = io.StringIO(text, newline="").readlines()
    offsets = [0, *accumulate(map(len, lines))]
    reader = csv.reader(io.StringIO("".join(lines[skipped:]), newline=""), strict=True, **dialect)
    rows, positions, previous = [], [], skipped
    for row in reader:
        end = reader.line_num + skipped
        rows.append(row)
        positions.append({"lines": [previous + 1, end], "chars": [offsets[previous], offsets[end]],
            "text_basis": "csv-decoded-record"})
        previous = end
    first = next((i for i, row in enumerate(rows) if any(v.strip() for v in row)), len(rows))
    detected, reason = is_header([r for r in rows[first:] if r])
    has_header = header if header is not None else bool(entity_keys) or detected
    headers = rows[first] if has_header and first < len(rows) else []
    keys = entity_keys or (entity_columns(headers) if header is None else [])
    if keys and (not has_header or any(headers.count(k) != 1 for k in keys)):
        raise HTTPException(422, "CSV 实体键的各字段必须对应唯一表头")
    if header is None and reason == "uncertain" and not has_header:
        result.warnings.append("首行未能明确识别为表头，已保留全部记录并按列号读取")
    width = len(headers) if headers else max(map(len, rows), default=0)
    data_row = 0
    for rownum, row in enumerate(rows):
        if rownum < first or (has_header and rownum == first) or not row:
            continue
        data_row += 1
        if len(row) != width:
            result.warnings.append(f"第 {rownum + 1} 条记录列数与表格不同，已保留原记录")
        values = [row[headers.index(k)] if headers.index(k) < len(row) else "" for k in keys]
        entity = {"entity_id": values[0] if len(values) == 1 else json.dumps(values, ensure_ascii=False, separators=(",", ":")),
            "entity_keys": keys} if values and all(v.strip() for v in values) else {}
        for column, value in enumerate(row):
            add("table_cell", value, {**positions[rownum], "record": rownum + 1, "column": column + 1,
                "data_row": data_row, **entity}, record=f"row:{rownum + 1}",
                context=headers[column] if column < len(headers) else f"列 {column + 1}")
    result.quality["table_detection"] = {"encoding": encoding, "delimiter": reader.dialect.delimiter,
        "header": has_header, "header_reason": reason if header is None else "explicit", "entity_keys": keys}
