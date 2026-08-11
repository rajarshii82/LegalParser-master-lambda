"""FastAPI app for reading document processing status from Postgres."""

from __future__ import annotations

import json
import logging
import os
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen

from fastapi import APIRouter, FastAPI, Header, HTTPException, Path
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, root_validator

try:
    from mangum import Mangum
except ModuleNotFoundError:
    Mangum = None


AWS_REGION = os.getenv("AWS_REGION", "us-east-2")
POSTGRES_URL = os.getenv("POSTGRES_URL", "")
DOCUMENTS_TABLE = "documents"
COGNITO_REGION = os.getenv("COGNITO_REGION", AWS_REGION)
COGNITO_USER_POOL_ID = os.getenv("COGNITO_USER_POOL_ID", "")
COGNITO_APP_CLIENT_ID = os.getenv("COGNITO_APP_CLIENT_ID", "")
COGNITO_ISSUER = os.getenv("COGNITO_ISSUER", "")
if not COGNITO_ISSUER and COGNITO_USER_POOL_ID:
    COGNITO_ISSUER = (
        f"https://cognito-idp.{COGNITO_REGION}.amazonaws.com/"
        f"{COGNITO_USER_POOL_ID}"
    )
COGNITO_JWKS_URL = os.getenv(
    "COGNITO_JWKS_URL",
    f"{COGNITO_ISSUER}/.well-known/jwks.json" if COGNITO_ISSUER else "",
)
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
DEFAULT_CORS_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:5173",
    "http://localhost:8000",
    "http://localhost:8004",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:8000",
    "http://127.0.0.1:8004",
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

router = APIRouter()
logger = logging.getLogger(__name__)
_JWKS_CACHE: dict[str, dict[str, Any]] = {}

app = FastAPI(title="Legal DB Status API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_origin_regex=CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

logging.basicConfig(level=LOG_LEVEL)
logger.setLevel(LOG_LEVEL)
handler = Mangum(app) if Mangum is not None else None


class DbStatusUpdateRequest(BaseModel):
    project_name: str = Field(..., min_length=1)
    filename: str | None = Field(default=None, min_length=1)
    fileNames: list[str] | None = None

    @root_validator(pre=True)
    def normalize_frontend_payload(cls, values: Any) -> Any:
        """Accept frontend spellings used by the existing APIs."""
        if not isinstance(values, dict):
            return values

        normalized = dict(values)
        aliases = {
            "project_name": ("project_name", "projectName", "ProjName", "projName"),
            "filename": ("filename", "fileName", "FileName"),
            "fileNames": ("fileNames", "filenames", "file_names", "FileNames"),
        }
        for canonical_name, candidate_names in aliases.items():
            if canonical_name in normalized:
                continue
            for candidate_name in candidate_names:
                if candidate_name in normalized:
                    normalized[canonical_name] = normalized[candidate_name]
                    break
        return normalized


class DbStatusUpdateResponse(BaseModel):
    tenant_id: str
    project_name: str
    project_id: str | None = None
    filename: str
    status: str | None = None
    found: bool


class DbStatusUpdateBatchResponse(BaseModel):
    tenant_id: str
    project_name: str
    project_id: str | None = None
    files: list[DbStatusUpdateResponse]


if hasattr(DbStatusUpdateBatchResponse, "model_rebuild"):
    DbStatusUpdateBatchResponse.model_rebuild()


def _clean_s3_path_part(value: str, field_name: str) -> str:
    """Validate one user-provided S3 path segment."""
    cleaned = value.strip().strip("/")
    if not cleaned:
        raise HTTPException(status_code=400, detail=f"{field_name} cannot be blank.")
    if "\\" in cleaned or "/" in cleaned:
        raise HTTPException(
            status_code=400,
            detail=f"{field_name} must be a single S3 path segment.",
        )
    return cleaned


def _filename_variants(filename: str) -> list[str]:
    """Return likely documents.file_name values for one frontend filename."""
    stem, dot, suffix = filename.rpartition(".")
    extensionless = stem if dot and suffix else filename
    variants: list[str] = []
    for candidate in (filename, extensionless, f"{extensionless}.pdf"):
        if candidate and candidate not in variants:
            variants.append(candidate)
    return variants


def _set_app_tenant_id(connection: Any, tenant_id: str | None) -> None:
    """Set the Postgres RLS tenant context for this connection."""
    if not tenant_id:
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT set_config('app.tenant_id', %s, false)", (tenant_id,))


def _postgres_connect(tenant_id: str | None = None) -> Any:
    """Connect to Postgres using either psycopg v3 or psycopg2."""
    if not POSTGRES_URL:
        raise HTTPException(
            status_code=500,
            detail="Set POSTGRES_URL before reading document status.",
        )

    try:
        import psycopg

        connection = psycopg.connect(POSTGRES_URL)
        _set_app_tenant_id(connection, tenant_id)
        return connection
    except ImportError as psycopg_error:
        try:
            import psycopg2

            connection = psycopg2.connect(POSTGRES_URL)
            _set_app_tenant_id(connection, tenant_id)
            return connection
        except ImportError:
            raise HTTPException(
                status_code=500,
                detail=(
                    "A Postgres driver with libpq is required. Install one with: "
                    'python -m pip install "psycopg[binary]"'
                ),
            ) from psycopg_error


def _quote_identifier(identifier: str) -> str:
    """Quote a trusted Postgres identifier."""
    return '"' + identifier.replace('"', '""') + '"'


def _matching_column(
    columns: set[str],
    candidates: tuple[str, ...],
    table_name: str,
) -> str:
    for candidate in candidates:
        if candidate in columns:
            return candidate
    raise HTTPException(
        status_code=500,
        detail=(
            f"{table_name} table is missing one of the required status "
            f"columns: {', '.join(candidates)}"
        ),
    )


def _bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise HTTPException(
            status_code=401,
            detail="Authorization header is required.",
        )

    scheme, _, token = authorization.strip().partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status_code=401,
            detail="Authorization header must be Bearer <jwt>.",
        )
    return token.strip()


