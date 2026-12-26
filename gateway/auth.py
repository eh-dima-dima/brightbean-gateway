"""The management token: one server-to-server secret, held by the panel's server.

Blank or short means the API is off, and every call answers the same 401.
The checks run in the order of ``apps.api.auth``: the free ones first, the body
only after the credential is known to be good.
"""

import secrets
from typing import Any

from apps.api.errors import ApiError, PayloadTooLargeError
from apps.api.ratelimit import auth_failures_exhausted, record_auth_failure
from apps.common.jsonlimits import max_json_depth
from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.http import HttpRequest
from ninja.security import HttpBearer

__all__ = ["MIN_TOKEN_CHARS", "ManagementAuth"]

MIN_TOKEN_CHARS = 32
#: Below Django's own 2.5 MB cap on a body read into memory.
MAX_BODY_BYTES = 2 * 1024 * 1024
MAX_BODY_DEPTH = 30


class ManagementAuth(HttpBearer):
    openapi_scheme = "bearer"

    def authenticate(self, request: HttpRequest, token: str) -> Any:
        if not (request.is_secure() or settings.DEBUG):
            return None
        expected = settings.MANAGEMENT_API_TOKEN
        if len(expected) < MIN_TOKEN_CHARS or auth_failures_exhausted(request):
            return None
        if not secrets.compare_digest(token.encode("utf-8"), expected.encode("utf-8")):
            record_auth_failure(request)
            return None
        self._check_body(request)
        return "management"

    @staticmethod
    def _check_body(request: HttpRequest) -> None:
        if request.method in {"GET", "HEAD", "DELETE"}:
            return
        message = f"Request bodies are limited to {MAX_BODY_BYTES} bytes."
        try:
            declared = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            declared = 0
        if declared > MAX_BODY_BYTES:
            raise PayloadTooLargeError(message)
        try:
            raw = request.body
        except RequestDataTooBig as exc:
            raise PayloadTooLargeError(message) from exc
        if len(raw) > MAX_BODY_BYTES:
            raise PayloadTooLargeError(message)
        if raw and max_json_depth(raw) > MAX_BODY_DEPTH:
            raise ApiError("The request body is nested too deeply.", code="body_too_deep", status=422)
