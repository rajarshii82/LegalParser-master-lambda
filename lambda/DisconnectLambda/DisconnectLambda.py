"""API Gateway WebSocket $disconnect handler."""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import psycopg


LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
POSTGRES_URL = os.getenv("POSTGRES_URL", "")

logging.basicConfig(level=LOG_LEVEL)
logger = logging.getLogger(__name__)
logger.setLevel(LOG_LEVEL)


def _response(status_code: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body),
    }


def _connection_id_from_event(event: dict[str, Any]) -> str | None:
    request_context = event.get("requestContext")
    if not isinstance(request_context, dict):
        return None

    connection_id = request_context.get("connectionId")
    if isinstance(connection_id, str) and connection_id.strip():
        return connection_id.strip()
    return None


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    connection_id = _connection_id_from_event(event)
    if connection_id is None:
        return _response(400, {"detail": "requestContext.connectionId is required"})

    if not POSTGRES_URL:
        logger.error("POSTGRES_URL environment variable is not set")
        return _response(500, {"detail": "POSTGRES_URL environment variable is required"})

    try:
        with psycopg.connect(POSTGRES_URL) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    DELETE FROM websocket_connection
                    WHERE connection_id = %s;
                    """,
                    (connection_id,),
                )
                deleted_rows = cursor.rowcount
    except Exception as error:
        logger.exception(
            "Failed to delete WebSocket connection | connection_id=%s",
            connection_id,
        )
        return _response(
            500,
            {"detail": f"Unable to delete WebSocket connection: {error}"},
        )

    return _response(
        200,
        {
            "status": "disconnected",
            "connectionId": connection_id,
            "deletedRows": int(deleted_rows or 0),
        },
    )
