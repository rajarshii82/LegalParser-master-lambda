"""Regression tests derived from 64abe3bf110e45ead01aad142e549a45.pdf."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from chunking_module import load_chunking_module


_chunking = load_chunking_module()
chunk_markdown = _chunking.chunk_markdown
write_chunks_json = _chunking.write_chunks_json


PDF_HASH = "64abe3bf110e45ead01aad142e549a45"

ALPHA_ROOT_MARKDOWN = """
## CONFIDENTIALITY AGREEMENT
Proprietary Information includes (i) notes and analyses and (ii) transaction information. It excludes information which (a) is public, (b) was previously available, or (c) becomes available lawfully.
You agree that for one year you will not:
(a) acquire securities or assets of the Company;
(b) participate in a solicitation of proxies;
(c) nominate a person to the Board of Directors;
(d) propose a merger or other extraordinary transaction;
(e) form or join a group in connection with the foregoing;
(f) assist or encourage another person in the foregoing;
(g) agree or offer to take any foregoing action; or
(h) request an amendment or waiver of this paragraph.
The expiration of the Standstill Period does not affect other provisions.
## Exhibit A
## Gentlemen,
Reference is made to the Letter Agreement dated October 30, 2012.
"""


class Document64abe3ChunkingTests(unittest.TestCase):
    def test_document_hash_is_stable(self) -> None:
        self.assertEqual(PDF_HASH, "64abe3bf110e45ead01aad142e549a45")

    def test_alphabetic_markers_become_root_chunks_without_numeric_sections(self) -> None:
        chunks = chunk_markdown(ALPHA_ROOT_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        for marker in "abcdefgh":
            path = f"/({marker})"
            self.assertIn(path, by_path)
            self.assertIsNone(by_path[path]["parent_id"])
            self.assertEqual(by_path[path]["level"], 1)

    def test_inline_prose_markers_do_not_start_root_chunks(self) -> None:
        chunks = chunk_markdown(ALPHA_ROOT_MARKDOWN)
        paths = {chunk["path"] for chunk in chunks}

        self.assertNotIn("/(i)", paths)
        self.assertNotIn("/(ii)", paths)
        self.assertEqual(sum(path == "/(a)" for path in paths), 1)

    def test_roman_markers_can_be_root_chunks_without_numeric_or_alpha_roots(self) -> None:
        markdown = "Preamble.\n(i) First Roman item.\n(ii) Second Roman item.\n(iii) Third Roman item."
        chunks = chunk_markdown(markdown)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        for roman in ("i", "ii", "iii"):
            path = f"/({roman})"
            self.assertIn(path, by_path)
            self.assertIsNone(by_path[path]["parent_id"])
            self.assertEqual(by_path[path]["level"], 1)

    def test_roman_sequence_remains_child_when_alpha_root_exists(self) -> None:
        markdown = """
Preamble.
(a) Alphabetic root.
(i) First Roman child.
(ii) Second Roman child.
(b) Second alphabetic root.
"""
        chunks = chunk_markdown(markdown)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        self.assertEqual(by_path["/(a)/(i)"]["parent_id"], by_path["/(a)"]["id"])
        self.assertEqual(by_path["/(a)/(ii)"]["parent_id"], by_path["/(a)"]["id"])
        self.assertIsNone(by_path["/(b)"]["parent_id"])

    def test_special_section_is_detected_after_alpha_fallback_starts(self) -> None:
        chunks = chunk_markdown(ALPHA_ROOT_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        self.assertIn("/EXHIBIT_A", by_path)
        self.assertIn("/EXHIBIT_A/GENTLEMEN", by_path)
        self.assertEqual(
            by_path["/EXHIBIT_A/GENTLEMEN"]["parent_id"],
            by_path["/EXHIBIT_A"]["id"],
        )

    def test_paths_are_unique_and_preamble_is_isolated(self) -> None:
        chunks = chunk_markdown(ALPHA_ROOT_MARKDOWN)
        paths = [chunk["path"] for chunk in chunks]

        self.assertEqual(len(paths), len(set(paths)))
        self.assertEqual(paths.count("/preamble"), 1)
        self.assertFalse(any(path.startswith("/preamble/") for path in paths))

    def test_json_round_trip(self) -> None:
        chunks = chunk_markdown(ALPHA_ROOT_MARKDOWN)

        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / f"{PDF_HASH}_chunks.json"
            write_chunks_json(chunks, output_path)
            loaded = json.loads(output_path.read_text(encoding="utf-8"))

        self.assertEqual(loaded, chunks)


if __name__ == "__main__":
    unittest.main()
