"""Regression tests derived from 6e023262e1d6b3a98d36e937a55b59f5.pdf."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from chunking_module import load_chunking_module


_chunking = load_chunking_module()
chunk_markdown = _chunking.chunk_markdown
write_chunks_json = _chunking.write_chunks_json


PDF_HASH = "6e023262e1d6b3a98d36e937a55b59f5"

PAGE_PREFIXED_MARKDOWN = """
Agreement preamble.
1. Protection of Confidential Information.
2. (a) You acknowledge that your employment involves Confidential Information.
3. (b) Accordingly, you agree that:
4. (i) you will keep all Confidential Information secret;
5. (ii) you will return all Company records; and
6. (iii) you will not use Confidential Information for personal benefit.
7. (c) Confidential Information includes information of the Company and its suppliers.
2. Non-solicitation of Associates; Non-competition.
9. (a) During employment you shall not solicit Company associates.
10. (b) During employment you shall not work for a Competitor.
(c) The Company shall provide Separation Pay in qualifying circumstances.
(d) The Company shall provide the applicable bonus.
(e) The Company shall pay vested restricted cash.
(f) Cause includes conviction of a felony.
(g) Separation Pay requires an acceptable separation agreement.
(h) Certain payments may be delayed under Section 409A.
(i) Future payments are forfeited following specified violations.
3. Injunctive Relief. The Company may seek injunctive relief.
"""


class Document6e0232ChunkingTests(unittest.TestCase):
    def test_document_hash_is_stable(self) -> None:
        self.assertEqual(PDF_HASH, "6e023262e1d6b3a98d36e937a55b59f5")

    def test_clause_1_alpha_and_roman_hierarchy(self) -> None:
        chunks = chunk_markdown(PAGE_PREFIXED_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}
        expected = {
            "/1/(a)",
            "/1/(b)",
            "/1/(b)/(i)",
            "/1/(b)/(ii)",
            "/1/(b)/(iii)",
            "/1/(c)",
        }

        self.assertTrue(expected.issubset(by_path))
        self.assertEqual(by_path["/1/(a)"]["parent_id"], by_path["/1"]["id"])
        self.assertEqual(by_path["/1/(b)"]["parent_id"], by_path["/1"]["id"])
        for roman in ("(i)", "(ii)", "(iii)"):
            child = by_path[f"/1/(b)/{roman}"]
            self.assertEqual(child["parent_id"], by_path["/1/(b)"]["id"])
            self.assertEqual(child["level"], 3)

    def test_fused_page_numbers_do_not_create_false_top_level_paths(self) -> None:
        chunks = chunk_markdown(PAGE_PREFIXED_MARKDOWN)
        top_level = [
            chunk["number"]
            for chunk in chunks
            if chunk["number"] is not None and chunk["level"] == 1
        ]

        self.assertEqual(top_level, ["1", "2", "3"])

    def test_clause_2_alpha_sequence_runs_a_through_i(self) -> None:
        chunks = chunk_markdown(PAGE_PREFIXED_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        for marker in "abcdefghi":
            path = f"/2/({marker})"
            self.assertIn(path, by_path)
            self.assertEqual(by_path[path]["parent_id"], by_path["/2"]["id"])
            self.assertEqual(by_path[path]["level"], 2)

    def test_page_prefix_removal_preserves_marker_text(self) -> None:
        chunks = chunk_markdown(PAGE_PREFIXED_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        self.assertTrue(by_path["/1/(a)"]["text"].startswith("You acknowledge"))
        self.assertTrue(by_path["/1/(b)/(i)"]["text"].startswith("you will keep"))
        self.assertTrue(by_path["/2/(a)"]["text"].startswith("During employment"))

    def test_paths_are_unique_and_preamble_is_isolated(self) -> None:
        chunks = chunk_markdown(PAGE_PREFIXED_MARKDOWN)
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
        chunks = chunk_markdown(PAGE_PREFIXED_MARKDOWN)

        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / f"{PDF_HASH}_chunks.json"
            write_chunks_json(chunks, output_path)
            loaded = json.loads(output_path.read_text(encoding="utf-8"))

        self.assertEqual(loaded, chunks)


if __name__ == "__main__":
    unittest.main()
