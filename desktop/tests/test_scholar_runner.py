import csv
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

DESKTOP_DIR = Path(__file__).resolve().parents[1]
if str(DESKTOP_DIR) not in sys.path:
    sys.path.insert(0, str(DESKTOP_DIR))

import Citatio  # noqa: E402
from core import scholar_runner as sr  # noqa: E402


class TestQueryParser(unittest.TestCase):
    def test_general_query_preserves_hyphens(self) -> None:
        parsed = sr._parse_query("UE-Mercosur")
        self.assertEqual(parsed.search_text, "UE-Mercosur")
        self.assertIsNone(parsed.exact_title)
        self.assertIsNone(parsed.author_filter)
        self.assertIsNone(parsed.source_filter)
        self.assertEqual(parsed.excluded_terms, ())

    def test_exact_title_quotes(self) -> None:
        for q in ('"UE-Mercosur"', "'UE-Mercosur'"):
            parsed = sr._parse_query(q)
            self.assertEqual(parsed.exact_title, "UE-Mercosur")

    def test_boolean_with_multiple_quotes_is_not_exact_title(self) -> None:
        raw = '("UE-Mercosur" OR "Transformer Models") AND (GPT OR BERT)'
        parsed = sr._parse_query(raw)
        self.assertIsNone(parsed.exact_title)
        self.assertEqual(parsed.search_text, raw)

    def test_author_source_and_exclusion(self) -> None:
        parsed = sr._parse_query('UE-Mercosur -transformer author:"Geoffrey Hinton" source:Nature')
        self.assertEqual(parsed.search_text, "UE-Mercosur NOT transformer")
        self.assertEqual(parsed.author_filter, "Geoffrey Hinton")
        self.assertEqual(parsed.source_filter, "Nature")
        self.assertEqual(parsed.excluded_terms, ("transformer",))


class TestHelpers(unittest.TestCase):
    def test_normalize_lang(self) -> None:
        self.assertIsNone(sr._normalize_lang("All"))
        self.assertEqual(sr._normalize_lang(["es"]), "es")
        self.assertEqual(sr._normalize_lang(["zh-CN"]), "zh")
        self.assertEqual(sr._normalize_lang("zh-TW"), "zh")

    def test_reconstruct_abstract(self) -> None:
        inv = {"Hello": [0], "world": [1], "again": [2]}
        self.assertEqual(sr._reconstruct_abstract(inv), "Hello world again")
        self.assertEqual(sr._reconstruct_abstract(None), "No abstract available")

    def test_clean_jats_text(self) -> None:
        raw = "<jats:title>Abstract</jats:title><jats:p>A &amp; B</jats:p>"
        self.assertEqual(sr._clean_jats_text(raw), "Abstract A & B")


class TestSearchBackends(unittest.TestCase):
    def test_openalex_primary_success_and_sort(self) -> None:
        oa_payload = {
            "results": [
                {
                    "title": "Paper Old",
                    "publication_year": 2015,
                    "cited_by_count": 100,
                    "authorships": [{"author": {"display_name": "Alice Smith"}}],
                    "primary_location": {
                        "source": {"display_name": "Nature"},
                        "landing_page_url": "https://example.org/old",
                        "pdf_url": "https://example.org/old.pdf",
                    },
                    "abstract_inverted_index": {"Old": [0], "study": [1]},
                },
                {
                    "title": "Paper New",
                    "publication_year": 2025,
                    "cited_by_count": 40,
                    "authorships": [{"author": {"display_name": "Bob Jones"}}],
                    "primary_location": {
                        "source": {"display_name": "Science"},
                        "landing_page_url": "https://example.org/new",
                    },
                    "open_access": {"oa_url": "https://example.org/new.pdf"},
                    "abstract_inverted_index": {"New": [0], "finding": [1]},
                },
            ]
        }

        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = oa_payload

        with patch("core.scholar_runner.requests.Session.get", return_value=resp):
            headers, rows = sr.run_search("machine learning", nresults=10, sortby="cit/year", end_year=2025)

        self.assertEqual(headers, sr.HEADERS)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0][0], 1)
        self.assertEqual(rows[0][2], "Paper New")  # 40/1 = 40 > 100/11 = 9
        self.assertEqual(rows[1][2], "Paper Old")

    def test_crossref_fallback_when_openalex_fails(self) -> None:
        cr_payload = {
            "message": {
                "items": [
                    {
                        "title": ["Fallback Study"],
                        "author": [{"given": "Ada", "family": "Lovelace"}],
                        "is-referenced-by-count": 55,
                        "published": {"date-parts": [[2021, 5, 1]]},
                        "container-title": ["Journal of Computing"],
                        "abstract": "<jats:p>Clean text</jats:p>",
                        "URL": "https://doi.org/10.1000/test",
                        "link": [{"URL": "https://example.org/paper.pdf", "content-type": "application/pdf"}],
                    }
                ]
            }
        }

        cr_resp = MagicMock()
        cr_resp.status_code = 200
        cr_resp.json.return_value = cr_payload

        def fake_get(url, params=None, timeout=15):
            if "openalex.org" in url:
                raise sr.requests.Timeout("OpenAlex timed out")
            return cr_resp

        with patch("core.scholar_runner.requests.Session.get", side_effect=fake_get):
            headers, rows = sr.run_search("computing", nresults=10, sortby="Citations")

        self.assertEqual(headers, sr.HEADERS)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "Ada Lovelace")
        self.assertEqual(rows[0][2], "Fallback Study")
        self.assertEqual(rows[0][3], 55)
        self.assertEqual(rows[0][6], "Clean text")
        self.assertEqual(rows[0][8], "https://example.org/paper.pdf")


class TestDesktopExports(unittest.TestCase):
    def test_export_csv_and_xlsx(self) -> None:
        headers = sr.HEADERS
        rows = [[1, "Author A", "Title A", 10, 2024, "Nature", "Abs", "https://doi.org/1", "No PDF link", 10]]
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "out.csv"
            xlsx_path = Path(td) / "out.xlsx"
            Citatio._export_results(headers, rows, "csv", csv_path)
            Citatio._export_results(headers, rows, "xlsx", xlsx_path)

            with csv_path.open("r", encoding="utf-8", newline="") as f:
                data = list(csv.reader(f))
            self.assertEqual(data[0], headers)
            self.assertEqual(data[1][2], "Title A")
            self.assertTrue(xlsx_path.exists() and xlsx_path.stat().st_size > 0)


if __name__ == "__main__":
    unittest.main()
