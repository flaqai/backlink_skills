from datetime import date
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
from site_experience import append_site_experience


class SiteExperienceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name, "notes.md")
        self.original = "# 常投目录填表经验\n\n| 原有站点 | 原有笔记 |\n"
        self.path.write_text(self.original)

    def append(self, note, *, safe=True):
        return append_site_experience(self.path, "www.directory.test", "免费档", note,
                                      observed_on=date(2026, 12, 15), verified_public=safe)

    def test_preserves_old_notes_and_deduplicates_exact_observation(self):
        s = "通过 Standard 标签选择免费档，回读选中状态"
        self.assertTrue(self.append(s))
        self.assertFalse(self.append(s))
        self.assertTrue(self.path.read_text().startswith(self.original))
        self.assertEqual(self.path.read_text().count(s), 1)

    def test_rejects_unverified_or_sensitive_data(self):
        with self.assertRaises(ValueError):
            self.append("Standard 是免费档", safe=False)
        for note in ("contact@example.test", "联系电话 123 555 20000",
                     "https://product.test/my-page", "查看 /private?token=abc", "账户密码为示例",
                     "品牌账号 example", "回执编号 abc123"):
            with self.subTest(note=note), self.assertRaises(ValueError):
                self.append(note)
        self.assertEqual(self.path.read_text(), self.original)
