"""Frozen pre-change intent rules, for reproducible offline comparison only."""
import re


def legacy_intents(question):
    types = []
    if re.search(r'全部|所有|列出|有哪些|哪些|逐项|\b(?:all|enumerate|list|every)\b', question, re.I) or re.search(
        r'\bwhat\s+(?:should|must)\b[^?]*\band\b', question, re.I
    ):
        types.append('enumeration')
    if re.search(r'条件|例外|除非|限制|至少|至多|\b(?:conditions?|unless|except|requirements?)\b', question, re.I):
        types.append('condition')
    if re.search(r'编号|\$\[|\b[A-Za-z]+[-_]\d+\b|\b\d+(?:\.\d+)+\b', question):
        types.append('identifier')
    if re.search(r'比较|对比|区别|差异|\b(?:compare|versus|vs\.?|difference)\b', question, re.I):
        types.append('comparison')
    if re.search(r'优先|优先级|顺序|先后|\b(?:priority|precedence|order)\b', question, re.I):
        types.append('priority')
    return tuple(types or ['fact'])
