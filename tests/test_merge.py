"""Offline checks for API-based automatic grouping and star protection."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import app
import auto_merge
import merge
import pipeline
import reader
import settings
import task_queue
from test_pipeline import api_response, wait_until


class AutomaticMergeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.queue = task_queue.TaskQueue()
        for module, field, value in ((reader, "OUTPUT_DIR", self.root), (pipeline, "OUTPUT_DIR", self.root),
                                     (reader, "STATE_FILE", self.root / "reader.local.json"),
                                     (reader, "ARCHIVE_FILE", self.root / "archive.local.json"),
                                     (settings, "LOCAL_FILE", self.root / "settings.local.json"),
                                     (app, "tasks", self.queue)):
            patcher = patch.object(module, field, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        settings.LOCAL_FILE.write_text(json.dumps({"source_dir": str(self.root), "api_key": "test-only-key"}), encoding="utf-8")
        self.manager = auto_merge.AutoMerge(self.queue, self.root / "auto_merge.local.json")
        patcher = patch.object(app, "auto_merger", self.manager)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.files = [self.write("A.summary.md", "## 中文总结\n共同机制甲与证据一\n\n## English Summary\nShared mechanism."),
                      self.write("B.summary.md", "## 中文总结\n共同机制甲与独有条件乙")]
        self.groups = [{"title": "共同机制", "ids": ["D1", "D2"], "reason": "重复论述机制甲"}]
        self.finish = "stop"
        self.addCleanup(self.wait)

    def write(self, name, text):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path

    def response(self, *args, **kwargs):
        system = kwargs["json"]["messages"][0]["content"]
        if system.startswith("你负责从视频总结"):
            return api_response(json.dumps({"overview": "机制甲的适用条件", "claims": ["共同结论与独有证据"]}, ensure_ascii=False))
        if system.startswith("你负责为视频内容"):
            payload = json.loads(kwargs["json"]["messages"][1]["content"].rsplit("\n", 1)[-1])
            return api_response(json.dumps({"documents": [{"id": doc["id"], "tags": ["机制甲", "研究方法"]} for doc in payload["documents"]]}, ensure_ascii=False))
        if system.startswith("你负责识别一批"):
            return api_response(json.dumps({"groups": self.groups}, ensure_ascii=False))
        return api_response("## 中文总结\n共同机制 [S1]，独有证据 [S2]\n\n## English Summary\nMerged findings.", self.finish)

    def wait(self):
        wait_until(lambda: not self.queue.worker_active)

    def test_automatic_detection_merge_save_star_exclusion_and_restart_dedup(self):
        protected = self.write("Star.summary.md", "收藏内容不能参与识别")
        self.write("Partial.summary.partial.md", "未完整内容")
        self.write("合并_已有.summary.md", "标签：#合并总结\n之前的产物")
        reader.update_marks(protected.name, {"star": True})
        reader.update_marks(self.files[0].name, {"read": True, "tags": ["Agent"]})
        original = [p.read_bytes() for p in self.files + [protected]]
        marks = reader.STATE_FILE.read_bytes()
        with patch.object(pipeline.requests, "post", side_effect=self.response) as post:
            state = self.manager.scan()
            self.assertFalse(state["error"], state)
            self.wait()
            self.assertEqual(post.call_count, 6)  # Three profiles (including basis), tags, detection, merge.
            self.assertNotIn(protected.name, str(post.call_args_list))
            self.assertNotIn("未完整内容", str(post.call_args_list))
            task = self.queue.state()["recent"][0]
            self.assertTrue(task["automatic"])
            self.assertEqual(task["status"], "completed")
            saved = Path(task["saved_path"])
            self.assertIn("标签：#合并总结", saved.read_text(encoding="utf-8"))
            self.assertIn("合并来源 / Sources", saved.read_text(encoding="utf-8"))
            self.assertEqual([reader.document_path(p.name).read_bytes() for p in self.files + [protected]], original)
            self.assertEqual(reader.read_document(self.files[0].name)["manual_tags"], ["Agent"])
            self.assertTrue(reader.read_document(self.files[0].name)["read"])
            self.assertEqual(reader.read_document(self.files[0].name)["video_tags"], ["机制甲", "研究方法"])
            self.assertNotIn("test-only-key", str(self.manager.public()) + self.manager.path.read_text(encoding="utf-8"))
            self.manager.scan()
            after_basis_index = post.call_count
            restarted = auto_merge.AutoMerge(self.queue, self.manager.path)
            restarted.scan()
            self.assertEqual(post.call_count, after_basis_index)
            self.assertEqual(restarted.public()["merged_sources"], 2)
            saved.unlink()
            restarted.scan()
            self.wait()
            self.assertEqual(post.call_count, after_basis_index + 1)  # Cached matches; only merge again.

    def test_no_overlap_uses_api_and_unchanged_profiles_are_cached(self):
        self.groups = []
        with patch.object(pipeline.requests, "post", side_effect=self.response) as post:
            self.manager.scan()
            self.assertEqual(post.call_count, 4)
            self.assertFalse(self.queue.state()["recent"])
            self.manager.scan()
            self.assertEqual(post.call_count, 4)
            self.write("C.summary.md", "主题相近但内容不同")
            self.manager.scan()
            self.assertEqual(post.call_count, 7)  # Only C profile + C tags + two new comparisons.
            reader.update_marks(self.files[0].name, {"star": True})
            self.manager.scan()
            self.assertEqual(post.call_count, 7)  # Every remaining comparison is cached; star causes no new request.
            last_input = post.call_args.kwargs["json"]["messages"][1]["content"]
            self.assertNotIn("A.summary.md", last_input)

    def test_star_set_while_waiting_for_model_lock_prevents_merge_request(self):
        with patch.object(pipeline.requests, "post", side_effect=self.response) as post:
            # Hold the shared request lock only when the merge is about to enter it.
            original_submit = self.queue.submit
            def submit(*args, **kwargs):
                pipeline.model_lock.acquire()
                try:
                    response = original_submit(*args, **kwargs)
                    wait_until(lambda: self.queue.state()["current"] is not None)
                    reader.update_marks(self.files[0].name, {"star": True})
                finally:
                    pipeline.model_lock.release()
                return response
            with patch.object(self.queue, "submit", side_effect=submit):
                self.manager.scan()
            self.wait()
            self.assertEqual(post.call_count, 4)
            task = self.queue.state()["recent"][0]
            self.assertIn("star", task["error"])
            self.assertFalse(task.get("saved_path"))
            self.assertFalse(self.manager.state["merged"])

    def test_star_changed_during_profile_blocks_detection(self):
        original = self.response
        def star_during_request(*args, **kwargs):
            response = original(*args, **kwargs)
            reader.update_marks(self.files[0].name, {"star": True})
            return response
        with patch.object(pipeline.requests, "post", side_effect=star_during_request) as post:
            state = self.manager.scan()
            self.assertIn("star", state["error"])
            self.assertEqual(post.call_count, 3)  # A already in flight; B profile and tags, no detection.
            self.assertFalse(self.queue.state()["pending"])
            self.manager.scan()
            self.assertEqual(post.call_count, 3)

    def test_invalid_group_response_is_atomic_and_not_automatically_retried(self):
        self.groups = [{"title": "valid", "ids": ["D1", "D2"], "reason": "same"},
                       {"title": "invalid", "ids": ["D1", "unknown"], "reason": "bad"}]
        with patch.object(pipeline.requests, "post", side_effect=self.response) as post:
            state = self.manager.scan()
            self.assertTrue(state["error"])
            self.assertFalse(self.queue.state()["pending"])
            self.assertFalse(self.queue.state()["recent"])
            self.assertEqual(post.call_count, 4)
            again = self.manager.scan()
            self.assertTrue(again["error"])
            self.assertEqual(post.call_count, 4)
            with patch.object(self.manager, "start"):
                self.manager.configure(True, retry=True)
            self.groups = []
            self.manager.scan()
            self.assertEqual(post.call_count, 5)  # Retry failed comparison only.

    def test_truncated_merge_keeps_sources_eligible_but_does_not_retry_loop(self):
        self.finish = "length"
        with patch.object(pipeline.requests, "post", side_effect=self.response) as post:
            self.manager.scan()
            self.wait()
            task = self.queue.state()["recent"][0]
            self.assertEqual(task["status"], "attention")
            self.assertIn(".summary.partial.md", task["saved_path"])
            self.assertFalse(self.manager.state["merged"])
            self.manager.scan()
            self.assertEqual(post.call_count, 5)
            self.assertEqual(len(self.queue.state()["recent"]), 1)
            self.finish = "stop"
            with patch.object(self.manager, "start"):
                self.manager.configure(True, retry=True)
            self.manager.scan()
            self.wait()
            self.assertEqual(post.call_count, 6)
            self.assertEqual(len(self.manager.state["merged"]), 2)

    def test_paused_existing_queue_and_closed_automatic_mode_make_no_requests(self):
        dummy = {"title": "waiting", "source_name": "waiting.txt", "source_path": "waiting", "text": "waiting"}
        self.queue.submit([dummy], "test-only-key", settings.load_agent())
        with patch.object(pipeline.requests, "post") as post:
            self.manager.scan()
            post.assert_not_called()
            self.assertTrue(self.queue.state()["paused"])
            with patch.object(self.manager, "start"):
                self.manager.configure(False)
            self.queue.remove(self.queue.state()["pending"][0]["id"])
            self.manager.scan()
            post.assert_not_called()
            restarted = auto_merge.AutoMerge(self.queue, self.manager.path)
            self.assertFalse(restarted.public()["enabled"])

    def test_profile_accepts_eleven_claims_within_budget(self):
        doc = reader.read_document(self.files[0].name)
        profile = {"overview": "重复请求的缓存收益", "claims": [f"测试条件 {i}" for i in range(11)]}
        with patch.object(pipeline.requests, "post", return_value=api_response(json.dumps(profile))) as post:
            agent = settings.load_agent("profile")
            self.assertEqual(self.manager._profile(doc, "test-only-key", agent), profile)
            self.assertEqual(self.manager._profile(doc, "test-only-key", agent), profile)
            post.assert_called_once()
        with self.assertRaisesRegex(ValueError, "超过 2000 字符预算"):
            auto_merge.AutoMerge.validate_profile({**profile, "claims": ["结论" * 1000]})

    def test_profile_json_limits_missing_key_and_local_api(self):
        with patch.object(pipeline.requests, "post", return_value=api_response("not json")) as post:
            self.assertTrue(self.manager.scan()["error"])
            self.manager.scan()
            self.assertEqual(post.call_count, 2)
        agent = settings.load_agent("merge")
        agent[0]["max_input_chars"] = 1
        with self.assertRaisesRegex(ValueError, "不会截断"):
            merge.prepare_merge([p.name for p in self.files], "", agent)
        reader.update_marks(self.files[0].name, {"star": True})
        with self.assertRaisesRegex(ValueError, "star"):
            merge.prepare_merge([p.name for p in self.files], "", settings.load_agent("merge"))
        client = app.app.test_client()
        headers = {"X-Summary-Token": app.app.config["LOCAL_TOKEN"]}
        self.assertEqual(client.get("/api/merge/automatic").status_code, 403)
        self.assertEqual(client.get("/api/merge/automatic", headers=headers).status_code, 200)
        with patch.object(self.manager, "start"):
            self.assertEqual(client.post("/api/merge/automatic", json={"enabled": False}, headers=headers).status_code, 200)
            self.assertEqual(client.post("/api/merge/automatic", json={"enabled": "yes"}, headers=headers).status_code, 400)
        self.assertEqual(client.post("/api/merge/preview", json={}, headers=headers).status_code, 404)


    def seed_profiles(self, docs):
        agent = settings.load_agent("profile")
        agent[0]["max_tokens"] = min(agent[0]["max_tokens"], 2048)
        for path in docs:
            doc = reader.read_document(path.name)
            cache_key = auto_merge.fingerprint([auto_merge.source_key(doc), doc["title"], agent])
            self.manager.state["profiles"][cache_key] = {"overview": "具体机制与限定条件" * 15,
                "claims": [("关键结论和证据" * 20)[:160] for _ in range(4)]}

    def test_84_cached_profiles_over_limit_cover_every_cross_batch_pair(self):
        for path in self.files:
            path.unlink()
        docs = [self.write(f"V{i:03}.summary.md", f"完整内容 {i}") for i in range(84)]
        self.seed_profiles(docs)
        requests = []
        seen = set()
        def response(*args, **kwargs):
            system = kwargs["json"]["messages"][0]["content"]
            if system.startswith("你负责从视频总结"):
                self.fail("Existing 84 profiles must be reused")
            if system.startswith("你负责为视频内容"):
                payload = json.loads(kwargs["json"]["messages"][1]["content"].rsplit("\n", 1)[-1])
                return api_response(json.dumps({"documents": [{"id": d["id"], "tags": [f"独立关键词{d['id']}"]} for d in payload["documents"]]}, ensure_ascii=False))
            if system.startswith("你负责识别一批"):
                payload = json.loads(kwargs["json"]["messages"][1]["content"].rsplit("\n", 1)[-1])
                self.assertLessEqual(len(auto_merge.encode(payload)), 60000)
                requests.append(payload)
                for pair in payload["pairs"]:
                    frozen = frozenset(pair)
                    self.assertNotIn(frozen, seen)
                    seen.add(frozen)
                groups = []
                if frozenset(["D1", "D84"]) in [frozenset(pair) for pair in payload["pairs"]]:
                    groups = [{"title": "跨批次重复", "ids": ["D1", "D84"], "reason": "跨批次的具体机制重叠"}]
                return api_response(json.dumps({"groups": groups}, ensure_ascii=False))
            return api_response("## 中文总结\n跨批次机制 [S1] [S2]\n\n## English Summary\nCross batch.")
        with patch.object(pipeline.requests, "post", side_effect=response):
            state = self.manager.scan()
            self.wait()
        self.assertFalse(state["error"], state)
        self.assertGreater(len(requests), 1)
        self.assertEqual(len(seen), 84 * 83 // 2)
        self.assertEqual(len(self.manager.state["comparisons"]), len(seen))
        sources = self.queue.state()["recent"][0]["sources"]
        self.assertEqual({s["name"] for s in sources}, {docs[0].name, docs[-1].name})
        self.assertTrue(all(reader.read_document(path.name)["video_tags"] for path in docs))

    def test_failed_comparison_batch_resumes_only_missing_pairs_after_restart(self):
        for path in self.files:
            path.unlink()
        docs = [self.write(f"F{i}.summary.md", f"内容 {i}") for i in range(7)]
        self.seed_profiles(docs)
        original_load = auto_merge.load_agent
        def agent(kind):
            result = original_load(kind)
            if kind == "detect":
                result[0]["max_input_chars"] = 4000
            return result
        comparison_calls = []
        def response(*args, **kwargs):
            if kwargs["json"]["messages"][0]["content"].startswith("你负责识别一批"):
                comparison_calls.append(kwargs["json"])
                if len(comparison_calls) == 1:
                    return api_response(status=429)
                return api_response('{"groups":[]}')
            return self.response(*args, **kwargs)
        with patch.object(auto_merge, "load_agent", side_effect=agent), patch.object(pipeline.requests, "post", side_effect=response) as post:
            self.assertIn("429", self.manager.scan()["error"])
            self.assertEqual(len(self.manager.state["comparisons"]), 20)
            calls = post.call_count
            restarted = auto_merge.AutoMerge(self.queue, self.manager.path)
            with patch.object(restarted, "start"):
                restarted.configure(True, retry=True)
            self.assertFalse(restarted.scan()["error"])
            self.assertEqual(post.call_count, calls + 1)
            self.assertEqual(len(restarted.state["comparisons"]), 21)

    def test_long_document_profile_keeps_all_fragments_and_reuses_checkpoint(self):
        text = ("具体机制、证据与限定条件，英文 explanation。\n" * 300)
        self.files[0].write_text(text, encoding="utf-8")
        doc = reader.read_document(self.files[0].name)
        agent = settings.load_agent("profile")
        agent[0]["max_input_chars"] = 1000
        fragments = []
        def response(*args, **kwargs):
            payload = json.loads(kwargs["json"]["messages"][1]["content"].rsplit("\n", 1)[-1])
            self.assertLessEqual(len(auto_merge.encode(payload)), 1000)
            fragments.extend(record["markdown"] for record in payload if not record["markdown"].startswith("{"))
            return self.response(*args, **kwargs)
        with patch.object(pipeline.requests, "post", side_effect=response) as post:
            profile = self.manager._profile(doc, "test-only-key", agent)
            self.assertEqual("".join(fragments), doc["text"])
            calls = post.call_count
            self.assertGreater(calls, 1)
            self.assertEqual(self.manager._profile(doc, "test-only-key", agent), profile)
            self.assertEqual(post.call_count, calls)

    def test_long_merge_checkpoint_resume_and_source_provenance(self):
        for index, path in enumerate(self.files):
            path.write_text((f"重要证据和机制 {index}。\n" * 300), encoding="utf-8")
        agent = settings.load_agent("merge")
        agent[0]["max_input_chars"] = 1200
        reducer = settings.load_agent("merge_reduce")
        reducer[0]["max_input_chars"] = 1200
        item, _ = merge.prepare_merge([p.name for p in self.files], "长组合", agent, allow_large=True)
        requested = []
        failed = False
        def response(*args, **kwargs):
            nonlocal failed
            system = kwargs["json"]["messages"][0]["content"]
            text = kwargs["json"]["messages"][1]["content"].rsplit("\n", 1)[-1]
            self.assertLessEqual(len(text), 1200)
            requested.append(text)
            payload = json.loads(text)
            number = payload["part"]
            self.assertEqual(payload["previous_summary"], f"累计至 Part {number - 1}" if number > 1 else "")
            if system == reducer[1]:
                if number == 2 and not failed:
                    failed = True
                    return api_response(status=429)
                return api_response(f"累计至 Part {number}")
            return api_response("## 中文总结\n证据融合 [S1] [S2]\n\n## English Summary\nEvidence combined.")
        checkpoint = lambda step, produce: self.manager.cached("merge_steps", step, produce)
        with patch.object(pipeline.requests, "post", side_effect=response):
            with self.assertRaisesRegex(ValueError, "429"):
                pipeline.summarize(item["text"], item["title"], "test-only-key", agent, sources=item["sources"], reduce_agent=reducer, checkpoint=checkpoint)
            first = requested[0]
            result = pipeline.summarize(item["text"], item["title"], "test-only-key", agent, sources=item["sources"], reduce_agent=reducer, checkpoint=checkpoint)
            self.assertEqual(requested.count(first), 1)
        self.assertTrue(result["complete"])
        saved = Path(result["save"]["path"]).read_text(encoding="utf-8")
        for path in self.files:
            self.assertIn(path.name.replace(".", "\\."), saved)
        original = {s["id"]: reader.read_document(s["name"])["text"] for s in item["sources"]}
        collected = {id_: {} for id_ in original}
        for payload in set(requested):
            for part in json.loads(payload)["parts"]:
                if part.get("id") in collected:
                    collected[part["id"]][part.get("offset", 0)] = part["markdown"]
        for id_, parts in collected.items():
            self.assertEqual("".join(parts[i] for i in sorted(parts)), original[id_])


if __name__ == "__main__":
    unittest.main()
