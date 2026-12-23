"""Offline checks for built-in conversion, Markdown detection, and the queue."""

import os
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import app
import pipeline
import settings
import task_queue
import reader


def wait_until(predicate):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for queue state")


def api_response(content="## 總結\n學習模型", finish="stop", status=200):
    from unittest.mock import MagicMock
    response = MagicMock(status_code=status)
    response.__enter__.return_value = response
    response.json.return_value = {"choices": [{"message": {"content": content}, "finish_reason": finish}],
                                  "usage": {"total_tokens": 30}}
    return response


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / "output"
        self.output_patch = patch.object(pipeline, "OUTPUT_DIR", self.output)
        self.output_patch.start()
        self.addCleanup(self.output_patch.stop)
        archive_patch = patch.object(reader, "ARCHIVE_FILE", self.root / "archive.local.json")
        archive_patch.start()
        self.addCleanup(archive_patch.stop)

    def test_builtin_conversion_and_summary_file_detection(self):
        source = self.root / "繁體.txt"
        original = "繁體中文與模型學習\r\nDeepSeek 42\n"
        source.write_bytes(b"\xef\xbb\xbf" + original.encode("utf-8"))
        first = pipeline.read_transcript(self.root, source.name)
        self.assertEqual(first["text"], "繁体中文与模型学习\r\nDeepSeek 42\n")
        self.assertEqual(source.read_bytes(), b"\xef\xbb\xbf" + original.encode("utf-8"))
        self.assertFalse(self.output.exists())  # No separate simplified TXT is written.
        self.assertFalse(pipeline.list_transcripts(self.root)[0]["has_summary"])
        saved = pipeline.save_output("总结一", first["title"])
        second = pipeline.save_output("总结二", first["title"])
        self.assertNotEqual(saved["path"], second["path"])
        self.assertEqual(Path(saved["path"]).read_text(encoding="utf-8"), "总结一")
        self.assertEqual(len(pipeline.list_transcripts(self.root)[0]["summary_files"]), 2)
        sibling = self.root / "繁體_1.txt"
        sibling.write_text("同名相似文件", encoding="utf-8")
        indexed = {item["name"]: item for item in pipeline.list_transcripts(self.root)}
        self.assertFalse(indexed[sibling.name]["has_summary"])
        (self.output / "繁體_1.md").write_text("已有手写总结", encoding="utf-8")
        indexed = {item["name"]: item for item in pipeline.list_transcripts(self.root)}
        self.assertTrue(indexed[sibling.name]["has_summary"])
        with self.assertRaises(ValueError):
            pipeline.read_transcript(self.root, "../outside.txt")

    def test_markdown_and_legacy_txt_inputs_skip_generated_summaries(self):
        markdown = self.root / "Markdown文字稿.md"
        original = "# 原文\n\n繁體中文與模型學習\n"
        markdown.write_bytes(original.encode("utf-8"))
        legacy = self.root / "旧稿.txt"
        legacy.write_text("历史文字稿", encoding="utf-8")
        summaries = ["结果.summary.md", "结果.summary.1.md", "结果.summary.partial.md",
                     "结果.summary.partial.1.md"]
        for name in summaries:
            (self.root / name).write_text("已有总结", encoding="utf-8")
        archived = self.root / "归档"
        archived.mkdir()
        (archived / "原始.summary.md").write_text("归档总结", encoding="utf-8")
        self.assertEqual({item["name"] for item in pipeline.list_transcripts(self.root)},
                         {markdown.name, legacy.name})
        item = pipeline.read_transcript(self.root, markdown.name)
        self.assertEqual(item["text"], "# 原文\n\n繁体中文与模型学习\n")
        self.assertEqual(markdown.read_text(encoding="utf-8"), original)
        saved = pipeline.save_output("总结", item["title"])
        self.assertEqual(Path(saved["path"]).name, "Markdown文字稿.summary.md")
        indexed = {item["name"]: item for item in pipeline.list_transcripts(self.root)}
        self.assertTrue(indexed[markdown.name]["has_summary"])
        self.assertEqual(pipeline.read_transcript(self.root, legacy.name)["text"], "历史文字稿")
        for name in summaries + ["../outside.md"]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                pipeline.read_transcript(self.root, name)

    def test_model_payload_uses_prompts_and_preserves_literal_placeholders(self):
        agent = settings.load_agent()
        agent = (agent[0], "system-test", "{title}\n{text}")
        with patch.object(pipeline.requests, "post", return_value=api_response()) as post:
            result = pipeline.summarize("正文 {title}", "标题 {text}", "test-only-key", agent)
        payload = post.call_args.kwargs["json"]
        self.assertEqual(payload["messages"], [{"role": "system", "content": "system-test"},
                                             {"role": "user", "content": "标题 {text}\n正文 {title}"}])
        self.assertFalse(payload["stream"])
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertEqual(result["text"], "## 总结\n学习模型")
        self.assertTrue(Path(result["save"]["path"]).exists())

    def test_long_summary_tag_is_saved_and_detected(self):
        source = self.root / "长视频.txt"
        source.write_text("文字稿", encoding="utf-8")
        content = "标签：#长视频\n\n## 中文总结\n三个阅读层次\n\n## English Summary\nThree reading levels"
        with patch.object(pipeline.requests, "post", return_value=api_response(content)):
            result = pipeline.summarize("正文", source.stem, "test-only-key", settings.load_agent())
        self.assertTrue(result["complete"])
        self.assertFalse(result["warning"])
        self.assertEqual(Path(result["save"]["path"]).read_text(encoding="utf-8"), content + "\n")
        self.assertTrue(pipeline.list_transcripts(self.root)[0]["has_summary"])

    def test_incomplete_result_is_saved_separately_and_api_errors_do_not_save(self):
        source = self.root / "标题.txt"
        source.write_text("文字稿", encoding="utf-8")
        content = "标签：#长视频\n\n## 中文总结\n已生成的内容"
        with patch.object(pipeline.requests, "post", return_value=api_response(content, finish="length")):
            result = pipeline.summarize("正文", source.stem, "test-only-key", settings.load_agent())
            second = pipeline.summarize("正文", source.stem, "test-only-key", settings.load_agent())
        self.assertFalse(result["complete"])
        self.assertTrue(result["warning"])
        self.assertIn("已自动保存", result["warning"])
        saved = Path(result["save"]["path"])
        self.assertEqual(saved.name, "标题.summary.partial.md")
        self.assertEqual(Path(second["save"]["path"]).name, "标题.summary.partial.1.md")
        self.assertEqual(saved.read_text(encoding="utf-8"), result["text"] + "\n")
        self.assertIn("未完整生成 / Incomplete", result["text"])
        self.assertTrue(result["text"].endswith(content))
        listed = pipeline.list_transcripts(self.root)[0]
        self.assertFalse(listed["has_summary"])
        self.assertEqual(len(listed["partial_summary_files"]), 2)
        pipeline.save_output("完整总结", source.stem)
        listed = pipeline.list_transcripts(self.root)[0]
        self.assertTrue(listed["has_summary"])
        self.assertEqual(len(listed["summary_files"]), 1)
        before = sorted(self.output.iterdir())
        with patch.object(pipeline.requests, "post", return_value=api_response(status=401)) as post:
            with self.assertRaisesRegex(ValueError, "API Key"):
                pipeline.summarize("正文", "标题", "test-only-key", settings.load_agent())
            self.assertEqual(post.call_count, 1)
        self.assertEqual(sorted(self.output.iterdir()), before)

    def test_web_flow_and_key_is_not_returned(self):
        source = self.root / "example.md"
        source.write_text("模型與學習", encoding="utf-8")
        with patch.object(settings, "LOCAL_FILE", self.root / "settings.local.json"), \
             patch.object(app, "tasks", task_queue.TaskQueue()), \
             patch.dict(os.environ, {"DEEPSEEK_API_KEY": ""}), \
             patch.object(pipeline.requests, "post", return_value=api_response()) as post:
            client = app.app.test_client()
            headers = {"X-Summary-Token": app.app.config["LOCAL_TOKEN"]}
            self.assertEqual(client.post("/api/queue", json={"names": [source.name]}).status_code, 403)
            saved = client.post("/api/settings", json={"source_dir": str(self.root), "api_key": "test-only-key"}, headers=headers)
            self.assertNotIn("test-only-key", saved.get_data(as_text=True))
            started = client.post("/api/summarize", json={"name": source.name}, headers=headers)
            self.assertEqual(started.status_code, 202)
            wait_until(lambda: not app.tasks.worker_active)
            state = client.get("/api/queue", headers=headers).get_json()
            task = client.get('/api/tasks/' + state["recent"][0]["id"], headers=headers).get_json()
            self.assertEqual(task["status"], "completed")
            self.assertIn("模型与学习", post.call_args.kwargs["json"]["messages"][1]["content"])
            self.assertNotIn("test-only-key", str(task))
            self.assertNotIn("test-only-key", str(state))
            self.assertTrue(Path(task["result"]["save"]["path"]).exists())
            files = client.get("/api/files", headers=headers).get_json()["files"]
            self.assertTrue(files[0]["has_summary"])
            queued = client.post("/api/queue", json={"names": [source.name]}, headers=headers).get_json()
            self.assertTrue(queued["queue"]["paused"])
            self.assertEqual(len(queued["queue"]["pending"]), 1)
            self.assertEqual(client.get("/api/files", headers=headers).get_json()["files"][0]["queue_status"], "queued")
            duplicate = client.post("/api/queue", json={"names": [source.name]}, headers=headers).get_json()
            self.assertEqual(duplicate["skipped"], [source.name])
            removed = client.post('/api/queue/' + queued["added"][0] + '/remove', json={}, headers=headers)
            self.assertEqual(removed.get_json()["pending"], [])
            source.write_text("字" * 60001, encoding="utf-8")
            oversized = client.post("/api/queue", json={"names": [source.name]}, headers=headers)
            self.assertEqual(oversized.status_code, 202)
            self.assertEqual(len(oversized.get_json()["added"]), 1)
            client.post("/api/settings", json={"clear_key": True}, headers=headers)
            missing = client.post("/api/summarize", json={"name": source.name}, headers=headers)
            self.assertEqual(missing.status_code, 400)

    def test_long_transcript_passes_cumulative_context_and_preserves_section_boundaries(self):
        agent = settings.load_agent()
        agent[0]["max_input_chars"] = 480
        agent = (agent[0], agent[1], "{title}\n{text}")
        sections = [f"## 主题 {i}\n\n" + f"证据 {i}、限定条件和相关说明。\n" * 14 + "\n"
                    for i in range(1, 4)]
        calls = []

        def response(*args, **kwargs):
            system, user = kwargs["json"]["messages"]
            raw = user["content"].rsplit("\n", 1)[-1]
            self.assertLessEqual(len(raw), 480)
            data = json.loads(raw)
            number = len(calls) + 1
            self.assertEqual(data["part"], number)
            self.assertEqual(data["previous_summary"], f"累计到 Part {number - 1}" if number > 1 else "")
            self.assertEqual(data["parts"][0]["markdown"], sections[number - 1])
            calls.append(data)
            if number < len(sections):
                return api_response(f"累计到 Part {number}")
            self.assertIn("输出须覆盖整篇", system["content"])
            return api_response("## 中文总结\n全篇要点\n\n## English Summary\nAll sections.")

        with patch.object(pipeline.requests, "post", side_effect=response):
            result = pipeline.summarize("".join(sections), "长稿", "test-only-key", agent)

        self.assertEqual(len(calls), 3)
        self.assertEqual(result["usage"]["total_tokens"], 90)
        self.assertTrue(result["complete"])
        self.assertEqual(len(list(self.output.glob("*.md"))), 1)

    def test_queue_pause_resume_snapshot_and_failure_continuation(self):
        queue = task_queue.TaskQueue()
        entered, release = threading.Event(), threading.Event()
        calls = []
        agent = settings.load_agent()
        original_model = agent[0]["model"]
        inputs = [{"title": name, "source_name": name + ".txt", "source_path": str(self.root / (name + ".txt")),
                   "text": "文字 " + name} for name in ("first", "second", "third")]

        def fake_summary(text, title, key, snapshot):
            calls.append((title, snapshot[0]["model"], text))
            if title == "first":
                entered.set()
                if not release.wait(2):
                    raise AssertionError("Test did not release first task")
            if title == "second":
                raise ValueError("test failure")
            return {"text": title, "warning": "", "save": {"path": "/test/summary.md", "error": None}}

        with patch.object(task_queue, "summarize", side_effect=fake_summary):
            queue.submit(inputs[:2], "test-only-key", agent)
            agent[0]["model"] = "changed-after-enqueue"
            inputs[0]["text"] = "changed-after-enqueue"
            queue.start()
            self.assertTrue(entered.wait(1))
            queue.pause()
            queue.submit(inputs[2:], "test-only-key", agent)
            release.set()
            wait_until(lambda: not queue.worker_active)
            self.assertEqual([item["title"] for item in queue.state()["pending"]], ["second", "third"])
            self.assertEqual(calls, [("first", original_model, "文字 first")])
            queue.start()
            wait_until(lambda: not queue.worker_active)
            self.assertEqual([call[0] for call in calls], ["first", "second", "third"])
            self.assertEqual([task["status"] for task in reversed(queue.state()["recent"])], ["completed", "failed", "completed"])
            self.assertFalse(queue.state()["pending"])
            self.assertNotIn("test-only-key", str(queue.state()))


if __name__ == "__main__":
    unittest.main()
