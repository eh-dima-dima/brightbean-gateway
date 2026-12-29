# ruff: noqa: F811
"""Broadcasts, series and WhatsApp templates through the management API."""

import datetime as dt
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest
from apps.campaigns.models import SequenceEnrollment
from apps.channels.events import SendResult, SendStatus
from apps.channels.models import WhatsAppTemplate
from apps.channels.providers import whatsapp
from apps.channels.providers.exceptions import APIError
from apps.contacts.models import Contact
from apps.contacts.services import create_contact
from apps.flows.models import Flow
from apps.messaging.models import ContactChannelIdentity
from apps.queueing.models import ActionStatus, ActionType, ScheduledAction
from apps.queueing.worker import process_action
from django.db import connection as database
from django.utils import timezone
from tests.support import make_connection

from gateway.models import ManagedWorkspace
from gateway_tests.test_management_api import _enabled, automation, call, project  # noqa: F401

pytestmark = pytest.mark.django_db

EVERYONE = {"match": "all", "rules": []}
P = "/projects/p1"


@pytest.fixture
def sent(monkeypatch: Any) -> list[Any]:
    """What reached a platform: ``(address, message)``."""
    from apps.channels.registry import adapter_for

    out: list[Any] = []

    def send(self: Any, connection: Any, identity: Any, outbound: Any, *args: Any, **kwargs: Any) -> SendResult:
        out.append((identity.platform_user_id, outbound))
        return SendResult(status=SendStatus.SENT, provider_message_id=str(uuid.uuid4()))

    for platform in ("telegram", "messenger", "whatsapp"):
        monkeypatch.setattr(type(adapter_for(platform)), "send", send)
    return out


@pytest.fixture
def meta(monkeypatch: Any) -> Any:
    """Meta's answer to a template call. Nothing leaves the machine."""

    class Meta:
        answer: Any = {"id": "meta-1"}
        calls: list[Any] = []

    def ask(token: str, path: str, payload: Any = None, *, method: str = "POST", **rest: Any) -> Any:
        Meta.calls.append((method, path))
        if isinstance(Meta.answer, Exception):
            raise Meta.answer
        return Meta.answer

    Meta.calls = []
    monkeypatch.setattr(whatsapp, "call", ask)
    monkeypatch.setattr(whatsapp, "credentials_of", lambda connection: {"waba_id": "waba", "access_token": "x"})
    return Meta


def reachable(channel: Any, name: str, *, open_: bool = True, **extra: Any) -> Contact:
    contact = create_contact(channel.workspace, first_name=name, source="api")
    then = timezone.now() - dt.timedelta(hours=1 if open_ else 48)
    ContactChannelIdentity.objects.create(
        contact=contact,
        channel_connection=channel,
        platform_user_id=f"{name}-{uuid.uuid4()}",
        window_expires_at=then + dt.timedelta(hours=24),
        last_inbound_at=then,
        **{"opt_in": True, "opt_in_at": then, "opt_in_source": "message_in", **extra},
    )
    return contact


def text(words: str) -> dict[str, Any]:
    return {"blocks": [{"type": "text", "text": words}]}


def draft(channel: Any, **extra: Any) -> dict[str, Any]:
    body = {"name": "News", "channel": str(channel.pk), "filter": EVERYONE, "message": text("Hello"), **extra}
    made = call("post", f"{P}/broadcasts", {key: value for key, value in body.items() if value is not None})
    assert made.status_code == 201, made.json()
    return made.json()


def run(workspace: Any) -> None:
    """The worker, without waiting for the time of an action."""
    while True:
        action = (
            ScheduledAction.objects.for_workspace(workspace)
            .filter(status=ActionStatus.PENDING, type__in=("broadcast_fanout", "broadcast_send"))
            .order_by("run_at")
            .first()
        )
        if action is None:
            return
        step(action)


def step(action: ScheduledAction) -> None:
    action.status = ActionStatus.RUNNING
    action.save(update_fields=["status"])
    process_action(action)


def next_step(workspace: Any) -> None:
    step(
        ScheduledAction.objects.for_workspace(workspace)
        .filter(type=ActionType.SEQUENCE_STEP, status=ActionStatus.PENDING)
        .get()
    )


def code(answer: Any) -> tuple[int, str]:
    return answer.status_code, answer.json()["error"]["code"]


