"""API-based duplicate detection and automatic submission to the existing queue."""

from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
import threading
import time

from batching import encode, pack_records, split_record
from matching import comparison_jobs, conservative_groups, pair_key
from merge import prepare_merge
from pipeline import generate
from reader import document_path, list_documents, read_document, source_tags as reader_source_tags, normalize_tags, update_video_tags, organize_library
from settings import ROOT, effective_key, load_agent, load_local, read_json, replace_state_file

STATE_FILE = ROOT / "auto_merge.local.json"
SCAN_SECONDS = 60


def fingerprint(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def source_key(doc):
    return fingerprint([doc["name"].casefold(), doc["text"]])


def json_result(response):
    if response["finish"] != "stop":
        raise ValueError("自动识别响应未完整结束，本轮不提交合并。")
    text = response["content"].strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    try:
        result = json.loads(text)
    except ValueError:
        raise ValueError("自动识别未返回有效 JSON，本轮不提交合并。") from None
    if not isinstance(result, dict):
        raise ValueError("自动识别结果必须是 JSON 对象。")
    return result


class AutoMerge:
    def __init__(self, queue, state_file=None):
        self.queue = queue
        self.path = state_file or STATE_FILE
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.thread = None
        self.busy = False
        self.storage_failed = False
        self.message = "等待扫描总结库。"
        self.error = ""
        self.state = {"enabled": True, "profiles": {}, "merged": {}, "attempts": {}, "last_scan": "",
                      "profile_parts": {}, "tag_cache": {}, "comparisons": {}, "merge_steps": {}}
        if self.path.exists():
            try:
                saved = read_json(self.path)
                if type(saved.get("enabled")) is not bool or any(
                    not isinstance(saved.get(field), dict) for field in ("profiles", "merged", "attempts")
                ) or not isinstance(saved.get("last_scan", ""), str):
                    raise ValueError("auto_merge.local.json 格式错误，请恢复备份后重启。")
                self.state.update(saved)
                self.error = saved.get("last_error", "")
                if saved.get("scan_status") == "running" or any(
                    value.get("status") == "queued" for value in self.state["attempts"].values()
                ):
                    self.error = "上次服务停止时有未完成的识别或自动组，请点击重新扫描 / 重试。"
            except ValueError as error:
                self.state["enabled"] = False
                self.error = str(error)
                self.storage_failed = True

    def public(self):
        with self.lock:
            return {"enabled": self.state["enabled"], "busy": self.busy,
                    "message": self.message, "error": self.error,
                    "last_checked": self.state.get("last_checked"), "interval_seconds": SCAN_SECONDS,
                    "merged_sources": len(self.state["merged"])}

    def _save(self):
        # Caller holds the state lock; credentials and source Markdown are never stored here.
        temporary = self.path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(self.state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            replace_state_file(temporary, self.path)
        except OSError:
            self.storage_failed = True
            raise
        finally:
            temporary.unlink(missing_ok=True)

    def start(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return
            self.thread = threading.Thread(target=self._loop, daemon=True, name="auto-merge")
            self.thread.start()

    def _loop(self):
        while True:
            self.scan()
            self.wake.wait(SCAN_SECONDS)
            self.wake.clear()

    def configure(self, enabled, retry=False):
        if type(enabled) is not bool or type(retry) is not bool:
            raise ValueError("enabled 和 retry 必须是布尔值。")
        with self.lock:
            if self.storage_failed:
                raise ValueError("自动合并记录无法读写，请修复 auto_merge.local.json 或目录权限后重启。")
            if retry and self.busy:
                raise ValueError("自动识别正在进行，请等待本轮结束后再重试。")
            resuming = enabled and not self.state["enabled"]
            self.state["enabled"] = enabled
            if retry or resuming:
                self.state["last_scan"] = ""
                self.state["attempts"] = {key: value for key, value in self.state["attempts"].items()
                                          if value.get("status") == "completed"}
            self._save()
        self.start()
        self.wake.set()
        return self.public()

    def check_documents(self, documents):
        with self.lock:
            if not self.state["enabled"] or self.storage_failed:
                raise ValueError("自动合并已关闭，本组不会发送给 API。")
        for doc in documents:
            current = read_document(doc["name"])
            if current["star"]:
                raise ValueError(f"{doc['name']} 已标记 star，本组已跳过。")
            if current["incomplete"] or source_key(current) != source_key(doc):
                raise ValueError(f"{doc['name']} 已变化，本组已跳过，等待重新识别。")

    def cached(self, namespace, cache_key, produce):
        with self.lock:
            cache = self.state[namespace]
            if cache_key in cache:
                return cache[cache_key]
        result = produce()
        with self.lock:
            self.state[namespace][cache_key] = result
            self._save()
        return result

    @staticmethod
    def validate_profile(profile):
        overview, claims = profile.get("overview"), profile.get("claims")
        if not isinstance(overview, str) or not overview.strip():
            raise ValueError("API 返回的 overview 必须是非空字符串。")
        if (not isinstance(claims, list) or not claims
                or any(not isinstance(claim, str) or not claim.strip() for claim in claims)):
            raise ValueError("API 返回的 claims 必须是非空字符串列表。")
        result = {"overview": overview.strip(), "claims": [claim.strip() for claim in claims]}
        # The request packer uses encoded length, which also accounts for JSON escaping.
        size = len(encode(result))
        if size > 2000:
            raise ValueError(f"API 返回的识别要点共 {size} 字符，超过 2000 字符预算。")
        return result

    def _profile(self, doc, key, agent):
        # Keep the original cache key, including all 84 existing profiles.
        cache_key = fingerprint([source_key(doc), doc["title"], agent])
        with self.lock:
            cached = self.state["profiles"].get(cache_key)
        if cached is not None:
            return cached
        limit = agent[0]["max_input_chars"]
        record = {"name": doc["name"], "markdown": doc["text"]}
        records = split_record(record, "markdown", limit)
        while True:
            profiles = []
            for batch in pack_records(records, limit):
                text = encode(batch)
                step = fingerprint([cache_key, text])
                def produce(text=text):
                    response = generate(text, doc["title"], key, agent,
                                        before_request=lambda: self.check_documents([doc]))
                    return self.validate_profile(json_result(response))
                profiles.append(self.cached("profile_parts", step, produce))
            if len(profiles) == 1:
                profile = profiles[0]
                break
            next_records = [{"name": doc["name"], "fragment": i, "markdown": encode(profile)}
                            for i, profile in enumerate(profiles, 1)]
            if len(encode(next_records)) >= len(encode(records)):
                raise ValueError("分段识别要点未收敛，请检查识别 prompt；已完成片段保留。")
            records = next_records
        with self.lock:
            self.state["profiles"][cache_key] = profile
            self._save()
        return profile

    def tag_documents(self, documents, profiles, key, agent, errors):
        indexed = {profile["id"]: doc for profile, doc in zip(profiles, documents)}
        pending, tags_by_id = [], {}
        cache_keys = {}
        for profile in profiles:
            id_ = profile["id"]
            cache_key = fingerprint([source_key(indexed[id_]), profile["overview"], profile["claims"], agent])
            cache_keys[id_] = cache_key
            with self.lock:
                cached = self.state["tag_cache"].get(cache_key)
            if cached is not None:
                tags_by_id[id_] = cached
            else:
                pending.append(profile)
        known = sorted({tag for doc in list_documents() for tag in doc["video_tags"]})
        vocabulary = []
        limit = agent[0]["max_input_chars"]
        for tag in known:
            if len(encode(vocabulary + [tag])) > limit // 4:
                break
            vocabulary.append(tag)
        overhead = len(encode({"known_tags": vocabulary, "documents": []})) + 8

        def process(batch):
            self.message = f"API 生成视频 tag，待处理 {len(pending)} 份；每批最多 12 份。"
            try:
                payload = encode({"known_tags": vocabulary, "documents": batch})
                response = generate(payload, "视频关键词分类", key, agent,
                                    before_request=lambda: self.check_documents([indexed[p["id"]] for p in batch]))
                if response["finish"] == "length" and len(batch) > 1:
                    middle = len(batch) // 2
                    process(batch[:middle])
                    process(batch[middle:])
                    return
                result = json_result(response).get("documents")
                expected = {p["id"] for p in batch}
                if not isinstance(result, list) or len(result) != len(expected):
                    raise ValueError("视频 tag 响应未覆盖本批全部 ID。")
                validated = {}
                for item in result:
                    if not isinstance(item, dict) or not isinstance(item.get("id"), str) or item["id"] not in expected or item["id"] in validated:
                        raise ValueError("视频 tag 响应含无效或重复 ID。")
                    validated[item["id"]] = normalize_tags(item.get("tags"))
                for id_, tags in validated.items():
                    tags_by_id[id_] = tags
                    with self.lock:
                        self.state["tag_cache"][cache_keys[id_]] = tags
                        self._save()
            except ValueError as error:
                errors.append(str(error))
        for batch in pack_records(pending, limit - overhead, max_records=12):
            process(batch)
        for id_, tags in tags_by_id.items():
            try:
                self.check_documents([indexed[id_]])
                current = read_document(indexed[id_]["name"])
                expected = normalize_tags(reader_source_tags(current["text"]) + tags)
                if current["video_tags"] != expected:
                    update_video_tags(current["name"], tags)
            except ValueError as error:
                errors.append(str(error))
        return tags_by_id

    def compare(self, documents, profiles, key, agent, errors):
        indexed = {profile["id"]: doc for profile, doc in zip(profiles, documents)}
        profile_index = {profile["id"]: profile for profile in profiles}
        jobs = list(comparison_jobs(profiles, self.state["comparisons"], agent[0]["max_input_chars"]))
        def smaller(pairs):
            middle = len(pairs) // 2
            for subset in (pairs[:middle], pairs[middle:]):
                subset_ids = {id_ for pair in subset for id_ in pair}
                wire = [{k: v for k, v in profile_index[id_].items() if k not in ("revision", "all_tags")}
                        for id_ in sorted(subset_ids)]
                process(subset, encode({"documents": wire, "pairs": subset}))
        def process(pairs, payload):
            ids = {id_ for pair in pairs for id_ in pair}
            response = None
            try:
                response = generate(payload, "自动识别重复总结", key, agent,
                                    before_request=lambda: self.check_documents([indexed[id_] for id_ in ids]))
                if response["finish"] == "length" and len(pairs) > 1:
                    smaller(pairs)
                    return
                groups = self.validate_groups(json_result(response), {id_: indexed[id_] for id_ in ids}, allow_overlap=True)
                matches = {}
                for group in groups:
                    for pair in combinations(group["ids"], 2):
                        matches[frozenset(pair)] = {"duplicate": True, "title": group["title"], "reason": group["reason"]}
                with self.lock:
                    for left, right in pairs:
                        cache_key = pair_key(profile_index[left], profile_index[right])
                        self.state["comparisons"][cache_key] = matches.get(frozenset([left, right]), {"duplicate": False})
                    self._save()
            except ValueError as error:
                if response is not None and len(pairs) > 1:
                    smaller(pairs)
                    return
                errors.append(f"对比批次失败: {error}")
        for index, (pairs, payload) in enumerate(jobs, 1):
            self.message = f"API 跨批次比较 {index}/{len(jobs)}，本批 {len(pairs)} 对（优先共同 tag，覆盖所有组合）。"
            process(pairs, payload)
        return conservative_groups(profiles, self.state["comparisons"])

    @staticmethod
    def validate_groups(result, indexed, *, allow_overlap=False):
        groups = result.get("groups")
        if not isinstance(groups, list):
            raise ValueError("API 识别结果缺少 groups 列表。")
        used = set()
        for group in groups:
            if not isinstance(group, dict):
                raise ValueError("API 分组格式错误。")
            ids, title, reason = group.get("ids"), group.get("title"), group.get("reason")
            if (not isinstance(ids, list) or not 2 <= len(ids) <= 100
                    or any(not isinstance(id_, str) or id_ not in indexed or not allow_overlap and id_ in used for id_ in ids)
                    or len(set(ids)) != len(ids)
                    or not isinstance(title, str) or not title.strip() or len(title) > 80
                    or any(ord(char) < 32 for char in title)
                    or not isinstance(reason, str) or not reason.strip() or len(reason) > 800):
                raise ValueError("API 分组含无效/重复 ID、重叠分组或无效标题，本轮不提交合并。")
            used.update(ids)
        return groups

    def finished(self, task, docs, digest):
        result = task.get("result", {})
        output = task.get("saved_path")
        complete = result.get("complete") is True and output and not result.get("save", {}).get("error")
        with self.lock:
            self.state["attempts"][digest] = {"status": "completed" if complete else task["status"],
                                               "output": Path(output).name if output else None}
            if complete:
                for doc in docs:
                    self.state["merged"][source_key(doc)] = Path(output).name
            else:
                self.error = task.get("error") or task.get("warning") or "自动合并未完整保存，请查看任务并按需重试。"
                self.state["last_error"] = self.error
            self._save()
        if complete:
            organize_library(snapshots=(Path(output).name, docs))

    def scan(self):
        with self.lock:
            if self.busy or not self.state["enabled"] or self.storage_failed:
                return self.public()
            self.busy = True
        attempted = False
        try:
            queue = self.queue.state()
            if queue["current"] or queue["pending"]:
                self.message = "等待现有队列完成；暂停的队列需先继续。"
                return self.public()
            organize_library()
            documents = []
            for info in list_documents():
                if info["star"] or info["incomplete"]:
                    continue
                doc = read_document(info["name"])
                if not doc["text"].strip():
                    continue
                with self.lock:
                    merged_output = self.state["merged"].get(source_key(doc))
                if merged_output and self._output_exists(merged_output):
                    continue
                doc["basis"] = info["name"].startswith("合并_") or "合并总结" in reader_source_tags(doc["text"])
                documents.append(doc)
            documents.sort(key=lambda doc: doc["name"].casefold())
            profile_agent, detect_agent, merge_agent = load_agent("profile"), load_agent("detect"), load_agent("merge")
            tag_agent, reduce_agent = load_agent("tags"), load_agent("merge_reduce")
            profile_agent[0]["max_tokens"] = min(profile_agent[0]["max_tokens"], 2048)
            signature = fingerprint(["batched-v3", [source_key(doc) for doc in documents],
                                     profile_agent, detect_agent, merge_agent, tag_agent, reduce_agent])
            with self.lock:
                if signature == self.state["last_scan"]:
                    if not self.error:
                        self.message = "资料无变化，等待新总结或 star 标记变化。"
                    return self.public()
                self.error = ""
            key = effective_key(load_local())
            if documents and not key:
                raise ValueError("请先配置 DeepSeek API Key，自动识别和合并均使用该 API。")
            with self.lock:
                self.state.update(last_scan=signature, last_checked=time.time(), scan_status="running", last_error="")
                self._save()
                attempted = True
            if not documents:
                self.message = "暂无可参与的完整、未 star 的总结。"
                return self.public()
            profiles, ready, errors = [], [], []
            for index, doc in enumerate(documents, 1):
                self.message = f"API 提取内容要点 {index}/{len(documents)}（已有缓存会复用）。"
                try:
                    self.check_documents([doc])
                    profile = self._profile(doc, key, profile_agent)
                    self.check_documents([doc])
                    ready.append(doc)
                    profiles.append({"id": f"D{index}", "title": doc["title"], **profile})
                except ValueError as error:
                    errors.append(f"{doc['name']}: {error}")
            documents = ready
            tags = self.tag_documents(documents, profiles, key, tag_agent, errors)
            indexed = {profile["id"]: doc for profile, doc in zip(profiles, documents)}
            for profile in profiles:
                doc = indexed[profile["id"]]
                all_tags = tags.get(profile["id"], doc["video_tags"])
                profile.update(basis=doc["basis"], video_tags=all_tags)
                # Tag changes reorder candidates, but do not invalidate comparisons of unchanged content.
                profile["revision"] = fingerprint([source_key(doc), profile["title"],
                                                    profile["overview"], profile["claims"], detect_agent])
                # All tags remain in metadata; keep classification hints inside the comparison budget.
                while profile["video_tags"] and len(encode(profile)) > detect_agent[0]["max_input_chars"] // 3:
                    profile["video_tags"] = profile["video_tags"][:-1]
                profile["all_tags"] = all_tags
            groups = self.compare(documents, profiles, key, detect_agent, errors)
            self.error = "；".join(errors[:8]) + (f"；另有 {len(errors) - 8} 项失败" if len(errors) > 8 else "")
            with self.lock:
                self.state["scan_errors"] = errors
                self._save()
            prepared = []
            # Validate all groups before submitting any of them.
            for group in groups:
                docs = [indexed[id_] for id_ in group["ids"]]
                self.check_documents(docs)
                item, digest = prepare_merge([doc["name"] for doc in docs], group["title"], merge_agent, allow_large=True)
                digest = fingerprint([digest, reduce_agent, "batched-v2"])
                self.check_documents(docs)
                with self.lock:
                    attempt = self.state["attempts"].get(digest, {})
                if attempt and (attempt.get("status") != "completed" or attempt.get("output") and
                                self._output_exists(attempt["output"])):
                    continue
                item["automatic"] = True
                prepared.append((item, digest, docs))
            added = 0
            for item, digest, docs in prepared:
                self.check_documents(docs)
                with self.lock:
                    self.state["attempts"][digest] = {"status": "queued", "output": None}
                    self._save()
                submitted = self.queue.submit([item], key, merge_agent, start_if_idle=True,
                    before_request=lambda docs=docs: self.check_documents(docs),
                    on_finished=lambda task, docs=docs, digest=digest: self.finished(task, docs, digest),
                    reduce_agent=reduce_agent,
                    checkpoint=lambda step, produce, digest=digest: self.cached("merge_steps", fingerprint([digest, step]), produce))
                added += len(submitted["added"])
            self.message = f"已自动提交 {added} 组合并。" if added else "本轮未发现新的实质重复组，无需合并。"
        except (ValueError, OSError) as error:
            with self.lock:
                self.error = str(error) if isinstance(error, ValueError) else "无法保存自动合并记录，请检查目录权限。"
                self.message = "本轮已停止；失败不会自动反复请求，可修正后点击重新扫描 / 重试。"
        except Exception:
            with self.lock:
                self.error = "自动合并识别失败，请检查配置、网络或文件。"
                self.message = "本轮已停止，未自动重试。"
        finally:
            with self.lock:
                self.busy = False
                if attempted:
                    self.state.update(scan_status="finished", last_error=self.error)
                    try:
                        self._save()
                    except OSError:
                        self.error = "自动合并记录保存失败，请修复目录权限后重启。"
        return self.public()

    @staticmethod
    def _output_exists(name):
        try:
            document_path(name)
            return True
        except ValueError:
            return False
