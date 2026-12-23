"""Saved Markdown library and per-file reading marks."""

import json
from hashlib import sha256
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
import threading

from markdown_it import MarkdownIt

from settings import OUTPUT_DIR, ROOT, read_json, replace_state_file
import archive

STATE_FILE = ROOT / "reader.local.json"
ARCHIVE_FILE = ROOT / "archive.local.json"
state_lock = threading.RLock()
MAX_BYTES = 4 * 1024 * 1024


def _resolve_document(name):
    return archive.resolve(OUTPUT_DIR.resolve(), archive.load_index(ARCHIVE_FILE), name)


@archive.locked
def document_path(name):
    return _resolve_document(name)[1]


def organize_library(*, snapshots=None, dry_run=False):
    return archive.organize(OUTPUT_DIR, ARCHIVE_FILE, snapshots=snapshots, dry_run=dry_run)


def normalize_tags(tags):
    if not isinstance(tags, list):
        raise ValueError("tags 必须是列表。")
    result, seen = [], set()
    for tag in tags:
        if not isinstance(tag, str):
            raise ValueError("tag 必须是文本。")
        tag = tag.strip().lstrip("#").strip()
        if not tag or len(tag) > 40 or any(ord(char) < 32 for char in tag):
            raise ValueError("每个 tag 需要 1–40 个字符，不能包含换行或控制字符。")
        if tag.casefold() not in seen:
            result.append(tag)
            seen.add(tag.casefold())
    return result


def load_state():
    if not STATE_FILE.exists():
        return {}
    documents = read_json(STATE_FILE).get("documents")
    if not isinstance(documents, dict):
        raise ValueError("reader.local.json 中 documents 必须是对象。")
    for marks in documents.values():
        if (not isinstance(marks, dict)
                or any(type(marks.get(key, False)) is not bool for key in ("read", "star"))):
            raise ValueError("reader.local.json 中的阅读标记格式错误。")
        for field in ("tags", "manual_tags", "video_tags"):
            if field in marks:
                normalize_tags(marks[field])
    return documents


def source_tags(prefix):
    tags = []
    for line in prefix.splitlines()[:40]:
        match = re.match(r"\s*(?:标签|Tags)\s*[:：]\s*(.+)$", line, re.IGNORECASE)
        if match:
            tags.extend(re.findall(r"#([^\s#,，;；]+)", match[1]))
    return normalize_tags(tags) if tags else []


def describe(path, state, prefix, name=None):
    name = name or path.name
    marks = state.get(name, {})
    stat = path.stat()
    manual = normalize_tags(marks.get("manual_tags", marks.get("tags", [])))
    video = normalize_tags(source_tags(prefix) + marks.get("video_tags", []))
    return {"name": name,
            "title": archive.title(name),
            "modified": stat.st_mtime, "bytes": stat.st_size,
            "read": marks.get("read", False), "star": marks.get("star", False),
            "manual_tags": manual, "video_tags": video,
            "tags": normalize_tags(manual + video),
            "incomplete": bool(re.search(r"\.summary\.partial(?:\.\d+)?\.md$", name, re.IGNORECASE))
                          or "未完整生成 / Incomplete" in prefix}


def read_prefix(path):
    with path.open("rb") as stream:
        return stream.read(8192).decode("utf-8-sig", errors="replace")


@archive.locked
def list_documents(include_archived=False):
    with state_lock:
        state = load_state()
    root = OUTPUT_DIR.resolve()
    if not root.is_dir():
        return []
    documents = []
    paths = archive.inventory(root, archive.load_index(ARCHIVE_FILE)) if include_archived else {
        path.name: path for path in root.iterdir()
        if path.suffix.lower() == ".md" and path.is_file() and path.resolve().parent == root}
    for name, path in paths.items():
        try:
            documents.append(describe(path, state, read_prefix(path), name))
        except FileNotFoundError:
            continue
    return sorted(documents, key=lambda item: item["modified"], reverse=True)