class TestBroadcast:
    def test_sent_once_however_often_it_is_asked(self, project: Any, sent: list[Any]) -> None:
        bot = make_connection(project, platform="telegram")
        for name in ("Olena", "Markus"):
            reachable(bot, name)
        path = f"{P}/broadcasts/{draft(bot, message=text('Hi {{first_name}}'))['id']}"

        assert call("post", f"{path}/send", {"send_at": None}).status_code == 202
        assert call("post", f"{path}/send", {"send_at": None}).status_code == 200
        run(project)
        again = call("post", f"{path}/send", {"send_at": None})
        run(project)

        assert (again.status_code, again.json()["status"], again.json()["people"]) == (200, "sent", 2)
        assert again.json()["counts"]["sent"] == 2
        assert sorted(message.blocks[0].text for _, message in sent) == ["Hi Markus", "Hi Olena"]
        assert code(call("patch", path, {"name": "x"})) == (409, "not_draft")
        assert code(call("post", f"{path}/cancel")) == (409, "not_running")
        copy = call("post", f"{path}/duplicate", {"name": "Again"}).json()
        assert (copy["name"], copy["status"], copy["message"]) == ("Again", "draft", again.json()["message"])
        assert [row["name"] for row in call("get", f"{P}/broadcasts?status=sent").json()["data"]] == ["News"]

    def test_a_time_is_kept_and_a_cancel_stops_it(self, project: Any, sent: list[Any]) -> None:
        bot = make_connection(project, platform="telegram")
        reachable(bot, "Olena")
        path = f"{P}/broadcasts/{draft(bot)['id']}"
        soon = timezone.now() + dt.timedelta(hours=2)
        past = (timezone.now() - dt.timedelta(minutes=1)).isoformat()

        assert code(call("post", f"{path}/send", {"send_at": past})) == (422, "in_the_past")
        assert call("post", f"{path}/send", {}).status_code == 422
        assert call("post", f"{path}/send", {"send_at": soon.isoformat()}).json()["status"] == "scheduled"
        assert call("post", f"{path}/send", {"send_at": soon.isoformat()}).status_code == 200
        assert code(call("post", f"{path}/send", {"send_at": None})) == (409, "already_scheduled")
        assert code(call("delete", path)) == (409, "still_running")
        assert call("post", f"{path}/cancel").json()["status"] == "cancelled"
        assert call("post", f"{path}/cancel").status_code == 200
        assert code(call("post", f"{path}/send", {"send_at": soon.isoformat()})) == (409, "cancelled")
        run(project)
        assert sent == []
        assert call("delete", path).status_code == 204
        assert call("get", path).status_code == 404

    def test_an_archived_project_sends_nothing_even_when_it_comes_back(self, project: Any, sent: list[Any]) -> None:
        bot = make_connection(project, platform="telegram")
        reachable(bot, "Olena")
        path = f"{P}/broadcasts/{draft(bot)['id']}"
        call("post", f"{path}/send", {"send_at": (timezone.now() + dt.timedelta(hours=2)).isoformat()})
        assert call("delete", P).status_code == 204
        call("put", P, {"name": "Alpha"})
        call("patch", f"{P}/channels/{bot.pk}", {"enabled": True})
        run(project)
        assert (call("get", path).json()["status"], sent) == ("cancelled", [])

    def test_the_preview_says_who_is_left_out_and_the_tag_lets_them_in(self, project: Any, sent: list[Any]) -> None:
        page = make_connection(project, platform="messenger")
        reachable(page, "Olena")
        reachable(page, "Late", open_=False)
        reachable(page, "Gone", opted_out_at=timezone.now())
        hidden = reachable(page, "", open_=False)
        Contact.objects.for_workspace(project).filter(pk=hidden.pk).update(email="secret@example.com")
        ask = {"channel": str(page.pk), "filter": EVERYONE}

        answer = call("post", f"{P}/broadcasts/audience", ask)
        found = answer.json()
        assert (found["total"], found["reachable"]) == (4, 1)
        assert {row["code"]: (row["people"], row["names"]) for row in found["skipped"]} == {
            "needs_tag": (2, ["Late"]),
            "opted_out": (1, ["Gone"]),
        }
        assert "secret" not in answer.content.decode()
        tagged = call("post", f"{P}/broadcasts/audience", {**ask, "message_tag": "ACCOUNT_UPDATE"}).json()
        assert tagged["reachable"] == 3
        assert code(call("post", f"{P}/broadcasts/audience", {**ask, "message_tag": "SALE"})) == (422, "invalid_tag")

        path = f"{P}/broadcasts/{draft(page)['id']}"
        refused = call("post", f"{path}/send", {"send_at": None})
        assert code(refused) == (409, "needs_tag")
        assert refused.json()["error"]["detail"]["people"] == 2
        call("patch", path, {"message_tag": "ACCOUNT_UPDATE"})
        assert call("post", f"{path}/send", {"send_at": None}).status_code == 202
        run(project)
        shown = call("get", path).json()
        assert (shown["counts"]["sent"], shown["skipped"]) == (3, [{"code": "opted_out", "people": 1}])

    def test_what_is_missing_is_named(self, project: Any) -> None:
        bot = make_connection(project, platform="telegram")
        now = {"send_at": None}

        def refusal(row: dict[str, Any]) -> tuple[int, str]:
            return code(call("post", f"{P}/broadcasts/{row['id']}/send", now))

        assert refusal(draft(bot, message=None)) == (409, "no_content")
        assert refusal(draft(bot, filter=None)) == (409, "no_audience")
        assert refusal(draft(bot)) == (409, "audience_empty")
        create_contact(project, first_name="Nobody", source="api")
        ready = draft(bot)
        assert refusal(ready) == (409, "nobody_reachable")
        call("patch", f"{P}/channels/{bot.pk}", {"enabled": False})
        assert refusal(ready) == (409, "channel_off")

    def test_a_bad_message_changes_nothing(self, project: Any) -> None:
        insta, bot = make_connection(project, platform="instagram"), make_connection(project, platform="telegram")
        path = f"{P}/broadcasts/{draft(insta)['id']}"
        for message, expected in (
            (text("x" * 1001), "too_long"),
            (text("a\x00b"), "invalid_request"),
            ({"blocks": [{"type": "text"}]}, "invalid_message"),
            ({"blocks": [{"type": "file", "url": "https://example.com/a.pdf"}]}, "file_not_supported"),
            ({"blocks": [{"type": "image", "url": "http://example.com/a.jpg"}]}, "invalid_request"),
        ):
            assert code(call("patch", path, {"name": "New", "message": message})) == (422, expected)
        assert code(call("patch", path, {"name": "New", "filter": {"x": 1}})) == (422, "refused")
        assert call("get", path).json()["name"] == "News"

        # A message that fits one channel may be too long for another.
        long = f"{P}/broadcasts/{draft(bot, message=text('x' * 1001))['id']}"
        assert code(call("patch", long, {"channel": str(insta.pk)})) == (422, "too_long")
        assert call("get", long).json()["channel"]["id"] == str(bot.pk)


