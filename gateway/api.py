"""``/api/manage/v1/``: a panel's server drives this deployment.

Apart from the public ``/api/v1/`` on purpose. A public key acts inside one
workspace and can never touch channels or flows; this token can, so it is a
deployment setting rather than something a page can issue.
"""

from typing import Any

from apps.api.errors import error_response, register_exception_handlers
from apps.billing.entitlements import PlanLimitError
from apps.broadcasts.services import BroadcastError
from apps.campaigns.errors import CampaignsError
from apps.contacts.conditions import ConditionError
from apps.contacts.errors import ContactsError
from apps.inbox.services import InboxError
from django.http import HttpRequest, JsonResponse
from ninja import NinjaAPI

from gateway.auth import ManagementAuth
from gateway.routers import automations, broadcasts, contacts, inbox, projects, sequences, team, whatsapp

api = NinjaAPI(
    title="BrightBean Chat management API",
    version="1.0.0",
    auth=ManagementAuth(),
    docs_url=None,
    openapi_url=None,
    urls_namespace="manage_v1",
)
register_exception_handlers(api)


def _refused(request: HttpRequest, exc: Any) -> JsonResponse:
    """The services phrase these for a person, so the sentence is passed on."""
    return error_response("refused", str(exc), status=422)


for _error in (BroadcastError, CampaignsError, ConditionError, ContactsError, InboxError, PlanLimitError):
    api.add_exception_handler(_error, _refused)

api.add_router("", projects.router)
api.add_router("", automations.router)
api.add_router("", inbox.router)
api.add_router("", contacts.router)
api.add_router("", broadcasts.router)
api.add_router("", sequences.router)
api.add_router("", whatsapp.router)
api.add_router("", team.router)
