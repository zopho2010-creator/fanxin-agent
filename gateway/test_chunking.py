import unittest

import chunking


class BoundedToolResultTests(unittest.TestCase):
    """Requirement 7: tool results get a hard cap before the LLM context."""

    def test_small_result_unchanged(self):
        text = "hello small tool result"
        self.assertEqual(chunking.bounded_tool_result(text), text)

    def test_huge_result_hard_capped_and_keeps_tail(self):
        text = "HEAD" + ("x" * 300_000) + "TAIL-MARKER"
        limit = 60_000
        out = chunking.bounded_tool_result(text, limit)
        self.assertLessEqual(len(out), limit)
        self.assertIn("HEAD", out)
        self.assertIn("TAIL-MARKER", out)
        self.assertIn("已省略", out)

    def test_elide_middle_tiny_limit(self):
        out = chunking.elide_middle("x" * 100, limit=5)
        self.assertLessEqual(len(out), 5)
        self.assertEqual(chunking.elide_middle("x" * 100, limit=500), "x" * 100)



if __name__ == "__main__":
    unittest.main()