@pytest.mark.django_db(transaction=True)
def test_two_calls_at_the_same_moment_start_one_sending(project: Any, sent: list[Any]) -> None:
    bot = make_connection(project, platform="telegram")
    person = reachable(bot, "Olena")
    path = f"{P}/broadcasts/{draft(bot)['id']}/send"
    series = call("post", f"{P}/sequences", {"name": "Welcome"}).json()["id"]
    call("post", f"{P}/sequences/{series}/steps", {**STEP, "position": 1, "message": text("One")})
    call("patch", f"{P}/sequences/{series}", {"status": "active"})

    def together(where: str, body: Any) -> list[int]:
        gate = Barrier(4)

        def one(_: int) -> int:
            try:
                gate.wait(timeout=20)
                return call("post", where, body).status_code
            finally:
                database.close()

        with ThreadPoolExecutor(4) as pool:
            return sorted(pool.map(one, range(4)))

    assert together(path, {"send_at": None}) == [200, 200, 200, 202]
    assert ScheduledAction.objects.for_workspace(project).filter(type="broadcast_fanout").count() == 1
    run(project)
    assert len(sent) == 1

    assert together(f"{P}/sequences/{series}/people", {"contact": str(person.pk)}) == [200, 200, 200, 201]
    assert SequenceEnrollment.objects.for_workspace(project).count() == 1


STEP = {"delay": {"value": 0, "unit": "minutes"}}


