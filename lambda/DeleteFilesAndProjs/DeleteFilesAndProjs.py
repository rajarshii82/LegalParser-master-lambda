"""Standalone FastAPI app for deleting uploaded legal files and generated chunk JSON.

Run with:
    python DeleteFilesAndProjs.py

Or with uvicorn:
    uvicorn DeleteFilesAndProjs:app --reload --port 8005
"""

from __future__ import annotations

import logging
import os
import json
from functools import lru_cache
from pathlib import PurePosixPath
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

try:
    import boto3
    from botocore.config import Config
except ModuleNotFoundError:
    boto3 = None
    Config = None


AWS_ACCESS_KEY_ID = os.getenv("AWS_ACCESS_KEY_ID", "")
AWS_SECRET_ACCESS_KEY = os.getenv("AWS_SECRET_ACCESS_KEY", "")
AWS_SESSION_TOKEN = os.getenv("AWS_SESSION_TOKEN", "")
AWS_REGION = os.getenv("AWS_REGION", "us-east-2")
S3_UPLOAD_BUCKET = os.getenv("S3_UPLOAD_BUCKET", "legaldoc-upload-dev-east2")
S3_CHUNKING_BUCKET = os.getenv(
    "S3_CHUNKING_BUCKET", "legal-chunking-json-upload-dev-east2"
)
POSTGRES_URL = os.getenv("POSTGRES_URL", "")
DOCUMENT_CHUNKS_TABLE = "document_chunks"
DOCUMENTS_TABLE = "documents"
DOCUMENTS_SUMMARY_TABLE = "documents_summary"
CONTRACT_METADATA_TABLE = "contract_metadata"
CLAUSE_RISK_REVIEW_TABLE = "clause_risk_review"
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

app = FastAPI(title="Legal File Deletion API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_origin_regex=CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["Authorization", "Content-Type", "Accept"],
)

logging.basicConfig(level=LOG_LEVEL)
handler = Mangum(app) if Mangum is not None else None


class DeleteFilesAndProjsRequest(BaseModel):
    tenant_id: str | None = None
    project_name: str = Field(..., min_length=1)
    filename: str | None = Field(default=None, min_length=1)
    fileNames: list[str] | None = None
    deleteProject: bool = False

    @root_validator(pre=True)
    def normalize_frontend_payload(cls, values: Any) -> Any:
        """Accept common frontend spellings for tenant/project/file fields."""
        if not isinstance(values, dict):
            return values

        normalized = dict(values)
        cognito_payload = normalized.get("cognito")
        if (
            "tenant_id" not in normalized
            and isinstance(cognito_payload, dict)
            and "sub" in cognito_payload
        ):
            normalized["tenant_id"] = cognito_payload["sub"]
        aliases = {
            "tenant_id": (
                "tenant_id",
                "tenantId",
                "cognito_sub",
                "cognitoSub",
                "cognito[sub]",
                "sub",
            ),
            "project_name": ("project_name", "projectName", "ProjName", "projName"),
            "filename": ("filename", "fileName", "FileName"),
            "fileNames": ("fileNames", "filenames", "file_names", "FileNames"),
            "deleteProject": ("deleteProject", "deleteProjects", "deleteProj"),
        }
        for canonical_name, candidate_names in aliases.items():
            if canonical_name in normalized:
                continue
            for candidate_name in candidate_names:
                if candidate_name in normalized:
                    normalized[canonical_name] = normalized[candidate_name]
                    break
        return normalized


class DeletedS3Object(BaseModel):
    bucket: str
    key: str


class DeleteFilesAndProjsResponse(BaseModel):
    deleted: list[DeletedS3Object]
    deleted_chunk_rows: int = 0
    deleted_document_rows: int = 0
    deleted_summary_rows: int = 0
    deleted_contract_metadata_rows: int = 0
    deleted_risk_review_rows: int = 0
    deleted_project_rows: int = 0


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


def _filename_delete_variants(filename: str) -> list[str]:
    """Return temporary filename variants, preferring the extensionless stem."""
    stem = PurePosixPath(filename).stem
    variants: list[str] = []
    for candidate in (stem, filename):
        if candidate and candidate not in variants:
            variants.append(candidate)
    return variants


@lru_cache(maxsize=1)
def _s3_client() -> Any:
    """Create an S3 client using configured credentials or the default AWS chain."""
    if boto3 is None:
        raise HTTPException(
            status_code=500,
            detail="boto3 is required for S3 deletion. Install it with: pip install boto3",
        )

    client_kwargs: dict[str, Any] = {
        "region_name": AWS_REGION,
        "endpoint_url": f"https://s3.{AWS_REGION}.amazonaws.com",
    }
    if Config is not None:
        client_kwargs["config"] = Config(signature_version="s3v4")
    if AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY:
        client_kwargs.update(
            {
                "aws_access_key_id": AWS_ACCESS_KEY_ID,
                "aws_secret_access_key": AWS_SECRET_ACCESS_KEY,
            }
        )
        if AWS_SESSION_TOKEN:
            client_kwargs["aws_session_token"] = AWS_SESSION_TOKEN
    return boto3.client("s3", **client_kwargs)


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


def _summarize_jwks(jwks: dict[str, Any] | None) -> dict[str, Any]:
    keys = jwks.get("keys", []) if jwks else []
    return {
        "keys_count": len(keys),
        "kids": [key.get("kid") for key in keys],
        "key_uses": [key.get("use") for key in keys],
        "algorithms": [key.get("alg") for key in keys],
    }


def _summarize_jwt_headers(token_headers: dict[str, Any] | None) -> dict[str, Any]:
    if not token_headers:
        return {}
    return {
        "kid": token_headers.get("kid"),
        "alg": token_headers.get("alg"),
        "typ": token_headers.get("typ"),
    }


def _summarize_jwt_claims(claims: dict[str, Any] | None) -> dict[str, Any]:
    if not claims:
        return {}
    return {
        "iss": claims.get("iss"),
        "token_use": claims.get("token_use"),
        "aud": claims.get("aud"),
        "client_id": claims.get("client_id"),
        "sub_present": bool(claims.get("sub")),
        "exp": claims.get("exp"),
        "iat": claims.get("iat"),
    }