def _load_cognito_jwks(jwks_url: str) -> dict[str, Any]:
    """Fetch and cache the Cognito public signing keys."""
    try:
        with urlopen(jwks_url, timeout=10) as response:
            jwks = json.loads(response.read().decode("utf-8"))
    except (OSError, URLError, TimeoutError, json.JSONDecodeError) as error:
        logger.exception("Failed to fetch Cognito JWKS from %s", jwks_url)
        raise HTTPException(
            status_code=502,
            detail=f"Failed to fetch Cognito signing keys: {error}",
        ) from error

    _JWKS_CACHE[jwks_url] = jwks
    return jwks


def _get_cognito_jwks(jwks_url: str) -> dict[str, Any]:
    if jwks_url not in _JWKS_CACHE:
        return _load_cognito_jwks(jwks_url)
    return _JWKS_CACHE[jwks_url]


def _find_cognito_signing_key(
    jwks_url: str,
    key_id: str | None,
) -> dict[str, Any] | None:
    jwks = _get_cognito_jwks(jwks_url)
    key = next(
        (
            jwk_key
            for jwk_key in jwks.get("keys", [])
            if jwk_key.get("kid") == key_id
        ),
        None,
    )
    if key is not None:
        return key

    _JWKS_CACHE.pop(jwks_url, None)
    jwks = _load_cognito_jwks(jwks_url)
    return next(
        (
            jwk_key
            for jwk_key in jwks.get("keys", [])
            if jwk_key.get("kid") == key_id
        ),
        None,
    )


def _cognito_sub_from_authorization(authorization: str | None) -> str:
    token = _bearer_token(authorization)

    try:
        from jose import JWTError, jwt
    except ModuleNotFoundError as error:
        raise HTTPException(
            status_code=500,
            detail="python-jose is required for Cognito JWT validation.",
        ) from error

    try:
        header = jwt.get_unverified_header(token)
        unverified_claims = jwt.get_unverified_claims(token)
    except JWTError as error:
        raise HTTPException(status_code=401, detail="Invalid JWT.") from error

    issuer = COGNITO_ISSUER or str(unverified_claims.get("iss") or "").rstrip("/")
    if not issuer:
        raise HTTPException(status_code=401, detail="Cognito JWT is missing issuer.")
    jwks_url = COGNITO_JWKS_URL or f"{issuer}/.well-known/jwks.json"

    key = _find_cognito_signing_key(jwks_url, header.get("kid"))
    if key is None:
        raise HTTPException(status_code=401, detail="JWT signing key not found.")

    try:
        payload = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            issuer=issuer,
            options={"verify_aud": False},
        )
    except JWTError as error:
        raise HTTPException(status_code=401, detail="Invalid Cognito JWT.") from error

    token_use = payload.get("token_use")
    if token_use not in {"access", "id"}:
        raise HTTPException(status_code=401, detail="Unsupported Cognito token use.")

    if COGNITO_APP_CLIENT_ID:
        token_client_id = payload.get("aud") or payload.get("client_id")
        if token_client_id != COGNITO_APP_CLIENT_ID:
            raise HTTPException(
                status_code=401,
                detail="Cognito JWT was not issued for this app client.",
            )

    cognito_sub = str(payload.get("sub") or "").strip()
    if not cognito_sub:
        raise HTTPException(status_code=401, detail="Cognito JWT is missing sub.")
    return cognito_sub


