"""``{{first_name}}`` in the very first answer: the real webhook in, Brightbean's own code between, the real send out."""

import json
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from apps.channels import instagram_oauth
from apps.channels.providers import messenger
from apps.channels.tests import instagram_support, messenger_support
from apps.channels.views_webhooks import platform_webhook
from apps.common.platforms import Platform
from apps.contacts.models import Contact
from apps.flows.models import TriggerType
from apps.flows.tests.support import graph, node, published_flow
from apps.flows.triggers.services import create_trigger
from apps.messaging.identities import resolve_identity
from apps.messaging.ingest import _record_display_fields
from django.db import connection
from django.test import Client, RequestFactory
from django.utils import timezone
from tests.support import make_connection

from gateway import names
from gateway.models import Profile
from gateway_tests.test_management_api import _enabled, project  # noqa: F401

pytestmark = pytest.mark.django_db

SUPPORT = {"instagram": instagram_support, "messenger": messenger_support}
NAME = {"instagram": {"name": "Olena | Nails Berlin"}, "messenger": {"first_name": "Olena", "last_name": "K"}}


@pytest.fixture
def handed_on(monkeypatch: Any) -> list[dict[str, str]]:
    """Brightbean at the other end of the line: its own view, given exactly what the gateway sends."""
    seen: list[dict[str, str]] = []

    def send(method: str, path: str, *, headers: dict[str, str], body: bytes = b"", timeout: Any = None) -> Any:
        seen.append(headers)
        own = {k: v for k, v in headers.items() if k not in ("Content-Type", "Host")}
        request = RequestFactory().generic(
            method, path, body, headers.get("Content-Type", ""), secure=True, headers=own
        )
        answer = platform_webhook(request, platform=path.split("/")[2])
        return httpx.Response(answer.status_code, content=answer.content, headers={"Content-Type": "text/plain"})

    monkeypatch.setattr(names, "_send", send)
    return seen


@pytest.fixture(params=["instagram", "messenger"])
def meta(request: Any, project: Any, settings: Any, handed_on: Any) -> Any:  # noqa: F811
    platform = request.param
    support = SUPPORT[platform]
    payload = json.loads((support.FIXTURES / "message_text.json").read_text())
    entry = payload["entry"][0]
    channel = make_connection(project, platform=Platform(platform), external_id=entry["id"])
    if platform == "instagram":
        instagram_oauth.store_credentials(
            channel, token=support.ACCESS_TOKEN, expires_at=timezone.now() + timezone.timedelta(days=50)
        )
    else:
        messenger.store_page_token(channel, support.PAGE_TOKEN)
    channel.save()
    settings.ASK_META_FOR_NAMES = True
    settings.PLATFORM_CREDENTIALS_FROM_ENV = {
        platform: {"client_id": "1", "client_secret": support.APP_SECRET, "verify_token": "hub-token"}
    }
    flow = published_flow(
        project,
        graph([node("n", "send_message", {"blocks": [{"type": "text", "text": "Hi {{first_name}}!"}]})]),
        name="F",
    )
    create_trigger(flow, trigger_type=TriggerType.DEFAULT_REPLY, config={}, connection=channel)
    person = entry["messaging"][0]["sender"]["id"]

    def deliver(*, signature: str | None = None, mid: str = "m1") -> Any:
        item = entry["messaging"][0]
        item["message"]["mid"], item["timestamp"] = mid, int(timezone.now().timestamp() * 1000)
        body = json.dumps(payload).encode()
        return Client().post(
            f"/webhooks/{platform}/",
            body,
            "application/json",
            secure=True,
            headers={"X-Hub-Signature-256": signature or support.sign(body)},
        )

    return SimpleNamespace(platform=platform, support=support, person=person, channel=channel, deliver=deliver)


def _asked(fake: Any, person: str) -> int:
    return sum(1 for call in fake.calls if person in str(call[0] if isinstance(call, tuple) else call.path))


def test_the_first_answer_already_has_the_name(meta: Any, project: Any) -> None:  # noqa: F811
    with meta.support.fake_graph() as fake:
        fake.reply(meta.person, meta.support.Reply(body=NAME[meta.platform]))
        assert meta.deliver().status_code == 200
        assert "Hi Olena!" in json.dumps([str(c) for c in fake.calls])
        meta.deliver(mid="m2")
    contact = Contact.objects.for_workspace(project).get()
    assert contact.first_name == "Olena"
    assert _asked(fake, meta.person) == 1
    assert not Profile.objects.exists()


def test_switched_off_nobody_is_asked_and_the_message_arrives(meta: Any, settings: Any) -> None:
    settings.ASK_META_FOR_NAMES = False
    with meta.support.fake_graph() as fake:
        assert meta.deliver().status_code == 200
        assert "Hi !" in json.dumps([str(c) for c in fake.calls])
    assert _asked(fake, meta.person) == 0


