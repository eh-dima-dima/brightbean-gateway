# ruff: noqa: F811
"""Conversations and contacts through the management API."""

import datetime as dt
import uuid
from typing import Any

import pytest
from apps.channels.events import SendResult, SendStatus
from apps.contacts.models import Contact
from apps.contacts.services import create_contact
from apps.flows.models import FlowExecution
from apps.inbox.models import ScheduledReply
from apps.messaging.models import ContactChannelIdentity, Conversation, Message, MessageDirection, MessageStatus
from apps.messaging.services import open_conversation
from django.http import HttpResponse
from django.utils import timezone
from tests.support import make_connection

from gateway_tests.test_management_api import _enabled, automation, call, project  # noqa: F401

pytestmark = pytest.mark.django_db


@pytest.fixture
def sent(monkeypatch: Any) -> list[Any]:
    """What reached the platform."""
    from apps.channels.registry import adapter_for

    out: list[Any] = []

    def send(self: Any, connection: Any, identity: Any, outbound: Any, *args: Any, **kwargs: Any) -> SendResult:
        out.append(outbound)
        return SendResult(status=SendStatus.SENT, provider_message_id=str(uuid.uuid4()))

    monkeypatch.setattr(type(adapter_for("instagram")), "send", send)
    return out


def write_in(workspace: Any, text: str = "Hello", *, name: str = "Olena", hours_ago: float = 1) -> Conversation:
    connection = getattr(workspace, "_channel", None) or make_connection(workspace, platform="instagram")
    workspace._channel = connection
    contact = create_contact(workspace, first_name=name, source="api")
    then = timezone.now() - dt.timedelta(hours=hours_ago)
    ContactChannelIdentity.objects.create(
        contact=contact,
        channel_connection=connection,
        platform_user_id=str(uuid.uuid4()),
        window_expires_at=then + dt.timedelta(hours=24),
        last_inbound_at=then,
        opt_in=True,
        opt_in_at=then,
        opt_in_source="message_in",
    )
    row = open_conversation(workspace=workspace, contact=contact, connection=connection)
    Message.objects.create(
        conversation=row,
        direction=MessageDirection.IN,
        status=MessageStatus.DELIVERED,
        body={"blocks": [{"type": "text", "text": text}]},
    )
    row.last_message_at = then
    row.save()
    return row


def at(row: Conversation, tail: str = "") -> str:
    return f"/projects/p1/conversations/{row.pk}{tail}"


def answer(text: str = "Hi", **extra: Any) -> dict[str, Any]:
    return {"token": str(uuid.uuid4()), "text": text, **extra}


