"""Connecting a channel without anybody opening this product.

Two shapes. Telegram, WhatsApp, SMS and email take pasted credentials and go
through the same functions as the pages here. Instagram and Messenger need a
browser at Meta, so a :class:`ConnectAttempt` carries them there and back.

**The ticket.** The callback stores Meta's token on the attempt and hands a
one-time ticket to the browser it redirects. Only a caller with that ticket can
use the token. Without it, somebody could start an attempt in their own project,
get another person to approve it at Meta, and end up with that person's account.
"""

import logging
import secrets
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit

from apps.api.errors import ApiError
from apps.channels import (
    instagram_oauth,
    messenger_oauth,
    views_email,
    views_messenger,
    views_sms,
    views_telegram,
    views_whatsapp,
)
from apps.channels.forms import DUPLICATE_ACCOUNT_ERROR
from apps.channels.forms_whatsapp import WhatsAppConnectForm
from apps.channels.models import ChannelConnection, ConnectionStatus
from apps.channels.plan import plan_refusal
from apps.channels.providers.exceptions import APIError
from apps.common import signing
from apps.common.encryption import hmac_digest
from apps.common.platforms import Platform
from django.conf import settings
from django.contrib.messages import get_messages
from django.db import IntegrityError, transaction
from django.http import Http404, HttpRequest, HttpResponse, QueryDict
from django.shortcuts import redirect
from django.utils import timezone

from gateway.models import ConnectAttempt, DeadChannel

logger = logging.getLogger(__name__)

__all__ = ["accounts", "callback", "connect_pasted", "finish", "prune_attempts", "start"]

STATE_PURPOSE = "management-connect"
ATTEMPT_TTL = timedelta(minutes=15)
META_PLATFORMS = (Platform.INSTAGRAM.value, Platform.MESSENGER.value)


# ---------------------------------------------------------------------------
# Pasted credentials
# ---------------------------------------------------------------------------


def connect_pasted(request: Any, platform: str, fields: dict[str, str]) -> tuple[ChannelConnection, list[str]]:
    """Connect a channel from credentials. ``(connection, notes)``."""
    before = set(_connections(request, platform).values_list("pk", flat=True))
    problem = _paste(request, platform, fields)
    notes = [str(message) for message in get_messages(request)]
    if problem:
        raise ApiError(problem, code="connect_refused", status=422)
    connection = _connections(request, platform).exclude(pk__in=before).first()
    if connection is None:  # pragma: no cover - each function above adds a row or returns a problem
        raise ApiError("The channel was not saved.", code="connect_refused", status=422)
    return connection, notes


def _connections(request: Any, platform: str) -> Any:
    return ChannelConnection.objects.for_workspace(request.workspace).filter(platform=platform)


def _paste(request: Any, platform: str, fields: dict[str, str]) -> str:
    clean = {key: value.strip() for key, value in fields.items()}
    if platform == Platform.TELEGRAM:
        token = clean.get("token", "")
        return views_telegram._connect(request, token) if token else "Paste the bot token."
    if platform == Platform.WHATSAPP:
        form = WhatsAppConnectForm(clean)
        if not form.is_valid():
            return " ".join(str(error) for errors in form.errors.values() for error in errors)
        return views_whatsapp._connect(request, form.cleaned_data)
    if platform == Platform.SMS:
        return views_sms._connect(
            request,
            account_sid=clean.get("account_sid", ""),
            token=clean.get("auth_token", ""),
            from_number=clean.get("from_number", ""),
            messaging_service_sid=clean.get("messaging_service_sid", ""),
        )
    if platform == Platform.EMAIL:
        provider = clean.get("provider", "")
        if provider not in {"smtp", "resend", "ses"}:
            return "Choose smtp, resend or ses."
        # The page's function reads a form post, so it gets one. The password is
        # passed as typed: a space may belong to it.
        post = QueryDict(mutable=True)
        post.update({**clean, "password": fields.get("password", "")})
        request.POST = post
        return views_email._connect(request, provider)
    raise Http404("No such platform.")


# ---------------------------------------------------------------------------
# Meta sign-in
# ---------------------------------------------------------------------------


def start(request: Any, platform: str, return_url: str) -> dict[str, str]:
    """Begin a sign-in. The panel sends the browser to ``url``."""
    if platform not in META_PLATFORMS:
        raise Http404("No such platform.")
    if not _return_allowed(return_url):
        raise ApiError("This return address is not allowed.", code="return_url_refused", status=422)
    client_id, _ = _app_credentials(request.workspace, platform)
    prune_attempts()
    attempt = ConnectAttempt.objects.create(workspace=request.workspace, platform=platform, return_url=return_url)
    state = signing.sign({"attempt": str(attempt.pk)}, purpose=STATE_PURPOSE)
    module: Any = instagram_oauth if platform == Platform.INSTAGRAM else messenger_oauth
    return {"attempt_id": str(attempt.pk), "url": module.authorize_url(client_id=client_id, state=state)}


