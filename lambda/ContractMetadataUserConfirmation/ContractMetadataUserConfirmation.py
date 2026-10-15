"""FastAPI endpoint for reading and confirming contract metadata."""

from __future__ import annotations

import logging
import os
import json
from typing import Any

import boto3
import psycopg
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from mangum import Mangum
from pydantic import BaseModel, Field, model_validator


LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
POSTGRES_URL = os.getenv("POSTGRES_URL", "")
RISK_AND_REDLINING_QUEUE_URL = os.getenv("RISK_AND_REDLINING_QUEUE_URL", "")
DEFAULT_CORS_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:5173",
    "https://feature-amplify-ready.d19c918citw9a2.amplifyapp.com",
    "https://lexcompassai.com",
    "https://www.lexcompassai.com",
]
CORS_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", ",".join(DEFAULT_CORS_ORIGINS)).split(",")
    if origin.strip()
]
CORS_ORIGIN_REGEX = os.getenv(
    "CORS_ORIGIN_REGEX",
    r"https?://(localhost|127\.0\.0\.1)(:\d+)?",
)
ROLE_FLAG_COLUMN_NAMES = (
    "mutual",
    "discloser",
    "recipient",
    "customer",
    "service_provider",
    "vendor",
    "supplier",
    "buyer",
)
ROLE_DISPLAY_NAMES = {
    "discloser": "disclosure",
}
CONTRACT_TYPE_PERSISTENCE_ALIASES = {
    "VENDOR_AGREEMENT": "VENDOR",
}
JURISDICTION_PERSISTENCE_ALIASES = {
    "CA_GENERAL": "CANADA_COMMON_LAW",
}

logging.basicConfig(level=LOG_LEVEL)
logger = logging.getLogger(__name__)
logger.setLevel(LOG_LEVEL)

