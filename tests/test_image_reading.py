"""读图与图片预算：只测会改变行为的分支。"""

import struct
import tempfile
import unittest
from pathlib import Path

from aaa.boundary.policy import MODE_READ, sandbox_policy
from aaa.cli.app import fit_images
from aaa.tools.builtin.files import workspace_tool


def png(width: int = 800, height: int = 600) -> bytes:
    return (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
            + struct.pack(">II", width, height) + b"\x08\x02\x00\x00\x00")


class ReadImageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pic = self.root / "chart.png"
        self.pic.write_bytes(png())

    def tools(self, vision, max_image_bytes=None):
        caps = {} if max_image_bytes is None else {"max_image_bytes": max_image_bytes}
        return workspace_tool(
            sandbox_policy(MODE_READ, self.root),
            base=self.root,
            file_caps=caps or None,
            vision=vision,
        )

    def test_vision_model_gets_the_image_attached(self):
        result = self.tools(True).read_file(path="chart.png")
        self.assertEqual(result.content.count("chart.png"), 1)
        self.assertEqual(len(result.images), 1)
        self.assertIn("800x600", result.content)

    def test_text_only_model_gets_metadata_and_no_image(self):
        for vision in (False, None):
            with self.subTest(vision=vision):
                result = self.tools(vision).read_file(path="chart.png")
                self.assertFalse(result.images)
                self.assertIn("不支持图片输入", result.content)
                self.assertIn("800x600", result.content)

    def test_oversized_image_is_refused_with_reason(self):
        result = self.tools(True, max_image_bytes=10).read_file(path="chart.png")
        self.assertIsInstance(result, str)
        self.assertIn("图片过大", result)

    def test_missing_image_reports_not_found(self):
        self.assertIn("file not found", str(self.tools(True).read_file(path="nope.png")))


class ImageBudgetTests(unittest.TestCase):
    def test_no_images_is_untouched(self):
        self.assertEqual(fit_images("hi", None, vision=True, limit=5), ("hi", None))

    def test_text_only_model_drops_every_image(self):
        text, images = fit_images("看这个", [object(), object()], vision=False, limit=5)
        self.assertIsNone(images)
        self.assertIn("图片未发送", text)
        self.assertIn("共 2 张", text)

    def test_over_budget_keeps_newest_and_says_how_many(self):
        images = [object() for _ in range(7)]
        text, kept = fit_images("多张", images, vision=True, limit=5)
        self.assertEqual(kept, images[-5:])
        self.assertIn("2 张图片未发送", text)

    def test_within_budget_passes_through(self):
        images = [object() for _ in range(5)]
        self.assertEqual(fit_images("ok", images, vision=True, limit=5), ("ok", images))


if __name__ == "__main__":
    unittest.main()