def _log_jwt_lookup(
    message: str,
    *,
    headers: dict[str, Any] | None,
    claims: dict[str, Any] | None,
    jwks: dict[str, Any] | None,
) -> None:
    logger.warning(
        "%s | cognito_issuer=%s | cognito_jwks_url=%s | jwt_headers=%s | "
        "jwt_claims=%s | jwks=%s",
        message,
        COGNITO_ISSUER,
        COGNITO_JWKS_URL,
        json.dumps(_summarize_jwt_headers(headers), default=str),
        json.dumps(_summarize_jwt_claims(claims), default=str),
        json.dumps(_summarize_jwks(jwks), default=str),
    )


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
    logger.info(
        "Cognito JWT signing key not found in cached JWKS; refreshed cache | kid=%s",
        key_id,
    )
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
    """Validate the Cognito JWT and return its subject."""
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
    except JWTError as error:
        raise HTTPException(status_code=401, detail="Invalid JWT header.") from error

    try:
        unverified_claims = jwt.get_unverified_claims(token)
    except JWTError as error:
        raise HTTPException(status_code=401, detail="Invalid JWT claims.") from error

    issuer = COGNITO_ISSUER or str(unverified_claims.get("iss") or "").rstrip("/")
    if not issuer:
        raise HTTPException(status_code=401, detail="Cognito JWT is missing issuer.")
    jwks_url = COGNITO_JWKS_URL or f"{issuer}/.well-known/jwks.json"

    key_id = header.get("kid")
    key = _find_cognito_signing_key(jwks_url, key_id)
    if key is None:
        _log_jwt_lookup(
            "JWT signing key not found after JWKS refresh",
            headers=header,
            claims=unverified_claims,
            jwks=_get_cognito_jwks(jwks_url),
        )
        raise HTTPException(
            status_code=401,
            detail="JWT signing key not found.",
        )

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
            detail="Set POSTGRES_URL before deleting document chunk rows.",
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
    table_name: str = DOCUMENT_CHUNKS_TABLE,
) -> str:
    for candidate in candidates:
        if candidate in columns:
            return candidate
    raise HTTPException(
        status_code=500,
        detail=(
            f"{table_name} table is missing one of the required delete "
            f"columns: {', '.join(candidates)}"
        ),
    )


def _optional_matching_column(
    columns: set[str],
    candidates: tuple[str, ...],
) -> str | None:
    return next((candidate for candidate in candidates if candidate in columns), None)


def _sql_placeholders(count: int) -> str:
    return ", ".join(["%s"] * count)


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
          ON (
            p.{_quote_identifier(project_user_id_column)}::text
              = u.{_quote_identifier(user_id_column)}::text
            OR p.{_quote_identifier(project_user_id_column)}::text
              = u.{_quote_identifier(cognito_sub_column)}::text
          )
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
            detail="Multiple projects match this name; cannot safely delete rows.",
        )
    return str(project_rows[0][0])


def delete_document_chunk_rows(
    tenant_id: str, project_name: str, filename: str
) -> int:
    """Delete chunk rows for the project id resolved from the projects table."""
    metadata_sql = """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name IN (%s, %s, %s)
    """

    try:
        with _postgres_connect(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(metadata_sql, (DOCUMENT_CHUNKS_TABLE, "projects", "users"))
                table_columns: dict[str, set[str]] = {
                    DOCUMENT_CHUNKS_TABLE: set(),
                    "projects": set(),
                    "users": set(),
                }
                for table_name, column_name in cursor.fetchall():
                    table_columns[str(table_name)].add(str(column_name))

                chunk_columns = table_columns[DOCUMENT_CHUNKS_TABLE]
                project_columns = table_columns["projects"]
                user_columns = table_columns["users"]
                if not chunk_columns:
                    raise HTTPException(
                        status_code=500,
                        detail=f"{DOCUMENT_CHUNKS_TABLE} table was not found.",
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

                chunk_project_id_column = _matching_column(
                    chunk_columns,
                    ("project_id", "projectId"),
                )
                filename_column = _matching_column(
                    chunk_columns, ("filename", "fileName", "FileName", "file_name")
                )
                project_id = _resolve_project_id(
                    cursor, tenant_id, project_name, project_columns, user_columns
                )

                if project_id is None:
                    logger.warning(
                        "No project id found for tenant=%s project=%s while deleting file=%s",
                        tenant_id,
                        project_name,
                        filename,
                    )
                    deleted_rows = 0
                else:
                    filename_variants = _filename_delete_variants(filename)
                    delete_sql = f"""
                        DELETE FROM {_quote_identifier(DOCUMENT_CHUNKS_TABLE)}
                        WHERE {_quote_identifier(chunk_project_id_column)}::text = %s
                          AND {_quote_identifier(filename_column)} IN (%s, %s)
                    """
                    cursor.execute(
                        delete_sql,
                        (
                            project_id,
                            filename_variants[0],
                            filename_variants[-1],
                        ),
                    )
                    deleted_rows = cursor.rowcount

                if not deleted_rows:
                    logger.warning(
                        "Deleted 0 %s rows for tenant=%s project=%s file variants=%s",
                        DOCUMENT_CHUNKS_TABLE,
                        tenant_id,
                        project_name,
                        _filename_delete_variants(filename),
                    )
            connection.commit()
    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Failed to delete %s rows for tenant=%s project=%s file=%s",
            DOCUMENT_CHUNKS_TABLE,
            tenant_id,
            project_name,
            filename,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Failed to delete {DOCUMENT_CHUNKS_TABLE} rows: {error}",
        ) from error

    return int(deleted_rows or 0)


def delete_document_rows(tenant_id: str, project_name: str, filename: str) -> int:
    """Delete documents rows for the resolved project and filename variants."""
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
                project_id = _resolve_project_id(
                    cursor, tenant_id, project_name, project_columns, user_columns
                )

                if project_id is None:
                    logger.warning(
                        "No project id found for tenant=%s project=%s while deleting %s file=%s",
                        tenant_id,
                        project_name,
                        DOCUMENTS_TABLE,
                        filename,
                    )
                    deleted_rows = 0
                else:
                    filename_variants = _filename_delete_variants(filename)
                    delete_sql = f"""
                        DELETE FROM {_quote_identifier(DOCUMENTS_TABLE)}
                        WHERE {_quote_identifier(document_project_id_column)}::text = %s
                          AND {_quote_identifier(filename_column)} IN (%s, %s)
                    """
                    cursor.execute(
                        delete_sql,
                        (
                            project_id,
                            filename_variants[0],
                            filename_variants[-1],
                        ),
                    )
                    deleted_rows = cursor.rowcount

                if not deleted_rows:
                    logger.warning(
                        "Deleted 0 %s rows for tenant=%s project=%s file variants=%s",
                        DOCUMENTS_TABLE,
                        tenant_id,
                        project_name,
                        _filename_delete_variants(filename),
                    )
            connection.commit()
    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Failed to delete %s rows for tenant=%s project=%s file=%s",
            DOCUMENTS_TABLE,
            tenant_id,
            project_name,
            filename,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Failed to delete {DOCUMENTS_TABLE} rows: {error}",
        ) from error

    return int(deleted_rows or 0)


