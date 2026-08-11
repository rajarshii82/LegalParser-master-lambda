"""Regression tests derived from 3bb60c4310de5716f6ab389822851f1d.pdf."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from chunking_module import load_chunking_module


_chunking = load_chunking_module()
chunk_markdown = _chunking.chunk_markdown
write_chunks_json = _chunking.write_chunks_json


PDF_HASH = "3bb60c4310de5716f6ab389822851f1d"

CLAUSE_14_MARKDOWN = """
Agreement preamble.
12. No director or officer shall have personal liability.
13. This agreement governs over inconsistent dataroom terms.
14. (a) No failure or delay in exercising a right will operate as a waiver.
4. (b) The invalidity of one provision shall not affect the other provisions.
(c) This agreement expires after 18 months. (d) This agreement binds each party and its successors. (e) This agreement may be executed in counterparts.
15. The next valid top-level section.
"""


class Document3bb60cChunkingTests(unittest.TestCase):
    def test_document_hash_is_stable(self) -> None:
        self.assertEqual(PDF_HASH, "3bb60c4310de5716f6ab389822851f1d")

    def test_clause_14_has_all_alphabetic_children(self) -> None:
        chunks = chunk_markdown(CLAUSE_14_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        for marker in ("(a)", "(b)", "(c)", "(d)", "(e)"):
            path = f"/14/{marker}"
            self.assertIn(path, by_path)
            self.assertEqual(by_path[path]["parent_id"], by_path["/14"]["id"])
            self.assertEqual(by_path[path]["level"], 2)

    def test_page_number_prefix_does_not_create_false_clause_4(self) -> None:
        chunks = chunk_markdown(CLAUSE_14_MARKDOWN)
        paths = [chunk["path"] for chunk in chunks]

        self.assertNotIn("/4", paths)
        self.assertEqual(paths.count("/14"), 1)

    def test_inline_d_and_e_have_separate_text(self) -> None:
        chunks = chunk_markdown(CLAUSE_14_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        self.assertTrue(by_path["/14/(c)"]["text"].startswith("This agreement expires"))
        self.assertNotIn("(d)", by_path["/14/(c)"]["text"])
        self.assertTrue(by_path["/14/(d)"]["text"].startswith("This agreement binds"))
        self.assertNotIn("(e)", by_path["/14/(d)"]["text"])
        self.assertTrue(by_path["/14/(e)"]["text"].startswith("This agreement may"))

    def test_valid_next_top_level_clause_is_preserved(self) -> None:
        chunks = chunk_markdown(CLAUSE_14_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        self.assertIn("/15", by_path)
        self.assertIsNone(by_path["/15"]["parent_id"])
        self.assertEqual(by_path["/15"]["level"], 1)

    def test_paths_are_unique_and_preamble_is_isolated(self) -> None:
        chunks = chunk_markdown(CLAUSE_14_MARKDOWN)
        paths = [chunk["path"] for chunk in chunks]

        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(paths.count("/preamble"), 1)
        self.assertFalse(
            any(
                "preamble" in chunk["path"].lower()
                for chunk in chunks
                if chunk["number"] is not None
            )
        )

    def test_json_round_trip(self) -> None:
        chunks = chunk_markdown(CLAUSE_14_MARKDOWN)

        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / f"{PDF_HASH}_chunks.json"
            write_chunks_json(chunks, output_path)
            loaded = json.loads(output_path.read_text(encoding="utf-8"))

        self.assertEqual(loaded, chunks)


if __name__ == "__main__":
    unittest.main()
