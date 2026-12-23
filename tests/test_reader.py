"""Reading marks survive refreshes without changing Markdown files."""

import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import app
import reader
import start


class ReaderTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.output = self.root / "summaries"
        self.output.mkdir()
        for module, attribute, value in ((reader, "OUTPUT_DIR", self.output),
                                         (reader, "ARCHIVE_FILE", self.root / "archive.local.json"),
                                         (reader, "STATE_FILE", self.root / "reader.local.json")):
            patcher = patch.object(module, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.file = self.output / "测试.summary.md"
        self.text = "标签：#长视频\n\n## 中文总结\n\n**核心**\n\n- 条目\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n```python\nprint('ok')\n```\n\n## English Summary\nDetails.\n"
        self.file.write_text(self.text, encoding="utf-8")

    def test_rendering_source_tag_and_reading_do_not_change_marks(self):
        doc = reader.read_document(self.file.name)
        self.assertFalse(doc["read"])
        self.assertFalse(doc["star"])
        self.assertEqual(doc["tags"], ["长视频"])
        for fragment in ("<table>", "<strong>核心</strong>", "<li>条目</li>", "language-python", 'id="section-1"'):
            self.assertIn(fragment, doc["html"])
        self.assertEqual(len(doc["outline"]), 2)
        self.assertFalse(reader.STATE_FILE.exists())
        self.assertEqual(self.file.read_text(encoding="utf-8"), self.text)

    def test_marks_are_persistent_independent_and_can_be_cleared(self):
        reader.update_marks(self.file.name, {"read": True})
        reader.update_marks(self.file.name, {"star": True})
        reader.update_marks(self.file.name, {"tags": ["#长视频", " Agent ", "agent"]})
        doc = reader.read_document(self.file.name)
        self.assertTrue(doc["read"])
        self.assertTrue(doc["star"])
        self.assertEqual(doc["tags"], ["长视频", "Agent"])
        self.assertTrue(json.loads(reader.STATE_FILE.read_text(encoding="utf-8"))["documents"][self.file.name]["read"])
        new_version = self.output / "测试.summary.1.md"
        new_version.write_text(self.text, encoding="utf-8")
        self.assertFalse(reader.read_document(new_version.name)["read"])
        self.assertFalse(reader.read_document(new_version.name)["star"])
        partial = self.output / "测试.summary.partial.md"
        partial.write_text(self.text, encoding="utf-8")
        self.assertTrue(reader.read_document(partial.name)["incomplete"])
        reader.update_marks(self.file.name, {"read": False, "star": False, "tags": []})
        doc = reader.read_document(self.file.name)
        self.assertEqual((doc["read"], doc["star"], doc["tags"]), (False, False, ["长视频"]))
        self.assertEqual(self.file.read_text(encoding="utf-8"), self.text)

    def test_concurrent_field_updates_and_invalid_state_preservation(self):
        workers = [threading.Thread(target=reader.update_marks, args=(self.file.name, marks))
                   for marks in ({"read": True}, {"star": True})]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        doc = reader.read_document(self.file.name)
        self.assertTrue(doc["read"] and doc["star"])
        reader.STATE_FILE.write_text("broken JSON", encoding="utf-8")
        with self.assertRaises(ValueError):
            reader.update_marks(self.file.name, {"read": False})
        self.assertEqual(reader.STATE_FILE.read_text(encoding="utf-8"), "broken JSON")

    def test_local_api_validation_and_raw_html_safety(self):
        self.file.write_text('<script>alert(1)</script>\n\n[unsafe](javascript:alert(1))\n\n<img src=x onerror=alert(1)>', encoding="utf-8")
        client = app.app.test_client()
        headers = {"X-Summary-Token": app.app.config["LOCAL_TOKEN"]}
        self.assertEqual(client.get("/reader").status_code, 200)
        self.assertEqual(client.post("/api/library/metadata", json={"name": self.file.name, "read": True}).status_code, 403)
        self.assertEqual(client.get("/api/library").status_code, 403)
        rendered = client.get("/api/library/document", query_string={"name": self.file.name}, headers=headers).get_json()["html"]
        self.assertNotIn("<script>", rendered)
        self.assertNotIn("<img", rendered)
        self.assertNotIn('href="javascript:', rendered)
        for payload in ({"name": "../outside.md", "read": True},
                        {"name": self.file.name, "read": "true"},
                        {"name": self.file.name, "tags": ["a\nb"]},
                        {"name": self.file.name, "tags": ["x" * 41]},
                        {"name": self.file.name, "unknown": True}):
            self.assertEqual(client.post("/api/library/metadata", json=payload, headers=headers).status_code, 400)
        self.assertFalse(reader.STATE_FILE.exists())
        saved = client.post("/api/library/metadata", json={"name": self.file.name, "read": True, "star": True, "tags": ["RL"]}, headers=headers)
        self.assertEqual(saved.status_code, 200)
        listed = client.get("/api/library", headers=headers).get_json()["documents"][0]
        self.assertEqual((listed["read"], listed["star"], listed["tags"]), (True, True, ["RL"]))

    def test_hundreds_of_separate_manual_and_video_tags_preserve_other_marks(self):
        manual = [f"个人分类{i}" for i in range(150)]
        video = [f"视频关键词{i}" for i in range(180)]
        reader.update_marks(self.file.name, {"read": True, "star": True, "manual_tags": manual})
        reader.update_video_tags(self.file.name, video)
        doc = reader.read_document(self.file.name)
        self.assertEqual(doc["manual_tags"], manual)
        self.assertEqual(doc["video_tags"], ["长视频"] + video)
        self.assertTrue(doc["read"] and doc["star"])
        reader.update_marks(self.file.name, {"manual_tags": ["我的新分类"]})
        self.assertEqual(reader.read_document(self.file.name)["video_tags"], ["长视频"] + video)
        client = app.app.test_client()
        headers = {"X-Summary-Token": app.app.config["LOCAL_TOKEN"]}
        self.assertEqual(client.post("/api/library/metadata", json={"name": self.file.name, "video_tags": []}, headers=headers).status_code, 400)
        self.assertEqual(self.file.read_text(encoding="utf-8"), self.text)

    def test_launcher_prefers_chrome_and_can_fall_back(self):
        with patch.object(start, "chrome_path", return_value=Path("chrome.exe")), \
             patch.object(start.webbrowser, "BackgroundBrowser") as browser, \
             patch.object(start.webbrowser, "open", return_value=True) as fallback:
            browser.return_value.open.return_value = True
            start.open_page()
            browser.return_value.open.assert_called_once_with(start.URL, new=2)
            fallback.assert_not_called()
            browser.return_value.open.side_effect = OSError("not available")
            start.open_page()
            fallback.assert_called_once_with(start.URL, new=2)


if __name__ == "__main__":
    unittest.main()
