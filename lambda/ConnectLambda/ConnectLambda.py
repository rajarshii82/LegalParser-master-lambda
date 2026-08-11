"""API Gateway WebSocket $connect handler."""

from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

import psycopg
from jose import JWTError, jwt


LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
POSTGRES_URL = os.getenv("POSTGRES_URL", "")
COGNITO_REGION = os.getenv("COGNITO_REGION", "")
COGNITO_USER_POOL_ID = os.getenv("COGNITO_USER_POOL_ID", "")
COGNITO_APP_CLIENT_ID = os.getenv("COGNITO_APP_CLIENT_ID", "")

COGNITO_ISSUER = (
    f"https://cognito-idp.{COGNITO_REGION}.amazonaws.com/{COGNITO_USER_POOL_ID}"
    if COGNITO_REGION and COGNITO_USER_POOL_ID
    else ""
)
COGNITO_JWKS_URL = (
    f"{COGNITO_ISSUER}/.well-known/jwks.json" if COGNITO_ISSUER else ""
)

logging.basicConfig(level=LOG_LEVEL)
logger = logging.getLogger(__name__)
logger.setLevel(LOG_LEVEL)


class AuthError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _response(status_code: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


def _first_text(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _headers_from_event(event: dict[str, Any]) -> dict[str, Any]:
    headers = event.get("headers")
    return headers if isinstance(headers, dict) else {}


def _query_params_from_event(event: dict[str, Any]) -> dict[str, Any]:
    query_params = event.get("queryStringParameters")
    return query_params if isinstance(query_params, dict) else {}


def _event_diagnostics(event: dict[str, Any]) -> dict[str, Any]:
    request_context = event.get("requestContext")
    if not isinstance(request_context, dict):
        request_context = {}

    headers = _headers_from_event(event)
    origin = _first_text(headers.get("origin"), headers.get("Origin"))
    query_params = _query_params_from_event(event)

    return {
        "routeKey": request_context.get("routeKey"),
        "eventType": request_context.get("eventType"),
        "connectionId": request_context.get("connectionId"),
        "requestId": request_context.get("requestId"),
        "domainName": request_context.get("domainName"),
        "stage": request_context.get("stage"),
        "origin": origin,
        "queryKeys": sorted(str(key) for key in query_params.keys()),
        "hasRequestContext": bool(request_context),
    }


def _token_from_event(event: dict[str, Any]) -> str:
    query_params = _query_params_from_event(event)

    token = _first_text(
        query_params.get("token"),
        query_params.get("access_token"),
        query_params.get("id_token"),
        query_params.get("authorization"),
        query_params.get("Authorization"),
    )
    if token is None:
        raise AuthError(
            401,
            "JWT token is required in queryStringParameters.token.",
        )

    scheme, _, bearer_token = token.partition(" ")
    if scheme.lower() == "bearer" and bearer_token.strip():
        return bearer_token.strip()
    return token


def _require_cognito_config() -> None:
    missing = [
        name
        for name, value in (
            ("COGNITO_REGION", COGNITO_REGION),
            ("COGNITO_USER_POOL_ID", COGNITO_USER_POOL_ID),
            ("COGNITO_APP_CLIENT_ID", COGNITO_APP_CLIENT_ID),
        )
        if not value.strip()
    ]
    if missing:
        raise AuthError(
            500,
            f"Missing Cognito environment variables: {', '.join(missing)}",
        )


@lru_cache(maxsize=1)
def _get_cognito_jwks() -> dict[str, Any]:
    try:
        with urlopen(COGNITO_JWKS_URL, timeout=10) as response:
            return json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as error:
        logger.exception("Unable to fetch Cognito JWKS from %s", COGNITO_JWKS_URL)
        raise AuthError(
            401,
            "Unable to fetch Cognito signing keys.",
        ) from error


def _find_signing_key(key_id: str | None) -> dict[str, Any] | None:
    return next(
        (
            key
            for key in _get_cognito_jwks().get("keys", [])
            if key.get("kid") == key_id
        ),
        None,
    )


def _signing_key_for_token(token: str) -> dict[str, Any]:
    try:
        token_headers = jwt.get_unverified_header(token)
    except JWTError as error:
        raise AuthError(401, "Invalid JWT header.") from error

    signing_key = _find_signing_key(token_headers.get("kid"))
    if signing_key is not None:
        return signing_key

    _get_cognito_jwks.cache_clear()
    signing_key = _find_signing_key(token_headers.get("kid"))
    if signing_key is not None:
        return signing_key

    raise AuthError(401, "JWT signing key not found.")


def _user_id_from_query_string_jwt(event: dict[str, Any]) -> str:
    _require_cognito_config()
    token = _token_from_event(event)
    signing_key = _signing_key_for_token(token)

    try:
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=["RS256"],
            issuer=COGNITO_ISSUER,
            options={"verify_aud": False},
        )
    except JWTError as error:
        raise AuthError(401, "Invalid or expired JWT token.") from error

    token_use = claims.get("token_use")
    client_claim = "aud" if token_use == "id" else "client_id"
    if claims.get(client_claim) != COGNITO_APP_CLIENT_ID:
        raise AuthError(401, "Invalid Cognito app client.")

    user_id = _first_text(claims.get("sub"))
    if user_id is None:
        raise AuthError(401, "JWT token does not contain sub.")
    return user_id


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    diagnostics = _event_diagnostics(event)
    logger.info(
        "WebSocket connect invoked | diagnostics=%s",
        json.dumps(diagnostics, default=str),
    )

    request_context = event.get("requestContext")
    if not isinstance(request_context, dict):
        logger.warning(
            "WebSocket connect rejected: requestContext missing | diagnostics=%s",
            json.dumps(diagnostics, default=str),
        )
        return _response(400, {"detail": "requestContext is required"})

    connection_id = _first_text(request_context.get("connectionId"))
    if connection_id is None:
        logger.warning(
            "WebSocket connect rejected: connectionId missing | diagnostics=%s",
            json.dumps(diagnostics, default=str),
        )
        return _response(400, {"detail": "requestContext.connectionId is required"})

    try:
        user_id = _user_id_from_query_string_jwt(event)
    except AuthError as error:
        logger.warning(
            "WebSocket connect rejected: auth failed | status_code=%s detail=%s "
            "connection_id=%s diagnostics=%s",
            error.status_code,
            error.detail,
            connection_id,
            json.dumps(diagnostics, default=str),
        )
        return _response(error.status_code, {"detail": error.detail})

    if not POSTGRES_URL:
        logger.error("POSTGRES_URL environment variable is not set")
        return _response(500, {"detail": "POSTGRES_URL environment variable is required"})

    try:
        logger.info(
            "Storing WebSocket connection | connection_id=%s user_id=%s",
            connection_id,
            user_id,
        )
        with psycopg.connect(POSTGRES_URL) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO websocket_connection (
                        connection_id,
                        user_id,
                        connected_at,
                        expires_at
                    )
                    VALUES (%s, %s, now(), NULL)
                    ON CONFLICT (connection_id)
                    DO UPDATE SET
                        user_id = EXCLUDED.user_id,
                        connected_at = now(),
                        expires_at = NULL;
                    """,
                    (connection_id, user_id),
                )
                logger.info(
                    "WebSocket connection upsert executed | connection_id=%s "
                    "user_id=%s rowcount=%s",
                    connection_id,
                    user_id,
                    cursor.rowcount,
                )
    except Exception as error:
        logger.exception(
            "Failed to store WebSocket connection | connection_id=%s user_id=%s",
            connection_id,
            user_id,
        )
        return _response(500, {"detail": f"Unable to store WebSocket connection: {error}"})

    logger.info(
        "WebSocket connect completed | connection_id=%s user_id=%s",
        connection_id,
        user_id,
    )
    return _response(
        200,
        {
            "status": "connected",
            "connectionId": connection_id,
            "userId": user_id,
        },
    )