class TestSequence:
    def test_a_person_gets_the_words_of_each_step_in_order(self, project: Any, sent: list[Any]) -> None:
        bot = make_connection(project, platform="telegram")
        person = reachable(bot, "Olena")
        path = f"{P}/sequences/{call('post', f'{P}/sequences', {'name': 'Welcome'}).json()['id']}"
        who = {"contact": str(person.pk)}

        assert code(call("patch", path, {"status": "active"})) == (409, "no_steps")
        for position, words in enumerate(("One", "Two"), 1):
            body = {**STEP, "position": position, "message": text(words)}
            made = call("post", f"{path}/steps", body)
            assert made.status_code == 201, made.json()
            assert code(call("post", f"{path}/steps", body)) == (409, "position_taken")
        first, second = made.json()["steps"]
        assert (first["message"]["blocks"], first["automation"]) == (text("One")["blocks"], None)
        assert code(call("post", f"{path}/people", who)) == (409, "not_active")

        # "Two" goes first and gets other words. Nothing of this shows up among the automations.
        window = {"days": ["mon"], "start": "09:00", "end": "17:00", "contact_timezone": True}
        call("patch", f"{path}/steps/{second['id']}", {"position": 1, "message": text("New"), "window": window})
        shown = call("patch", f"{path}/steps/{second['id']}", {"position": 1}).json()["steps"]
        assert [row["message"]["blocks"][0]["text"] for row in shown] == ["New", "One"]
        assert (shown[0]["window"], shown[1]["window"]) == (window, None)
        assert call("get", f"{P}/automations").json()["data"] == []
        assert call("get", f"{P}/picklists").json()["flows"] == []

        assert call("patch", path, {"status": "active"}).json()["status"] == "active"
        run_ = call("post", f"{path}/people", who)
        assert (run_.status_code, call("post", f"{path}/people", who).status_code) == (201, 200)
        assert call("get", path).json()["steps"][0]["waiting"] == 1
        next_step(project)
        next_step(project)
        assert [message.blocks[0].text for _, message in sent] == ["New", "One"]
        assert call("get", path).json()["people"] == {"active": 0, "started": 1, "completed": 1}

        # Finished: a late repeat starts nothing, a wish for another run does, once.
        assert call("post", f"{path}/people", who).json()["status"] == "completed"
        once_more = {**who, "after": run_.json()["id"]}
        assert [call("post", f"{path}/people", once_more).status_code for _ in range(2)] == [201, 200]
        assert call("delete", f"{path}/people/{person.pk}").status_code == 204
        assert call("get", f"{path}/people").json()["total"] == 0
        assert call("get", f"{path}/people?status=unsubscribed").json()["total"] == 1

    def test_a_step_may_start_an_automation_and_leaves_nothing_live_behind(self, project: Any) -> None:
        path = f"{P}/sequences/{call('post', f'{P}/sequences', {'name': 'Welcome'}).json()['id']}"
        call("put", f"{P}/automations/a1", automation())
        assert code(call("post", f"{path}/steps", {**STEP, "position": 1, "automation": "a1"})) == (409, "not_live")
        call("put", f"{P}/automations/a1", automation(activate=True))
        made = call("post", f"{path}/steps", {**STEP, "position": 1, "message": text("One")}).json()["steps"][0]
        own = Flow.objects.for_workspace(project).exclude(name="Price").get()
        changed = call("patch", f"{path}/steps/{made['id']}", {"automation": "a1"}).json()["steps"][0]
        assert (changed["automation"], changed["message"]) == ({"key": "a1", "name": "Price"}, None)
        own.refresh_from_db()
        assert own.status == "archived"

        call("patch", path, {"status": "active"})
        assert code(call("delete", f"{path}/steps/{made['id']}")) == (409, "last_step")
        assert call("delete", path).status_code == 204
        assert call("get", f"{P}/automations/a1").json()["status"] == "active"

    def test_after_an_archive_the_steps_work_again_once_switched_on(self, project: Any) -> None:
        path = f"{P}/sequences/{call('post', f'{P}/sequences', {'name': 'Welcome'}).json()['id']}"
        call("post", f"{path}/steps", {**STEP, "position": 1, "message": text("One")})
        call("patch", path, {"status": "active"})
        call("delete", P)
        call("put", P, {"name": "Alpha"})
        shown = call("get", path).json()
        assert (shown["status"], shown["steps"][0]["live"]) == ("draft", False)
        shown = call("patch", path, {"status": "active"}).json()
        assert (shown["status"], shown["steps"][0]["live"]) == ("active", True)