class TestReading:
    def test_the_list_says_who_waits_until_the_thread_is_read(self, project: Any) -> None:
        old = write_in(project, "first", name="Markus", hours_ago=3)
        new = write_in(project, "second")
        found = call("get", "/projects/p1/conversations").json()

        assert [row["id"] for row in found["data"]] == [str(new.pk), str(old.pk)]
        assert (found["open"], found["done"], found["unread"]) == (2, 0, 2)
        assert found["data"][0]["preview"] == "second"

        assert call("post", at(new, "/read")).status_code == 204
        found = call("get", "/projects/p1/conversations").json()
        assert [row["unread"] for row in found["data"]] == [False, True]
        assert [row["id"] for row in call("get", "/projects/p1/conversations?q=mark").json()["data"]] == [str(old.pk)]

    def test_a_long_history_opens_step_by_step(self, project: Any) -> None:
        row = write_in(project, "0")
        for number in range(1, 120):
            Message.objects.create(
                conversation=row,
                direction=MessageDirection.IN,
                status=MessageStatus.DELIVERED,
                body={"blocks": [{"type": "text", "text": str(number)}]},
            )
        for limit, first, more in ((50, "70", True), (100, "20", True), (150, "0", False)):
            shown = call("get", at(row, f"?limit={limit}")).json()
            assert (shown["messages"][0]["parts"][0]["text"], shown["has_more"]) == (first, more)
            assert shown["messages"][-1]["parts"][0]["text"] == "119"

    def test_an_unsafe_address_from_a_stranger_never_leaves(self, project: Any) -> None:
        row = write_in(project)
        Message.objects.create(
            conversation=row,
            direction=MessageDirection.IN,
            status=MessageStatus.DELIVERED,
            body={
                "blocks": [
                    {"type": "image", "url": "javascript:alert(1)"},
                    {"type": "image", "url": "https://cdn.example.com/a.jpg"},
                    {"type": "media", "media_id": "abc", "media_kind": "audio"},
                ]
            },
        )
        answer = call("get", at(row))
        parts = answer.json()["messages"][-1]["parts"]
        assert "javascript" not in answer.content.decode()
        assert [part["type"] for part in parts] == ["unsupported", "image", "audio"]
        assert (parts[1]["held"], parts[2]["held"], parts[2]["url"]) == (False, True, "")

    def test_a_held_file_is_served_only_inside_its_project(self, project: Any, monkeypatch: Any) -> None:
        from apps.inbox import views

        row = write_in(project)
        body = {"blocks": [{"type": "media", "media_id": "abc", "media_kind": "image"}]}
        held = Message.objects.create(
            conversation=row, direction=MessageDirection.IN, status=MessageStatus.DELIVERED, body=body
        )
        asked: list[str] = []
        monkeypatch.setattr(views, "fetch_media", lambda connection, media_id: asked.append(media_id))
        monkeypatch.setattr(views, "media_response", lambda resolved: HttpResponse(b"png", content_type="image/png"))

        assert call("get", at(row, f"/messages/{held.pk}/media/0")).content == b"png"
        call("put", "/projects/p2", {"name": "Beta"})
        assert call("get", f"/projects/p2/conversations/{row.pk}/messages/{held.pk}/media/0").status_code == 404
        assert call("get", at(row, f"/messages/{held.pk}/media/0"), token="x" * 40).status_code == 401
        assert asked == ["abc"]

    def test_another_projects_conversation_is_not_found(self, project: Any) -> None:
        row = write_in(project)
        call("put", "/projects/p2", {"name": "Beta"})
        for method, tail, body in (
            ("get", "", None),
            ("post", "/read", None),
            ("post", "/messages", answer()),
            ("post", "/state", {"state": "done"}),
            ("post", "/automation", {"paused": True}),
        ):
            assert call(method, f"/projects/p2/conversations/{row.pk}{tail}", body).status_code == 404, tail
        contact = f"/projects/p2/contacts/{row.contact_id}"
        assert call("get", contact).status_code == 404
        assert call("delete", contact).status_code == 404


class TestAnswering:
    def test_a_repeated_answer_goes_out_once(self, project: Any, sent: list[Any]) -> None:
        row = write_in(project)
        body = answer("On Saturday at 10")
        first = call("post", at(row, "/messages"), body)
        second = call("post", at(row, "/messages"), body)

        assert first.status_code == second.status_code == 201
        assert first.json()["id"] == second.json()["id"]
        assert first.json()["status"] == "sent"
        assert [message.blocks[0].text for message in sent] == ["On Saturday at 10"]

    def test_a_note_stays_inside(self, project: Any, sent: list[Any]) -> None:
        row = write_in(project)
        note = call("post", at(row, "/messages"), answer("call back", note=True)).json()
        assert note["note"] is True
        assert sent == []

    def test_after_the_window_the_refusal_is_a_failed_message(self, project: Any, sent: list[Any]) -> None:
        row = write_in(project, hours_ago=24 * 30)
        assert call("get", at(row)).json()["reply"]["allowed"] is False
        said = call("post", at(row, "/messages"), answer()).json()
        assert (said["status"], said["can_retry"]) == ("failed", True)
        assert said["error"]
        assert sent == []

    @pytest.mark.parametrize(
        ("body", "code"),
        [
            (answer("  "), "empty"),
            (answer("x" * 1001), "too_long"),
            (answer("a\x00b"), "invalid_request"),
            (answer("", files=[{"kind": "image", "url": "http://example.com/a.jpg"}]), "invalid_request"),
            (answer("x", note=True, files=[{"kind": "image", "url": "https://example.com/a.jpg"}]), "invalid_request"),
        ],
    )
    def test_what_cannot_be_sent_is_refused_whole(self, project: Any, sent: list[Any], body: Any, code: str) -> None:
        refused = call("post", at(write_in(project), "/messages"), body)
        assert (refused.status_code, refused.json()["error"]["code"]) == (422, code)
        assert sent == []

    def test_a_channel_that_is_off_sends_nothing(self, project: Any, sent: list[Any]) -> None:
        row = write_in(project)
        channel = f"/projects/p1/channels/{row.channel_connection_id}"
        assert call("patch", channel, {"enabled": False}).status_code == 200
        assert call("get", at(row)).json()["reply"] == {"allowed": False, "code": "channel_off", "until": None}
        assert call("post", at(row, "/messages"), answer()).json()["error"]["code"] == "channel_off"
        assert call("post", at(row, "/messages"), answer(note=True)).status_code == 201
        assert sent == []

    def test_later_waits_and_can_be_cancelled(self, project: Any) -> None:
        row = write_in(project)
        soon = (timezone.now() + dt.timedelta(hours=2)).isoformat()
        body = answer("later", send_at=soon)
        made = call("post", at(row, "/scheduled"), body)
        assert made.status_code == 201
        assert [item["text"] for item in call("get", at(row)).json()["scheduled"]] == ["later"]
        assert call("delete", at(row, f"/scheduled/{made.json()['id']}")).status_code == 204
        assert call("get", at(row)).json()["scheduled"] == []
        assert call("post", at(row, "/scheduled"), body).json()["error"]["code"] == "cancelled"
        far = answer("x", send_at="9999-12-31T23:59:59-05:00")
        assert call("post", at(row, "/scheduled"), far).json()["error"]["code"] == "too_far"
        past = (timezone.now() - dt.timedelta(minutes=1)).isoformat()
        assert call("post", at(row, "/scheduled"), answer("x", send_at=past)).json()["error"]["code"] == "in_the_past"
        assert ScheduledReply.objects.for_workspace(project).count() == 1


