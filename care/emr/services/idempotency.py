import hashlib
import json
from typing import Any

from rest_framework import status
from rest_framework.exceptions import APIException

from care.emr.models.medication_dispense import IdempotencyRecord


class IdempotencyConflictError(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = "Idempotency-Key was reused with a different request payload."
    default_code = "idempotency_conflict"


def extract_idempotency_key(request, fallback: str | None = None) -> str | None:
    """Extract and normalize the Idempotency-Key header from a Django/DRF request."""
    if request is not None:
        raw_key = request.headers.get("Idempotency-Key") or request.META.get(
            "HTTP_IDEMPOTENCY_KEY"
        )
        if raw_key and str(raw_key).strip():
            return str(raw_key).strip()[:128]
    if fallback and str(fallback).strip():
        return str(fallback).strip()[:128]
    return None


def compute_request_hash(payload: Any) -> str:
    """Compute a deterministic SHA-256 hash of a JSON-serializable payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def get_idempotency_record(scope: str, key: str) -> IdempotencyRecord | None:
    """Fetch an existing IdempotencyRecord with a row lock when inside transaction.atomic."""
    return IdempotencyRecord.objects.select_for_update().filter(scope=scope, key=key).first()


def save_idempotency_record(
    scope: str,
    key: str,
    request_hash: str,
    response_status: int,
    response_body: Any,
) -> IdempotencyRecord:
    """Persist an IdempotencyRecord after a successful operation."""
    return IdempotencyRecord.objects.create(
        scope=scope,
        key=key,
        request_hash=request_hash,
        response_status=response_status,
        response_body=response_body,
    )
