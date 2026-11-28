"""在临时目录运行，覆盖跨格式查找、持久化以及快照的一致性。"""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))

from harnesssearch.config import load_settings
from harnesssearch.core import Evidence, HashTable, fingerprint, merge_sorted, ranking_key
from harnesssearch.search import pending_tags, search, status, tag_file
from harnesssearch.storage import build, retry_errors


def write_word(path):
    with ZipFile(path, "w") as package:
        package.writestr(
            "word/document.xml",
            """
        <w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
          <w:body><w:tbl><w:tr><w:tc><w:p><w:r><w:t>数据结构剪枝 delNegLeaf</w:t></w:r></w:p>
          </w:tc></w:tr></w:tbl></w:body></w:document>""",
        )


def write_pdf(path):
    writer = PdfWriter()
    writer.add_blank_page(300, 300)
    page = writer.add_blank_page(300, 300)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
    )
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 12 Tf 50 150 Td (LeafReference) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    writer.write(path)


class CoreTests(unittest.TestCase):
    def test_hash_collisions_growth_and_replacement(self):
        keys = [str(i) for i in range(200) if fingerprint(str(i)) % 8 == 0]
        table = HashTable(8)
        for number, key in enumerate(keys):
            table.put(key, number)
        self.assertEqual([table.get(key) for key in keys], list(range(len(keys))))
        table.put(keys[0], -1)
        self.assertEqual(table.get(keys[0]), -1)
        self.assertEqual(len(keys), len(table))
        self.assertIsNone(table.get("missing"))

    def test_ordered_postings(self):
        self.assertEqual(merge_sorted([2, 5, 6], [1, 5, 9], intersection=True), [5])
        self.assertEqual(merge_sorted([2, 5, 6], [1, 5, 9], intersection=False), [1, 2, 5, 6, 9])

    def test_distinct_clues_rank_before_repeated_fields(self):
        symbol = Evidence("symbol", "行 1", "leaf", 5)
        body = Evidence("body", "段落 2", "leaf", 4)
        directory = Evidence("dir", "", "实验", 2)
        self.assertEqual(ranking_key(1, [[symbol, body], []]), (-1, -5, 1))
        self.assertLess(ranking_key(4, [[body], [directory]]), ranking_key(1, [[symbol, body], []]))


class SearchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.notes = base / "workspace-a"
        self.code = base / "workspace-b"
        self.notes.mkdir()
        self.code.mkdir()
        self.data = base / "data"
        defaults = load_settings()
        self.settings = replace(defaults, data=self.data, roots=(self.notes, self.code),
                                sessions=replace(defaults.sessions, auto_refresh=False))
        write_word(self.notes / "记录.docx")
        write_pdf(self.notes / "reference.pdf")
        self.target = self.code / "main.c"
        self.target.write_text("void delNegLeaf(void) {} /* 删除负数叶子 */", encoding="utf8")
        (self.code / "sample.py").write_text("def del_neg_leaf(): pass", encoding="utf8")
        (self.code / "tree.cpp").write_text(
            "class OldTree {}; int pruneLeaf(){return 0;}", encoding="utf8"
        )
        (self.code / "Sample.java").write_text(
            "class Sample { void dropLeaf(){} }", encoding="utf8"
        )
        (self.notes / "memo.md").write_text("# 树的剪枝\nLeafReference", encoding="utf8")
        (self.notes / "bad.pdf").write_bytes(b"not a PDF")
        (self.notes / "zxneedleXleend.exe").write_bytes(b"demo")
        (self.code / ".venv").mkdir()
        (self.code / ".venv/ignored.py").write_text("IgnoredProbe", encoding="utf8")
        self.snapshot = build(self.settings, progress=False)

    def test_word_code_and_chinese(self):
        answer = search(self.data, [["DELNEGLEAF"]], mode="all")
        self.assertEqual({r["name"] for r in answer["results"]}, {"main.c", "记录.docx"})
        fields = {e["field"] for r in answer["results"] for h in r["hits"] for e in h["evidence"]}
        self.assertTrue({"table", "symbol"}.issubset(fields))
        result = search(self.data, [["负数叶子"], ["del", "删除"]], "all")
        self.assertEqual(result["results"][0]["name"], "main.c")
        self.assertEqual(search(self.data, [["剪枝"]])["total"], 2)

    def test_language_aliases_and_filters(self):
        for term, language, filename in [
            ("neg", "Python", "sample.py"),
            ("pruneLeaf", "C++", "tree.cpp"),
            ("dropLeaf", "Java", "Sample.java"),
        ]:
            result = search(self.data, [[term]], language=language)
            self.assertEqual(result["total"], 1)
            self.assertEqual(result["results"][0]["name"], filename)
            self.assertIn(
                "symbol", {e["field"] for e in result["results"][0]["hits"][0]["evidence"]}
            )
        self.assertEqual(search(self.data, [["del"]], folder=str(self.notes))["total"], 1)
        self.assertEqual(search(self.data, [["IgnoredProbe"]])["total"], 0)
        self.assertEqual(search(self.data, [["zxneedleend"]])["total"], 0)

    def test_pdf_pagination_and_coverage(self):
        docs = search(self.data, [["leafreference"]], extension=".pdf")["results"]
        self.assertEqual(docs[0]["hits"][0]["evidence"][0]["location"], "第 2 页")
        self.assertEqual(docs[0]["status"], "partial")
        self.assertEqual(search(self.data, [["bad.pdf"]])["results"][0]["status"], "error")
        first = search(self.data, [["leaf"]], page_size=1)
        names = [first["results"][0]["path"]]
        page = first
        while page["next_cursor"]:
            page = search(self.data, [["leaf"]], page_size=1, cursor=page["next_cursor"])
            names.append(page["results"][0]["path"])
        self.assertEqual(len(set(names)), first["total"])
        self.assertEqual(names, [r["path"] for r in search(self.data, [["leaf"]])["results"]])
        with self.assertRaises(ValueError):
            search(self.data, [["del"]], cursor=first["next_cursor"])

    def test_tags_and_failed_rebuild(self):
        first = search(self.data, [["leaf"]], page_size=1)
        self.assertTrue(tag_file(self.data, str(self.target), "那份修剪记录")["added"])
        self.assertFalse(tag_file(self.data, str(self.target), "那份修剪记录")["added"])
        with self.assertRaises(ValueError):
            search(self.data, [["leaf"]], cursor=first["next_cursor"])
        with patch("harnesssearch.storage.add_file", side_effect=RuntimeError("中断")):
            with self.assertRaises(RuntimeError):
                build(self.settings, progress=False)
        self.assertEqual(status(self.settings)["version"], self.snapshot["version"])
        page = search(self.data, [["leaf"]], page_size=1)
        build(self.settings, progress=False)
        with self.assertRaises(ValueError):
            search(self.data, [["leaf"]], cursor=page["next_cursor"])
        matched = search(self.data, [["修剪记录"]])["results"]
        self.assertEqual(matched[0]["hits"][0]["evidence"][0]["field"], "tag")

    def test_cli_from_other_directory(self):
        env = dict(os.environ, HARNESSSEARCH_DATA=str(self.data))
        result = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                str(PROJECT / "scripts/harnesssearch.py"),
                "search",
                "--group",
                "delNegLeaf",
                "--filename",
                "main.c",
            ],
            cwd=self.notes,
            env=env,
            capture_output=True,
            check=True,
        )
        self.assertEqual(json.loads(result.stdout)["results"][0]["path"], str(self.target))

    def test_tag_follows_rename_and_never_attaches_to_replacement(self):
        label = "用途编号橙鹭"
        tag_file(self.data, str(self.target), label)
        original_stat = self.target.stat()
        moved = self.notes / "移动后的实现.c"
        self.target.rename(moved)
        # 内容、大小、修改时间完全相同，但复制品是另一个文件系统对象。
        self.target.write_bytes(moved.read_bytes())
        os.utime(self.target, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
        self.assertEqual(search(self.data, [[label]])["total"], 0)
        with self.assertRaisesRegex(ValueError, "路径已变化"):
            tag_file(self.data, str(self.target), "不应写入")
        build(self.settings, progress=False)
        self.assertEqual([r["path"] for r in search(self.data, [[label]])["results"]], [str(moved)])
        moved.write_text("/* 原地编辑 */", encoding="utf8")
        self.assertEqual(search(self.data, [[label]])["results"][0]["path"], str(moved))
        self.assertFalse(tag_file(self.data, str(moved), label)["added"])
        moved.unlink()
        self.assertEqual(search(self.data, [[label]])["total"], 0)

    def test_unbound_legacy_labels_need_explicit_confirmation(self):
        label = "旧系统标签橙鹭"
        with closing(sqlite3.connect(self.data / "tags.sqlite3")) as legacy, legacy:
            legacy.execute("DROP TABLE file_tags")
            legacy.execute("INSERT INTO tags VALUES(?,?)", (str(self.target), label))
        with closing(sqlite3.connect(self.data / "index.sqlite3")) as legacy, legacy:
            legacy.execute("DROP TABLE file_keys")
        self.assertEqual(search(self.data, [[label]])["total"], 0)
        self.assertEqual(pending_tags(self.data), [{"path": str(self.target), "label": label}])
        self.assertTrue(tag_file(self.data, str(self.target), label)["added"])
        self.assertEqual(pending_tags(self.data), [])
        self.assertEqual(search(self.data, [[label]])["total"], 1)
        moved = self.notes / "迁移后.c"
        self.target.rename(moved)
        self.target.write_text("新文件", encoding="utf8")
        self.assertEqual(search(self.data, [[label]])["total"], 0)
        build(self.settings, progress=False)
        self.assertEqual(search(self.data, [[label]])["results"][0]["path"], str(moved))

    def test_moving_a_tagged_candidate_invalidates_its_page(self):
        label = "双目标橙鹭"
        second = self.notes / "memo.md"
        for path in (self.target, second):
            tag_file(self.data, str(path), label)
        page = search(self.data, [[label]], page_size=1)
        self.assertEqual(page["total"], 2)
        second.rename(self.notes / "移走的备忘.md")
        with self.assertRaisesRegex(ValueError, "重新查询"):
            search(self.data, [[label]], page_size=1, cursor=page["next_cursor"])

    def test_retry_and_mislabeled_pdf(self):
        disguised = self.notes / "下载资料.docx"
        write_pdf(disguised)
        build(self.settings, progress=False)
        matched = search(self.data, [["leafreference"]], filename=disguised.name)["results"]
        self.assertIn("实际按 PDF", matched[0]["detail"])
        write_pdf(self.notes / "bad.pdf")
        self.assertEqual(retry_errors(self.settings), {"attempted": 1, "recovered": 1})
        matched = search(self.data, [["leafreference"]], filename="bad.pdf")["results"]
        self.assertEqual(matched[0]["hits"][0]["evidence"][0]["location"], "第 2 页")


if __name__ == "__main__":
    unittest.main()