class TestTakingOver:
    def waiting(self, project: Any) -> Conversation:
        """A person in the middle of an automation that waits for their answer."""
        row = write_in(project)
        body = automation(activate=True)
        body["graph"]["nodes"].append(
            {
                "id": "n2",
                "type": "smart_delay",
                "position": {"x": 0, "y": 0},
                "config": {"mode": "duration", "duration": {"value": 1, "unit": "days"}},
            }
        )
        body["graph"]["edges"] = [{"id": "e1", "source": "n1", "sourceHandle": "default", "target": "n2"}]
        saved = call("put", "/projects/p1/automations/a1", body)
        assert saved.status_code == 200, saved.json()
        assert call("post", f"/projects/p1/contacts/{row.contact_id}/start", {"automation": "a1"}).status_code == 202
        return row

    def test_a_pause_ends_the_automation_until_it_is_lifted(self, project: Any, sent: list[Any]) -> None:
        row = self.waiting(project)
        assert call("get", at(row)).json()["running"] == "Price"

        assert call("post", at(row, "/automation"), {"paused": True}).json() == {"paused": True, "stopped": 1}
        shown = call("get", at(row)).json()
        assert (shown["paused"], shown["paused_until"], shown["running"]) == (True, None, None)

        # An answer pauses for 30 minutes by itself. It must not shorten this.
        call("post", at(row, "/messages"), answer())
        assert call("get", at(row)).json()["paused_until"] is None
        call("post", at(row, "/automation"), {"paused": False})
        assert call("get", at(row)).json()["paused"] is False

    def test_starting_by_hand_answers_in_the_conversation_and_lifts_the_pause(
        self, project: Any, sent: list[Any]
    ) -> None:
        row = self.waiting(project)
        assert len(sent) == 1
        call("post", at(row, "/automation"), {"paused": True})
        path = f"/projects/p1/contacts/{row.contact_id}/start"
        assert call("post", path, {"automation": "a1", "conversation": str(row.pk)}).status_code == 202
        assert len(sent) == 2
        assert call("get", at(row)).json()["paused"] is False

        nobody = create_contact(project, first_name="Ira", source="api")
        refused = call("post", f"/projects/p1/contacts/{nobody.pk}/start", {"automation": "a1"})
        assert (refused.status_code, refused.json()["error"]["code"]) == (409, "no_channel")

    def test_the_thread_names_the_automation_that_answered(self, project: Any, sent: list[Any]) -> None:
        row = self.waiting(project)
        assert [m["automation"] for m in call("get", at(row)).json()["messages"]] == ["", "Price"]

    def test_a_draft_cannot_be_started(self, project: Any) -> None:
        row = write_in(project)
        call("put", "/projects/p1/automations/a1", automation())
        refused = call("post", f"/projects/p1/contacts/{row.contact_id}/start", {"automation": "a1"})
        assert (refused.status_code, refused.json()["error"]["code"]) == (409, "not_live")
        assert not FlowExecution.objects.for_workspace(project).exists()

    def test_closing_and_opening(self, project: Any) -> None:
        row = write_in(project)
        assert call("post", at(row, "/state"), {"state": "done"}).json() == {"state": "done"}
        assert call("get", "/projects/p1/conversations").json()["data"] == []
        assert len(call("get", "/projects/p1/conversations?state=done").json()["data"]) == 1
        assert call("post", at(row, "/state"), {"state": "open"}).json() == {"state": "open"}


