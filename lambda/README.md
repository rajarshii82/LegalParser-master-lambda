# Lambda Deployment Units

Each folder is isolated for SAM packaging and has its own `requirements.txt`.

## Handlers

- `DeleteFilesAndProjs/DeleteFilesAndProjs.handler`
- `DbStatusUpdate/DbStatusUpdate.handler`
- `Feedback/Feedback.handler`
- `ProjectStructureMaintenanceAPI/main.handler`
- `UploadValidationApi/main.handler`
- `ConnectLambda/ConnectLambda.handler`
- `DisconnectLambda/DisconnectLambda.handler`
- `NotificationLambda/NotificationLambda.handler`
- `ContractMetadataUserConfirmation/ContractMetadataUserConfirmation.handler`
- `ContractExecutiveReviewRetrieval/ContractExecutiveReviewRetrieval.handler`

`mangum` is only required by the FastAPI functions:

- `DeleteFilesAndProjs`
- `DbStatusUpdate`
- `Feedback`
- `ProjectStructureMaintenanceAPI`
- `UploadValidationApi`
- `ContractMetadataUserConfirmation`
- `ContractExecutiveReviewRetrieval`

The WebSocket functions are plain Lambda handlers:

- `ConnectLambda`
- `DisconnectLambda`
- `NotificationLambda`

## SAM Notes

`DeleteFilesAndProjs`, `DbStatusUpdate`, `Feedback`,
`ProjectStructureMaintenanceAPI`, `UploadValidationApi`, `ConnectLambda`, and
`DisconnectLambda`, `NotificationLambda`, and
`ContractMetadataUserConfirmation` are configured as normal zip Lambdas. On
Windows, still build them with `sam build --use-container` so `psycopg`,
`psycopg2`, and `cryptography` are resolved as Linux-compatible wheels.

## Contract executive review retrieval

`GET /contractExecutiveReviewRetrieval` returns rows from
`public.contract_executive_review` as `{"count": 0, "items": []}`.
Each item includes every table column, preserving nested JSON values.
The table is expected to have `id`, `document_id`, and `created_at` columns.
Rows are ordered by `created_at` descending, then `id`.

Like RiskRetrieval, it supports `id`, `document_id` / `documentId` / `docId`,
`project_id` / `projectId` / `projId`, `file_name` / `fileName` / `filename` /
`fine_name` filters. The `status` parameter is accepted for frontend compatibility
but does not filter reviews: document processing can advance from
`EXECUTIVE_SUMMARY_READY` to `RISK_REDLINING_READY` after a review is saved.
Review availability is determined by the saved review row. Pagination uses `limit` (default
100, maximum 500) and `offset` (default 0); `count` is the returned page size.
Document filters use `public.documents`, joined on `document_id`.

The SAM routes also accept `/ContractExecutiveReviewRetrieval` and
`/contract-executive-review-retrieval`. All three require the existing Cognito
authorizer. The Lambda uses `POSTGRES_URL`, `CORS_ORIGINS`,
`CORS_ORIGIN_REGEX`, and `LOG_LEVEL`, matching RiskRetrieval.

Example: `/contractExecutiveReviewRetrieval?documentId=<document-id>&limit=100&offset=0`.

## Commands

```powershell
sam build --use-container
sam deploy --guided
```