app = FastAPI(title="Contract Metadata User Confirmation API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_origin_regex=CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    query_keys = sorted(request.query_params.keys())
    origin = request.headers.get("origin")
    logger.info(
        "Contract metadata request received | method=%s path=%s query_keys=%s "
        "origin=%s",
        request.method,
        request.url.path,
        query_keys,
        origin,
    )
    try:
        response = await call_next(request)
    except Exception:
        logger.exception(
            "Contract metadata request failed with unhandled error | method=%s "
            "path=%s query_keys=%s",
            request.method,
            request.url.path,
            query_keys,
        )
        raise

    logger.info(
        "Contract metadata request completed | method=%s path=%s status_code=%s",
        request.method,
        request.url.path,
        response.status_code,
    )
    return response


@app.exception_handler(HTTPException)
async def http_exception_logger(request: Request, exc: HTTPException) -> JSONResponse:
    logger.warning(
        "Contract metadata request returned HTTP error | method=%s path=%s "
        "status_code=%s detail=%s",
        request.method,
        request.url.path,
        exc.status_code,
        exc.detail,
    )
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_logger(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    logger.warning(
        "Contract metadata request validation failed | method=%s path=%s "
        "errors=%s",
        request.method,
        request.url.path,
        exc.errors(),
    )
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


class ContractMetadataRequest(BaseModel):
    docId: str = Field(..., min_length=1)
    projId: str = Field(..., min_length=1)
    file_name: str = Field(..., min_length=1)
    status: str | None = Field(default=None, min_length=1)
    contractType: str | None = Field(default=None, min_length=1)
    jurisdiction: str | None = Field(default=None, min_length=1)
    role: str | list[str] | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize_aliases(cls, values: Any) -> Any:
        if not isinstance(values, dict):
            return values

        normalized = dict(values)
        aliases = {
            "docId": ("docId", "documentId", "document_id", "doc_id"),
            "projId": ("projId", "projectId", "project_id", "proj_id"),
            "file_name": ("file_name", "fileName", "filename", "fine_name"),
            "status": ("status",),
            "contractType": ("contractType", "contract_type", "contracttype"),
            "jurisdiction": ("jurisdiction", "jurisdiction_code"),
            "role": ("role", "roles", "party_role", "user_role", "contract_role"),
        }
        for canonical_name, candidate_names in aliases.items():
            if canonical_name in normalized:
                continue
            for candidate_name in candidate_names:
                if candidate_name in normalized:
                    normalized[canonical_name] = normalized[candidate_name]
                    break
        return normalized

    def has_confirmation_values(self) -> bool:
        return any(
            value is not None
            for value in (self.contractType, self.jurisdiction, self.role, self.status)
        )

    def has_metadata_values(self) -> bool:
        return any(
            value is not None
            for value in (self.contractType, self.jurisdiction, self.role)
        )

    def normalized_role(self) -> str | None:
        if self.role is None:
            return None
        if isinstance(self.role, str):
            cleaned = self.role.strip()
            return cleaned or None

        roles: list[str] = []
        for role in self.role:
            if role is None:
                continue
            cleaned = str(role).strip()
            if cleaned:
                roles.append(cleaned)
        return ", ".join(roles) if roles else None

    def normalized_contract_type(self) -> str | None:
        if self.contractType is None:
            return None
        contract_type = self.contractType.strip()
        return CONTRACT_TYPE_PERSISTENCE_ALIASES.get(
            contract_type.upper(),
            contract_type,
        )

    def normalized_jurisdiction(self) -> str | None:
        if self.jurisdiction is None:
            return None
        jurisdiction = self.jurisdiction.strip()
        return JURISDICTION_PERSISTENCE_ALIASES.get(
            jurisdiction.upper(),
            jurisdiction,
        )


class ContractMetadataResponse(BaseModel):
    contractType: str | None
    jurisdiction: str | None
    role: str | None


def _postgres_connect() -> psycopg.Connection:
    if not POSTGRES_URL:
        raise HTTPException(
            status_code=500,
            detail="POSTGRES_URL environment variable is required",
        )
    return psycopg.connect(POSTGRES_URL)


def _risk_queue_client() -> Any:
    return boto3.client("sqs")


def _should_enqueue_risk_event(request: ContractMetadataRequest) -> bool:
    return (
        request.status is not None
        and request.status.strip().upper() == "USER_CONFIRMED"
        and request.has_metadata_values()
    )


def _send_risk_and_redlining_event(request: ContractMetadataRequest) -> None:
    if not _should_enqueue_risk_event(request):
        return
    if not RISK_AND_REDLINING_QUEUE_URL:
        raise HTTPException(
            status_code=500,
            detail="RISK_AND_REDLINING_QUEUE_URL environment variable is required",
        )

    message = {
        "docId": request.docId.strip(),
        "projId": request.projId.strip(),
        "filename": request.file_name.strip(),
        "status": request.status.strip(),
    }
    logger.info(
        "Sending RiskAndRedLiningQue event | message=%s",
        message,
    )
    response = _risk_queue_client().send_message(
        QueueUrl=RISK_AND_REDLINING_QUEUE_URL,
        MessageBody=json.dumps(message),
    )
    logger.info(
        "RiskAndRedLiningQue event sent | message_id=%s doc_id=%s project_id=%s file_name=%s",
        response.get("MessageId"),
        request.docId,
        request.projId,
        request.file_name,
    )


def _quote_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _table_columns(cursor: psycopg.Cursor, table_name: str) -> set[str]:
    cursor.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = %s;
        """,
        (table_name,),
    )
    return {str(row[0]) for row in cursor.fetchall()}


def _matching_column(
    columns: set[str],
    candidates: tuple[str, ...],
    table_name: str,
    purpose: str,
) -> str:
    for candidate in candidates:
        if candidate in columns:
            return candidate
    raise HTTPException(
        status_code=500,
        detail=(
            f"{table_name} table is missing a {purpose} column. Expected one of: "
            f"{', '.join(candidates)}"
        ),
    )


def _optional_column(columns: set[str], candidates: tuple[str, ...]) -> str | None:
    return next((candidate for candidate in candidates if candidate in columns), None)


def _documents_columns(cursor: psycopg.Cursor) -> dict[str, str]:
    columns = _table_columns(cursor, "documents")
    if not columns:
        raise HTTPException(
            status_code=500,
            detail="documents table was not found",
        )

    return {
        "document_id": _matching_column(
            columns,
            ("id", "document_id", "documentId", "documentid", "doc_id", "docId"),
            "documents",
            "document id",
        ),
        "project_id": _matching_column(
            columns,
            ("project_id", "projectId", "projectid", "proj_id", "projId"),
            "documents",
            "project id",
        ),
        "file_name": _matching_column(
            columns,
            ("file_name", "fileName", "filename", "fine_name"),
            "documents",
            "file name",
        ),
        "status": _matching_column(
            columns,
            ("status", "file_status", "fileStatus"),
            "documents",
            "status",
        ),
    }


def _contract_metadata_columns(cursor: psycopg.Cursor) -> dict[str, Any]:
    columns = _table_columns(cursor, "contract_metadata")
    if not columns:
        raise HTTPException(
            status_code=500,
            detail="contract_metadata table was not found",
        )

    column_names = {
        "document_id": _matching_column(
            columns,
            ("document_id", "documentId", "documentid", "doc_id", "docId"),
            "contract_metadata",
            "document id",
        ),
        "project_id": _matching_column(
            columns,
            ("project_id", "projectId", "projectid", "proj_id", "projId"),
            "contract_metadata",
            "project id",
        ),
        "file_name": _matching_column(
            columns,
            ("file_name", "fileName", "filename", "fine_name"),
            "contract_metadata",
            "file name",
        ),
        "contract_type": _matching_column(
            columns,
            ("contract_type", "contractType", "contracttype"),
            "contract_metadata",
            "contract type",
        ),
        "jurisdiction": _matching_column(
            columns,
            ("jurisdiction", "jurisdiction_code"),
            "contract_metadata",
            "jurisdiction",
        ),
        "role": _optional_column(
            columns,
            ("role", "parties", "party_role", "user_role", "contract_role"),
        ),
        "role_flags": {
            column_name: column_name
            for column_name in ROLE_FLAG_COLUMN_NAMES
            if column_name in columns
        },
        "updated_at": _optional_column(columns, ("updated_at", "updatedAt")),
    }
    logger.info("contract_metadata column mapping resolved | columns=%s", column_names)
    return column_names


def _where_clause(column_names: dict[str, Any]) -> str:
    return (
        f"{_quote_identifier(column_names['document_id'])}::text = %s "
        f"AND {_quote_identifier(column_names['project_id'])}::text = %s "
        f"AND trim(both '\"' from {_quote_identifier(column_names['file_name'])}::text) = %s"
    )


def _documents_where_clause(column_names: dict[str, str]) -> str:
    return (
        f"{_quote_identifier(column_names['document_id'])}::text = %s "
        f"AND {_quote_identifier(column_names['project_id'])}::text = %s "
        f"AND trim(both '\"' from {_quote_identifier(column_names['file_name'])}::text) = %s"
    )


def _lookup_values(request: ContractMetadataRequest) -> tuple[str, str, str]:
    return (
        request.docId.strip(),
        request.projId.strip(),
        request.file_name.strip(),
    )


def _update_document_status(
    cursor: psycopg.Cursor,
    request: ContractMetadataRequest,
) -> int:
    if request.status is None:
        return 0

    status_value = request.status.strip()
    if status_value.upper() == "USER_CONFIRMED":
        status_value = "USER_CONFIRMED"
    column_names = _documents_columns(cursor)
    logger.info(
        "Updating document status | doc_id=%s project_id=%s file_name=%s status=%s",
        request.docId,
        request.projId,
        request.file_name,
        status_value,
    )
    cursor.execute(
        f"""
        UPDATE documents
        SET {_quote_identifier(column_names['status'])} = %s
        WHERE {_documents_where_clause(column_names)};
        """,
        (status_value, *_lookup_values(request)),
    )
    updated_rows = int(cursor.rowcount or 0)
    if not updated_rows:
        logger.warning(
            "Document status update found no row | doc_id=%s project_id=%s file_name=%s status=%s",
            request.docId,
            request.projId,
            request.file_name,
            status_value,
        )
    else:
        logger.info(
            "Document status update succeeded | doc_id=%s project_id=%s file_name=%s status=%s rows=%s",
            request.docId,
            request.projId,
            request.file_name,
            status_value,
            updated_rows,
        )
    return updated_rows


def _roles_from_flag_columns(
    role_flag_names: list[str],
    role_flag_values: tuple[Any, ...],
) -> str | None:
    roles: list[str] = []
    for role_name, value in zip(role_flag_names, role_flag_values):
        if value is None:
            continue
        party_name = str(value).strip()
        if not party_name:
            continue
        role_label = ROLE_DISPLAY_NAMES.get(role_name, role_name)
        roles.append(f"{party_name} - {role_label}")
    return ", ".join(roles) if roles else None


def _read_metadata(
    cursor: psycopg.Cursor,
    request: ContractMetadataRequest,
    column_names: dict[str, Any],
) -> ContractMetadataResponse:
    logger.info(
        "Reading contract metadata | doc_id=%s project_id=%s file_name=%s",
        request.docId,
        request.projId,
        request.file_name,
    )
    role_select = (
        f"{_quote_identifier(column_names['role'])}::text"
        if column_names["role"] is not None
        else "NULL"
    )
    role_flags: dict[str, str] = column_names.get("role_flags", {})
    role_flag_names = list(role_flags.keys())
    role_flag_selects = [
        f"{_quote_identifier(column_name)}"
        for column_name in role_flags.values()
    ]
    optional_role_flag_select = (
        ",\n            " + ",\n            ".join(role_flag_selects)
        if role_flag_selects
        else ""
    )
    cursor.execute(
        f"""
        SELECT
            {_quote_identifier(column_names['contract_type'])},
            {_quote_identifier(column_names['jurisdiction'])},
            {role_select}
            {optional_role_flag_select}
        FROM contract_metadata
        WHERE {_where_clause(column_names)}
        LIMIT 1;
        """,
        _lookup_values(request),
    )
    row = cursor.fetchone()
    if row is None:
        logger.warning(
            "Contract metadata read found no row | doc_id=%s project_id=%s "
            "file_name=%s",
            request.docId,
            request.projId,
            request.file_name,
        )
        raise HTTPException(status_code=404, detail="Contract metadata not found")

    flag_roles = _roles_from_flag_columns(role_flag_names, tuple(row[3:]))
    response = ContractMetadataResponse(
        contractType=str(row[0]) if row[0] is not None else None,
        jurisdiction=str(row[1]) if row[1] is not None else None,
        role=flag_roles or (str(row[2]) if row[2] is not None else None),
    )
    logger.info(
        "Contract metadata read succeeded | doc_id=%s project_id=%s file_name=%s "
        "response=%s",
        request.docId,
        request.projId,
        request.file_name,
        response.model_dump(),
    )
    return response


def _update_metadata(
    cursor: psycopg.Cursor,
    request: ContractMetadataRequest,
    column_names: dict[str, Any],
) -> ContractMetadataResponse:
    assignments: list[str] = []
    values: list[str] = []
    updated_fields: list[str] = []
    role_value = request.normalized_role()
    if request.contractType is not None:
        assignments.append(f"{_quote_identifier(column_names['contract_type'])} = %s")
        values.append(request.normalized_contract_type())
        updated_fields.append("contractType")
    if request.jurisdiction is not None:
        assignments.append(f"{_quote_identifier(column_names['jurisdiction'])} = %s")
        values.append(request.normalized_jurisdiction())
        updated_fields.append("jurisdiction")
    if (
        role_value is not None
        and column_names["role"] is not None
        and column_names["role"] != "parties"
    ):
        assignments.append(f"{_quote_identifier(column_names['role'])} = %s")
        values.append(role_value)
        updated_fields.append("role")
    elif request.role is not None:
        logger.warning(
            "Ignoring role update because contract_metadata has no writable role column | "
            "doc_id=%s project_id=%s file_name=%s",
            request.docId,
            request.projId,
            request.file_name,
        )
    if column_names["updated_at"] is not None:
        assignments.append(f"{_quote_identifier(column_names['updated_at'])} = now()")

    if not assignments:
        logger.info(
            "Contract metadata update had no writable fields; falling back to read | "
            "doc_id=%s project_id=%s file_name=%s",
            request.docId,
            request.projId,
            request.file_name,
        )
        return _read_metadata(cursor, request, column_names)

    logger.info(
        "Updating contract metadata | doc_id=%s project_id=%s file_name=%s "
        "updated_fields=%s",
        request.docId,
        request.projId,
        request.file_name,
        updated_fields,
    )
    role_select = (
        f"{_quote_identifier(column_names['role'])}::text"
        if column_names["role"] is not None
        else "NULL"
    )

    cursor.execute(
        f"""
        UPDATE contract_metadata
        SET {", ".join(assignments)}
        WHERE {_where_clause(column_names)}
        RETURNING
            {_quote_identifier(column_names['contract_type'])},
            {_quote_identifier(column_names['jurisdiction'])},
            {role_select};
        """,
        (*values, *_lookup_values(request)),
    )
    row = cursor.fetchone()
    if row is None:
        logger.warning(
            "Contract metadata update found no row | doc_id=%s project_id=%s "
            "file_name=%s updated_fields=%s",
            request.docId,
            request.projId,
            request.file_name,
            updated_fields,
        )
        raise HTTPException(status_code=404, detail="Contract metadata not found")

    response = ContractMetadataResponse(
        contractType=str(row[0]) if row[0] is not None else None,
        jurisdiction=str(row[1]) if row[1] is not None else None,
        role=str(row[2]) if row[2] is not None else None,
    )
    logger.info(
        "Contract metadata update succeeded | doc_id=%s project_id=%s file_name=%s "
        "updated_fields=%s response=%s",
        request.docId,
        request.projId,
        request.file_name,
        updated_fields,
        response.model_dump(),
    )
    return response


def _get_or_update_metadata(request: ContractMetadataRequest) -> ContractMetadataResponse:
    operation = "update" if request.has_confirmation_values() else "read"
    logger.info(
        "Contract metadata confirmation started | operation=%s doc_id=%s "
        "project_id=%s file_name=%s has_contract_type=%s has_jurisdiction=%s "
        "has_role=%s",
        operation,
        request.docId,
        request.projId,
        request.file_name,
        request.contractType is not None,
        request.jurisdiction is not None,
        request.normalized_role() is not None,
    )
    try:
        with _postgres_connect() as connection:
            with connection.cursor() as cursor:
                _update_document_status(cursor, request)
                column_names = _contract_metadata_columns(cursor)
                if request.has_metadata_values():
                    response = _update_metadata(cursor, request, column_names)
                else:
                    response = _read_metadata(cursor, request, column_names)
                logger.info(
                    "Contract metadata confirmation completed | operation=%s "
                    "doc_id=%s project_id=%s file_name=%s",
                    operation,
                    request.docId,
                    request.projId,
                    request.file_name,
                )

        _send_risk_and_redlining_event(request)
        return response
    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Contract metadata confirmation failed | doc_id=%s project_id=%s file_name=%s",
            request.docId,
            request.projId,
            request.file_name,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Contract metadata confirmation failed: {error}",
        ) from error


def _required_query_value(field_name: str, value: str | None) -> str:
    if value is None or not value.strip():
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} query parameter is required",
        )
    return value.strip()


@app.get(
    "/contractMetadataUserConfirmation",
    response_model=ContractMetadataResponse,
)
@app.get(
    "/contractMetadataUserConfirmation/",
    response_model=ContractMetadataResponse,
    include_in_schema=False,
)
def get_contract_metadata_user_confirmation(
    docId: str | None = Query(default=None),
    projId: str | None = Query(default=None),
    file_name: str | None = Query(default=None),
    documentId: str | None = Query(default=None),
    projectId: str | None = Query(default=None),
    fileName: str | None = Query(default=None),
    filename: str | None = Query(default=None),
    fine_name: str | None = Query(default=None),
) -> ContractMetadataResponse:
    request = ContractMetadataRequest(
        docId=_required_query_value("docId", docId or documentId),
        projId=_required_query_value("projId", projId or projectId),
        file_name=_required_query_value(
            "file_name",
            file_name or fileName or filename or fine_name,
        ),
    )
    return _get_or_update_metadata(request)


@app.post(
    "/contractMetadataUserConfirmation",
    response_model=ContractMetadataResponse,
)
@app.post(
    "/contractMetadataUserConfirmation/",
    response_model=ContractMetadataResponse,
    include_in_schema=False,
)
def post_contract_metadata_user_confirmation(
    request: ContractMetadataRequest,
) -> ContractMetadataResponse:
    return _get_or_update_metadata(request)


handler = Mangum(app)