def _resolve_project_id(
    cursor: Any,
    tenant_id: str,
    project_name: str,
    project_columns: set[str],
    user_columns: set[str],
) -> str | None:
    """Resolve projects.id from project name, preferring the Cognito-owned project."""
    project_id_column = _matching_column(
        project_columns,
        ("id", "project_id", "projectId"),
        "projects",
    )
    project_user_id_column = _matching_column(
        project_columns,
        ("user_id", "userId"),
        "projects",
    )
    project_name_column = _matching_column(
        project_columns,
        ("name", "project_name", "projectName", "ProjName", "projName"),
        "projects",
    )
    user_id_column = _matching_column(
        user_columns,
        ("id", "user_id", "userId"),
        "users",
    )
    cognito_sub_column = _matching_column(
        user_columns,
        ("cognito_sub", "cognitoSub", "sub", "tenant_id", "tenantId"),
        "users",
    )

    owned_project_sql = f"""
        SELECT p.{_quote_identifier(project_id_column)}
        FROM {_quote_identifier("projects")} AS p
        JOIN {_quote_identifier("users")} AS u
          ON p.{_quote_identifier(project_user_id_column)}::text
           = u.{_quote_identifier(user_id_column)}::text
        WHERE u.{_quote_identifier(cognito_sub_column)}::text = %s
          AND p.{_quote_identifier(project_name_column)} = %s
        LIMIT 2
    """
    cursor.execute(owned_project_sql, (tenant_id, project_name))
    project_rows = cursor.fetchall()

    if not project_rows:
        project_by_name_sql = f"""
            SELECT p.{_quote_identifier(project_id_column)}
            FROM {_quote_identifier("projects")} AS p
            WHERE p.{_quote_identifier(project_name_column)} = %s
            LIMIT 2
        """
        cursor.execute(project_by_name_sql, (project_name,))
        project_rows = cursor.fetchall()

    if not project_rows:
        return None
    if len(project_rows) > 1:
        raise HTTPException(
            status_code=409,
            detail="Multiple projects match this name; cannot safely read status.",
        )
    return str(project_rows[0][0])


def read_document_status(
    tenant_id: str,
    project_name: str,
    filename: str,
) -> DbStatusUpdateResponse:
    """Read one document status for the tenant-owned project and file."""
    metadata_sql = """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name IN (%s, %s, %s)
    """
    try:
        with _postgres_connect(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(metadata_sql, (DOCUMENTS_TABLE, "projects", "users"))
                table_columns: dict[str, set[str]] = {
                    DOCUMENTS_TABLE: set(),
                    "projects": set(),
                    "users": set(),
                }
                for table_name, column_name in cursor.fetchall():
                    table_columns[str(table_name)].add(str(column_name))

                document_columns = table_columns[DOCUMENTS_TABLE]
                project_columns = table_columns["projects"]
                user_columns = table_columns["users"]
                if not document_columns:
                    raise HTTPException(
                        status_code=500,
                        detail=f"{DOCUMENTS_TABLE} table was not found.",
                    )
                if not project_columns:
                    raise HTTPException(
                        status_code=500,
                        detail="projects table was not found.",
                    )
                if not user_columns:
                    raise HTTPException(
                        status_code=500,
                        detail="users table was not found.",
                    )

                document_project_id_column = _matching_column(
                    document_columns,
                    ("project_id", "projectId"),
                    DOCUMENTS_TABLE,
                )
                filename_column = _matching_column(
                    document_columns,
                    ("file_name", "filename", "fileName", "FileName"),
                    DOCUMENTS_TABLE,
                )
                status_column = _matching_column(
                    document_columns,
                    ("status", "file_status", "fileStatus"),
                    DOCUMENTS_TABLE,
                )
                project_id = _resolve_project_id(
                    cursor, tenant_id, project_name, project_columns, user_columns
                )
                if project_id is None:
                    return DbStatusUpdateResponse(
                        tenant_id=tenant_id,
                        project_name=project_name,
                        project_id=None,
                        filename=filename,
                        status=None,
                        found=False,
                    )

                filenames = _filename_variants(filename)
                placeholders = ", ".join(["%s"] * len(filenames))
                status_sql = f"""
                    SELECT {_quote_identifier(status_column)}
                    FROM {_quote_identifier(DOCUMENTS_TABLE)}
                    WHERE {_quote_identifier(document_project_id_column)}::text = %s
                      AND {_quote_identifier(filename_column)} IN ({placeholders})
                    ORDER BY
                      CASE {_quote_identifier(filename_column)}
                        WHEN %s THEN 0
                        ELSE 1
                      END
                    LIMIT 1
                """
                cursor.execute(status_sql, (project_id, *filenames, filename))
                row = cursor.fetchone()

    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Failed to read document status for tenant=%s project=%s file=%s",
            tenant_id,
            project_name,
            filename,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Failed to read document status: {error}",
        ) from error

    return DbStatusUpdateResponse(
        tenant_id=tenant_id,
        project_name=project_name,
        project_id=project_id,
        filename=filename,
        status=str(row[0]) if row is not None and row[0] is not None else None,
        found=row is not None,
    )