def delete_document_summary_rows(
    tenant_id: str, project_name: str, filename: str
) -> int:
    """Delete document summary rows for the resolved project and filename variants."""
    metadata_sql = """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name IN (%s, %s, %s)
    """

    try:
        with _postgres_connect(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    metadata_sql, (DOCUMENTS_SUMMARY_TABLE, "projects", "users")
                )
                table_columns: dict[str, set[str]] = {
                    DOCUMENTS_SUMMARY_TABLE: set(),
                    "projects": set(),
                    "users": set(),
                }
                for table_name, column_name in cursor.fetchall():
                    table_columns[str(table_name)].add(str(column_name))

                summary_columns = table_columns[DOCUMENTS_SUMMARY_TABLE]
                project_columns = table_columns["projects"]
                user_columns = table_columns["users"]
                if not summary_columns:
                    raise HTTPException(
                        status_code=500,
                        detail=f"{DOCUMENTS_SUMMARY_TABLE} table was not found.",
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

                summary_project_id_column = _matching_column(
                    summary_columns,
                    ("project_id", "projectId"),
                    DOCUMENTS_SUMMARY_TABLE,
                )
                filename_column = _matching_column(
                    summary_columns,
                    ("file_name", "filename", "fileName", "FileName"),
                    DOCUMENTS_SUMMARY_TABLE,
                )
                project_id = _resolve_project_id(
                    cursor, tenant_id, project_name, project_columns, user_columns
                )

                if project_id is None:
                    logger.warning(
                        "No project id found for tenant=%s project=%s while deleting %s file=%s",
                        tenant_id,
                        project_name,
                        DOCUMENTS_SUMMARY_TABLE,
                        filename,
                    )
                    deleted_rows = 0
                else:
                    filename_variants = _filename_delete_variants(filename)
                    delete_sql = f"""
                        DELETE FROM {_quote_identifier(DOCUMENTS_SUMMARY_TABLE)}
                        WHERE {_quote_identifier(summary_project_id_column)}::text = %s
                          AND {_quote_identifier(filename_column)} IN (%s, %s)
                    """
                    cursor.execute(
                        delete_sql,
                        (
                            project_id,
                            filename_variants[0],
                            filename_variants[-1],
                        ),
                    )
                    deleted_rows = cursor.rowcount

                if not deleted_rows:
                    logger.warning(
                        "Deleted 0 %s rows for tenant=%s project=%s file variants=%s",
                        DOCUMENTS_SUMMARY_TABLE,
                        tenant_id,
                        project_name,
                        _filename_delete_variants(filename),
                    )
            connection.commit()
    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Failed to delete %s rows for tenant=%s project=%s file=%s",
            DOCUMENTS_SUMMARY_TABLE,
            tenant_id,
            project_name,
            filename,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Failed to delete {DOCUMENTS_SUMMARY_TABLE} rows: {error}",
        ) from error

    return int(deleted_rows or 0)


