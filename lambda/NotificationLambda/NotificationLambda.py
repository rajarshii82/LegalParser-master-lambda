"""SQS-driven WebSocket notification sender."""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import boto3
import psycopg
from botocore.exceptions import ClientError


LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
POSTGRES_URL = os.getenv("POSTGRES_URL", "")
WEBSOCKET_API_ENDPOINT = os.getenv("WEBSOCKET_API_ENDPOINT", "")

logging.basicConfig(level=LOG_LEVEL)
logger = logging.getLogger(__name__)
logger.setLevel(LOG_LEVEL)


def _first_text(*values: Any) -> str | None:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _json_loads(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return {}
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _payload_from_record(record: dict[str, Any]) -> dict[str, Any]:
    payload = _json_loads(record.get("body"))
    nested_message = payload.get("Message")
    if isinstance(nested_message, str):
        sns_payload = _json_loads(nested_message)
        if sns_payload:
            return sns_payload
    return payload


def _quote_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _matching_column(columns: set[str], candidates: tuple[str, ...]) -> str | None:
    return next((candidate for candidate in candidates if candidate in columns), None)


def _table_columns(cursor: psycopg.Cursor, table_names: tuple[str, ...]) -> dict[str, set[str]]:
    cursor.execute(
        """
        SELECT table_name, column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = ANY(%s);
        """,
        (list(table_names),),
    )
    columns = {table_name: set() for table_name in table_names}
    for table_name, column_name in cursor.fetchall():
        columns.setdefault(str(table_name), set()).add(str(column_name))
    return columns


def _event_fields(payload: dict[str, Any]) -> dict[str, str]:
    fields = {
        "documentId": _first_text(
            payload.get("documentId"),
            payload.get("document_id"),
            payload.get("documentID"),
            payload.get("document_id"),
        ),
        "projectId": _first_text(
            payload.get("projectId"),
            payload.get("project_id"),
            payload.get("projectID"),
        ),
        "file_name": _first_text(
            payload.get("fine_name"),
            payload.get("file_name"),
            payload.get("fileName"),
            payload.get("filename"),
        ),
        "status": _first_text(payload.get("status")),
    }
    missing = [name for name, value in fields.items() if value is None]
    if missing:
        raise ValueError(f"Missing required SQS fields: {', '.join(missing)}")
    return {name: str(value) for name, value in fields.items()}


def _metadata_for_event(
    cursor: psycopg.Cursor,
    document_id: str,
    project_id: str,
    file_name: str,
) -> dict[str, str | None]:
    columns = _table_columns(cursor, ("contract_metadata",))["contract_metadata"]
    if not columns:
        logger.warning("contract_metadata table was not found")
        return {"contractType": None, "jurisdiction": None, "role": None}

    contract_type_column = _matching_column(
        columns,
        ("contract_type", "contractType", "contracttype", "type"),
    )
    jurisdiction_column = _matching_column(columns, ("jurisdiction", "jurisdiction_code"))
    role_column = _matching_column(
        columns,
        ("role", "parties", "party_role", "user_role", "contract_role"),
    )
    document_id_column = _matching_column(columns, ("document_id", "documentId", "documentid"))
    project_id_column = _matching_column(columns, ("project_id", "projectId", "projectid"))
    file_name_column = _matching_column(columns, ("file_name", "fileName", "filename"))

    select_parts = [
        f"{_quote_identifier(contract_type_column)} AS contract_type"
        if contract_type_column
        else "NULL AS contract_type",
        f"{_quote_identifier(jurisdiction_column)} AS jurisdiction"
        if jurisdiction_column
        else "NULL AS jurisdiction",
        f"{_quote_identifier(role_column)} AS role" if role_column else "NULL AS role",
    ]
    filters: list[str] = []
    values: list[str] = []
    if document_id_column:
        filters.append(f"{_quote_identifier(document_id_column)}::text = %s")
        values.append(document_id)
    if project_id_column:
        filters.append(f"{_quote_identifier(project_id_column)}::text = %s")
        values.append(project_id)
    if file_name_column:
        filters.append(f"{_quote_identifier(file_name_column)} = %s")
        values.append(file_name)

    if not filters:
        logger.warning("contract_metadata has no document/project/file lookup columns")
        return {"contractType": None, "jurisdiction": None, "role": None}

    cursor.execute(
        f"""
        SELECT {", ".join(select_parts)}
        FROM contract_metadata
        WHERE {" OR ".join(filters)}
        LIMIT 1;
        """,
        values,
    )
    row = cursor.fetchone()
    if row is None:
        return {"contractType": None, "jurisdiction": None, "role": None}

    return {
        "contractType": str(row[0]) if row[0] is not None else None,
        "jurisdiction": str(row[1]) if row[1] is not None else None,
        "role": str(row[2]) if row[2] is not None else None,
    }


def _user_id_for_project(cursor: psycopg.Cursor, project_id: str) -> str | None:
    columns = _table_columns(cursor, ("projects",))["projects"]
    if not columns:
        logger.warning("projects table was not found")
        return None

    project_id_column = _matching_column(columns, ("id", "project_id", "projectId"))
    user_id_column = _matching_column(columns, ("user_id", "userId", "cognito_sub", "sub"))
    if not project_id_column or not user_id_column:
        logger.warning("projects table does not have project/user id columns")
        return None

    cursor.execute(
        f"""
        SELECT {_quote_identifier(user_id_column)}
        FROM projects
        WHERE {_quote_identifier(project_id_column)}::text = %s
        LIMIT 1;
        """,
        (project_id,),
    )
    row = cursor.fetchone()
    return str(row[0]) if row and row[0] is not None else None


def _connection_ids_for_event(
    cursor: psycopg.Cursor,
    project_id: str,
    payload: dict[str, Any],
) -> list[str]:
    explicit_connection_id = _first_text(
        payload.get("connectionId"),
        payload.get("connection_id"),
    )
    if explicit_connection_id is not None:
        return [explicit_connection_id]

    user_id = _first_text(payload.get("userId"), payload.get("user_id"), payload.get("sub"))
    if user_id is None:
        user_id = _user_id_for_project(cursor, project_id)
    if user_id is None:
        logger.warning("Unable to resolve user_id for project_id=%s", project_id)
        return []

    cursor.execute(
        """
        SELECT connection_id
        FROM websocket_connection
        WHERE user_id = %s
          AND (expires_at IS NULL OR expires_at > now());
        """,
        (user_id,),
    )
    return [str(row[0]) for row in cursor.fetchall() if row and row[0] is not None]


def _management_client() -> Any:
    if not WEBSOCKET_API_ENDPOINT:
        raise RuntimeError("WEBSOCKET_API_ENDPOINT environment variable is required")
    return boto3.client("apigatewaymanagementapi", endpoint_url=WEBSOCKET_API_ENDPOINT)


def _delete_connection(cursor: psycopg.Cursor, connection_id: str) -> None:
    cursor.execute(
        """
        DELETE FROM websocket_connection
        WHERE connection_id = %s;
        """,
        (connection_id,),
    )


def _send_to_connections(
    cursor: psycopg.Cursor,
    connection_ids: list[str],
    message: dict[str, Any],
) -> dict[str, int]:
    client = _management_client()
    data = json.dumps(message).encode("utf-8")
    sent = 0
    stale = 0
    failed = 0

    for connection_id in connection_ids:
        try:
            client.post_to_connection(ConnectionId=connection_id, Data=data)
            sent += 1
        except ClientError as error:
            error_code = error.response.get("Error", {}).get("Code")
            if error_code == "GoneException":
                stale += 1
                _delete_connection(cursor, connection_id)
                continue
            failed += 1
            logger.exception("Failed to post to WebSocket connection %s", connection_id)

    return {"sent": sent, "stale": stale, "failed": failed}


def _process_payload(cursor: psycopg.Cursor, payload: dict[str, Any]) -> dict[str, Any]:
    fields = _event_fields(payload)
    metadata = _metadata_for_event(
        cursor,
        fields["documentId"],
        fields["projectId"],
        fields["file_name"],
    )
    message = {
        "documentId": fields["documentId"],
        "projectId": fields["projectId"],
        "file_name": fields["file_name"],
        "status": fields["status"],
        "contractType": metadata["contractType"],
        "jurisdiction": metadata["jurisdiction"],
        "role": metadata["role"],
    }
    connection_ids = _connection_ids_for_event(cursor, fields["projectId"], payload)
    results = _send_to_connections(cursor, connection_ids, message)

    return {
        "documentId": fields["documentId"],
        "projectId": fields["projectId"],
        "connectionCount": len(connection_ids),
        **results,
    }


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    if not POSTGRES_URL:
        raise RuntimeError("POSTGRES_URL environment variable is required")

    records = event.get("Records")
    if not isinstance(records, list):
        records = []

    results: list[dict[str, Any]] = []
    with psycopg.connect(POSTGRES_URL) as connection:
        with connection.cursor() as cursor:
            for record in records:
                payload = _payload_from_record(record)
                results.append(_process_payload(cursor, payload))

    return {"statusCode": 200, "body": json.dumps({"records": results})}