def _db_status_response(
    request: DbStatusUpdateRequest,
    authorization: str | None,
    filename_override: str | None = None,
) -> DbStatusUpdateResponse | DbStatusUpdateBatchResponse:
    tenant_id = _clean_s3_path_part(
        _cognito_sub_from_authorization(authorization), "tenant_id"
    )
    project_name = _clean_s3_path_part(request.project_name, "project_name")
    if filename_override:
        filename = _clean_s3_path_part(filename_override, "filename")
        return read_document_status(tenant_id, project_name, filename)

    if request.fileNames is not None:
        if not request.fileNames:
            raise HTTPException(
                status_code=400,
                detail="fileNames cannot be empty.",
            )
        filenames = [
            _clean_s3_path_part(request_filename, "filename")
            for request_filename in request.fileNames
        ]
        files = [
            read_document_status(tenant_id, project_name, filename)
            for filename in filenames
        ]
        project_id = next(
            (status.project_id for status in files if status.project_id), None
        )
        return DbStatusUpdateBatchResponse(
            tenant_id=tenant_id,
            project_name=project_name,
            project_id=project_id,
            files=files,
        )

    filename_value = filename_override or request.filename
    if not filename_value:
        raise HTTPException(
            status_code=400,
            detail="filename or fileNames is required in the request body or URL path.",
        )
    filename = _clean_s3_path_part(filename_value, "filename")
    return read_document_status(tenant_id, project_name, filename)


@router.post(
    "/DbStatusUpdate",
    response_model=DbStatusUpdateResponse | DbStatusUpdateBatchResponse,
)
@router.post(
    "/DbStatusUpdate/",
    response_model=DbStatusUpdateResponse | DbStatusUpdateBatchResponse,
    include_in_schema=False,
)
@router.post(
    "/dbstatusupdate",
    response_model=DbStatusUpdateResponse | DbStatusUpdateBatchResponse,
    include_in_schema=False,
)
@router.post(
    "/dbstatusupdate/",
    response_model=DbStatusUpdateResponse | DbStatusUpdateBatchResponse,
    include_in_schema=False,
)
@router.post(
    "/db-status-update",
    response_model=DbStatusUpdateResponse | DbStatusUpdateBatchResponse,
    include_in_schema=False,
)
@router.post(
    "/db-status-update/",
    response_model=DbStatusUpdateResponse | DbStatusUpdateBatchResponse,
    include_in_schema=False,
)
def db_status_update(
    request: DbStatusUpdateRequest,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> DbStatusUpdateResponse | DbStatusUpdateBatchResponse:
    return _db_status_response(request, authorization)


@router.get(
    "/DbStatusUpdate/{filename}",
    response_model=DbStatusUpdateResponse,
    include_in_schema=False,
)
@router.get(
    "/dbstatusupdate/{filename}",
    response_model=DbStatusUpdateResponse,
    include_in_schema=False,
)
@router.get(
    "/db-status-update/{filename}",
    response_model=DbStatusUpdateResponse,
    include_in_schema=False,
)
def db_status_update_by_path(
    request: DbStatusUpdateRequest,
    filename: str = Path(..., min_length=1),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> DbStatusUpdateResponse:
    return _db_status_response(request, authorization, filename)


app.include_router(router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("DbStatusUpdate:app", host="0.0.0.0", port=8006, reload=True)
