from django.conf import settings
from django.db import transaction
from drf_spectacular.utils import extend_schema
from pydantic import BaseModel, Field
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from care.emr.api.viewsets.base import emr_exception_handler
from care.emr.services.idempotency import (
    IdempotencyConflictError,
    compute_request_hash,
    extract_idempotency_key,
    get_idempotency_record,
    save_idempotency_record,
)
from care.emr.utils.batch_requests import execute_batch_requests


class Request(BaseModel):
    url: str
    method: str
    body: dict = {}
    headers: dict[str, str] = {}
    reference_id: str


class BatchRequest(BaseModel):
    requests: list[Request] = Field(
        ..., min_length=1, max_length=settings.MAX_REQUESTS_PER_BATCH_REQUEST
    )


class HandledError(Exception):
    pass


class UnHandledError(Exception):
    pass


class BatchRequestView(GenericViewSet):
    def get_exception_handler(self):
        return emr_exception_handler

    @extend_schema(
        request=BatchRequest,
    )
    def create(self, request, *args, **kwargs):
        requests = BatchRequest(**request.data)
        idem_key = extract_idempotency_key(request)
        req_hash = compute_request_hash(request.data) if idem_key else None
        scope = f"batch:{request.user.id}"
        errored = False
        loop = 0
        try:
            with transaction.atomic():
                if idem_key:
                    existing = get_idempotency_record(scope, idem_key)
                    if existing:
                        if existing.request_hash != req_hash:
                            raise IdempotencyConflictError
                        return Response(
                            existing.response_body, status=existing.response_status
                        )
                responses = execute_batch_requests(request, requests)
                structured_responses = []
                for response in responses:
                    if response["status_code"] > 299:  # noqa PLR2004
                        errored = True
                    if response["status_code"] >= 500:  # noqa PLR2004
                        structured_responses.append(
                            {
                                "reference_id": requests.requests[loop].reference_id,
                                "status_code": response["status_code"],
                            }
                        )
                        raise UnHandledError
                    structured_responses.append(
                        {
                            "reference_id": requests.requests[loop].reference_id,
                            "data": response["data"],
                            "status_code": response["status_code"],
                        }
                    )
                    loop += 1
                if errored:
                    raise HandledError
                if idem_key:
                    save_idempotency_record(
                        scope,
                        idem_key,
                        req_hash,
                        200,
                        {"results": structured_responses},
                    )
        except HandledError:
            return Response({"results": structured_responses}, status=400)
        except UnHandledError:
            return Response({"results": structured_responses}, status=500)
        return Response({"results": structured_responses})
