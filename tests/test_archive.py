"""Sources move once; their stable links, bytes and reading marks survive."""

import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import app
import archive
import pipeline
import reader


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "summaries"
        self.root.mkdir()
        self.clock = 1000000000
        for module, field, value in ((reader, "OUTPUT_DIR", self.root),
                                     (reader, "STATE_FILE", Path(self.temp.name) / "reader.local.json"),
                                     (reader, "ARCHIVE_FILE", Path(self.temp.name) / "archive.local.json"),
                                     (pipeline, "OUTPUT_DIR", self.root)):
            patcher = patch.object(module, field, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.a = self.write("原始[A]_一.summary.md", "## 中文总结\n独有证据甲\n\n## English Summary\nEvidence A.")
        self.b = self.write("原始二.summary.md", "## 中文总结\n独有条件乙")

    def write(self, name, text):
        path = self.root / name
        path.write_bytes(text.encode("utf-8"))
        self.clock += 1000000000
        os.utime(path, ns=(self.clock, self.clock))
        return path

    def merge(self, name, sources, partial=False):
        def escape(value):
            return re.sub(r"([\\`*_{}\[\]()#+.!<>|])", r"\\\1", value)
        text = ("> **未完整生成 / Incomplete**\n\n" if partial else "") + "标签：#合并总结\n\n## 中文总结\n融合后的最终内容\n\n## English Summary\nMerged content."
        text += "\n\n## 合并来源 / Sources\n\n" + "\n".join(f"- [S{i}] {escape(source)}" for i, source in enumerate(sources, 1))
        return self.write(name, text)

    def test_archive_links_marks_and_existing_transcript_detection(self):
        reader.update_marks(self.a.name, {"read": True, "star": True, "manual_tags": ["我的分类"]})
        reader.update_video_tags(self.a.name, ["视频关键词"])
        original = {path.name: path.read_bytes() for path in (self.a, self.b)}
        final = self.merge("合并_最终主题.summary.md", [self.a.name, self.b.name])
        self.assertEqual(reader.organize_library()["archived"], 2)
        self.assertEqual([d["name"] for d in reader.list_documents()], [final.name])
        for name, raw in original.items():
            path = reader.document_path(name)
            self.assertEqual(path.parent.name, "合并_最终主题")
            self.assertEqual(path.read_bytes(), raw)
        doc = reader.read_document(self.a.name)
        self.assertTrue(doc["read"] and doc["star"])
        self.assertEqual(doc["manual_tags"], ["我的分类"])
        self.assertEqual(doc["video_tags"], ["视频关键词"])
        reader.update_marks(self.a.name, {"manual_tags": ["补充分类"]})
        self.assertEqual(reader.read_document(self.a.name)["manual_tags"], ["补充分类"])
        merged = reader.read_document(final.name)
        self.assertEqual({d["name"] for d in merged["originals"]}, set(original))
        self.assertEqual(merged["archive_folder"], "合并_最终主题")
        self.assertNotIn("合并来源 / Sources", merged["html"])
        self.assertIn("合并来源 / Sources", merged["text"])
        self.assertEqual(doc["parents"][0]["name"], final.name)
        (self.root / self.a.name.replace(".summary.md", ".txt")).write_text("transcript", encoding="utf-8")
        self.assertTrue(pipeline.list_transcripts(self.root)[0]["has_summary"])
        saved = pipeline.save_output("new version", self.a.name.removesuffix(".summary.md"))
        self.assertTrue(saved["path"].endswith(".summary.1.md"))
        self.assertEqual(reader.document_path(self.a.name).read_bytes(), original[self.a.name])
        before = reader.ARCHIVE_FILE.read_bytes()
        self.assertEqual(reader.organize_library()["moves"], 0)
        self.assertEqual(before, reader.ARCHIVE_FILE.read_bytes())

    def test_repeated_merge_collects_all_originals_under_latest_title(self):
        first = self.merge("合并_第一版.summary.md", [self.a.name, self.b.name])
        reader.organize_library()
        c = self.write("新增视频.summary.md", "## 新证据\n证据丙")
        final = self.merge("合并_新的最终标题.summary.md", [first.name, c.name])
        reader.organize_library()
        self.assertEqual([d["name"] for d in reader.list_documents()], [final.name])
        folder = self.root / "合并_新的最终标题"
        self.assertEqual({p.name for p in folder.iterdir()}, {self.a.name, self.b.name, first.name, c.name})
        self.assertFalse((self.root / "合并_第一版").exists())
        result = reader.read_document(final.name)
        self.assertEqual({d["name"] for d in result["originals"]}, {self.a.name, self.b.name, c.name})
        self.assertEqual([d["name"] for d in result["versions"]], [first.name])
        self.assertTrue(all(d["available"] for d in result["originals"] + result["versions"]))
        self.assertEqual(reader.read_document(first.name)["originals"][0]["available"], True)
        client = app.app.test_client()
        headers = {"X-Summary-Token": app.app.config["LOCAL_TOKEN"]}
        self.assertEqual(client.get("/api/library/document", query_string={"name": self.a.name}, headers=headers).status_code, 200)
        self.assertEqual([d["name"] for d in client.get("/api/library", headers=headers).get_json()["documents"]], [final.name])

    def test_parallel_versions_partial_outputs_and_changed_sources(self):
        original = self.merge("合并_主题.summary.md", [self.a.name, self.b.name])
        final = self.merge("合并_主题.summary.2.md", [self.a.name, self.b.name])
        partial = self.merge("合并_主题.summary.partial.md", [self.a.name, self.b.name], partial=True)
        reader.organize_library()
        self.assertEqual([d["name"] for d in reader.list_documents()], [final.name])
        self.assertEqual({d["name"] for d in reader.read_document(final.name)["versions"]}, {original.name, partial.name})
        # A fresh source edit is not hidden beneath an old final summary.
        edited = reader.document_path(self.a.name)
        edited.write_bytes("更新后的原始总结".encode("utf-8"))
        reader.organize_library()
        self.assertTrue((self.root / self.a.name).is_file())
        self.assertEqual({d["name"] for d in reader.list_documents()}, {self.a.name, final.name})

    def test_incomplete_merge_does_not_move_sources_and_target_is_not_overwritten(self):
        partial = self.merge("合并_主题.summary.partial.md", [self.a.name, self.b.name], partial=True)
        self.assertEqual(reader.organize_library()["moves"], 0)
        self.assertTrue(self.a.exists() and self.b.exists())
        self.assertTrue(partial.exists())
        self.merge("合并_主题.summary.md", [self.a.name, self.b.name])
        target = self.root / "合并_主题"
        target.mkdir()
        existing = target / self.a.name
        existing.write_bytes(b"unrelated existing file")
        with self.assertRaisesRegex(ValueError, "未覆盖"):
            reader.organize_library()
        self.assertEqual(existing.read_bytes(), b"unrelated existing file")
        self.assertTrue(self.a.exists() and self.b.exists())

    def test_archive_index_cannot_escape_output_root(self):
        import json
        reader.ARCHIVE_FILE.write_text(json.dumps({"files": {"escape.md": {"path": "../outside.md"}}, "merges": {}}), encoding="utf-8")
        with self.assertRaises(ValueError):
            reader.read_document("escape.md")
        with self.assertRaises(ValueError):
            reader.read_document("../outside.md")

    def test_edit_merge_preserves_sources_and_rejects_stale_revision(self):
        final = self.merge("合并_主题.summary.md", [self.a.name, self.b.name])
        reader.organize_library()
        reader.update_marks(final.name, {"star": True, "manual_tags": ["自己的标签"]})
        client = app.app.test_client()
        headers = {"X-Summary-Token": app.app.config["LOCAL_TOKEN"]}
        url = "/api/library/document"
        original = client.get(url, query_string={"name": final.name}, headers=headers).get_json()
        text = "## 校订后的正文\n\n<strong>引用</strong>\n"
        self.assertNotIn("合并来源 / Sources", original["editable_text"])
        payload = {"name": final.name, "text": text, "revision": original["revision"]}
        self.assertEqual(client.post(url, json=payload).status_code, 403)
        response = client.post(url, json=payload, headers=headers)
        self.assertEqual(response.status_code, 200)
        edited = response.get_json()
        self.assertIn("校订后的正文", edited["html"])
        self.assertIn("&lt;strong&gt;", edited["html"])
        self.assertEqual(edited["manual_tags"], ["自己的标签"])
        self.assertTrue(edited["star"])
        self.assertEqual(archive.source_names(edited["text"]), [self.a.name, self.b.name])
        self.assertEqual(edited["originals"], original["originals"])
        self.assertEqual(client.post(url, json=payload, headers=headers).status_code, 400)
        self.assertEqual(final.read_text(encoding="utf-8"), edited["text"])
