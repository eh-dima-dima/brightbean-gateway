"""The first name of a person, for ``{{first_name}}``.

Brightbean fills a message from the contact's card, and never writes the name of
somebody who wrote in into that card. Telegram and WhatsApp send the name with
the message: the database copies it (migration 0004). Meta sends none for
Instagram and Messenger. With ``ASK_META_FOR_NAMES`` (off by default) Meta's
deliveries come through :func:`relay`. It asks
Meta for the name, keeps it in ``gateway_profile``, and hands the untouched
delivery on to Brightbean. When Brightbean then stores the new contact, the
database moves the name into the card, before any automation answers.

A name is only ever written into an empty field. A failed question costs the
name, never the message.
"""

import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import httpx
from apps.channels.events import EventType
from apps.channels.models import ConnectionStatus
from apps.channels.providers import instagram, messenger
from apps.channels.providers.exceptions import APIError
from apps.channels.providers.messenger import is_reauth_error
from apps.channels.registry import adapter_for
from apps.common.views import healthz
from apps.contacts.models import Contact
from apps.messaging.ingest import IDENTITY_EVENTS
from apps.messaging.models import ContactChannelIdentity
from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from gateway.models import Profile

__all__ = ["health", "relay"]

logger = logging.getLogger(__name__)

#: For all questions of one delivery together. Meta wants its answer within seconds.
ASK_SECONDS = 2.0
ASK_AT_MOST = 3
#: After a refusal or an empty name, and after an outage.
ASK_AGAIN = timedelta(days=1)
ASK_SOON = timedelta(minutes=2)
#: Brightbean refuses larger deliveries itself.
MAX_READ_BYTES = 1024 * 1024
#: What Brightbean's webhook reads, and what its proxy settings need.
PASSED_ON = ("Content-Type", "User-Agent", "X-Hub-Signature", "X-Hub-Signature-256", "X-Forwarded-For")

_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="names")
_client = httpx.Client(timeout=httpx.Timeout(25, connect=3), follow_redirects=False)


def _send(method: str, path: str, *, headers: dict[str, str], body: bytes = b"", timeout: Any = None) -> httpx.Response:
    extra = {} if timeout is None else {"timeout": timeout}
    return _client.request(method, f"{settings.BRIGHTBEAN_URL}{path}", headers=headers, content=body, **extra)


def health(request: HttpRequest) -> JsonResponse:
    """Unhealthy when deliveries cannot be handed on: the proxy then sends them to Brightbean directly."""
    answer = healthz(request)
    if settings.ASK_META_FOR_NAMES and answer.status_code == 200 and not _brightbean_answers():
        return JsonResponse({"status": "error", "brightbean": "unreachable"}, status=503)
    return answer


def _brightbean_answers() -> bool:
    try:
        host = settings.ALLOWED_HOSTS[0] if settings.ALLOWED_HOSTS else "localhost"
        headers = {"Host": host, "X-Forwarded-Proto": "https"}
        return _send("GET", "/healthz", headers=headers, timeout=4).status_code == 200
    except httpx.HTTPError:
        return False


@csrf_exempt
def relay(request: HttpRequest, platform: str) -> HttpResponse:
    body = request.body
    wanted = settings.ASK_META_FOR_NAMES and getattr(request, "versions_match", False)
    if wanted and request.method == "POST" and len(body) <= MAX_READ_BYTES:
        try:
            _learn_names(request, platform, body)
        except Exception as exc:
            # Whatever went wrong here, the message still has to arrive.
            logger.warning("No name was looked up for a %s delivery: %s", platform, type(exc).__name__)
    headers = {name: request.headers[name] for name in PASSED_ON if name in request.headers}
    headers |= {"Host": request.get_host(), "X-Forwarded-Proto": "https"}
    try:
        answer = _send(request.method or "POST", request.get_full_path(), headers=headers, body=body)
    except httpx.HTTPError as exc:
        # Meta delivers again after an error.
        logger.error("A %s delivery did not reach Brightbean: %s", platform, type(exc).__name__)
        return HttpResponse("Brightbean does not answer", status=502)
    return HttpResponse(answer.content, status=answer.status_code, content_type=answer.headers.get("Content-Type"))