class TestTemplates:
    def body(self, channel: Any, **extra: Any) -> dict[str, Any]:
        return {
            "channel": str(channel.pk),
            "name": "order_shipped",
            "language": "de",
            "category": "utility",
            "body": "Hallo {{1}}, Ihre Bestellung ist unterwegs.",
            "quick_replies": ["Danke"],
            "url_button": {"text": "Status", "url": "https://example.com/{{1}}"},
            **extra,
        }

    def test_from_draft_to_a_broadcast_outside_the_window(self, project: Any, meta: Any, sent: list[Any]) -> None:
        number = make_connection(project, platform="whatsapp")
        reachable(number, "Olena", open_=False)
        made = call("post", f"{P}/whatsapp-templates", self.body(number))
        assert made.status_code == 201, made.json()
        assert (made.json()["status"], made.json()["slots"]) == ("draft", ["body.1", "button.1.1"])
        path = f"{P}/whatsapp-templates/{made.json()['id']}"
        assert code(call("post", f"{P}/whatsapp-templates", self.body(number))) == (409, "name_taken")
        bad = call("post", f"{P}/whatsapp-templates", self.body(number, name="Üb er", footer="{{1}}"))
        assert code(bad) == (422, "invalid_template")
        assert set(bad.json()["error"]["detail"]["fields"]) == {"name", "footer_text"}

        assert code(call("post", f"{path}/refresh")) == (409, "not_submitted")
        meta.answer = APIError("Meta said no.")
        assert code(call("post", f"{path}/submit")) == (502, "meta_refused")
        assert call("get", path).json()["status"] == "draft"
        meta.answer = {"id": "meta-1"}
        meta.calls.clear()
        assert [call("post", f"{path}/submit").json()["status"] for _ in range(2)] == ["pending"] * 2
        assert meta.calls == [("POST", "waba/message_templates")]
        assert code(call("put", path, self.body(number))) == (409, "not_editable")

        use = {"id": made.json()["id"], "variables": {"body.1": "{{first_name}}", "button.1.1": "7"}}
        row = f"{P}/broadcasts/{draft(number)['id']}"
        assert code(call("patch", row, {"template": use})) == (409, "template_not_approved")
        assert code(call("post", f"{row}/send", {"send_at": None})) == (409, "needs_template")
        meta.answer = {"status": "APPROVED"}
        assert call("post", f"{path}/refresh").json()["status"] == "approved"
        assert code(call("patch", row, {"template": {**use, "variables": {}}})) == (422, "missing_variables")
        shown = call("patch", row, {"template": use}).json()
        assert (shown["message"], shown["template"]["variables"]) == (None, use["variables"])
        ask = {"channel": str(number.pk), "filter": EVERYONE, "template": use["id"]}
        assert call("post", f"{P}/broadcasts/audience", ask).json()["reachable"] == 1

        assert call("post", f"{row}/send", {"send_at": None}).status_code == 202
        assert code(call("delete", path)) == (409, "in_use")
        run(project)
        ((_, message),) = sent
        assert (message.template_ref, dict(message.template_variables)["body.1"]) == ("order_shipped/de", "Olena")

        meta.answer = {"status": "PAUSED", "rejected_reason": "NONE"}
        refused = call("post", f"{path}/refresh").json()
        assert (refused["status"], refused["rejected_reason"]) == ("rejected", "PAUSED")
        assert call("delete", path).status_code == 204
        assert meta.calls[-1][0] == "DELETE"

    def test_a_step_can_send_a_template(self, project: Any, meta: Any, sent: list[Any]) -> None:
        number = make_connection(project, platform="whatsapp")
        person = reachable(number, "Olena", open_=False)
        made = call("post", f"{P}/whatsapp-templates", self.body(number, url_button=None)).json()
        WhatsAppTemplate.objects.for_workspace(project).update(status="approved")
        path = f"{P}/sequences/{call('post', f'{P}/sequences', {'name': 'Order'}).json()['id']}"
        use = {"id": made["id"], "variables": {"body.1": "{{first_name}}"}}
        added = call("post", f"{path}/steps", {**STEP, "position": 1, "template": use})
        assert added.status_code == 201, added.json()
        assert added.json()["steps"][0]["template"] == use
        assert code(call("delete", f"{P}/whatsapp-templates/{made['id']}")) == (409, "in_use")
        call("patch", path, {"status": "active"})
        call("post", f"{path}/people", {"contact": str(person.pk)})
        next_step(project)
        assert sent[0][1].template_ref == "order_shipped/de"
        assert sent[0][1].blocks[0].text == "Hallo Olena, Ihre Bestellung ist unterwegs."