def delete_contract_metadata_rows(
    tenant_id: str, project_name: str, filename: str
) -> int:
    """Delete contract metadata rows for the resolved project and filename variants."""
    metadata_sql = """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name IN (%s, %s, %s, %s)
    """

    try:
        with _postgres_connect(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    metadata_sql,
                    (
                        CONTRACT_METADATA_TABLE,
                        "projects",
                        "users",
                        DOCUMENTS_TABLE,
                    ),
                )
                table_columns: dict[str, set[str]] = {
                    CONTRACT_METADATA_TABLE: set(),
                    "projects": set(),
                    "users": set(),
                    DOCUMENTS_TABLE: set(),
                }
                for table_name, column_name in cursor.fetchall():
                    table_columns[str(table_name)].add(str(column_name))

                metadata_columns = table_columns[CONTRACT_METADATA_TABLE]
                project_columns = table_columns["projects"]
                user_columns = table_columns["users"]
                document_columns = table_columns[DOCUMENTS_TABLE]
                if not metadata_columns:
                    logger.warning("%s table was not found while deleting file metadata.", CONTRACT_METADATA_TABLE)
                    return 0
                if not project_columns:
                    raise HTTPException(status_code=500, detail="projects table was not found.")
                if not user_columns:
                    raise HTTPException(status_code=500, detail="users table was not found.")

                metadata_project_id_column = _optional_matching_column(
                    metadata_columns,
                    ("project_id", "projectId", "projectid", "proj_id", "projId"),
                )
                metadata_document_id_column = _optional_matching_column(
                    metadata_columns,
                    ("doc_id", "docId", "document_id", "documentId", "documentid"),
                )
                filename_column = _optional_matching_column(
                    metadata_columns,
                    ("file_name", "filename", "fileName", "FileName", "fine_name"),
                )
                if (
                    (metadata_project_id_column is None and metadata_document_id_column is None)
                    or filename_column is None
                ):
                    logger.warning(
                        "%s is missing usable file metadata lookup columns; skipped file metadata delete. columns=%s",
                        CONTRACT_METADATA_TABLE,
                        sorted(metadata_columns),
                    )
                    return 0

                project_id = _resolve_project_id(
                    cursor, tenant_id, project_name, project_columns, user_columns
                )
                if project_id is None:
                    logger.warning(
                        "No project id found for tenant=%s project=%s while deleting %s file=%s",
                        tenant_id,
                        project_name,
                        CONTRACT_METADATA_TABLE,
                        filename,
                    )
                    deleted_rows = 0
                else:
                    filename_variants = _filename_delete_variants(filename)
                    delete_filters: list[str] = []
                    delete_values: list[str] = []
                    if metadata_project_id_column is not None:
                        delete_filters.append(
                            f"""
                            (
                              {_quote_identifier(metadata_project_id_column)}::text = %s
                              AND trim(both '"' from {_quote_identifier(filename_column)}::text)
                                IN (%s, %s)
                            )
                            """
                        )
                        delete_values.extend(
                            (project_id, filename_variants[0], filename_variants[-1])
                        )

                    document_ids: list[str] = []
                    if metadata_document_id_column is not None and document_columns:
                        document_id_column = _optional_matching_column(
                            document_columns,
                            ("id", "document_id", "documentId", "documentid", "doc_id", "docId"),
                        )
                        document_project_id_column = _optional_matching_column(
                            document_columns,
                            ("project_id", "projectId", "projectid", "proj_id", "projId"),
                        )
                        document_filename_column = _optional_matching_column(
                            document_columns,
                            ("file_name", "filename", "fileName", "FileName"),
                        )
                        if (
                            document_id_column is not None
                            and document_project_id_column is not None
                            and document_filename_column is not None
                        ):
                            cursor.execute(
                                f"""
                                SELECT {_quote_identifier(document_id_column)}::text
                                FROM {_quote_identifier(DOCUMENTS_TABLE)}
                                WHERE {_quote_identifier(document_project_id_column)}::text = %s
                                  AND trim(both '"' from {_quote_identifier(document_filename_column)}::text)
                                    IN (%s, %s)
                                """,
                                (project_id, filename_variants[0], filename_variants[-1]),
                            )
                            document_ids = [
                                str(row[0])
                                for row in cursor.fetchall()
                                if row and row[0] is not None
                            ]

                    if metadata_document_id_column is not None and document_ids:
                        delete_filters.append(
                            f"{_quote_identifier(metadata_document_id_column)}::text "
                            f"IN ({_sql_placeholders(len(document_ids))})"
                        )
                        delete_values.extend(document_ids)

                    if not delete_filters:
                        logger.warning(
                            "No usable %s delete filters for tenant=%s project=%s file variants=%s",
                            CONTRACT_METADATA_TABLE,
                            tenant_id,
                            project_name,
                            filename_variants,
                        )
                        deleted_rows = 0
                    else:
                        delete_sql = f"""
                            DELETE FROM {_quote_identifier(CONTRACT_METADATA_TABLE)}
                            WHERE {" OR ".join(delete_filters)}
                        """
                        cursor.execute(delete_sql, tuple(delete_values))
                        deleted_rows = cursor.rowcount
                        logger.info(
                            "%s file delete executed | tenant=%s project=%s "
                            "project_id=%s file_variants=%s document_id_matches=%s "
                            "deleted_rows=%s",
                            CONTRACT_METADATA_TABLE,
                            tenant_id,
                            project_name,
                            project_id,
                            filename_variants,
                            len(document_ids),
                            deleted_rows,
                        )

                if not deleted_rows:
                    logger.warning(
                        "Deleted 0 %s rows for tenant=%s project=%s file variants=%s",
                        CONTRACT_METADATA_TABLE,
                        tenant_id,
                        project_name,
                        _filename_delete_variants(filename),
                    )
            connection.commit()
    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Failed to delete %s rows for tenant=%s project=%s file=%s",
            CONTRACT_METADATA_TABLE,
            tenant_id,
            project_name,
            filename,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Failed to delete {CONTRACT_METADATA_TABLE} rows: {error}",
        ) from error

    return int(deleted_rows or 0)


def delete_contract_metadata_project_rows(
    tenant_id: str, project_name: str
) -> int:
    """Delete all contract metadata rows for the resolved project id."""
    metadata_sql = """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name IN (%s, %s, %s, %s)
    """

    try:
        with _postgres_connect(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    metadata_sql,
                    (
                        CONTRACT_METADATA_TABLE,
                        "projects",
                        "users",
                        DOCUMENTS_TABLE,
                    ),
                )
                table_columns: dict[str, set[str]] = {
                    CONTRACT_METADATA_TABLE: set(),
                    "projects": set(),
                    "users": set(),
                    DOCUMENTS_TABLE: set(),
                }
                for table_name, column_name in cursor.fetchall():
                    table_columns[str(table_name)].add(str(column_name))

                metadata_columns = table_columns[CONTRACT_METADATA_TABLE]
                project_columns = table_columns["projects"]
                user_columns = table_columns["users"]
                document_columns = table_columns[DOCUMENTS_TABLE]
                if not metadata_columns:
                    logger.warning("%s table was not found while deleting project metadata.", CONTRACT_METADATA_TABLE)
                    return 0
                if not project_columns:
                    raise HTTPException(status_code=500, detail="projects table was not found.")
                if not user_columns:
                    raise HTTPException(status_code=500, detail="users table was not found.")

                metadata_project_id_column = _optional_matching_column(
                    metadata_columns,
                    ("project_id", "projectId", "projectid", "proj_id", "projId"),
                )
                metadata_document_id_column = _optional_matching_column(
                    metadata_columns,
                    ("doc_id", "docId", "document_id", "documentId", "documentid"),
                )
                if metadata_project_id_column is None and metadata_document_id_column is None:
                    logger.warning(
                        "%s is missing project lookup column; skipped project metadata delete. columns=%s",
                        CONTRACT_METADATA_TABLE,
                        sorted(metadata_columns),
                    )
                    return 0

                project_id = _resolve_project_id(
                    cursor, tenant_id, project_name, project_columns, user_columns
                )
                if project_id is None:
                    logger.warning(
                        "No project id found for tenant=%s project=%s while deleting %s project rows",
                        tenant_id,
                        project_name,
                        CONTRACT_METADATA_TABLE,
                    )
                    deleted_rows = 0
                else:
                    delete_filters: list[str] = []
                    delete_values: list[str] = []
                    if metadata_project_id_column is not None:
                        delete_filters.append(
                            f"{_quote_identifier(metadata_project_id_column)}::text = %s"
                        )
                        delete_values.append(project_id)

                    document_ids: list[str] = []
                    if metadata_document_id_column is not None and document_columns:
                        document_id_column = _optional_matching_column(
                            document_columns,
                            ("id", "document_id", "documentId", "documentid", "doc_id", "docId"),
                        )
                        document_project_id_column = _optional_matching_column(
                            document_columns,
                            ("project_id", "projectId", "projectid", "proj_id", "projId"),
                        )
                        if document_id_column is not None and document_project_id_column is not None:
                            cursor.execute(
                                f"""
                                SELECT {_quote_identifier(document_id_column)}::text
                                FROM {_quote_identifier(DOCUMENTS_TABLE)}
                                WHERE {_quote_identifier(document_project_id_column)}::text = %s
                                """,
                                (project_id,),
                            )
                            document_ids = [
                                str(row[0])
                                for row in cursor.fetchall()
                                if row and row[0] is not None
                            ]

                    if metadata_document_id_column is not None and document_ids:
                        delete_filters.append(
                            f"{_quote_identifier(metadata_document_id_column)}::text "
                            f"IN ({_sql_placeholders(len(document_ids))})"
                        )
                        delete_values.extend(document_ids)

                    if not delete_filters:
                        logger.warning(
                            "No usable %s project delete filters for tenant=%s project=%s",
                            CONTRACT_METADATA_TABLE,
                            tenant_id,
                            project_name,
                        )
                        deleted_rows = 0
                    else:
                        delete_sql = f"""
                            DELETE FROM {_quote_identifier(CONTRACT_METADATA_TABLE)}
                            WHERE {" OR ".join(delete_filters)}
                        """
                        cursor.execute(delete_sql, tuple(delete_values))
                        deleted_rows = cursor.rowcount
                        logger.info(
                            "%s project delete executed | tenant=%s project=%s "
                            "project_id=%s document_id_matches=%s deleted_rows=%s",
                            CONTRACT_METADATA_TABLE,
                            tenant_id,
                            project_name,
                            project_id,
                            len(document_ids),
                            deleted_rows,
                        )

                if not deleted_rows:
                    logger.warning(
                        "Deleted 0 %s project rows for tenant=%s project=%s",
                        CONTRACT_METADATA_TABLE,
                        tenant_id,
                        project_name,
                    )
            connection.commit()
    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Failed to delete %s project rows for tenant=%s project=%s",
            CONTRACT_METADATA_TABLE,
            tenant_id,
            project_name,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Failed to delete {CONTRACT_METADATA_TABLE} project rows: {error}",
        ) from error

    return int(deleted_rows or 0)


