# -*- coding: utf-8 -*-
"""Size lint in memory_supersede_check.py: warns on long bodies and descriptions, silent otherwise.

Run: python tests/test_memory_size_lint.py     (unittest; stdlib only)
"""
import importlib.util
import os
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("msc", os.path.join(HERE, "..", "memory_supersede_check.py"))
msc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(msc)


class SizeLint(unittest.TestCase):
    def setUp(self):
        self.paths = []

    def tearDown(self):
        for p in self.paths:
            try:
                os.remove(p)
            except OSError:
                pass

    def _file(self, nbytes):
        fd, p = tempfile.mkstemp(suffix=".md")
        os.write(fd, b"x" * nbytes)
        os.close(fd)
        self.paths.append(p)
        return p

    def test_small_file_short_description_is_silent(self):
        self.assertEqual(msc._size_lint(self._file(1000), "a.md", "short"), [])

    def test_long_body_warns(self):
        out = msc._size_lint(self._file(msc.BODY_WARN + 1), "a.md", "short")
        self.assertEqual(len(out), 1)
        self.assertIn("bytes", out[0])

    def test_long_description_warns(self):
        out = msc._size_lint(self._file(10), "a.md", "d" * (msc.DESC_WARN + 1))
        self.assertEqual(len(out), 1)
        self.assertIn("description", out[0])

    def test_missing_file_is_silent(self):
        self.assertEqual(msc._size_lint(os.path.join(tempfile.gettempdir(), "no-such-file-cmt.md"), "x.md", ""), [])


if __name__ == "__main__":
    unittest.main()
