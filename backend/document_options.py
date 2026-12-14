"""One bounded, typed parser-option contract for API and isolated workers."""

import json

from fastapi import HTTPException


def validate_options(options):
    if not isinstance(options, dict) or set(options) - {'csv_header', 'csv_entity_key', 'csv_entity_keys', 'xlsx_header_row'}:
        raise HTTPException(422, "文档解析选项无效")
    header = options.get('csv_header')
    row = options.get('xlsx_header_row')
    keys = options.get('csv_entity_keys') or []
    if isinstance(keys, str):
        try:
            keys = json.loads(keys)
        except ValueError:
            raise HTTPException(422, "CSV 复合实体键须为字段名 JSON 数组") from None
    legacy = options.get('csv_entity_key')
    if legacy:
        if keys and keys != [legacy]:
            raise HTTPException(422, "CSV 单字段与复合实体键不能同时指定不同字段")
        keys = [legacy]
    if ((header is not None and type(header) is not bool) or (row is not None and (type(row) is not int or not 0 <= row <= 10000))
            or not isinstance(keys, list) or len(keys) > 8
            or any(not isinstance(k, str) or not k.strip() or len(k) > 100 for k in keys)
            or len(keys) != len(set(keys)) or (keys and header is False)):
        raise HTTPException(422, "文档表头或实体键选项无效；实体键最多 8 个唯一字段")
    return {'csv_header': header, 'csv_entity_keys': keys, 'xlsx_header_row': row}
