"""FastAPI endpoint for retrieving contract executive review rows."""

from __future__ import annotations

import logging
import os
from typing import Any

import psycopg
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from mangum import Mangum
from pydantic import BaseModel, Field


LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
POSTGRES_URL = os.getenv("POSTGRES_URL", "")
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

TABLE_NAME = "public.contract_executive_review"

logging.basicConfig(level=LOG_LEVEL)
logger = logging.getLogger(__name__)
logger.setLevel(LOG_LEVEL)

app = FastAPI(title="Contract Executive Review Retrieval API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_origin_regex=CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)


class ContractExecutiveReviewRetrievalResponse(BaseModel):
    count: int
    items: list[dict[str, Any]] = Field(default_factory=list)


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    query_keys = sorted(request.query_params.keys())
    origin = request.headers.get("origin")
    logger.info(
        "Contract executive review retrieval request received | method=%s path=%s query_keys=%s origin=%s",
        request.method,
        request.url.path,
        query_keys,
        origin,
    )
    try:
        response = await call_next(request)
    except Exception:
        logger.exception(
            "Contract executive review retrieval request failed with unhandled error | method=%s path=%s "
            "query_keys=%s",
            request.method,
            request.url.path,
            query_keys,
        )
        raise

    logger.info(
        "Contract executive review retrieval request completed | method=%s path=%s status_code=%s",
        request.method,
        request.url.path,
        response.status_code,
    )
    return response


@app.exception_handler(HTTPException)
async def http_exception_logger(request: Request, exc: HTTPException) -> JSONResponse:
    logger.warning(
        "Contract executive review retrieval request returned HTTP error | method=%s path=%s "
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
        "Contract executive review retrieval request validation failed | method=%s path=%s errors=%s",
        request.method,
        request.url.path,
        exc.errors(),
    )
    return JSONResponse(status_code=422, content={"detail": exc.errors()})


def _postgres_connect() -> psycopg.Connection:
    if not POSTGRES_URL:
        raise HTTPException(
            status_code=500,
            detail="POSTGRES_URL environment variable is required",
        )
    return psycopg.connect(POSTGRES_URL)


def _table_exists(cursor: psycopg.Cursor) -> bool:
    cursor.execute(
        """
        SELECT EXISTS (
            SELECT 1
            FROM information_schema.tables
            WHERE table_schema = 'public'
              AND table_name = 'contract_executive_review'
        );
        """
    )
    row = cursor.fetchone()
    return bool(row and row[0])


def _first_text(*values: str | None) -> str | None:
    for value in values:
        if value is not None and value.strip():
            return value.strip()
    return None


def _append_filter(
    filters: list[str],
    values: list[str],
    column_name: str,
    value: str | None,
) -> None:
    if value is None:
        return
    filters.append(f"{column_name}::text = %s")
    values.append(value)


def _append_text_filter(
    filters: list[str],
    values: list[str],
    expression: str,
    value: str | None,
) -> None:
    if value is None:
        return
    filters.append(f"{expression} = %s")
    values.append(value)


@app.get("/contractExecutiveReviewRetrieval", response_model=ContractExecutiveReviewRetrievalResponse)
@app.get("/contractExecutiveReviewRetrieval/", response_model=ContractExecutiveReviewRetrievalResponse, include_in_schema=False)
@app.get("/ContractExecutiveReviewRetrieval", response_model=ContractExecutiveReviewRetrievalResponse, include_in_schema=False)
@app.get("/ContractExecutiveReviewRetrieval/", response_model=ContractExecutiveReviewRetrievalResponse, include_in_schema=False)
@app.get("/contract-executive-review-retrieval", response_model=ContractExecutiveReviewRetrievalResponse, include_in_schema=False)
@app.get("/contract-executive-review-retrieval/", response_model=ContractExecutiveReviewRetrievalResponse, include_in_schema=False)
def get_contract_executive_review_retrieval(
    id: str | None = Query(default=None),
    document_id: str | None = Query(default=None),
    documentId: str | None = Query(default=None),
    docId: str | None = Query(default=None),
    project_id: str | None = Query(default=None),
    projectId: str | None = Query(default=None),
    projId: str | None = Query(default=None),
    file_name: str | None = Query(default=None),
    fileName: str | None = Query(default=None),
    filename: str | None = Query(default=None),
    fine_name: str | None = Query(default=None),
    status: str | None = Query(
        default=None,
        description="Accepted for compatibility; document processing status does not filter saved reviews.",
    ),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> ContractExecutiveReviewRetrievalResponse:
    filters: list[str] = []
    values: list[str] = []
    document_filters: list[str] = []
    document_values: list[str] = []

    _append_filter(filters, values, "cer.id", _first_text(id))
    _append_filter(
        document_filters,
        document_values,
        "d.id",
        _first_text(document_id, documentId, docId),
    )
    _append_filter(
        document_filters,
        document_values,
        "d.project_id",
        _first_text(project_id, projectId, projId),
    )
    _append_text_filter(
        document_filters,
        document_values,
        """trim(both '"' from d.file_name::text)""",
        _first_text(file_name, fileName, filename, fine_name),
    )
    # Processing can advance after a review is saved. A frontend status snapshot
    # must not hide that review; its presence in this table determines availability.
    all_filters = [*filters, *document_filters]
    all_values = [*values, *document_values]
    where_clause = f"WHERE {' AND '.join(all_filters)}" if all_filters else ""
    logger.info(
        "Retrieving contract executive reviews | review_filters=%s document_filters=%s "
        "limit=%s offset=%s",
        len(filters),
        len(document_filters),
        limit,
        offset,
    )

    try:
        with _postgres_connect() as connection:
            with connection.cursor() as cursor:
                if not _table_exists(cursor):
                    raise HTTPException(
                        status_code=500,
                        detail="public.contract_executive_review table was not found",
                    )

                cursor.execute(
                    f"""
                    SELECT row_to_json(cer)
                    FROM {TABLE_NAME} AS cer
                    LEFT JOIN public.documents AS d
                      ON d.id::text = cer.document_id::text
                    {where_clause}
                    ORDER BY cer.created_at DESC NULLS LAST, cer.id
                    LIMIT %s
                    OFFSET %s;
                    """,
                    (*all_values, limit, offset),
                )
                rows = [row[0] for row in cursor.fetchall()]

        logger.info("Contract executive reviews retrieved | count=%s", len(rows))
        return ContractExecutiveReviewRetrievalResponse(count=len(rows), items=rows)
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("Contract executive review retrieval failed")
        raise HTTPException(
            status_code=502,
            detail=f"Contract executive review retrieval failed: {error}",
        ) from error


handler = Mangum(app)