def _learn_names(request: HttpRequest, platform: str, body: bytes) -> None:
    """Only for a delivery that Meta signed: anybody can post to this address."""
    adapter = adapter_for(platform)
    verified = adapter.resolve_connection(request, body)
    if verified is None or verified.status != ConnectionStatus.ACTIVE or not adapter.verify_webhook(request, verified):
        return
    people: dict[tuple[Any, str], Any] = {}
    for event in adapter.parse_events(request, verified):
        # An event of another workspace was not proved by this signature. A comment
        # makes no contact, and Meta tells the name only of somebody who wrote a message.
        channel = event.connection or verified
        if (
            event.type in IDENTITY_EVENTS
            and event.type != EventType.COMMENT
            and event.platform_user_id.isdigit()
            and channel.workspace_id == verified.workspace_id
        ):
            people[(channel.pk, event.platform_user_id)] = channel

    deadline = time.monotonic() + ASK_SECONDS
    questions: list[tuple[Any, str, Future[tuple[str, str]]]] = []
    others: list[tuple[Any, str]] = []
    for (_, person), channel in list(people.items())[:ASK_AT_MOST]:
        if _card(channel, person).exclude(first_name="").exists():
            continue
        if _claim(channel, person):
            token = instagram.access_token(channel) if platform == "instagram" else messenger.page_token(channel)
            questions.append((channel, person, _pool.submit(_ask_meta, platform, token, person)))
        else:
            others.append((channel, person))
    for channel, person, question in questions:
        _keep(channel, person, question, max(0.0, deadline - time.monotonic()))
    # The first message of the same person is being asked about right now, in another thread.
    while others and time.monotonic() < deadline:
        others = [(c, p) for c, p in others if _rows(c, p).filter(asking=True).exists()]
        if others:
            time.sleep(0.1)


def _rows(channel: Any, person: str) -> Any:
    return Profile.objects.filter(channel=channel, platform_user_id=person)


def _card(channel: Any, person: str) -> Any:
    return Contact.objects.for_workspace(channel.workspace_id).filter(
        pk__in=ContactChannelIdentity.objects.for_workspace(channel.workspace_id)
        .filter(channel_connection=channel, platform_user_id=person)
        .values("contact_id")
    )


def _claim(channel: Any, person: str) -> bool:
    """One question per person at a time, and none again before ``retry_at``."""
    now = timezone.now()
    busy_until = now + timedelta(seconds=30)
    _, created = Profile.objects.get_or_create(
        channel=channel, platform_user_id=person, defaults={"asking": True, "retry_at": busy_until}
    )
    return created or bool(_rows(channel, person).filter(retry_at__lte=now).update(asking=True, retry_at=busy_until))


def _keep(channel: Any, person: str, question: "Future[tuple[str, str]]", seconds: float) -> None:
    first, last, wait = "", "", ASK_AGAIN
    try:
        first, last = question.result(timeout=seconds)
    except APIError as exc:
        if not exc.status_code or exc.status_code in (408, 429) or exc.status_code >= 500 or is_reauth_error(exc):
            wait = ASK_SOON
    except (TimeoutError, httpx.HTTPError):
        wait = ASK_SOON
    _rows(channel, person).update(
        first_name=first, last_name=last, asking=False, retry_at=timezone.now() + wait, updated_at=timezone.now()
    )
    # A contact that exists already gets no new row, so the database does not see it.
    if first and _card(channel, person).filter(first_name="").update(first_name=first):
        _rows(channel, person).delete()


def _ask_meta(platform: str, token: str, person: str) -> tuple[str, str]:
    """Runs in a thread of its own: no database here."""
    if platform == "instagram":
        answer = instagram.call(token, person, method="GET", params={"fields": "name"}, timeout=ASK_SECONDS)
        # One free text, often with an advert behind the name: "Olena | Nails Berlin".
        first = (str(answer.get("name") or "").split() or [""])[0]
        return (first[:150], "") if any(c.isalpha() for c in first) else ("", "")
    answer = messenger.graph_call(token, "GET", person, params={"fields": "first_name,last_name"}, timeout=ASK_SECONDS)
    return str(answer.get("first_name") or "").strip()[:150], str(answer.get("last_name") or "").strip()[:150]
