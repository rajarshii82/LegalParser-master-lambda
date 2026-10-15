"""FastAPI endpoint for retrieving clause risk review rows."""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any
from uuid import UUID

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

TABLE_NAME = "public.clause_risk_review"

logging.basicConfig(level=LOG_LEVEL)
logger = logging.getLogger(__name__)
logger.setLevel(LOG_LEVEL)

app = FastAPI(title="Risk Retrieval API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_origin_regex=CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["GET", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)


class ClauseRiskReviewRow(BaseModel):
    id: UUID
    document_id: UUID
    playbook_clause_id: UUID
    uploaded_clause_chunk: UUID | None
    clause: str | None
    confidence: float | None
    risk_score: float | None
    supporting_clauses: str | None
    overall_risk: str
    compliance_status: str
    headline: str | None
    risk_reason: str | None
    business_impact: str | None
    recommendation: str | None
    redline_summary: str | None
    redlined_clause: str | None
    diff_json: Any | None
    high_count: int | None
    medium_count: int | None
    low_count: int | None
    passed_count: int | None
    failed_count: int | None
    created_at: datetime | None


class RiskRetrievalResponse(BaseModel):
    count: int
    items: list[ClauseRiskReviewRow] = Field(default_factory=list)


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    query_keys = sorted(request.query_params.keys())
    origin = request.headers.get("origin")
    logger.info(
        "Risk retrieval request received | method=%s path=%s query_keys=%s origin=%s",
        request.method,
        request.url.path,
        query_keys,
        origin,
    )
    try:
        response = await call_next(request)
    except Exception:
        logger.exception(
            "Risk retrieval request failed with unhandled error | method=%s path=%s "
            "query_keys=%s",
            request.method,
            request.url.path,
            query_keys,
        )
        raise

    logger.info(
        "Risk retrieval request completed | method=%s path=%s status_code=%s",
        request.method,
        request.url.path,
        response.status_code,
    )
    return response


@app.exception_handler(HTTPException)
async def http_exception_logger(request: Request, exc: HTTPException) -> JSONResponse:
    logger.warning(
        "Risk retrieval request returned HTTP error | method=%s path=%s "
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
        "Risk retrieval request validation failed | method=%s path=%s errors=%s",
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
              AND table_name = 'clause_risk_review'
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


def _row_to_model(row: tuple[Any, ...]) -> ClauseRiskReviewRow:
    return ClauseRiskReviewRow(
        id=row[0],
        document_id=row[1],
        playbook_clause_id=row[2],
        uploaded_clause_chunk=row[3],
        clause=row[4],
        confidence=float(row[5]) if row[5] is not None else None,
        risk_score=float(row[6]) if row[6] is not None else None,
        supporting_clauses=row[7],
        overall_risk=row[8],
        compliance_status=row[9],
        headline=row[10],
        risk_reason=row[11],
        business_impact=row[12],
        recommendation=row[13],
        redline_summary=row[14],
        redlined_clause=row[15],
        diff_json=row[16],
        high_count=row[17],
        medium_count=row[18],
        low_count=row[19],
        passed_count=row[20],
        failed_count=row[21],
        created_at=row[22],
    )


@app.get("/riskRetrieval", response_model=RiskRetrievalResponse)
@app.get("/riskRetrieval/", response_model=RiskRetrievalResponse, include_in_schema=False)
@app.get("/RiskRetrieval", response_model=RiskRetrievalResponse, include_in_schema=False)
@app.get("/RiskRetrieval/", response_model=RiskRetrievalResponse, include_in_schema=False)
@app.get("/risk-retrieval", response_model=RiskRetrievalResponse, include_in_schema=False)
@app.get("/risk-retrieval/", response_model=RiskRetrievalResponse, include_in_schema=False)
def get_risk_retrieval(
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
    status: str | None = Query(default=None),
    playbook_clause_id: str | None = Query(default=None),
    playbookClauseId: str | None = Query(default=None),
    uploaded_clause_chunk: str | None = Query(default=None),
    uploadedClauseChunk: str | None = Query(default=None),
    overall_risk: str | None = Query(default=None),
    overallRisk: str | None = Query(default=None),
    compliance_status: str | None = Query(default=None),
    complianceStatus: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> RiskRetrievalResponse:
    filters: list[str] = []
    values: list[str] = []
    document_filters: list[str] = []
    document_values: list[str] = []

    _append_filter(filters, values, "crr.id", _first_text(id))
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
    _append_filter(document_filters, document_values, "d.status", _first_text(status))
    _append_filter(
        filters,
        values,
        "crr.playbook_clause_id",
        _first_text(playbook_clause_id, playbookClauseId),
    )
    _append_filter(
        filters,
        values,
        "crr.uploaded_clause_chunk",
        _first_text(uploaded_clause_chunk, uploadedClauseChunk),
    )
    _append_filter(
        filters,
        values,
        "crr.overall_risk",
        _first_text(overall_risk, overallRisk),
    )
    _append_filter(
        filters,
        values,
        "crr.compliance_status",
        _first_text(compliance_status, complianceStatus),
    )

    all_filters = [*filters, *document_filters]
    all_values = [*values, *document_values]
    where_clause = f"WHERE {' AND '.join(all_filters)}" if all_filters else ""
    logger.info(
        "Retrieving clause risk reviews | risk_filters=%s document_filters=%s "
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
                        detail="public.clause_risk_review table was not found",
                    )

                cursor.execute(
                    f"""
                    SELECT
                        crr.id,
                        crr.document_id,
                        crr.playbook_clause_id,
                        crr.uploaded_clause_chunk,
                        crr.clause,
                        crr.confidence,
                        crr.risk_score,
                        crr.supporting_clauses,
                        crr.overall_risk,
                        crr.compliance_status,
                        crr.headline,
                        crr.risk_reason,
                        crr.business_impact,
                        crr.recommendation,
                        crr.redline_summary,
                        crr.redlined_clause,
                        crr.diff_json,
                        crr.high_count,
                        crr.medium_count,
                        crr.low_count,
                        crr.passed_count,
                        crr.failed_count,
                        crr.created_at
                    FROM {TABLE_NAME} AS crr
                    LEFT JOIN public.documents AS d
                      ON d.id::text = crr.document_id::text
                    {where_clause}
                    ORDER BY crr.created_at DESC NULLS LAST, crr.id
                    LIMIT %s
                    OFFSET %s;
                    """,
                    (*all_values, limit, offset),
                )
                rows = [_row_to_model(row) for row in cursor.fetchall()]

        logger.info("Clause risk reviews retrieved | count=%s", len(rows))
        return RiskRetrievalResponse(count=len(rows), items=rows)
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("Risk retrieval failed")
        raise HTTPException(
            status_code=502,
            detail=f"Risk retrieval failed: {error}",
        ) from error


handler = Mangum(app)