@archive.locked
def read_document(name):
    name, path = _resolve_document(name)
    raw, text = _read_markdown(path)
    with state_lock:
        document = describe(path, load_state(), text[:8192], name)
    source_details = archive.details(OUTPUT_DIR.resolve(), ARCHIVE_FILE, name)
    display_text, _ = _split_merge_sources(name, text)
    # This preset renders tables/strikethrough and escapes raw HTML.
    markdown = MarkdownIt("js-default", {"html": False, "linkify": False})
    tokens = markdown.parse(display_text)
    outline = []
    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            anchor = f"section-{len(outline) + 1}"
            token.attrSet("id", anchor)
            inline = tokens[index + 1]
            label = "".join(child.content for child in inline.children or []
                            if child.type in ("text", "code_inline"))
            outline.append({"id": anchor, "text": label, "level": int(token.tag[1:])})
    document.update(text=text, revision=sha256(raw).hexdigest(),
                    html=markdown.renderer.render(tokens, markdown.options, {}), outline=outline)
    if display_text != text:
        document["editable_text"] = display_text
    document.update(source_details)
    document["path"] = path.relative_to(OUTPUT_DIR.resolve()).as_posix()
    return document


def _read_markdown(path):
    with path.open("rb") as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("阅读框支持不超过 4 MiB 的 Markdown。")
    try:
        return raw, raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("Markdown 必须为 UTF-8 编码。") from None


def _split_merge_sources(name, text):
    if (name.startswith("合并_") or "合并总结" in source_tags(text[:8192])) and archive.source_names(text):
        body = text.rpartition(archive.SOURCE_HEADING)[0].rstrip()
        return body, text[len(body):]
    return text, ""


@archive.locked
def update_document(name, text, revision):
    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        raise ValueError("正文不能为空或包含空字符。")
    name, path = _resolve_document(name)
    old_bytes, old_text = _read_markdown(path)
    if revision != sha256(old_bytes).hexdigest():
        raise ValueError("文件已在别处修改。请先复制当前编辑内容，重新打开文章后再保存。")
    old_body, footer = _split_merge_sources(name, old_text)
    # Textareas normalize newlines to LF; retain the file's existing convention.
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if "\r\n" in old_body:
        text = text.replace("\n", "\r\n")
    text = text.rstrip() + footer if footer else text
    source_tags(text[:8192])
    try:
        data = text.encode("utf-8-sig" if old_bytes.startswith(b"\xef\xbb\xbf") else "utf-8")
    except UnicodeEncodeError:
        raise ValueError("正文包含无法保存为 UTF-8 的字符。") from None
    if len(data) > MAX_BYTES:
        raise ValueError("保存后的 Markdown 不能超过 4 MiB。")
    if data != old_bytes:
        temporary = None
        try:
            with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(data)
            if _read_markdown(path)[0] != old_bytes:
                raise ValueError("文件已在别处修改，请重新打开后再保存。")
            replace_state_file(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return read_document(name)


def _write_marks(path, changes, prefix, name):
    with state_lock:
        state = load_state()
        state[name] = {**state.get(name, {}), **changes}
        temporary = STATE_FILE.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps({"documents": state}, ensure_ascii=False, indent=2) + "\n",
                                 encoding="utf-8")
            replace_state_file(temporary, STATE_FILE)
        finally:
            temporary.unlink(missing_ok=True)
        return describe(path, state, prefix, name)


@archive.locked
def update_video_tags(name, tags):
    name, path = _resolve_document(name)
    return _write_marks(path, {"video_tags": normalize_tags(tags)}, read_prefix(path), name)


@archive.locked
def update_marks(name, changes):
    name, path = _resolve_document(name)
    if not changes or set(changes) - {"read", "star", "tags", "manual_tags"}:
        raise ValueError("只能修改 read、star 和我的 tag；视频 tag 由 API 生成。")
    if "tags" in changes and "manual_tags" in changes:
        raise ValueError("请只提交一组我的 tag。")
    for key in ("read", "star"):
        if key in changes and type(changes[key]) is not bool:
            raise ValueError(f"{key} 必须是布尔值。")
    tag_field = "manual_tags" if "manual_tags" in changes else "tags" if "tags" in changes else None
    if tag_field:
        manual = normalize_tags(changes[tag_field])
        changes = {**changes, "manual_tags": manual, "tags": manual}
    prefix = read_prefix(path)
    return _write_marks(path, changes, prefix, name)