class TestContacts:
    def test_the_card_is_edited_and_the_list_follows(self, project: Any) -> None:
        row = write_in(project)
        write_in(project, name="Markus")
        path = f"/projects/p1/contacts/{row.contact_id}"
        card = call("patch", path, {"phone": "+49 170 1"}).json()
        assert (card["phone"], card["name"]) == ("+49 170 1", "Olena")
        tag = call("post", f"{path}/tags", {"name": "price"}).json()["tags"][0]

        found = call("get", f"/projects/p1/contacts?tag={tag['id']}").json()
        assert (found["total"], found["data"][0]["id"]) == (1, str(row.contact_id))
        assert found["data"][0]["platforms"] == ["instagram"]
        assert call("get", "/projects/p1/contacts").json()["total"] == 2
        assert call("delete", f"{path}/tags/{tag['id']}").json()["tags"] == []

    def test_a_segment_is_a_saved_filter(self, project: Any) -> None:
        row = write_in(project)
        write_in(project, name="Markus")
        tag = call("post", f"/projects/p1/contacts/{row.contact_id}/tags", {"name": "price"}).json()["tags"][0]
        rule = {"source": "tag", "key": tag["id"], "op": "has"}
        body = {"name": "Asked", "filter": {"match": "all", "rules": [rule]}}
        made = call("post", "/projects/p1/segments", body)
        assert made.status_code == 201, made.json()
        path = f"/projects/p1/segments/{made.json()['id']}"

        assert call("get", f"/projects/p1/contacts?segment={made.json()['id']}").json()["total"] == 1
        options = call("get", "/projects/p1/contact-options").json()
        assert options["segments"][0]["filter"] == body["filter"]
        assert call("post", "/projects/p1/segments", {**body, "name": "B", "filter": {"x": 1}}).status_code == 422
        assert call("get", "/projects/p1/contacts?filter={").status_code == 422
        assert call("delete", path).status_code == 204

    def test_erasing_leaves_nothing_of_the_person(self, project: Any) -> None:
        row = write_in(project)
        assert call("delete", f"/projects/p1/contacts/{row.contact_id}").status_code == 204
        assert not Contact.objects.for_workspace(project).exists()
        assert not Message.objects.for_workspace(project).exists()

    def test_an_erasure_that_stopped_is_finished_by_the_worker(self, project: Any, monkeypatch: Any) -> None:
        from apps.contacts import erasure
        from apps.contacts.models import ContactErasure
        from apps.queueing.models import ScheduledAction

        row = write_in(project)
        path = f"/projects/p1/contacts/{row.contact_id}"
        with monkeypatch.context() as broken:
            broken.setattr(erasure, "run", lambda *args, **kwargs: 1 / 0)
            assert call("delete", path).status_code == 202
        assert Message.objects.for_workspace(project).exists()
        assert call("get", at(row)).status_code == 404
        assert call("get", "/projects/p1/conversations").json()["open"] == 0

        action = ScheduledAction.objects.for_workspace(project).get(type=erasure.ACTION_TYPE)
        erasure.handle_contact_erasure(action.payload, action)
        assert not Message.objects.for_workspace(project).exists()
        assert not ContactErasure.objects.for_workspace(project).filter(status="pending").exists()
