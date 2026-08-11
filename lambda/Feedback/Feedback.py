"""FastAPI app for sending authenticated user feedback by email."""

from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen

from fastapi import APIRouter, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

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


AWS_REGION = os.getenv("AWS_REGION", "us-east-2")
SES_REGION = os.getenv("SES_REGION", AWS_REGION)
FEEDBACK_EMAIL_TO = os.getenv("FEEDBACK_EMAIL_TO", "rajarshib13@gmail.com")
FEEDBACK_EMAIL_FROM = os.getenv("FEEDBACK_EMAIL_FROM", FEEDBACK_EMAIL_TO)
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

app = FastAPI(title="Legal Feedback API")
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


class FeedbackRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    feedback: str = Field(..., min_length=1, max_length=10000)


class FeedbackResponse(BaseModel):
    sent: bool
    message_id: str | None = None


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


@lru_cache(maxsize=1)
def _ses_client() -> Any:
    if boto3 is None or Config is None:
        raise HTTPException(status_code=500, detail="boto3 is required to send email.")
    return boto3.client(
        "ses",
        region_name=SES_REGION,
        config=Config(connect_timeout=10, read_timeout=30),
    )


def _send_feedback_email(name: str, feedback: str) -> str:
    subject_name = " ".join(name.strip().split())
    body = (
        f"Name: {name.strip()}\n"
        "\n"
        f"Feedback:\n{feedback.strip()}\n"
    )
    try:
        response = _ses_client().send_email(
            Source=FEEDBACK_EMAIL_FROM,
            Destination={"ToAddresses": [FEEDBACK_EMAIL_TO]},
            Message={
                "Subject": {
                    "Data": f"New from {subject_name}",
                    "Charset": "UTF-8",
                },
                "Body": {
                    "Text": {
                        "Data": body,
                        "Charset": "UTF-8",
                    }
                },
            },
        )
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("Failed to send feedback email.")
        raise HTTPException(
            status_code=502,
            detail=f"Failed to send feedback email: {error}",
        ) from error

    return str(response.get("MessageId") or "")


@router.post("/feedback", response_model=FeedbackResponse)
@router.post("/feedback/", response_model=FeedbackResponse, include_in_schema=False)
def send_feedback(
    request: FeedbackRequest,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> FeedbackResponse:
    _cognito_sub_from_authorization(authorization)
    message_id = _send_feedback_email(request.name, request.feedback)
    return FeedbackResponse(sent=True, message_id=message_id or None)


app.include_router(router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("Feedback:app", host="0.0.0.0", port=8008, reload=True)
