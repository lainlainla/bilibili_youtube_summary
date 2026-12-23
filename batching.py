"""Keep every character while packing JSON records within a request budget."""

import json
import re


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def take_section(text, offset, budget):
    """Choose a natural boundary within the escaped JSON character budget."""
    window = text[offset:offset + max(0, budget)]
    if len(encode(window)) - 2 > budget:
        low, high = 0, len(window)
        while low < high:
            middle = (low + high + 1) // 2
            if len(encode(window[:middle])) - 2 <= budget:
                low = middle
            else:
                high = middle - 1
        window = window[:low]
    if not window or offset + len(window) == len(text):
        return window

    boundaries = [
        [m.start() for m in re.finditer(r"(?m)^ {0,3}#{1,6}[ \t]+\S", window) if m.start()],
        [m.end() for m in re.finditer(r"\n(?:[ \t\r]*\n)+", window)],
        [m.end() for m in re.finditer(r'[。！？；]+[”’」』）]?|[.!?;](?=\s)|\n', window)],
    ]
    for group in boundaries:
        if group and group[-1] >= len(window) // 2:
            return window[:group[-1]]
    # A single paragraph or sentence can exceed the entire request budget.
    end = max((group[-1] for group in boundaries if group), default=len(window))
    return window[:end]


def pack_records(records, limit, max_records=None):
    batch = []
    for record in records:
        if len(encode([record])) > limit:
            raise ValueError("单项识别资料超过请求预算，请检查 max_input_chars 和 prompt。")
        if batch and (len(encode(batch + [record])) > limit or max_records and len(batch) >= max_records):
            yield batch
            batch = []
        batch.append(record)
    if batch:
        yield batch


def split_record(record, field, limit):
    if len(encode([record])) <= limit:
        return [record]
    text = record[field]
    fragments = []
    offset = 0
    while offset < len(text):
        base = {**record, "fragment": len(fragments) + 1}
        low, high = 0, len(text) - offset
        while low < high:
            size = (low + high + 1) // 2
            if len(encode([{**base, field: text[offset:offset + size]}])) <= limit:
                low = size
            else:
                high = size - 1
        if not low:
            raise ValueError("max_input_chars 太小，连一个正文字符与来源信息都无法容纳。")
        end = offset + low
        if end < len(text):
            newline = text.rfind("\n", offset + low // 2, end)
            if newline >= 0:
                end = newline + 1
        fragments.append({**base, field: text[offset:end]})
        offset = end
    return fragments
