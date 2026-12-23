"""Build a group from saved summaries without modifying its sources."""

from hashlib import sha256
import json

from reader import read_document


def prepare_merge(names, title, agent, *, allow_large=False):
    if (not isinstance(names, list) or len(names) < 2 or not allow_large and len(names) > 100
            or any(not isinstance(name, str) for name in names)):
        raise ValueError("请选择 2–100 份不同的 summary。")
    if (not isinstance(title, str) or len(title.strip()) > 80
            or any(ord(char) < 32 for char in title)):
        raise ValueError("合并标题最多 80 个字符，不能包含换行或控制字符。")
    documents, seen = [], set()
    for name in names:
        doc = read_document(name)
        if doc["star"]:
            raise ValueError(f"{doc['name']} 已标记 star，不参与合并。")
        if doc["name"].casefold() in seen:
            continue
        if not doc["text"].strip():
            raise ValueError(f"{doc['name']} 内容为空，请取消选择。")
        seen.add(doc["name"].casefold())
        documents.append(doc)
    if len(documents) < 2:
        raise ValueError("至少需要两份不同的 summary。")
    title = title.strip() or "与".join(doc["title"].removeprefix("transcript_")[:24] for doc in documents[:2])
    title = "合并_" + title.removeprefix("合并_")
    sources = [{"id": f"S{index}", "name": doc["name"], "incomplete": doc["incomplete"]}
               for index, doc in enumerate(documents, 1)]
    text = json.dumps([{**source, "markdown": doc["text"]} for source, doc in zip(sources, documents)],
                      ensure_ascii=False, indent=2)
    limit = agent[0]["max_input_chars"]
    if len(text) > limit and not allow_large:
        raise ValueError(f"本组共 {len(text)} 字符，超过当前 {limit} 字符上限；请减少选择或调整 max_input_chars，不会截断。")
    group = sha256("\n".join(sorted(seen)).encode("utf-8")).hexdigest()
    item = {"title": title, "source_name": f"{title}（{len(sources)} 份）",
            "source_path": "merge:" + group, "kind": "merge", "sources": sources, "text": text}
    # Fingerprint the exact input and prompts to prevent duplicate automatic submissions.
    digest = sha256(json.dumps({"item": item, "agent": agent}, ensure_ascii=False,
                              sort_keys=True).encode("utf-8")).hexdigest()
    return item, digest