def delete_clause_risk_review_rows(
    tenant_id: str, project_name: str, filename: str
) -> int:
    """Delete clause risk review rows that reference this file's chunks/document."""
    metadata_sql = """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name IN (%s, %s, %s, %s, %s)
    """

    try:
        with _postgres_connect(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    metadata_sql,
                    (
                        CLAUSE_RISK_REVIEW_TABLE,
                        DOCUMENT_CHUNKS_TABLE,
                        DOCUMENTS_TABLE,
                        "projects",
                        "users",
                    ),
                )
                table_columns: dict[str, set[str]] = {
                    CLAUSE_RISK_REVIEW_TABLE: set(),
                    DOCUMENT_CHUNKS_TABLE: set(),
                    DOCUMENTS_TABLE: set(),
                    "projects": set(),
                    "users": set(),
                }
                for table_name, column_name in cursor.fetchall():
                    table_columns[str(table_name)].add(str(column_name))

                risk_columns = table_columns[CLAUSE_RISK_REVIEW_TABLE]
                chunk_columns = table_columns[DOCUMENT_CHUNKS_TABLE]
                document_columns = table_columns[DOCUMENTS_TABLE]
                project_columns = table_columns["projects"]
                user_columns = table_columns["users"]
                if not risk_columns:
                    logger.warning(
                        "%s table was not found while deleting file risk reviews.",
                        CLAUSE_RISK_REVIEW_TABLE,
                    )
                    return 0
                if not project_columns:
                    raise HTTPException(status_code=500, detail="projects table was not found.")
                if not user_columns:
                    raise HTTPException(status_code=500, detail="users table was not found.")

                uploaded_chunk_column = _optional_matching_column(
                    risk_columns,
                    ("uploaded_clause_chunk", "uploadedClauseChunk", "chunk_id", "chunkId"),
                )
                risk_document_id_column = _optional_matching_column(
                    risk_columns,
                    ("document_id", "documentId", "documentid", "doc_id", "docId"),
                )

                project_id = _resolve_project_id(
                    cursor, tenant_id, project_name, project_columns, user_columns
                )
                if project_id is None:
                    logger.warning(
                        "No project id found for tenant=%s project=%s while deleting %s file=%s",
                        tenant_id,
                        project_name,
                        CLAUSE_RISK_REVIEW_TABLE,
                        filename,
                    )
                    deleted_rows = 0
                else:
                    filename_variants = _filename_delete_variants(filename)
                    delete_filters: list[str] = []
                    delete_values: list[str] = []

                    chunk_id_column = _optional_matching_column(
                        chunk_columns,
                        ("id", "chunk_id", "chunkId"),
                    )
                    chunk_project_id_column = _optional_matching_column(
                        chunk_columns,
                        ("project_id", "projectId", "projectid", "proj_id", "projId"),
                    )
                    chunk_filename_column = _optional_matching_column(
                        chunk_columns,
                        ("file_name", "filename", "fileName", "FileName"),
                    )
                    if (
                        uploaded_chunk_column is not None
                        and chunk_id_column is not None
                        and chunk_project_id_column is not None
                        and chunk_filename_column is not None
                    ):
                        delete_filters.append(
                            f"""
                            {_quote_identifier(uploaded_chunk_column)}::text IN (
                                SELECT {_quote_identifier(chunk_id_column)}::text
                                FROM {_quote_identifier(DOCUMENT_CHUNKS_TABLE)}
                                WHERE {_quote_identifier(chunk_project_id_column)}::text = %s
                                  AND trim(both '"' from {_quote_identifier(chunk_filename_column)}::text)
                                    IN (%s, %s)
                            )
                            """
                        )
                        delete_values.extend(
                            (project_id, filename_variants[0], filename_variants[-1])
                        )

                    document_id_column = _optional_matching_column(
                        document_columns,
                        ("id", "document_id", "documentId", "documentid", "doc_id", "docId"),
                    )
                    document_project_id_column = _optional_matching_column(
                        document_columns,
                        ("project_id", "projectId", "projectid", "proj_id", "projId"),
                    )
                    document_filename_column = _optional_matching_column(
                        document_columns,
                        ("file_name", "filename", "fileName", "FileName"),
                    )
                    if (
                        risk_document_id_column is not None
                        and document_id_column is not None
                        and document_project_id_column is not None
                        and document_filename_column is not None
                    ):
                        delete_filters.append(
                            f"""
                            {_quote_identifier(risk_document_id_column)}::text IN (
                                SELECT {_quote_identifier(document_id_column)}::text
                                FROM {_quote_identifier(DOCUMENTS_TABLE)}
                                WHERE {_quote_identifier(document_project_id_column)}::text = %s
                                  AND trim(both '"' from {_quote_identifier(document_filename_column)}::text)
                                    IN (%s, %s)
                            )
                            """
                        )
                        delete_values.extend(
                            (project_id, filename_variants[0], filename_variants[-1])
                        )

                    if not delete_filters:
                        logger.warning(
                            "No usable %s file delete filters for tenant=%s project=%s file variants=%s",
                            CLAUSE_RISK_REVIEW_TABLE,
                            tenant_id,
                            project_name,
                            filename_variants,
                        )
                        deleted_rows = 0
                    else:
                        delete_sql = f"""
                            DELETE FROM {_quote_identifier(CLAUSE_RISK_REVIEW_TABLE)}
                            WHERE {" OR ".join(delete_filters)}
                        """
                        cursor.execute(delete_sql, tuple(delete_values))
                        deleted_rows = cursor.rowcount
                        logger.info(
                            "%s file delete executed | tenant=%s project=%s "
                            "project_id=%s file_variants=%s deleted_rows=%s",
                            CLAUSE_RISK_REVIEW_TABLE,
                            tenant_id,
                            project_name,
                            project_id,
                            filename_variants,
                            deleted_rows,
                        )

                if not deleted_rows:
                    logger.warning(
                        "Deleted 0 %s rows for tenant=%s project=%s file variants=%s",
                        CLAUSE_RISK_REVIEW_TABLE,
                        tenant_id,
                        project_name,
                        _filename_delete_variants(filename),
                    )
            connection.commit()
    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Failed to delete %s rows for tenant=%s project=%s file=%s",
            CLAUSE_RISK_REVIEW_TABLE,
            tenant_id,
            project_name,
            filename,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Failed to delete {CLAUSE_RISK_REVIEW_TABLE} rows: {error}",
        ) from error

    return int(deleted_rows or 0)


