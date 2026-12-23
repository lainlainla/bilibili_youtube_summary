"""Keep final summaries in the library and move their sources into named folders."""

from hashlib import sha256
from functools import wraps
import json
from pathlib import Path
import re
import threading
from settings import replace_state_file

lock = threading.RLock()
SOURCE_HEADING = "## 合并来源 / Sources"


def locked(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with lock:
            return function(*args, **kwargs)
    return wrapped


def title(name):
    return re.sub(r"\.summary(?:\.partial)?(?:\.\d+)?$", "", Path(name).stem)


def content_hash(text):
    return sha256(text.encode("utf-8")).hexdigest()


def safe_path(root, relative):
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise ValueError("归档路径必须位于总结目录内。")
    path = (root / relative).resolve()
    if path == root or not path.is_relative_to(root):
        raise ValueError("归档路径超出总结目录。")
    return path


def load_index(index_file):
    if not index_file.exists():
        return {"files": {}, "merges": {}}
    try:
        data = json.loads(index_file.read_text(encoding="utf-8-sig"))
    except (ValueError, OSError):
        raise ValueError("无法读取 archive.local.json，请检查文件与权限。") from None
    if not isinstance(data, dict) or any(not isinstance(data.get(key), dict) for key in ("files", "merges")):
        raise ValueError("archive.local.json 格式错误。")
    return data


def save_index(index_file, data):
    temporary = index_file.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        replace_state_file(temporary, index_file)
    finally:
        temporary.unlink(missing_ok=True)


def resolve(root, index, name):
    if not isinstance(name, str) or not name or Path(name).name != name or name in (".", ".."):
        raise ValueError("请选择阅读库中的 Markdown。")
    for candidate in root.iterdir() if root.is_dir() else []:
        if candidate.name.casefold() == name.casefold():
            path = safe_path(root, candidate.name)
            if path.is_file() and path.suffix.lower() == ".md":
                return candidate.name, path
    for canonical, entry in index["files"].items():
        if canonical.casefold() != name.casefold():
            continue
        if not isinstance(entry, dict):
            raise ValueError("归档文件记录格式错误。")
        for relative in (entry.get("path"), entry.get("previous")):
            if relative:
                path = safe_path(root, relative)
                if path.is_file() and path.suffix.lower() == ".md":
                    return canonical, path
    raise ValueError("Markdown 不存在或不在总结目录中，请刷新阅读库。")


def inventory(root, index):
    names = {path.name for path in root.iterdir() if path.suffix.lower() == ".md" and path.is_file()} if root.is_dir() else set()
    names.update(index["files"])
    found = {}
    for name in sorted(names):
        try:
            canonical, path = resolve(root, index, name)
        except ValueError:
            continue
        found[canonical] = path
    return found


def source_names(text):
    if SOURCE_HEADING not in text:
        return []
    sources = []
    for line in text.rsplit(SOURCE_HEADING, 1)[1].splitlines():
        match = re.fullmatch(r"- \[S\d+\] (.+?)(?:（来源未完整）)?", line.strip())
        if not match:
            if line.strip() and sources:
                break
            continue
        name = re.sub(r"\\([\\`*_{}\[\]()#+.!<>|])", r"\1", match[1])
        if Path(name).name != name or Path(name).suffix.lower() != ".md":
            return []
        if name not in sources:
            sources.append(name)
    return sources


def organize(root, index_file, *, snapshots=None, dry_run=False):
    """Snapshots bind new outputs to the exact source text; old outputs use mtime checks."""
    root = root.resolve()
    with lock:
        index = load_index(index_file)
        paths = inventory(root, index)
        documents, candidates = {}, {}
        for name, path in paths.items():
            if path.stat().st_size > 4 * 1024 * 1024:
                continue
            try:
                text = path.read_bytes().decode("utf-8-sig")
            except UnicodeError:
                continue
            partial = bool(re.search(r"\.summary\.partial(?:\.\d+)?\.md$", name, re.I)) or "未完整生成 / Incomplete" in text[:8192]
            documents[name] = {"path": path, "modified": path.stat().st_mtime_ns,
                               "hash": content_hash(text), "partial": partial}
            sources = source_names(text)
            if len(sources) >= 2 and (name.startswith("合并_") or re.search(r"(?m)^标签：.*#合并总结", text[:8192])):
                hashes = index["merges"].get(name, {}).get("source_hashes", {})
                candidates[name] = {"sources": sources, "source_hashes": dict(hashes)}
        if snapshots:
            output, sources = snapshots
            if output in candidates:
                candidates[output]["source_hashes"] = {doc["name"]: content_hash(doc["text"]) for doc in sources}

        leaf_cache = {}
        def leaves(name, trail=()):
            if name in trail:
                return None
            if name not in candidates:
                return {name}
            if name in leaf_cache:
                return leaf_cache[name]
            result = set()
            for source in candidates[name]["sources"]:
                nested = leaves(source, trail + (name,))
                if nested is None:
                    return None
                result.update(nested)
            leaf_cache[name] = result
            return result

        groups = {}
        for name in candidates:
            flattened = leaves(name)
            if flattened is not None:
                groups.setdefault(tuple(sorted(flattened)), []).append(name)
        winners = set()
        for names in groups.values():
            complete = [name for name in names if not documents[name]["partial"]]
            if complete:
                winners.add(max(complete, key=lambda name: (documents[name]["modified"], name)))

        def ancestry(name, seen=None):
            seen = set() if seen is None else seen
            for source in candidates.get(name, {}).get("sources", []):
                if source not in seen:
                    seen.add(source)
                    ancestry(source, seen)
            return seen

        roots = winners - {source for name in winners for source in ancestry(name)}
        owners, merge_records = {}, {}
        # A shared source is moved once; all parents retain a link to its stable ID.
        for final in sorted(roots, key=lambda name: (documents[name]["modified"], name)):
            members = ancestry(final)
            history = set()
            for merge in [final] + [name for name in members if name in candidates]:
                peers = groups.get(tuple(sorted(leaves(merge) or [])), [])
                history.update(name for name in peers if name != final)
            history.update(name for name in members if name in candidates)
            members.update(history)
            for historic in history:
                members.update(ancestry(historic))
            for name in members - roots:
                if name not in documents:
                    continue
                parents = [parent for parent in [final] + list(members & set(candidates))
                           if name in candidates[parent]["sources"] and not documents[parent]["partial"]]
                matches = False
                for parent in parents:
                    expected = candidates[parent]["source_hashes"].get(name)
                    if expected:
                        matches |= expected == documents[name]["hash"]
                    elif documents[name]["modified"] <= documents[parent]["modified"]:
                        candidates[parent]["source_hashes"][name] = documents[name]["hash"]
                        matches = True
                # Same-source old/partial versions belong to history, even when not a direct input.
                if name in history or matches:
                    owners[name] = {"owner": final, "kind": "history" if name in candidates else "source"}
            merge_records[final] = {"sources": candidates[final]["sources"],
                                    "leaves": sorted(leaves(final) or []),
                                    "history": sorted(history, key=lambda name: documents[name]["modified"], reverse=True),
                                    "folder": title(final)}

        plan, planned_files = [], {}
        for name, doc in documents.items():
            entry = owners.get(name)
            relative = f"{title(entry['owner'])}/{name}" if entry else name
            target = safe_path(root, relative)
            source = doc["path"]
            if target != source and target.exists():
                raise ValueError(f"归档目标已存在，未覆盖文件：{relative}")
            record = {**(entry or {}), "path": relative}
            if source != target:
                record["previous"] = source.relative_to(root).as_posix()
                plan.append((name, source, target))
            if entry or source != target:
                planned_files[name] = record
        summary = {"moves": len(plan), "archived": len(owners), "finals": len(roots),
                   "visible": len(documents) - len(owners),
                   "max_path_chars": max((len(str(target)) for _, _, target in plan), default=0)}
        if dry_run:
            return summary
        updated = {"files": planned_files,
                   "merges": {name: {**record, "leaves": sorted(leaves(name) or []), **merge_records.get(name, {})}
                              for name, record in candidates.items()}}
        if updated == index and not plan:
            return summary
        # Persist old and planned paths first so interrupted moves keep working links.
        save_index(index_file, updated)
        old_folders = set()
        for name, source, target in plan:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Recheck resolved paths after directory creation (including Windows junctions).
            safe_path(root, target.relative_to(root).as_posix())
            safe_path(root, source.relative_to(root).as_posix())
            if target.exists():
                raise ValueError(f"归档目标已存在，未覆盖文件：{target.name}")
            source.rename(target)
            if source.parent != root:
                old_folders.add(source.parent)
        updated["files"] = {name: {k: v for k, v in entry.items() if k != "previous"}
                            for name, entry in planned_files.items() if name in owners}
        save_index(index_file, updated)
        for folder in old_folders:
            try:
                folder.rmdir()  # Remove only empty former group folders.
            except OSError:
                pass
        return summary


def details(root, index_file, name):
    with lock:
        index = load_index(index_file)
        record = index["merges"].get(name, {})
        def links(names):
            result = []
            for source in names:
                try:
                    canonical, path = resolve(root, index, source)
                    result.append({"name": canonical, "title": title(canonical), "available": True,
                                   "path": path.relative_to(root).as_posix()})
                except ValueError:
                    result.append({"name": source, "title": title(source), "available": False})
            return result
        parents = [final for final, item in index["merges"].items()
                   if final != name and final not in index["files"]
                   and name in item.get("leaves", []) + item.get("history", [])]
        return {"originals": links(record.get("leaves", record.get("sources", []))),
                "versions": links(record.get("history", [])),
                "archive_folder": record.get("folder"), "parents": links(parents)}
