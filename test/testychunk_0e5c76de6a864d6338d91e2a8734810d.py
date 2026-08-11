"""Regression tests derived from 0e5c76de6a864d6338d91e2a8734810d.pdf."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from chunking_module import load_chunking_module


_chunking = load_chunking_module()
chunk_markdown = _chunking.chunk_markdown
curate_output_chunks = _chunking.curate_output_chunks
write_chunks_json = _chunking.write_chunks_json


PDF_HASH = "0e5c76de6a864d6338d91e2a8734810d"

MAIN_SECTIONS_MARKDOWN = """
## CONFIDENTIALITY, INTELLECTUAL PROPERTY AND NON-COMPETITION AGREEMENT
This Agreement is entered into effective as of September 7, 2010.
1. Confidentiality. Employee shall keep Confidential Information confidential.
2. Return of Confidential Material. Employee shall return all Company material.
3. Assignment of Inventions and Moral Rights.
(a) Employee assigns all Inventions which: (i) occur during employment and (ii) relate to Delivery Technologies.
(b) Employee irrevocably transfers and assigns all Moral Rights.
4. Disclosure of Inventions. In connection with Section 3:
(a) Employee will disclose all Inventions promptly.
(b) Employee will execute written assignments.
(c) Employee will assist the Company in obtaining patents and copyrights.
5. Execution of Documents. Employee will execute necessary documents.
6. Maintenance of Records. Employee will maintain adequate records.
7. Prior Inventions. Excluded Inventions are listed on Exhibit A.
8. Other Obligations. Employee will comply with other obligations.
9. Trade Secrets of Others. Employee will not misuse third-party information.
12. Injunctive Relief. The Company may obtain injunctive relief.
13. Modification. This Agreement may only be modified in writing.
14. Reasonable Terms. The restrictive covenants are reasonable.
15. Entire Agreement. This is the entire agreement.
16. Severability. Invalid provisions do not invalidate the Agreement.
17. Successors and Assigns. This Agreement binds successors and assigns.
18. Governing Law. Delaware law governs this Agreement.
19. Counterparts. This Agreement may be signed in counterparts.
"""

EXHIBIT_ATTACHMENT_MARKDOWN = """
## EXHIBIT A TO
## CONFIDENTIALITY, INTELLECTUAL PROPERTY AND NON-COMPETITION AGREEMENT
## PRIOR INVENTIONS WITHIN THE SCOPE OF ASSIGNMENT
The following is a complete list of prior inventions and improvements.
## Check one:
- x No inventions or improvements.
- As follows:
Additional sheets attached.
Dated: September 7, 2010
"""

EXHIBIT_MARKDOWN = (
    "Preamble.\n1. Main Agreement. Main body.\n" + EXHIBIT_ATTACHMENT_MARKDOWN
)

CAPTIONED_SUBCLAUSES_MARKDOWN = """
Agreement preamble.
3. CONFIDENTIALITY.
(a) Confidential Information Disclosures. Party-2 may receive Confidential Information.
(b) Exclusions. Confidential Information excludes public domain information.
(c) Duties. The receiving party must protect Confidential Information.
4. NON-COMPETITION AND NON-SOLICITATION.
(a) Non-Competition. Employee agrees not to compete for one year.
(b) Non-Solicitation. Employee agrees not to solicit employees.
"""


class Document0e5c76deChunkingTests(unittest.TestCase):
    def test_document_hash_is_stable(self) -> None:
        self.assertEqual(PDF_HASH, "0e5c76de6a864d6338d91e2a8734810d")

    def test_top_level_sections_match_pdf_extraction(self) -> None:
        chunks = chunk_markdown(MAIN_SECTIONS_MARKDOWN)
        top_level_numbers = [
            chunk["number"]
            for chunk in chunks
            if chunk["number"] is not None and chunk["level"] == 1
        ]

        self.assertEqual(
            top_level_numbers,
            [
                "1",
                "2",
                "3",
                "4",
                "5",
                "6",
                "7",
                "8",
                "9",
                "12",
                "13",
                "14",
                "15",
                "16",
                "17",
                "18",
                "19",
            ],
        )

    def test_clause_3_alphabetic_children(self) -> None:
        chunks = chunk_markdown(MAIN_SECTIONS_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        for marker in ("(a)", "(b)"):
            child = by_path[f"/3/{marker}"]
            self.assertEqual(child["parent_id"], by_path["/3"]["id"])
            self.assertEqual(child["level"], 2)

    def test_clause_4_alphabetic_children(self) -> None:
        chunks = chunk_markdown(MAIN_SECTIONS_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        for marker in ("(a)", "(b)", "(c)"):
            child = by_path[f"/4/{marker}"]
            self.assertEqual(child["parent_id"], by_path["/4"]["id"])
            self.assertEqual(child["level"], 2)

    def test_numeric_titles_are_separate_from_body_text(self) -> None:
        chunks = chunk_markdown(MAIN_SECTIONS_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        self.assertEqual(by_path["/1"]["title"], "Confidentiality.")
        self.assertTrue(by_path["/1"]["text"].startswith("Employee shall keep"))
        self.assertNotEqual(by_path["/1"]["title"], by_path["/1"]["text"])
        self.assertEqual(
            by_path["/3"]["title"], "Assignment of Inventions and Moral Rights."
        )

    def test_captioned_subclause_titles_are_separate_from_body_text(self) -> None:
        chunks = chunk_markdown(CAPTIONED_SUBCLAUSES_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        self.assertEqual(by_path["/3"]["title"], "CONFIDENTIALITY.")
        self.assertEqual(
            by_path["/4"]["title"], "NON-COMPETITION AND NON-SOLICITATION."
        )
        self.assertEqual(
            by_path["/3/(a)"]["title"], "Confidential Information Disclosures."
        )
        self.assertTrue(by_path["/3/(a)"]["text"].startswith("Party-2 may receive"))
        self.assertNotIn(
            "Confidential Information Disclosures.",
            by_path["/3/(a)"]["text"],
        )
        self.assertEqual(by_path["/4/(a)"]["title"], "Non-Competition.")
        self.assertTrue(by_path["/4/(a)"]["text"].startswith("Employee agrees"))

    def test_missing_pdf_sections_are_not_invented(self) -> None:
        paths = {chunk["path"] for chunk in chunk_markdown(MAIN_SECTIONS_MARKDOWN)}

        self.assertNotIn("/10", paths)
        self.assertNotIn("/11", paths)
        self.assertIn("/12", paths)

    def test_exhibit_root_and_subheadings_have_unique_paths(self) -> None:
        chunks = chunk_markdown(EXHIBIT_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}
        expected = {
            "/EXHIBIT_A_TO",
            "/EXHIBIT_A_TO/CONFIDENTIALITY_INTELLECTUAL_PROPERTY_AND_NON_COMPETITION_AGREEMENT",
            "/EXHIBIT_A_TO/PRIOR_INVENTIONS_WITHIN_THE_SCOPE_OF_ASSIGNMENT",
            "/EXHIBIT_A_TO/CHECK_ONE",
        }

        self.assertTrue(expected.issubset(by_path))
        self.assertEqual(len(by_path), len(chunks))
        exhibit_root = by_path["/EXHIBIT_A_TO"]
        for path in expected - {"/EXHIBIT_A_TO"}:
            self.assertEqual(by_path[path]["parent_id"], exhibit_root["id"])

    def test_exhibit_checkboxes_and_date_are_body_text(self) -> None:
        chunks = chunk_markdown(EXHIBIT_MARKDOWN)
        by_path = {chunk["path"]: chunk for chunk in chunks}
        check_one = by_path["/EXHIBIT_A_TO/CHECK_ONE"]

        self.assertIn("No inventions or improvements", check_one["text"])
        self.assertIn("Dated: September 7, 2010", check_one["text"])
        self.assertFalse(any(chunk.get("number") == "7" for chunk in chunks))

    def test_preamble_is_not_a_clause_parent(self) -> None:
        chunks = chunk_markdown(MAIN_SECTIONS_MARKDOWN)

        self.assertEqual(chunks[0]["path"], "/preamble")
        self.assertFalse(
            any(
                "preamble" in chunk["path"].lower()
                for chunk in chunks
                if chunk["number"] is not None
            )
        )

    def test_all_paths_are_unique(self) -> None:
        chunks = chunk_markdown(MAIN_SECTIONS_MARKDOWN + EXHIBIT_ATTACHMENT_MARKDOWN)
        paths = [chunk["path"] for chunk in chunks]

        self.assertEqual(len(paths), len(set(paths)))

    def test_json_round_trip(self) -> None:
        chunks = chunk_markdown(MAIN_SECTIONS_MARKDOWN + EXHIBIT_ATTACHMENT_MARKDOWN)

        with tempfile.TemporaryDirectory() as directory:
            output_path = Path(directory) / f"{PDF_HASH}_chunks.json"
            write_chunks_json(chunks, output_path)
            loaded = json.loads(output_path.read_text(encoding="utf-8"))

        self.assertEqual(loaded, chunks)

    def test_reference_fields_are_resolved_and_propagated(self) -> None:
        chunks = curate_output_chunks(
            chunk_markdown(
                """