def delete_clause_risk_review_project_rows(
    tenant_id: str, project_name: str
) -> int:
    """Delete all clause risk review rows that reference a project's chunks/documents."""
    metadata_sql = """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name IN (%s, %s, %s, %s, %s)
    """

    try:
        with _postgres_connect(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    metadata_sql,
                    (
                        CLAUSE_RISK_REVIEW_TABLE,
                        DOCUMENT_CHUNKS_TABLE,
                        DOCUMENTS_TABLE,
                        "projects",
                        "users",
                    ),
                )
                table_columns: dict[str, set[str]] = {
                    CLAUSE_RISK_REVIEW_TABLE: set(),
                    DOCUMENT_CHUNKS_TABLE: set(),
                    DOCUMENTS_TABLE: set(),
                    "projects": set(),
                    "users": set(),
                }
                for table_name, column_name in cursor.fetchall():
                    table_columns[str(table_name)].add(str(column_name))

                risk_columns = table_columns[CLAUSE_RISK_REVIEW_TABLE]
                chunk_columns = table_columns[DOCUMENT_CHUNKS_TABLE]
                document_columns = table_columns[DOCUMENTS_TABLE]
                project_columns = table_columns["projects"]
                user_columns = table_columns["users"]
                if not risk_columns:
                    logger.warning(
                        "%s table was not found while deleting project risk reviews.",
                        CLAUSE_RISK_REVIEW_TABLE,
                    )
                    return 0
                if not project_columns:
                    raise HTTPException(status_code=500, detail="projects table was not found.")
                if not user_columns:
                    raise HTTPException(status_code=500, detail="users table was not found.")

                project_id = _resolve_project_id(
                    cursor, tenant_id, project_name, project_columns, user_columns
                )
                if project_id is None:
                    logger.warning(
                        "No project id found for tenant=%s project=%s while deleting %s project rows",
                        tenant_id,
                        project_name,
                        CLAUSE_RISK_REVIEW_TABLE,
                    )
                    deleted_rows = 0
                else:
                    delete_filters: list[str] = []
                    delete_values: list[str] = []

                    uploaded_chunk_column = _optional_matching_column(
                        risk_columns,
                        ("uploaded_clause_chunk", "uploadedClauseChunk", "chunk_id", "chunkId"),
                    )
                    chunk_id_column = _optional_matching_column(
                        chunk_columns,
                        ("id", "chunk_id", "chunkId"),
                    )
                    chunk_project_id_column = _optional_matching_column(
                        chunk_columns,
                        ("project_id", "projectId", "projectid", "proj_id", "projId"),
                    )
                    if (
                        uploaded_chunk_column is not None
                        and chunk_id_column is not None
                        and chunk_project_id_column is not None
                    ):
                        delete_filters.append(
                            f"""
                            {_quote_identifier(uploaded_chunk_column)}::text IN (
                                SELECT {_quote_identifier(chunk_id_column)}::text
                                FROM {_quote_identifier(DOCUMENT_CHUNKS_TABLE)}
                                WHERE {_quote_identifier(chunk_project_id_column)}::text = %s
                            )
                            """
                        )
                        delete_values.append(project_id)

                    risk_document_id_column = _optional_matching_column(
                        risk_columns,
                        ("document_id", "documentId", "documentid", "doc_id", "docId"),
                    )
                    document_id_column = _optional_matching_column(
                        document_columns,
                        ("id", "document_id", "documentId", "documentid", "doc_id", "docId"),
                    )
                    document_project_id_column = _optional_matching_column(
                        document_columns,
                        ("project_id", "projectId", "projectid", "proj_id", "projId"),
                    )
                    if (
                        risk_document_id_column is not None
                        and document_id_column is not None
                        and document_project_id_column is not None
                    ):
                        delete_filters.append(
                            f"""
                            {_quote_identifier(risk_document_id_column)}::text IN (
                                SELECT {_quote_identifier(document_id_column)}::text
                                FROM {_quote_identifier(DOCUMENTS_TABLE)}
                                WHERE {_quote_identifier(document_project_id_column)}::text = %s
                            )
                            """
                        )
                        delete_values.append(project_id)

                    if not delete_filters:
                        logger.warning(
                            "No usable %s project delete filters for tenant=%s project=%s",
                            CLAUSE_RISK_REVIEW_TABLE,
                            tenant_id,
                            project_name,
                        )
                        deleted_rows = 0
                    else:
                        delete_sql = f"""
                            DELETE FROM {_quote_identifier(CLAUSE_RISK_REVIEW_TABLE)}
                            WHERE {" OR ".join(delete_filters)}
                        """
                        cursor.execute(delete_sql, tuple(delete_values))
                        deleted_rows = cursor.rowcount
                        logger.info(
                            "%s project delete executed | tenant=%s project=%s "
                            "project_id=%s deleted_rows=%s",
                            CLAUSE_RISK_REVIEW_TABLE,
                            tenant_id,
                            project_name,
                            project_id,
                            deleted_rows,
                        )

                if not deleted_rows:
                    logger.warning(
                        "Deleted 0 %s project rows for tenant=%s project=%s",
                        CLAUSE_RISK_REVIEW_TABLE,
                        tenant_id,
                        project_name,
                    )
            connection.commit()
    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Failed to delete %s project rows for tenant=%s project=%s",
            CLAUSE_RISK_REVIEW_TABLE,
            tenant_id,
            project_name,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Failed to delete {CLAUSE_RISK_REVIEW_TABLE} project rows: {error}",
        ) from error

    return int(deleted_rows or 0)


