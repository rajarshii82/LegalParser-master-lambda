"""API contract checks with PostgreSQL mocked; no database credentials needed."""

import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient


MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "lambda/ContractExecutiveReviewRetrieval/ContractExecutiveReviewRetrieval.py"
)
spec = importlib.util.spec_from_file_location("executive_review_api", MODULE_PATH)
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


class ContractExecutiveReviewRetrievalTests(unittest.TestCase):
    def setUp(self):
        self.connection = MagicMock()
        self.cursor = self.connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        self.cursor.fetchone.return_value = (True,)
        self.cursor.fetchall.return_value = []
        self.connection_patch = patch.object(api, "_postgres_connect", return_value=self.connection)
        self.connect = self.connection_patch.start()
        self.addCleanup(self.connection_patch.stop)
        self.client = TestClient(api.app)
        self.addCleanup(self.client.close)

    def test_returns_all_columns_and_nested_json(self):
        row = {
            "id": "e5da7ac4-77d9-4795-b113-73c8ecaaf813",
            "document_id": "a5d7ec5d-7554-4636-a984-9eecb19258c4",
            "created_at": "2026-10-14T12:00:00+00:00",
            "summary": {"risks": ["Liability"], "score": 2.5},
            "optional_column": None,
        }
        self.cursor.fetchall.return_value = [(row,)]
        response = self.client.get("/contractExecutiveReviewRetrieval")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"count": 1, "items": [row]})
        self.assertTrue(response.headers["content-type"].startswith("application/json"))

    def test_route_variants_return_empty_page(self):
        for path in (
            "/contractExecutiveReviewRetrieval",
            "/ContractExecutiveReviewRetrieval",
            "/contract-executive-review-retrieval",
        ):
            for suffix in ("", "/"):
                with self.subTest(path=path + suffix):
                    response = self.client.get(path + suffix, follow_redirects=False)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json(), {"count": 0, "items": []})

    def test_filters_are_bound_parameters(self):
        filename = "contract'; DROP TABLE documents; --.pdf"
        response = self.client.get(
            "/contractExecutiveReviewRetrieval",
            params={
                "id": " review-id ", "documentId": " doc-id ",
                "projectId": "project-id", "fileName": filename,
                "status": "processed", "limit": 5, "offset": 10,
            },
        )
        self.assertEqual(response.status_code, 200)
        query, values = self.cursor.execute.call_args.args
        self.assertNotIn(filename, query)
        self.assertIn("FROM public.contract_executive_review AS cer", query)
        self.assertIn("LEFT JOIN public.documents AS d", query)
        self.assertIn("trim(both '\"' from d.file_name::text) = %s", query)
        self.assertEqual(values, ("review-id", "doc-id", "project-id", filename, 5, 10))

    def test_processing_status_snapshot_does_not_hide_saved_review(self):
        document_id = "01213289-194e-455f-9b7f-b31769587fa0"
        project_id = "3027a161-0132-48b1-93ed-e0adae3d7e9b"
        filename = "Master Services Agreement10.pdf"
        row = {"id": "review-id", "document_id": document_id}
        self.cursor.fetchall.return_value = [(row,)]

        for status in ("EXECUTIVE_SUMMARY_READY", "RISK_REDLINING_READY", None):
            with self.subTest(status=status):
                params = {
                    "documentId": document_id,
                    "projectId": project_id,
                    "file_name": filename,
                }
                if status is not None:
                    params["status"] = status
                response = self.client.get("/contractExecutiveReviewRetrieval", params=params)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"count": 1, "items": [row]})
                query, values = self.cursor.execute.call_args.args
                self.assertIn("d.id::text = %s", query)
                self.assertIn("d.project_id::text = %s", query)
                self.assertIn("trim(both '\"' from d.file_name::text) = %s", query)
                self.assertNotIn("d.status", query)
                self.assertEqual(values, (document_id, project_id, filename, 100, 0))

    def test_alias_precedence_and_blank_values(self):
        response = self.client.get(
            "/contractExecutiveReviewRetrieval",
            params={"document_id": " ", "documentId": "first", "docId": "second", "fileName": " "},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.cursor.execute.call_args.args[1], ("first", 100, 0))

    def test_invalid_pagination_does_not_connect(self):
        for params in ({"limit": 0}, {"limit": 501}, {"offset": -1}, {"limit": "invalid"}):
            with self.subTest(params=params):
                response = self.client.get("/contractExecutiveReviewRetrieval", params=params)
                self.assertEqual(response.status_code, 422)
                self.assertIn("detail", response.json())
        self.connect.assert_not_called()

    def test_missing_table_returns_json_error(self):
        self.cursor.fetchone.return_value = (False,)
        response = self.client.get("/contractExecutiveReviewRetrieval")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"detail": "public.contract_executive_review table was not found"})

    def test_database_failure_returns_json_error(self):
        self.connect.side_effect = api.psycopg.OperationalError("connection failed")
        response = self.client.get("/contractExecutiveReviewRetrieval")
        self.assertEqual(response.status_code, 502)
        self.assertIn("detail", response.json())

    def test_missing_configuration(self):
        self.connection_patch.stop()
        with patch.object(api, "POSTGRES_URL", ""):
            response = self.client.get("/contractExecutiveReviewRetrieval")
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json(), {"detail": "POSTGRES_URL environment variable is required"})

    def test_cors_preflight_does_not_connect(self):
        response = self.client.options(
            "/contractExecutiveReviewRetrieval",
            headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "GET"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["access-control-allow-origin"], "http://localhost:3000")
        self.connect.assert_not_called()

    def test_lambda_proxy_returns_json(self):
        event = {
            "version": "2.0",
            "routeKey": "GET /contractExecutiveReviewRetrieval",
            "rawPath": "/contractExecutiveReviewRetrieval",
            "rawQueryString": "",
            "headers": {"host": "example.execute-api.us-east-2.amazonaws.com"},
            "requestContext": {
                "stage": "$default",
                "http": {"method": "GET", "path": "/contractExecutiveReviewRetrieval", "sourceIp": "127.0.0.1"},
            },
            "isBase64Encoded": False,
        }
        response = api.handler(event, {})
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(json.loads(response["body"]), {"count": 0, "items": []})


if __name__ == "__main__":
    unittest.main()