def test_nothing_is_reachable_from_another_project(project: Any) -> None:
    number = make_connection(project, platform="whatsapp")
    person = reachable(number, "Olena")
    cast = draft(number)["id"]
    series = call("post", f"{P}/sequences", {"name": "Welcome"}).json()["id"]
    step_ = call("post", f"{P}/sequences/{series}/steps", {**STEP, "position": 1, "message": text("One")})
    step_id = step_.json()["steps"][0]["id"]
    call("patch", f"{P}/sequences/{series}", {"status": "active"})
    template = call("post", f"{P}/whatsapp-templates", TestTemplates().body(number)).json()["id"]
    segment = call("post", f"{P}/segments", {"name": "All", "filter": EVERYONE}).json()["id"]

    call("put", "/projects/p2", {"name": "Beta"})
    other = call("get", "/projects/p2/broadcasts").json()
    assert other == {"data": [], "next_offset": None}
    for method, path, body in (
        ("get", f"broadcasts/{cast}", None),
        ("patch", f"broadcasts/{cast}", {"name": "x"}),
        ("delete", f"broadcasts/{cast}", None),
        ("post", f"broadcasts/{cast}/send", {"send_at": None}),
        ("post", f"broadcasts/{cast}/cancel", None),
        ("post", f"broadcasts/{cast}/duplicate", {}),
        ("post", "broadcasts", {"name": "x", "channel": str(number.pk)}),
        ("post", "broadcasts/audience", {"channel": str(number.pk), "filter": EVERYONE}),
        ("get", f"sequences/{series}", None),
        ("patch", f"sequences/{series}", {"name": "x"}),
        ("delete", f"sequences/{series}", None),
        ("post", f"sequences/{series}/steps", {**STEP, "position": 2, "message": text("x")}),
        ("patch", f"sequences/{series}/steps/{step_id}", {"position": 1}),
        ("delete", f"sequences/{series}/steps/{step_id}", None),
        ("get", f"sequences/{series}/people", None),
        ("post", f"sequences/{series}/people", {"contact": str(person.pk)}),
        ("delete", f"sequences/{series}/people/{person.pk}", None),
        ("get", f"whatsapp-templates/{template}", None),
        ("put", f"whatsapp-templates/{template}", TestTemplates().body(number)),
        ("post", "whatsapp-templates", TestTemplates().body(number)),
        ("post", f"whatsapp-templates/{template}/submit", None),
        ("post", f"whatsapp-templates/{template}/refresh", None),
        ("delete", f"whatsapp-templates/{template}", None),
    ):
        assert call(method, f"/projects/p2/{path}", body).status_code == 404, (method, path)

    # Nor can p2's own things be filled with p1's.
    own = make_connection(ManagedWorkspace.objects.get(key="p2").workspace, platform="telegram")
    mine = call("post", "/projects/p2/broadcasts", {"name": "x", "channel": str(own.pk)}).json()["id"]
    for body in ({"channel": str(number.pk)}, {"segment": segment}, {"template": {"id": template}}):
        assert call("patch", f"/projects/p2/broadcasts/{mine}", body).status_code == 404, body
    series2 = call("post", "/projects/p2/sequences", {"name": "Welcome"}).json()["id"]
    add = f"/projects/p2/sequences/{series2}"
    assert call("post", f"{add}/people", {"contact": str(person.pk)}).status_code == 404
    assert call("post", f"{add}/steps", {**STEP, "position": 1, "template": {"id": template}}).status_code == 404


def test_a_due_broadcast_is_on_its_way_and_a_taken_name_has_a_code(project: Any, sent: list[Any]) -> None:
    page = make_connection(project, platform="messenger")
    reachable(page, "Anna")
    path = f"{P}/broadcasts/{draft(page)['id']}"
    assert code(call("patch", path, {"message_tag": "SALE"})) == (422, "invalid_tag")
    call("patch", path, {"message_tag": "ACCOUNT_UPDATE"})
    assert call("patch", path, {"message_tag": ""}).json()["message_tag"] == ""
    assert call("post", f"{path}/send", {"send_at": None}).json()["status"] == "sending"
    first, second = (call("post", f"{P}/sequences", {"name": name}).json()["id"] for name in ("One", "Two"))
    assert code(call("post", f"{P}/sequences", {"name": "one"})) == (409, "name_taken")
    assert code(call("patch", f"{P}/sequences/{second}", {"name": "One"})) == (409, "name_taken")
    assert call("patch", f"{P}/sequences/{first}", {"name": "ONE"}).json()["name"] == "ONE"


def test_the_hours_of_a_project_are_those_of_berlin(project: Any) -> None:
    assert ManagedWorkspace.objects.get(key="p1").workspace.effective_timezone == "Europe/Berlin"
