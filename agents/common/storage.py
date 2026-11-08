"""SQLite storage layer for service requests."""

import json
import sqlite3
from datetime import UTC, datetime

from .models import ConversationMessage, RequestStatus, ServiceRequest


class Storage:
    """SQLite-backed store for service requests."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS service_requests (
                id TEXT PRIMARY KEY,
                trace_id TEXT,
                customer_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                status TEXT NOT NULL,
                original_text TEXT NOT NULL,
                workflow_type TEXT,
                extracted_data TEXT NOT NULL DEFAULT '{}',
                result TEXT,
                conversation TEXT NOT NULL DEFAULT '[]'
            )"""
        )
        self.conn.commit()

    def create_request(
        self, customer_id: str, original_text: str, trace_id: str | None = None,
    ) -> ServiceRequest:
        """Insert a new service request and return it."""
        req = ServiceRequest(
            customer_id=customer_id, original_text=original_text, trace_id=trace_id,
        )
        self.conn.execute(
            """INSERT INTO service_requests
               (id, trace_id, customer_id, created_at, updated_at, status, original_text,
                workflow_type, extracted_data, result, conversation)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                req.request_id,
                req.trace_id,
                req.customer_id,
                req.created_at.isoformat(),
                req.updated_at.isoformat(),
                req.status.value,
                req.original_text,
                req.workflow_type,
                json.dumps(req.extracted_data),
                json.dumps(req.result) if req.result is not None else None,
                json.dumps([m.model_dump(mode="json") for m in req.conversation]),
            ),
        )
        self.conn.commit()
        return req

    def _row_to_request(self, row: sqlite3.Row) -> ServiceRequest:
        """Convert a database row to a ServiceRequest model."""
        return ServiceRequest(
            request_id=row["id"],
            trace_id=row["trace_id"],
            customer_id=row["customer_id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            status=RequestStatus(row["status"]),
            original_text=row["original_text"],
            workflow_type=row["workflow_type"],
            extracted_data=json.loads(row["extracted_data"]),
            result=json.loads(row["result"]) if row["result"] is not None else None,
            conversation=[
                ConversationMessage(**m) for m in json.loads(row["conversation"])
            ],
        )

    def get_request(self, request_id: str) -> ServiceRequest | None:
        """Fetch a single request by ID, or None if not found."""
        row = self.conn.execute(
            "SELECT * FROM service_requests WHERE id = ?", (request_id,)
        ).fetchone()
        if row is None:
            return None
        return self._row_to_request(row)

    def list_requests(self, customer_id: str) -> list[ServiceRequest]:
        """Return all requests for a customer, ordered by creation time."""
        rows = self.conn.execute(
            "SELECT * FROM service_requests WHERE customer_id = ? ORDER BY created_at",
            (customer_id,),
        ).fetchall()
        return [self._row_to_request(row) for row in rows]

    def _update_field(self, request_id: str, **fields: str) -> ServiceRequest:
        """Update one or more columns and refresh updated_at."""
        now = datetime.now(UTC).isoformat()
        sets = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [now, request_id]
        self.conn.execute(
            f"UPDATE service_requests SET {sets}, updated_at = ? WHERE id = ?",
            vals,
        )
        self.conn.commit()
        req = self.get_request(request_id)
        if req is None:
            raise ValueError(f"Request {request_id} not found")
        return req

    def update_status(self, request_id: str, status: RequestStatus) -> ServiceRequest:
        """Set the request's status."""
        return self._update_field(request_id, status=status.value)

    def update_extracted_data(self, request_id: str, data: dict) -> ServiceRequest:
        """Replace the request's extracted_data with *data*."""
        return self._update_field(request_id, extracted_data=json.dumps(data))

    def update_result(self, request_id: str, result: dict) -> ServiceRequest:
        """Store the execution result."""
        return self._update_field(request_id, result=json.dumps(result))

    def update_workflow_type(
        self, request_id: str, workflow_type: str
    ) -> ServiceRequest:
        """Set the workflow type (e.g. 'address_change', 'mail_hold')."""
        return self._update_field(request_id, workflow_type=workflow_type)

    def merge_extracted_data(
        self, request_id: str, new_data: dict
    ) -> ServiceRequest:
        """Merge *new_data* into the existing extracted_data without overwriting."""
        req = self.get_request(request_id)
        if req is None:
            raise ValueError(f"Request {request_id} not found")
        merged = {**req.extracted_data, **new_data}
        return self.update_extracted_data(request_id, merged)

    def add_message(
        self, request_id: str, role: str, message: str
    ) -> ServiceRequest:
        """Append a conversation message to the request."""
        req = self.get_request(request_id)
        if req is None:
            raise ValueError(f"Request {request_id} not found")
        new_msg = ConversationMessage(role=role, message=message)
        msgs = [m.model_dump(mode="json") for m in req.conversation] + [
            new_msg.model_dump(mode="json")
        ]
        return self._update_field(request_id, conversation=json.dumps(msgs))