def delete_project_scoped_rows(
    table_name: str, tenant_id: str, project_name: str
) -> int:
    """Delete all rows in a project-scoped table for the resolved project id."""
    metadata_sql = """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name IN (%s, %s, %s)
    """

    try:
        with _postgres_connect(tenant_id) as connection:
            with connection.cursor() as cursor:
                cursor.execute(metadata_sql, (table_name, "projects", "users"))
                table_columns: dict[str, set[str]] = {
                    table_name: set(),
                    "projects": set(),
                    "users": set(),
                }
                for metadata_table_name, column_name in cursor.fetchall():
                    table_columns[str(metadata_table_name)].add(str(column_name))

                target_columns = table_columns[table_name]
                project_columns = table_columns["projects"]
                user_columns = table_columns["users"]
                if not target_columns:
                    raise HTTPException(
                        status_code=500,
                        detail=f"{table_name} table was not found.",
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

                target_project_id_column = _matching_column(
                    target_columns,
                    ("project_id", "projectId"),
                    table_name,
                )
                project_id = _resolve_project_id(
                    cursor, tenant_id, project_name, project_columns, user_columns
                )

                if project_id is None:
                    logger.warning(
                        "No project id found for tenant=%s project=%s while deleting %s rows",
                        tenant_id,
                        project_name,
                        table_name,
                    )
                    deleted_rows = 0
                else:
                    delete_sql = f"""
                        DELETE FROM {_quote_identifier(table_name)}
                        WHERE {_quote_identifier(target_project_id_column)}::text = %s
                    """
                    cursor.execute(delete_sql, (project_id,))
                    deleted_rows = cursor.rowcount

                if not deleted_rows:
                    logger.warning(
                        "Deleted 0 %s project rows for tenant=%s project=%s",
                        table_name,
                        tenant_id,
                        project_name,
                    )
            connection.commit()
    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Failed to delete all %s rows for tenant=%s project=%s",
            table_name,
            tenant_id,
            project_name,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Failed to delete all {table_name} rows: {error}",
        ) from error

    return int(deleted_rows or 0)


def delete_project_rows(cognito_sub: str, project_name: str) -> int:
    """Delete the resolved project row by projects.id."""
    metadata_sql = """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name IN (%s, %s)
    """

    try:
        with _postgres_connect(cognito_sub) as connection:
            with connection.cursor() as cursor:
                cursor.execute(metadata_sql, ("projects", "users"))
                table_columns: dict[str, set[str]] = {
                    "projects": set(),
                    "users": set(),
                }
                for table_name, column_name in cursor.fetchall():
                    table_columns[str(table_name)].add(str(column_name))

                project_columns = table_columns["projects"]
                user_columns = table_columns["users"]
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

                project_id_column = _matching_column(
                    project_columns,
                    ("id", "project_id", "projectId"),
                    "projects",
                )
                project_id = _resolve_project_id(
                    cursor, cognito_sub, project_name, project_columns, user_columns
                )

                if project_id is None:
                    logger.warning(
                        "No project id found for cognito_sub=%s project=%s while deleting project row",
                        cognito_sub,
                        project_name,
                    )
                    deleted_rows = 0
                else:
                    delete_sql = f"""
                        DELETE FROM {_quote_identifier("projects")}
                        WHERE {_quote_identifier(project_id_column)}::text = %s
                    """
                    cursor.execute(delete_sql, (project_id,))
                    deleted_rows = cursor.rowcount
            connection.commit()
    except HTTPException:
        raise
    except Exception as error:
        logger.exception(
            "Failed to delete project rows for cognito_sub=%s project=%s",
            cognito_sub,
            project_name,
        )
        raise HTTPException(
            status_code=502,
            detail=f"Failed to delete project rows: {error}",
        ) from error

    return int(deleted_rows or 0)


def delete_files_and_project_objects(
    tenant_id: str, project_name: str, filename: str
) -> list[DeletedS3Object]:
    filenames = _filename_delete_variants(filename)
    upload_keys = [f"{tenant_id}/{project_name}/{candidate}" for candidate in filenames]
    chunking_keys = set(upload_keys)
    for key in upload_keys:
        chunking_path = PurePosixPath(key)
        if chunking_path.suffix.lower() != ".json":
            chunking_keys.add(
                str(chunking_path.with_name(f"{chunking_path.stem}_chunkmy.json"))
            )

    delete_plan = {
        S3_UPLOAD_BUCKET: upload_keys,
        S3_CHUNKING_BUCKET: sorted(chunking_keys),
    }
    client = _s3_client()
    deleted: list[DeletedS3Object] = []
    for bucket, keys in delete_plan.items():
        for key in keys:
            try:
                client.delete_object(Bucket=bucket, Key=key)
            except Exception as error:
                logger.exception("Failed to delete s3://%s/%s", bucket, key)
                raise HTTPException(
                    status_code=502,
                    detail=f"Failed to delete s3://{bucket}/{key}: {error}",
                ) from error
            deleted.append(DeletedS3Object(bucket=bucket, key=key))

    return deleted


