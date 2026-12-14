"""Conservative PDF geometry recovery using the bundled PDFium text engine.

Coordinates are PDF points, origin at the lower left. Tables require repeated
aligned columns; uncertain layouts fall back to the ordinary text parser.
"""

import re
from ctypes import byref, c_double
from dataclasses import dataclass
from statistics import median


@dataclass
class LayoutLine:
    text: str
    bbox: list[float]
    cells: list[tuple[str, list[float]]]
    size: float


def page_lines(page):
    import pypdfium2.raw as pdfium

    text_page = page.get_textpage()
    try:
        count = text_page.count_chars()
        if count > 150000:
            return []
        glyphs = []
        for i in range(count):
            code = pdfium.FPDFText_GetUnicode(text_page, i)
            if not code or chr(code) in "\r\n":
                continue
            box = list(text_page.get_charbox(i))
            if chr(code).isspace():
                box = list(text_page.get_charbox(i, loose=True))
            if box[2] <= box[0] or box[3] <= box[1]:
                continue
            size = max(1.0, float(pdfium.FPDFText_GetFontSize(text_page, i)))
            x, y = c_double(), c_double()
            if not pdfium.FPDFText_GetCharOrigin(text_page, i, byref(x), byref(y)):
                return []
            glyphs.append((chr(code), box, size, y.value))
    finally:
        text_page.close()
    # Keep the original rendering order for lines, correcting only the order
    # within a geometric row. This avoids interpreting columns as a paragraph.
    rows = []
    for char, box, size, center in glyphs:
        found = next((row for row in reversed(rows[-8:]) if abs(row[0] - center) <= size * .35), None)
        if found is None:
            found = [center, []]
            rows.append(found)
        found[1].append((char, box, size))
    output = []
    for _, row in rows:
        row.sort(key=lambda item: item[1][0])
        cells, pending = [], []
        last = None
        for char, box, size in row:
            if last and box[0] - last[2] > max(size * 1.4, 12):
                if pending:
                    cells.append(pending)
                pending = []
            pending.append((char, box, size))
            last = box
        if pending:
            cells.append(pending)
        values = []
        for cell in cells:
            text = "".join(item[0] for item in cell).strip()
            if text:
                boxes = [item[1] for item in cell]
                values.append((text, [min(b[0] for b in boxes), min(b[1] for b in boxes),
                                      max(b[2] for b in boxes), max(b[3] for b in boxes)]))
        if values:
            boxes = [box for _, box in values]
            output.append(LayoutLine(" ".join(text for text, _ in values),
                [round(min(b[0] for b in boxes), 2), round(min(b[1] for b in boxes), 2),
                 round(max(b[2] for b in boxes), 2), round(max(b[3] for b in boxes), 2)],
                values, median(size for _, _, size in row)))
    return output


def heading_level(text):
    text = text.strip()
    if len(text) > 100:
        return None
    if re.match(r"^(?:第[一二三四五六七八九十百\d]+[章节]|[一二三四五六七八九十⼀⼆⼋]+[、．])", text):
        return 1
    match = re.match(r"^(?:(\d+(?:\.\d+)+)\s+|(\d+)[.)、．]\s+)\S", text)
    if match:
        return min(6, 2 + (match[1] or match[2]).count("."))
    return None


def table_runs(lines):
    runs, i = {}, 0
    while i < len(lines):
        first = lines[i]
        if len(first.cells) < 2:
            i += 1
            continue
        end = i + 1
        while end < len(lines):
            current = lines[end]
            if len(current.cells) != len(first.cells):
                break
            if any(abs(a[1][0] - b[1][0]) > max(8, first.size) for a, b in zip(first.cells, current.cells, strict=True)):
                break
            if abs(lines[end - 1].bbox[1] - current.bbox[3]) > first.size * 3:
                break
            end += 1
        # Two columns can be ordinary page layout. Require three rows and short
        # cell contents; a single spacing gap never establishes a table.
        if end - i >= 3 and all(len(text) <= 160 for line in lines[i:end] for text, _ in line.cells):
            runs[i] = end
            i = end
        else:
            i += 1
    return runs