1. Confidentiality.
(a) Subject to clause (d), Employee shall keep information confidential.
(b) Disclosure may be made as outlined in Section 1(d).
(c) No references here.
(d) Notices must follow Section 1(e).
(e) The Company may seek relief.
"""
            )
        )
        by_path = {chunk["path"]: chunk for chunk in chunks}

        self.assertEqual(by_path["/1/(a)"]["references"], ["1(d)", "1(e)"])
        self.assertEqual(by_path["/1/(b)"]["references"], ["1(d)", "1(e)"])
        self.assertNotIn("references", by_path["/1/(c)"])
        self.assertEqual(by_path["/1/(d)"]["references"], ["1(e)"])
        self.assertNotIn("references", by_path["/1/(e)"])

    def test_explicit_numeric_reference_does_not_require_existing_chunk(self) -> None:
        chunks = curate_output_chunks(
            chunk_markdown(
                """
3. Standstill.
(a) Subject to Section 3(b) and Section 13(d), clause (d) applies.
(b) Restrictions terminate under this Section 3.
(c) No other references.
(d) Notice provision.
"""
            )
        )
        by_path = {chunk["path"]: chunk for chunk in chunks}

        self.assertEqual(
            by_path["/3/(a)"]["references"], ["3(b)", "3", "13(d)", "3(d)"]
        )

    def test_edgar_exhibit_page_heading_does_not_break_clause_sequence(self) -> None:
        raw_chunks = chunk_markdown(
            """
1. Confidentiality.
(a) Disclosure may be made as outlined in Section1(d) below.
(b) You or
## Exhibit (d)(2)
your Representatives must follow section (d)below.
(c) Contacts go through the Company.
(d) Required disclosures need advance notice.
(e) Return or destroy Evaluation Material.
2. Non-Solicitation.
"""
        )
        self.assertIn("/EXHIBIT_D_2", {chunk["path"] for chunk in raw_chunks})

        chunks = curate_output_chunks(raw_chunks)
        by_path = {chunk["path"]: chunk for chunk in chunks}

        self.assertNotIn("/EXHIBIT_D_2", by_path)
        for marker in ("(a)", "(b)", "(c)", "(d)", "(e)"):
            self.assertIn(f"/1/{marker}", by_path)
        self.assertIn("your Representatives", by_path["/1/(b)"]["text"])
        self.assertEqual(by_path["/1/(a)"]["references"], ["1(d)"])
        self.assertEqual(by_path["/1/(b)"]["references"], ["1(d)"])

if __name__ == "__main__":
    unittest.main()