def prune_attempts() -> int:
    """Drop expired attempts: an abandoned one still holds a person's Meta token."""
    # Cross-tenant by nature: a sweep of the deployment.
    return ConnectAttempt.objects.unscoped().filter(created_at__lt=timezone.now() - ATTEMPT_TTL).delete()[0]


def _return_allowed(url: str) -> bool:
    parts = urlsplit(url)
    if parts.username or parts.password or "\\" in url or len(url) > 500:
        return False
    return f"{parts.scheme}://{parts.netloc}" in settings.MANAGEMENT_API_RETURN_ORIGINS


def _app_credentials(workspace: Any, platform: str) -> tuple[str, str]:
    error = ApiError("Meta sign-in is not configured on this deployment.", code="not_configured", status=503)
    if platform == Platform.INSTAGRAM:
        # Only the Facebook Login for Business sign-in is supported here. Without
        # its configuration id Meta would get the legacy one and every return fail.
        if not instagram_oauth.facebook_config_id():
            raise error
        try:
            return instagram_oauth.app_credentials(workspace)
        except instagram_oauth.InstagramCredentialsMissingError as exc:
            raise error from exc
    found = views_messenger._app_credentials(workspace)
    if not found:
        raise error
    return found["client_id"], found["client_secret"]


def callback(platform: str, page_view: Any) -> Any:
    """Meta's one redirect address serves the panel and this product's own pages.

    A ``state`` signed for the panel is handled here. Anything else goes to
    ``page_view`` untouched, with its own sign-in and checks.
    """

    def view(request: HttpRequest) -> HttpResponse:
        try:
            payload = signing.unsign(
                request.GET.get("state", ""), purpose=STATE_PURPOSE, max_age=int(ATTEMPT_TTL.total_seconds())
            )
        except signing.InvalidTokenError:
            return page_view(request)
        attempt = (
            # Cross-tenant by necessity: the signed state names the attempt.
            ConnectAttempt.objects.unscoped()
            .select_related("workspace")
            .filter(pk=str(payload.get("attempt")), platform=platform, ticket_digest="", used_at__isnull=True)
            .first()
        )
        if attempt is None:
            raise Http404("No such connection attempt.")
        return _returned(request, attempt)

    return view


def _returned(request: HttpRequest, attempt: ConnectAttempt) -> HttpResponse:
    answer = {"connect": str(attempt.pk), "platform": attempt.platform}
    code = request.GET.get("code", "")
    if not code or request.GET.get("error"):
        attempt.used_at = timezone.now()
        attempt.save(update_fields=["used_at", "updated_at"])
        return _back(attempt, {**answer, "status": "cancelled"})
    try:
        client_id, client_secret = _app_credentials(attempt.workspace, attempt.platform)
        exchange: Any = (
            instagram_oauth.exchange_code_facebook
            if attempt.platform == Platform.INSTAGRAM
            else messenger_oauth.exchange_code
        )
        token = exchange(code=code, client_id=client_id, client_secret=client_secret)
    except (APIError, ApiError):
        # No detail: this is where a live token and the app secret are in memory.
        logger.info("Panel connect: Meta refused the code for attempt %s.", attempt.pk)
        attempt.used_at = timezone.now()
        attempt.save(update_fields=["used_at", "updated_at"])
        return _back(attempt, {**answer, "status": "failed"})
    ticket = secrets.token_urlsafe(32)
    attempt.user_token = token
    attempt.ticket_digest = hmac_digest(ticket)
    attempt.save(update_fields=["user_token", "ticket_digest", "updated_at"])
    return _back(attempt, {**answer, "status": "ready", "ticket": ticket})


def _back(attempt: ConnectAttempt, answer: dict[str, str]) -> HttpResponse:
    glue = "&" if urlsplit(attempt.return_url).query else "?"
    response = redirect(f"{attempt.return_url}{glue}{urlencode(answer)}")
    response["Referrer-Policy"] = "no-referrer"
    response["Cache-Control"] = "no-store"
    return response


def _open_attempt(request: Any, attempt_id: Any, ticket: str) -> ConnectAttempt:
    attempt = ConnectAttempt.objects.for_workspace(request.workspace).filter(pk=attempt_id).first()
    if (
        attempt is None
        or attempt.used_at is not None
        or not attempt.ticket_digest
        or attempt.created_at < timezone.now() - ATTEMPT_TTL
        or not secrets.compare_digest(attempt.ticket_digest, hmac_digest(ticket))
    ):
        raise Http404("No such connection attempt.")
    return attempt