def reading_order(lines):
    """Recover only a sustained, wide two-column gutter; keep spanning barriers."""
    candidates = [line for line in lines if len(line.cells) == 2
                  and line.cells[1][1][0] - line.cells[0][1][2] >= 36
                  and all(box[2] - box[0] > 100 for _, box in line.cells)]
    if len(candidates) < 3 or not any(len(t) > 100 for line in candidates for t, _ in line.cells):
        return lines, False
    gutter = median((line.cells[0][1][2] + line.cells[1][1][0]) / 2 for line in candidates)
    output, left, right = [], [], []

    def flush():
        output.extend(sorted(left, key=lambda line: -line.bbox[3]))
        output.extend(sorted(right, key=lambda line: -line.bbox[3]))
        left.clear()
        right.clear()

    for line in sorted(lines, key=lambda line: -line.bbox[3]):
        if len(line.cells) == 2 and line.cells[0][1][2] < gutter < line.cells[1][1][0]:
            for target, (value, box) in zip((left, right), line.cells, strict=True):
                target.append(LayoutLine(value, box, [(value, box)], line.size))
        elif line.bbox[2] < gutter:
            left.append(line)
        elif line.bbox[0] > gutter:
            right.append(line)
        else:
            flush()
            output.append(line)
    flush()
    return output, True


def add_layout(lines, add, *, page_number, headings):
    """Recover hierarchy, tables and paragraph bounds. No text is generated."""
    if not lines:
        return False
    tables = table_runs(lines)
    body_size = median(line.size for line in lines)
    pending = []
    block = 0

    def flush():
        nonlocal block
        if not pending:
            return
        block += 1
        text = "\n".join(line.text for line in pending)
        boxes = [line.bbox for line in pending]
        location = {"page": page_number, "block": block,
                    "bbox": [min(b[0] for b in boxes), min(b[1] for b in boxes),
                             max(b[2] for b in boxes), max(b[3] for b in boxes)],
                    "text_basis": "pdfium-layout"}
        bullet = bool(re.match(r"^[•–-]\s", text))
        if bullet:
            location["list_scope"] = f"pdf:{page_number}:{headings[-1][1] if headings else 'root'}:{list_start}"
        caption = bool(re.match(r"^(?:图|表|Figure\s|Table\s)\s*\d", text, re.I))
        footnote = pending[0].bbox[3] < 100 and pending[0].size < body_size * .9 and bool(re.match(r"^\[?\d+[\].、)\s]", text))
        add("caption" if caption else "footnote" if footnote else "list_item" if bullet else "paragraph", text, location,
            parent=headings[-1][1] if headings else None, heading=" / ".join(h[2] for h in headings))
        pending.clear()

    i, list_start = 0, 0
    while i < len(lines):
        line = lines[i]
        if i in tables:
            flush()
            end = tables[i]
            headers = [text for text, _ in line.cells]
            for row, current in enumerate(lines[i:end]):
                for col, (text, box) in enumerate(current.cells):
                    add("table_cell", text, {"page": page_number, "block": i + 1,
                        "row": row + 1, "column": col + 1, "bbox": [round(v, 2) for v in box],
                        "table_header": row == 0, "text_basis": "pdfium-layout"},
                        record=f"pdf:{page_number}:table:{i}:row:{row}",
                        context=headers[col] if row else f"列 {col + 1}",
                        parent=headings[-1][1] if headings else None,
                        heading=" / ".join(h[2] for h in headings))
            i = end
            continue
        level = heading_level(line.text)
        if level is None and len(line.text) <= 90 and line.size >= body_size * 1.25:
            level = 1 if line.size >= body_size * 1.6 else 2
        if level:
            flush()
            headings[:] = [h for h in headings if h[0] < level]
            identifier = add("heading", line.text,
                {"page": page_number, "bbox": line.bbox, "text_basis": "pdfium-layout"},
                parent=headings[-1][1] if headings else None, heading=line.text)
            headings.append((level, identifier, line.text))
        else:
            bullet = bool(re.match(r"^[•–-]\s", line.text))
            if bullet or re.match(r"^(?:图|表|Figure\s|Table\s)\s*\d", line.text, re.I) or (pending and (abs(pending[-1].bbox[1] - line.bbox[3]) > body_size * .8 or abs(pending[-1].size - line.size) > body_size * .2)):
                flush()
            if not bullet and (not pending or not re.match(r"^[•–-]\s", pending[0].text)):
                list_start = i
            pending.append(line)
        i += 1
    flush()
    return True
