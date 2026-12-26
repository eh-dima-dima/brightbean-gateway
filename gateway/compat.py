"""Does the running Brightbean still match the version this gateway was built for?

Both use one database, so the list of applied migrations says it. After an
update of Brightbean alone the gateway answers a clear error instead of writing
rows the new version may read differently.
"""

import re
import time
from typing import Any

from apps.api.errors import error_response
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.http import HttpRequest, HttpResponseNotFound

__all__ = ["GatewayMiddleware", "differences"]

CHECK_SECONDS = 30
HEALTH = "/healthz"
SERVED = re.compile(
    r"^(/healthz|/api/manage/v1/.*|(/channels/(instagram|messenger)/callback|/webhooks/(instagram|messenger))/)$"
)
#: These go on to Brightbean whatever its version is. Only the lookup of names stops.
PASSED_ON = re.compile(r"^/webhooks/")


def differences() -> list[str]:
    """Migrations only one side has. Empty means the versions match."""
    loader = MigrationLoader(connection)
    applied = {key for key in loader.applied_migrations if key[0] != "gateway"}
    known = {key for key in loader.disk_migrations if key[0] != "gateway"}
    return [
        *(f"not known to the gateway: {app}.{name}" for app, name in sorted(applied - known)),
        *(f"not applied by Brightbean: {app}.{name}" for app, name in sorted(known - applied)),
    ]


def own_tables_ready() -> bool:
    loader = MigrationLoader(connection)
    return all(key in loader.applied_migrations for key in loader.disk_migrations if key[0] == "gateway")


class GatewayMiddleware:
    """Serve only the gateway's own paths, and those only while the versions match."""

    def __init__(self, get_response: Any) -> None:
        self.get_response = get_response
        self.checked_at: float | None = None
        self.matches = False

    def __call__(self, request: HttpRequest) -> Any:
        if not SERVED.match(request.path_info):
            return HttpResponseNotFound()
        request.versions_match = request.path_info != HEALTH and self._matches()  # type: ignore[attr-defined]
        if PASSED_ON.match(request.path_info):
            return self.get_response(request)
        if request.path_info != HEALTH and not request.versions_match:  # type: ignore[attr-defined]
            return error_response(
                "brightbean_changed",
                "Brightbean and this gateway are on different versions. Update the gateway.",
                status=503,
            )
        return self.get_response(request)

    def _matches(self) -> bool:
        now = time.monotonic()
        if self.checked_at is None or now - self.checked_at > CHECK_SECONDS:
            self.matches = not differences() and own_tables_ready()
            self.checked_at = now
        return self.matches