def _shared(attempt: ConnectAttempt) -> list[dict[str, str]]:
    """The accounts the person shared, page tokens included. Never leaves the server."""
    try:
        if attempt.platform == Platform.INSTAGRAM:
            return [
                {
                    "id": row["user_id"],
                    "name": f"@{row['username']}",
                    "page": row["page_id"],
                    "token": row["page_token"],
                }
                for row in instagram_oauth.list_facebook_instagram_accounts(attempt.user_token)
            ]
        return [
            {"id": page.id, "name": page.name, "page": page.id, "token": page.access_token}
            for page in messenger_oauth.list_pages(attempt.user_token)
        ]
    except APIError as exc:
        raise ApiError("Meta would not list the accounts. Start again.", code="meta_refused", status=502) from exc


def accounts(request: Any, attempt_id: Any, ticket: str) -> list[dict[str, str]]:
    return [{"id": row["id"], "name": row["name"]} for row in _shared(_open_attempt(request, attempt_id, ticket))]


def finish(request: Any, attempt_id: Any, ticket: str, account_id: str) -> tuple[ChannelConnection, list[str]]:
    """Connect exactly the chosen account."""
    attempt = _open_attempt(request, attempt_id, ticket)
    chosen = next((row for row in _shared(attempt) if row["id"] == account_id), None)
    if chosen is None:
        raise ApiError("Choose one of the listed accounts.", code="unknown_account", status=422)
    # Claimed before the calls to Meta, so two parallel requests cannot connect two
    # accounts with one ticket. Given back when nothing was connected.
    claim = ConnectAttempt.objects.for_workspace(request.workspace).filter(pk=attempt.pk)
    if not claim.filter(used_at__isnull=True).update(used_at=timezone.now()):
        raise Http404("No such connection attempt.")
    problem = "The account was not connected."
    try:
        connect = _connect_instagram if attempt.platform == Platform.INSTAGRAM else _connect_messenger
        problem = connect(request, chosen)
    finally:
        if problem:
            claim.update(used_at=None)
    notes = [str(message) for message in get_messages(request)]
    if problem:
        raise ApiError(problem, code="connect_refused", status=422)
    claim.update(user_token="")
    connection = _connections(request, attempt.platform).get(external_id=account_id)
    DeadChannel.objects.filter(channel=connection).delete()
    return connection, notes


def _refused_by_plan(request: Any, existing: ChannelConnection | None) -> str:
    """A new channel and a switched-off one both add to the count."""
    if existing is not None and existing.status != ConnectionStatus.DISABLED:
        return ""
    return plan_refusal(request.workspace)


def _connect_messenger(request: Any, chosen: dict[str, str]) -> str:
    from apps.channels.providers import messenger

    existing = _connections(request, Platform.MESSENGER.value).filter(external_id=chosen["id"]).first()
    if existing is None:
        page = messenger_oauth.MetaPage(id=chosen["id"], name=chosen["name"], access_token=chosen["token"])
        return views_messenger._connect_page(request, page)
    refusal = _refused_by_plan(request, existing)
    if refusal:
        return refusal
    messenger.store_page_token(existing, chosen["token"])
    try:
        messenger.subscribe_page(existing)
    except APIError:
        return views_messenger.SUBSCRIBE_FAILED
    existing.status = ConnectionStatus.ACTIVE
    existing.save(update_fields=["credentials", "status", "updated_at"])
    return ""


def _connect_instagram(request: Any, chosen: dict[str, str]) -> str:
    """One account, and only when Meta agreed to deliver its messages.

    The page flow connects every shared account and only logs a refused
    subscription. Here a refusal is an error: a channel that looks connected and
    never receives anything is the worse outcome.
    """
    from apps.channels.providers.messenger import graph_call

    platform = Platform.INSTAGRAM.value
    connection = _connections(request, platform).filter(external_id=chosen["id"]).first()
    refusal = _refused_by_plan(request, connection)
    if refusal:
        return refusal
    if connection is None:
        # Cross-tenant by necessity: one account serves one workspace of the
        # deployment. Asked before the subscription, so a refused connect changes
        # nothing at Meta.
        if ChannelConnection.objects.unscoped().filter(platform=platform, external_id=chosen["id"]).exists():
            return DUPLICATE_ACCOUNT_ERROR
        connection = ChannelConnection(workspace=request.workspace, platform=platform, external_id=chosen["id"])
    try:
        graph_call(
            chosen["token"],
            "POST",
            f"{chosen['page']}/subscribed_apps",
            params={"subscribed_fields": ",".join(instagram_oauth.FB_WEBHOOK_FIELDS)},
        )
    except APIError:
        logger.info("Panel connect: Instagram subscription refused for workspace %s.", request.workspace.pk)
        return "Meta would not deliver this account's messages. Check the permissions and start again."
    connection.display_name = chosen["name"][:200]
    connection.status = ConnectionStatus.ACTIVE
    instagram_oauth.store_credentials(
        connection,
        token=chosen["token"],
        expires_at=timezone.now() + instagram_oauth.FB_PAGE_TOKEN_LIFETIME,
        user_id=chosen["id"],
        facebook=True,
    )
    try:
        with transaction.atomic():
            connection.save()
    except IntegrityError:
        return DUPLICATE_ACCOUNT_ERROR
    return ""