@pytest.mark.parametrize(("status", "hours"), [(400, 23), (503, 0)])
def test_without_a_name_from_meta_the_message_still_arrives(meta: Any, project: Any, status: int, hours: int) -> None:  # noqa: F811
    with meta.support.fake_graph() as fake:
        fake.reply(meta.person, meta.support.Reply(status=status))
        assert meta.deliver().status_code == 200
        assert "Hi !" in json.dumps([str(c) for c in fake.calls])
    assert Contact.objects.for_workspace(project).get().first_name == ""
    # An outage is asked about again in minutes, a refusal the next day.
    assert (Profile.objects.get().retry_at - timezone.now()).total_seconds() // 3600 == hours


def test_a_name_that_comes_late_still_reaches_the_card(meta: Any, project: Any) -> None:  # noqa: F811
    with meta.support.fake_graph() as fake:
        fake.reply(meta.person, meta.support.Reply(status=503))
        meta.deliver()
        Profile.objects.update(retry_at=timezone.now())
        fake.reply(meta.person, meta.support.Reply(body=NAME[meta.platform]))
        meta.deliver(mid="m2")
    assert Contact.objects.for_workspace(project).get().first_name == "Olena"
    assert not Profile.objects.exists()


def test_a_slow_meta_does_not_hold_the_message(meta: Any, monkeypatch: Any) -> None:
    monkeypatch.setattr(names, "ASK_SECONDS", 0.2)
    monkeypatch.setattr(names, "_ask_meta", lambda *args: time.sleep(1.5) or ("Olena", ""))
    with meta.support.fake_graph() as fake:
        assert meta.deliver().status_code == 200
        assert "Hi !" in json.dumps([str(c) for c in fake.calls])


def test_a_comment_asks_nobody(meta: Any) -> None:
    name = {"instagram": "comment", "messenger": "feed_comment"}[meta.platform]
    body = (meta.support.FIXTURES / f"{name}.json").read_bytes()
    with meta.support.fake_graph():
        headers = {"X-Hub-Signature-256": meta.support.sign(body)}
        Client().post(f"/webhooks/{meta.platform}/", body, "application/json", secure=True, headers=headers)
    assert not Profile.objects.exists()


def test_an_unsigned_delivery_asks_nobody_and_is_refused_by_brightbean(meta: Any) -> None:
    with meta.support.fake_graph() as fake:
        assert meta.deliver(signature="sha256=" + "0" * 64).status_code == 403
        assert fake.calls == []


def test_another_version_of_brightbean_still_gets_its_messages(meta: Any, handed_on: Any) -> None:
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO django_migrations (app, name, applied) VALUES ('flows', '9999_new', now())")
    with meta.support.fake_graph() as fake:
        assert meta.deliver().status_code == 200
        assert _asked(fake, meta.person) == 0
    assert len(handed_on) == 1


def test_brightbean_out_of_reach_is_an_error_for_meta_and_for_the_proxy(monkeypatch: Any, settings: Any) -> None:
    settings.ASK_META_FOR_NAMES = True

    def down(*args: Any, **kwargs: Any) -> Any:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(names, "_send", down)
    assert Client().post("/webhooks/instagram/", b"{}", "application/json", secure=True).status_code == 502
    assert Client().get("/healthz").status_code == 503


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"first_name": "Olena", "last_name": "K"}, ("Olena", "K")),
        ({"profile_name": "Olena Kovalenko"}, ("Olena", "Kovalenko")),
        ({"username": "olena"}, ("", "")),
    ],
)
def test_the_database_copies_a_name_that_came_with_the_message(project: Any, extra: Any, expected: Any) -> None:  # noqa: F811
    found = resolve_identity(make_connection(project, platform=Platform.TELEGRAM), "77")
    event: Any = SimpleNamespace(payload=SimpleNamespace(extra=extra))
    _record_display_fields(found.identity, event)
    found.contact.refresh_from_db()
    assert (found.contact.first_name, found.contact.last_name) == expected


def test_a_name_written_by_hand_stays_and_a_broken_copy_costs_no_message(project: Any) -> None:  # noqa: F811
    channel = make_connection(project, platform=Platform.TELEGRAM)
    found = resolve_identity(channel, "78")
    Contact.objects.for_workspace(project).filter(pk=found.contact.pk).update(first_name="Frau Müller")
    event: Any = SimpleNamespace(payload=SimpleNamespace(extra={"first_name": "Olena"}))
    _record_display_fields(found.identity, event)
    found.contact.refresh_from_db()
    assert found.contact.first_name == "Frau Müller"
    with connection.cursor() as cursor:
        cursor.execute("DROP TABLE gateway_profile")
    assert resolve_identity(channel, "79").created_contact