def delete_project_s3_objects(tenant_id: str, project_name: str) -> list[DeletedS3Object]:
    """Delete every S3 object under the tenant/project prefix in both buckets."""
    prefix = f"{tenant_id}/{project_name}/"
    client = _s3_client()
    deleted: list[DeletedS3Object] = []

    for bucket in (S3_UPLOAD_BUCKET, S3_CHUNKING_BUCKET):
        continuation_token: str | None = None
        while True:
            list_kwargs: dict[str, Any] = {"Bucket": bucket, "Prefix": prefix}
            if continuation_token:
                list_kwargs["ContinuationToken"] = continuation_token

            try:
                response = client.list_objects_v2(**list_kwargs)
            except Exception as error:
                logger.exception("Failed to list s3://%s/%s", bucket, prefix)
                raise HTTPException(
                    status_code=502,
                    detail=f"Failed to list s3://{bucket}/{prefix}: {error}",
                ) from error

            keys = [
                str(item["Key"])
                for item in response.get("Contents", [])
                if item.get("Key")
            ]
            for key_index in range(0, len(keys), 1000):
                key_batch = keys[key_index : key_index + 1000]
                if not key_batch:
                    continue
                try:
                    client.delete_objects(
                        Bucket=bucket,
                        Delete={
                            "Objects": [{"Key": key} for key in key_batch],
                            "Quiet": True,
                        },
                    )
                except Exception as error:
                    logger.exception("Failed to delete project objects from s3://%s/%s", bucket, prefix)
                    raise HTTPException(
                        status_code=502,
                        detail=(
                            f"Failed to delete project objects from "
                            f"s3://{bucket}/{prefix}: {error}"
                        ),
                    ) from error
                deleted.extend(
                    DeletedS3Object(bucket=bucket, key=key) for key in key_batch
                )

            if not response.get("IsTruncated"):
                break
            continuation_token = response.get("NextContinuationToken")
            if not continuation_token:
                break

    return deleted


def _delete_files_and_projs_response(
    request: DeleteFilesAndProjsRequest,
    authorization: str | None,
    filename_override: str | None = None,
) -> DeleteFilesAndProjsResponse:
    """Delete requested files and optionally the project."""
    tenant_id = _clean_s3_path_part(
        _cognito_sub_from_authorization(authorization), "tenant_id"
    )
    project_name = _clean_s3_path_part(request.project_name, "project_name")

    request_filenames: list[str]
    if filename_override:
        request_filenames = [filename_override]
    elif request.fileNames is not None:
        request_filenames = request.fileNames
    elif request.filename:
        request_filenames = [request.filename]
    elif request.deleteProject:
        request_filenames = []
    else:
        raise HTTPException(
            status_code=400,
            detail="filename or fileNames is required in the request body or URL path.",
        )

    filenames = [
        _clean_s3_path_part(request_filename, "filename")
        for request_filename in request_filenames
    ]
    deleted_chunk_rows = 0
    deleted_document_rows = 0
    deleted_summary_rows = 0
    deleted_contract_metadata_rows = 0
    deleted_risk_review_rows = 0
    deleted: list[DeletedS3Object] = []
    for filename in filenames:
        deleted_risk_review_rows += delete_clause_risk_review_rows(
            tenant_id, project_name, filename
        )
        deleted_contract_metadata_rows += delete_contract_metadata_rows(
            tenant_id, project_name, filename
        )
        deleted_summary_rows += delete_document_summary_rows(
            tenant_id, project_name, filename
        )
        deleted_chunk_rows += delete_document_chunk_rows(
            tenant_id, project_name, filename
        )
        deleted_document_rows += delete_document_rows(tenant_id, project_name, filename)
        deleted.extend(delete_files_and_project_objects(tenant_id, project_name, filename))

    deleted_project_rows = 0
    if request.deleteProject:
        deleted_risk_review_rows += delete_clause_risk_review_project_rows(
            tenant_id, project_name
        )
        deleted_contract_metadata_rows += delete_contract_metadata_project_rows(
            tenant_id, project_name
        )
        deleted_summary_rows += delete_project_scoped_rows(
            DOCUMENTS_SUMMARY_TABLE, tenant_id, project_name
        )
        deleted_chunk_rows += delete_project_scoped_rows(
            DOCUMENT_CHUNKS_TABLE, tenant_id, project_name
        )
        deleted_document_rows += delete_project_scoped_rows(
            DOCUMENTS_TABLE, tenant_id, project_name
        )
        deleted.extend(delete_project_s3_objects(tenant_id, project_name))
        deleted_project_rows = delete_project_rows(tenant_id, project_name)

    return DeleteFilesAndProjsResponse(
        deleted=deleted,
        deleted_chunk_rows=deleted_chunk_rows,
        deleted_document_rows=deleted_document_rows,
        deleted_summary_rows=deleted_summary_rows,
        deleted_contract_metadata_rows=deleted_contract_metadata_rows,
        deleted_risk_review_rows=deleted_risk_review_rows,
        deleted_project_rows=deleted_project_rows,
    )


@router.post("/DeleteFilesAndProjs", response_model=DeleteFilesAndProjsResponse)
@router.post(
    "/DeleteFilesAndProjs/",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.post(
    "/deletefilesandprojs",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.post(
    "/deletefilesandprojs/",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.post(
    "/delete-files-and-projs",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.post(
    "/delete-files-and-projs/",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.delete(
    "/DeleteFilesAndProjs",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.delete(
    "/DeleteFilesAndProjs/",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.delete(
    "/deletefilesandprojs",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.delete(
    "/deletefilesandprojs/",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.delete(
    "/delete-files-and-projs",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.delete(
    "/delete-files-and-projs/",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
def delete_files_and_projs(
    request: DeleteFilesAndProjsRequest,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> DeleteFilesAndProjsResponse:
    return _delete_files_and_projs_response(request, authorization)


@router.post(
    "/DeleteFilesAndProjs/{filename}",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.post(
    "/deletefilesandprojs/{filename}",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.post(
    "/delete-files-and-projs/{filename}",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.delete(
    "/DeleteFilesAndProjs/{filename}",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.delete(
    "/deletefilesandprojs/{filename}",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
@router.delete(
    "/delete-files-and-projs/{filename}",
    response_model=DeleteFilesAndProjsResponse,
    include_in_schema=False,
)
def delete_files_and_projs_by_path(
    request: DeleteFilesAndProjsRequest,
    filename: str = Path(..., min_length=1),
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> DeleteFilesAndProjsResponse:
    return _delete_files_and_projs_response(request, authorization, filename)


app.include_router(router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("DeleteFilesAndProjs:app", host="0.0.0.0", port=8005, reload=True)
