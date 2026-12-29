# ruff: noqa: F811
"""People, labels, reminders, rules and many contacts at once, through the management API."""

import datetime as dt
import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest
from apps.api.models import OutboundWebhook
from apps.billing.entitlements import count_seats
from apps.contacts import services
from apps.contacts.models import Contact, ContactErasure, CustomField, Tag
from apps.contacts.services import create_contact
from apps.flows.models import FlowStatus
from apps.flows.tests.routing_support import routing_adapter
from apps.flows.tests.support import inbound
from apps.flows.triggers.pipeline import route_events
from apps.inbox.models import InboxReminder, InboxRule
from apps.messaging.models import ContactChannelIdentity, Conversation
from apps.notifications.models import NotificationDelivery
from apps.queueing.models import ScheduledAction
from apps.queueing.worker import process_action
from django.db import connection as database
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from gateway.models import ImportPart, Person
from gateway_tests.test_broadcasts import STEP, text
from gateway_tests.test_inbox import at, write_in
from gateway_tests.test_management_api import _enabled, automation, call, project  # noqa: F401

pytestmark = pytest.mark.django_db

P = "/projects/p1"
ANNA, BEN = {"key": "acc_1", "name": "Anna"}, {"key": "acc_2", "name": "Ben"}


@pytest.fixture
def team(project: Any) -> Any:
    assert call("put", f"{P}/people", {"people": [ANNA, BEN]}).json() == {"data": [ANNA, BEN]}
    return project


@pytest.fixture
def elsewhere(project: Any) -> Any:
    """Another project with a label, a person and a conversation of its own."""
    from gateway.models import ManagedWorkspace

    call("put", "/projects/p2", {"name": "Other"})
    call("put", "/projects/p2/people", {"people": [{"key": "foreign", "name": "Eve"}]})
    return ManagedWorkspace.objects.get(key="p2").workspace


def label(name: str = "Urgent", project: str = "p1") -> str:
    made = call("post", f"/projects/{project}/labels", {"name": name, "color": "#ff0000"})
    assert made.status_code == 201, made.content
    return str(made.json()["id"])


def in_days(days: float) -> str:
    return (timezone.now() + dt.timedelta(days=days)).isoformat()


def reminder(**extra: Any) -> dict[str, Any]:
    return {"token": str(uuid.uuid4()), "person": "acc_1", "at": in_days(1), "note": "Call", **extra}


def rule(**extra: Any) -> dict[str, Any]:
    return {
        "name": "Prices",
        "conditions": {"words": [{"text": "price", "mode": "contains"}]},
        "actions": {"person": "acc_1"},
        **extra,
    }


def code(response: Any) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


def comes_in(row: Conversation, text: str, **extra: Any) -> None:
    person = ContactChannelIdentity.objects.for_workspace(row.workspace_id).get(contact=row.contact)
    with routing_adapter(row.channel_connection.platform):
        route_events(
            row.channel_connection,
            [inbound(row.channel_connection, text=text, user=person.platform_user_id, event_id=str(uuid.uuid4()))],
        )


class TestPeople:
    def test_they_take_no_seat_and_get_no_mail(self, team: Any) -> None:
        assert count_seats(team.organization) == 1
        call("put", f"{P}/people", {"people": [{**ANNA, "name": "Anna K."}, BEN]})
        people = list(Person.objects.for_workspace(team).select_related("user").order_by("key"))
        assert [row.user.name for row in people] == ["Anna K.", "Ben"]
        assert not any(row.user.has_usable_password() for row in people)
        assert code(call("put", f"{P}/people", {"people": [ANNA, ANNA]})) == (422, "invalid_request")

    def test_who_leaves_loses_conversations_reminders_and_rules(self, team: Any) -> None:
        row = write_in(team)
        call("put", at(row, "/assignee"), {"person": "acc_1"})
        call("post", at(row, "/reminders"), reminder())
        only = call("post", f"{P}/rules", rule()).json()["id"]
        both = call("post", f"{P}/rules", rule(actions={"person": "acc_1", "done": True})).json()["id"]

        assert call("put", f"{P}/people", {"people": [BEN]}).status_code == 200

        shown = call("get", at(row)).json()
        assert (shown["assignee"], shown["reminders"]) == (None, [])
        rules = {entry["id"]: entry for entry in call("get", f"{P}/rules").json()["data"]}
        assert (rules[only]["enabled"], rules[only]["actions"]["person"]) == (False, None)
        assert (rules[both]["enabled"], rules[both]["actions"]["done"]) == (True, True)
        assert code(call("put", at(row, "/assignee"), {"person": "acc_1"})) == (422, "unknown_person")

    def test_a_project_deleted_in_brightbean_takes_them_along(self, team: Any) -> None:
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*), count(*) FILTER (WHERE confdeltype = 'c') FROM pg_constraint WHERE"
                " conrelid IN ('gateway_person'::regclass, 'gateway_import_part'::regclass)"
                " AND contype = 'f'"
            )
            assert cursor.fetchone() == (3, 3)

    def test_the_contact_is_held_before_the_workspace(self, team: Any) -> None:
        """Brightbean's worker and rules hold the contact first: the other order could overwrite or deadlock."""
        row = write_in(team)
        made = call("post", at(row, "/reminders"), reminder()).json()["id"]
        call("post", at(row, "/reminders"), reminder())
        for method, path, body, then in (
            ("put", at(row, "/assignee"), {"person": "acc_1"}, "workspaces_workspace"),
            ("delete", f"{P}/reminders/{made}", None, "inbox_"),
            ("put", f"{P}/people", {"people": [BEN]}, "workspaces_workspace"),
        ):
            with CaptureQueriesContext(database) as seen:
                assert call(method, path, body).status_code in {200, 204}
            locks = [q["sql"] for q in seen if "pg_advisory_xact_lock" in q["sql"] or "FOR " in q["sql"]]
            assert "pg_advisory_xact_lock" in locks[0], path
            assert then in locks[1], path


class TestConversations:
    def test_assign_label_and_filter(self, team: Any) -> None:
        mine, other = write_in(team, name="Olena"), write_in(team, name="Markus")
        mark = label()
        assert call("put", at(mine, "/assignee"), {"person": "acc_1"}).json() == {"assignee": ANNA}
        shown = {"id": mark, "name": "Urgent", "color": "#ff0000"}
        for _ in range(2):
            assert call("put", at(mine, f"/labels/{mark}")).json() == {"labels": [shown]}

        def found(query: str) -> list[str]:
            return [row["id"] for row in call("get", f"{P}/conversations?{query}").json()["data"]]

        assert found("assignee=acc_1") == found(f"label={mark}") == [str(mine.pk)]
        assert found("assignee=none") == [str(other.pk)]
        assert found("assignee=acc_2") == []
        assert code(call("get", f"{P}/conversations?assignee=nobody")) == (422, "unknown_person")
        assert call("get", at(mine)).json()["labels"] == [shown]

        assert call("put", at(mine, "/assignee"), {"person": None}).json() == {"assignee": None}
        for _ in range(2):
            assert call("delete", at(mine, f"/labels/{mark}")).json() == {"labels": []}

    def test_twenty_labels_are_the_most(self, team: Any) -> None:
        row = write_in(team)
        marks = [label(f"L{number}") for number in range(21)]
        for mark in marks[:20]:
            assert call("put", at(row, f"/labels/{mark}")).status_code == 200
        assert call("put", at(row, f"/labels/{marks[0]}")).status_code == 200
        assert code(call("put", at(row, f"/labels/{marks[20]}"))) == (409, "too_many_labels")

    def test_labels_themselves(self, team: Any) -> None:
        mark, row = label(), write_in(team)
        call("put", at(row, f"/labels/{mark}"))
        assert call("get", f"{P}/labels").json()["data"][0]["conversations"] == 1
        assert code(call("post", f"{P}/labels", {"name": "urgent", "color": "#000000"})) == (409, "name_taken")
        assert call("patch", f"{P}/labels/{mark}", {"name": "Hot"}).json()["color"] == "#ff0000"
        made = call("post", f"{P}/rules", rule(actions={"labels": [mark]})).json()
        assert call("delete", f"{P}/labels/{mark}").status_code == 204
        assert call("get", at(row)).json()["labels"] == []
        assert call("get", f"{P}/rules").json()["data"][0] == {
            **made,
            "enabled": False,
            "actions": {"labels": [], "person": None, "done": False},
        }

    def test_nothing_of_another_project_is_reachable(self, team: Any, elsewhere: Any) -> None:
        mine, theirs, mark = write_in(team), write_in(elsewhere), label("Theirs", "p2")
        for stranger in ("foreign", ""):
            assert code(call("put", at(mine, "/assignee"), {"person": stranger})) == (422, "unknown_person")
        assert call("put", at(mine, f"/labels/{mark}")).status_code == 404
        assert call("put", at(theirs, "/assignee"), {"person": "acc_1"}).status_code == 404
        assert code(call("post", f"{P}/rules", rule(actions={"labels": [mark]}))) == (422, "unknown_label")
        channel = {"channels": [str(theirs.channel_connection_id)]}
        assert code(call("post", f"{P}/rules", rule(conditions=channel))) == (422, "unknown_channel")
        assert call(
            "post", f"{P}/contacts/bulk", {"contacts": [str(theirs.contact_id)], "action": "add_tag", "tag": "x"}
        ).json() == {"changed": 0, "unchanged": 0, "failed": [str(theirs.contact_id)]}


class TestReminders:
    def test_it_waits_becomes_due_and_is_put_away(self, team: Any) -> None:
        row, body = write_in(team), reminder()
        made = call("post", at(row, "/reminders"), body)
        assert made.status_code == 201
        assert call("post", at(row, "/reminders"), body).json()["id"] == made.json()["id"]
        call("post", at(row, "/reminders"), reminder(person="acc_2", at=in_days(0.5)))
        assert made.json() == call("get", at(row)).json()["reminders"][1]

        stored = InboxReminder.objects.for_workspace(team).get(pk=made.json()["id"])
        process_action(stored.action)
        listed = call("get", f"{P}/reminders").json()
        assert [(entry["person"], entry["status"]) for entry in listed["data"]] == [(ANNA, "due"), (BEN, "waiting")]
        assert listed["due"] == 1
        assert listed["data"][0]["conversation"]["contact"]["name"] == "Olena"
        assert call("get", f"{P}/reminders?person=acc_2").json()["due"] == 0
        assert not NotificationDelivery.objects.exists()

        for entry in listed["data"]:
            assert call("delete", f"{P}/reminders/{entry['id']}").status_code == 204
            assert call("delete", f"{P}/reminders/{entry['id']}").status_code == 404
        assert call("get", f"{P}/reminders").json()["data"] == []

    def test_refusals_and_a_deleted_person(self, team: Any) -> None:
        row = write_in(team)
        assert code(call("post", at(row, "/reminders"), reminder(at=in_days(-1)))) == (422, "in_the_past")
        assert code(call("post", at(row, "/reminders"), reminder(at=in_days(400)))) == (422, "too_far")
        assert code(call("post", at(row, "/reminders"), reminder(note="a\x00"))) == (422, "invalid_request")
        call("post", at(row, "/reminders"), reminder())
        Contact.objects.for_workspace(team).filter(pk=row.contact_id).update(status="deleted")
        assert call("get", f"{P}/reminders").json()["data"] == []


class TestRules:
    def test_a_rule_really_acts_on_a_message(self, team: Any) -> None:
        row, mark = write_in(team), label()
        made = call("post", f"{P}/rules", rule(actions={"labels": [mark], "person": "acc_1", "done": True}))
        assert made.status_code == 201
        assert made.json()["warnings"] == []

        comes_in(row, "hello")
        assert call("get", at(row)).json()["assignee"] is None
        comes_in(row, "What is the PRICE?")
        shown = call("get", at(row)).json()
        assert (shown["assignee"], shown["labels"][0]["id"], shown["state"]) == (ANNA, mark, "done")

        call("put", at(row, "/assignee"), {"person": "acc_2"})
        comes_in(row, "price again")
        assert call("get", at(row)).json()["assignee"] == BEN

    def test_what_a_rule_needs(self, team: Any) -> None:
        everybody = {"contact": {"match": "all", "rules": []}}
        assert code(call("post", f"{P}/rules", rule(conditions={}))) == (422, "no_conditions")
        assert code(call("post", f"{P}/rules", rule(conditions=everybody))) == (422, "no_conditions")
        assert code(call("post", f"{P}/rules", rule(actions={}))) == (422, "no_actions")
        # Dropped in silence they would leave a rule that does less than it says.
        blank = {"words": [{"text": "price"}, {"text": "  "}]}
        assert code(call("post", f"{P}/rules", rule(conditions=blank))) == (422, "blank_word")
        nobody = rule(actions={"person": "", "done": True})
        assert code(call("post", f"{P}/rules", nobody)) == (422, "unknown_person")
        broken = {"contact": {"match": "all", "rules": [{"source": "tag", "op": "has", "key": str(uuid.uuid4())}]}}
        assert code(call("post", f"{P}/rules", rule(conditions=broken))) == (422, "invalid_filter")

    def test_change_order_and_try(self, team: Any) -> None:
        write_in(team, "price please")
        write_in(team, "hello")
        first = call("post", f"{P}/rules", rule(name="A")).json()
        second = call("post", f"{P}/rules", rule(name="B")).json()
        turned = call("post", f"{P}/rules/order", {"ids": [second["id"], first["id"]]}).json()["data"]
        assert [entry["name"] for entry in turned] == ["B", "A"]
        assert call("put", f"{P}/rules/{first['id']}", rule(name="A", enabled=False)).json()["enabled"] is False
        tried = call("post", f"{P}/rules/test", {"conditions": rule()["conditions"]}).json()
        assert (tried["checked"], tried["matched"], tried["examples"][0]["text"]) == (2, 1, "price please")
        assert call("delete", f"{P}/rules/{first['id']}").status_code == 204
        assert InboxRule.objects.for_workspace(team).count() == 1


class TestManyContacts:
    def test_the_dry_run_says_what_the_import_does(self, project: Any) -> None:
        create_contact(project, first_name="Old", email="old@example.com")
        create_contact(project, first_name="Phone", phone="+491")
        agreed = call("post", f"{P}/fields", {"name": "Agreed", "type": "boolean"}).json()["id"]
        since = call("post", f"{P}/fields", {"name": "Since", "type": "date"}).json()["id"]
        body = {
            "columns": {
                "0": "first_name",
                "1": "email",
                "2": "phone",
                "3": "tags",
                "4": f"field:{agreed}",
                "5": f"field:{since}",
            },
            "rows": [
                ["New", "new@example.com", "", "vip; Berlin", "ja", "21.08.2026"],
                ["New again", "NEW@example.com", "", "", "", ""],
                ["Older", "old@example.com", "'+492", "", "", ""],
                ["", "", "+491", "vip", "", ""],
                ["Bad", "nope", "", "", "", ""],
                ["Bad", "", "+493", "", "maybe", ""],
                ["", "", "", "", "", ""],
            ],
        }
        dry = call("post", f"{P}/contacts/import", body).json()
        assert Contact.objects.for_workspace(project).count() == 2
        assert (dry["created"], dry["updated"], dry["skipped"]) == (1, 3, 1)
        assert [(entry["row"], entry["column"], entry["code"]) for entry in dry["errors"]] == [
            (4, "email", "bad_email"),
            (5, f"field:{agreed}", "bad_value"),
        ]
        stored = {**body, "write": True, "token": str(uuid.uuid4())}
        assert call("post", f"{P}/contacts/import", stored).json() == dry
        assert Contact.objects.for_workspace(project).count() == 3
        assert Contact.objects.for_workspace(project).get(email="old@example.com").phone == "+492"

        skipped = call(
            "post", f"{P}/contacts/import", {**stored, "existing": "skip", "token": str(uuid.uuid4())}
        ).json()
        assert (skipped["created"], skipped["updated"], skipped["skipped"]) == (0, 0, 5)

        # What goes out comes in again unchanged.
        file = b"".join(call("get", f"{P}/contacts/export?q=old@").streaming_content).decode("utf-8")
        assert file.startswith("\ufeffid,first_name")
        assert "'+492" in file
        assert "new@example.com" not in file

    @pytest.mark.parametrize(
        ("columns", "expected"),
        [
            ({}, "no_columns"),
            ({"0": "email", "1": "email"}, "column_twice"),
            ({"0": f"field:{uuid.uuid4()}"}, "unknown_field"),
            ({"0": "status"}, "unknown_field"),
            ({"9" * 5000: "email"}, "invalid_request"),
        ],
    )
    def test_columns_that_cannot_be(self, project: Any, columns: Any, expected: str) -> None:
        refused = call("post", f"{P}/contacts/import", {"columns": columns, "rows": [["a", "b"]]})
        assert code(refused) == (422, expected)

    def test_the_dry_run_knows_a_person_by_what_the_rows_before_left(self, project: Any) -> None:
        create_contact(project, first_name="Old", email="old@example.com", phone="+490")
        OutboundWebhook.objects.create(
            workspace=project, url="https://example.com/", secret="s", events=["contact.created", "contact.tag_added"]
        )
        body = {
            "columns": {"0": "email", "1": "phone", "2": "tags"},
            "rows": [
                ["a@example.com", "+49  1", "vip"],
                ["", "+49 1", ""],
                ["old@example.com", "+492", ""],
                ["", "+492", ""],
                ["", "+490", ""],
            ],
        }
        dry = call("post", f"{P}/contacts/import", body).json()
        assert dry == {"created": 2, "updated": 3, "skipped": 0, "errors": []}
        assert Contact.objects.for_workspace(project).count() == 1
        assert not Tag.objects.for_workspace(project).exists()
        assert not ScheduledAction.objects.for_workspace(project).exists()

        assert call("post", f"{P}/contacts/import", {**body, "write": True, "token": str(uuid.uuid4())}).json() == dry
        assert ScheduledAction.objects.for_workspace(project).count() == 3

    def test_a_row_that_cannot_be_stored_stops_no_other(self, project: Any, monkeypatch: Any) -> None:
        body = {
            "columns": {"0": "first_name", "1": "phone", "2": "tags"},
            "rows": [["x" * 151, "", ""], ["", "1" * 33, ""], ["\ud800", "", ""], ["A", "", "broken"], ["B", "", "ok"]],
            "write": True,
            "token": str(uuid.uuid4()),
        }
        real = services.add_tag

        def add_tag(contact: Any, tag: Any) -> bool:
            if tag.name == "broken":
                with database.cursor() as cursor:
                    cursor.execute("SELECT 1/0")
            return real(contact, tag)

        monkeypatch.setattr(services, "add_tag", add_tag)
        done = call("post", f"{P}/contacts/import", body).json()
        assert [(entry["row"], entry["column"], entry["code"]) for entry in done["errors"]] == [
            (0, "first_name", "too_long"),
            (1, "phone", "too_long"),
            (2, "", "bad_character"),
            (3, "", "refused"),
        ]
        assert [row.first_name for row in Contact.objects.for_workspace(project)] == ["B"]

        ids = [str(row.pk) for row in Contact.objects.for_workspace(project)]
        many = {"contacts": ids, "action": "add_tag", "tag": "broken"}
        assert call("post", f"{P}/contacts/bulk", many).json() == {"changed": 0, "unchanged": 0, "failed": ids}

    def test_an_export_starts_no_formula(self, project: Any) -> None:
        create_contact(project, first_name="=HYPERLINK(1)")
        file = b"".join(call("get", f"{P}/contacts/export").streaming_content).decode("utf-8")
        assert "'=HYPERLINK(1)" in file

    def test_bulk(self, project: Any) -> None:
        rows = [write_in(project, name=name) for name in ("A", "B")]
        ids, gone = [str(row.contact_id) for row in rows], str(uuid.uuid4())

        def bulk(**body: Any) -> Any:
            return call("post", f"{P}/contacts/bulk", {"contacts": [*ids, gone], **body})

        assert bulk(action="add_tag", tag="VIP").json() == {"changed": 2, "unchanged": 0, "failed": [gone]}
        assert bulk(action="add_tag", tag="vip").json()["unchanged"] == 2
        assert call("get", f"{P}/contact-options").json()["tags"][0]["people"] == 2
        assert bulk(action="remove_tag", tag="vip").json()["changed"] == 2
        assert bulk(action="remove_tag", tag="never").json()["unchanged"] == 2
        series = call("post", f"{P}/sequences", {"name": "S"}).json()["id"]
        assert code(bulk(action="subscribe_series", series=series)) == (409, "not_active")
        call("post", f"{P}/sequences/{series}/steps", {**STEP, "position": 1, "message": text("One")})
        assert call("patch", f"{P}/sequences/{series}", {"status": "active"}).status_code == 200
        assert bulk(action="subscribe_series", series=series).json() == {"changed": 2, "unchanged": 0, "failed": [gone]}
        assert bulk(action="subscribe_series", series=series).json()["unchanged"] == 2

        assert bulk(action="erase").json() == {"changed": 2, "unchanged": 0, "failed": [gone]}
        assert call("get", f"{P}/contacts").json()["total"] == 0
        for record in ContactErasure.objects.for_workspace(project):
            assert record.status == "pending"
        for action in ScheduledAction.objects.for_workspace(project).filter(type="contact_erasure"):
            process_action(action)
        assert not Contact.objects.for_workspace(project).filter(pk__in=ids).exists()

    def test_fields_and_tags(self, project: Any) -> None:
        row = create_contact(project, first_name="A")
        field = call("post", f"{P}/fields", {"name": "City", "type": "text"}).json()
        assert code(call("post", f"{P}/fields", {"name": "city", "type": "text"})) == (409, "name_taken")
        call("put", f"{P}/contacts/{row.pk}/fields/{field['id']}", {"value": "Berlin"})
        gone = create_contact(project, first_name="B")
        call("put", f"{P}/contacts/{gone.pk}/fields/{field['id']}", {"value": "Bonn"})
        Contact.objects.for_workspace(project).filter(pk=gone.pk).update(status="deleted")
        assert call("get", f"{P}/contact-options").json()["fields"] == [{**field, "people": 1}]
        assert call("patch", f"{P}/fields/{field['id']}", {"name": "Town"}).json() == {**field, "name": "Town"}
        assert call("delete", f"{P}/fields/{field['id']}").json() == {"people": 1}
        assert not CustomField.objects.for_workspace(project).exists()
        for name in ("one", "two"):
            call("post", f"{P}/contacts/{row.pk}/tags", {"name": name})
        tags = {tag["name"]: tag["id"] for tag in call("get", f"{P}/contact-options").json()["tags"]}
        assert code(call("patch", f"{P}/tags/{tags['one']}", {"name": "TWO"})) == (409, "name_taken")
        assert call("patch", f"{P}/tags/{tags['one']}", {"name": "One"}).json()["name"] == "One"
        assert call("delete", f"{P}/tags/{tags['one']}").json() == {"people": 1}


class TestPosts:
    def test_new_posts_count_at_once_and_the_draft_stays_a_draft(self, project: Any) -> None:
        from apps.flows.triggers.matching import _match_comment
        from apps.flows.triggers.services import triggers_for
        from tests.support import make_connection

        from gateway import automations

        make_connection(project, platform="instagram")
        body = automation()
        body["triggers"] = [{"type": "comment", "config": {"post_scope": "all", "include_keywords": ["info"]}}]
        live = call("put", f"{P}/automations/c1", {**body, "activate": True})
        assert live.json()["status"] == FlowStatus.ACTIVE, live.content
        draft = {**automation("Draft"), "triggers": body["triggers"]}
        call("put", f"{P}/automations/c1", draft)
        before = call("get", f"{P}/automations/c1").json()

        def fires(post: str) -> bool:
            from types import SimpleNamespace

            trigger = triggers_for(automations.get(project, "c1")).get()
            seen = SimpleNamespace(post_id=post, is_top_level_comment=True, text="info")
            return _match_comment(trigger, seen)  # type: ignore[arg-type]

        assert fires("1")
        changed = call("put", f"{P}/automations/c1/posts", {"post_ids": ["2", "3"]})
        assert changed.json() == {"post_ids": ["2", "3"], "live": True}
        assert (fires("1"), fires("2")) == (False, True)
        after = call("get", f"{P}/automations/c1").json()
        assert (after["graph"], after["live_graph"]) == (before["graph"], before["live_graph"])
        assert after["graph"] != after["live_graph"]
        assert after["triggers"][0]["config"]["include_keywords"] == ["info"]

        assert call("put", f"{P}/automations/c1/posts", {"post_ids": []}).json()["post_ids"] == []
        assert not fires("2")
        assert call("put", f"{P}/automations/c1/posts", {"post_ids": ["1", "1"]}).status_code == 422
        assert call("put", f"{P}/automations/none/posts", {"post_ids": []}).status_code == 404
        call("put", f"{P}/automations/k1", automation())
        assert code(call("put", f"{P}/automations/k1/posts", {"post_ids": []})) == (409, "no_comment_trigger")


def part(**extra: Any) -> dict[str, Any]:
    """Somebody without an address: nothing but the token could tell a repeat."""
    return {"columns": {"0": "first_name"}, "rows": [["Nameless"]], "write": True, **extra}


def test_a_part_is_remembered_for_a_week(project: Any) -> None:
    assert code(call("post", f"{P}/contacts/import", part())) == (422, "invalid_request")
    token = str(uuid.uuid4())
    first = call("post", f"{P}/contacts/import", part(token=token)).json()
    assert call("post", f"{P}/contacts/import", part(token=token)).json() == first
    assert first["created"] == Contact.objects.for_workspace(project).count() == 1

    # A refused part leaves no memory behind.
    other = str(uuid.uuid4())
    assert call("post", f"{P}/contacts/import", part(token=other, columns={})).status_code == 422
    assert call("post", f"{P}/contacts/import", part(token=other)).json()["created"] == 1

    old = timezone.now() - dt.timedelta(days=8)
    ImportPart.objects.for_workspace(project).filter(token=token).update(created_at=old)
    call("post", f"{P}/contacts/import", part(token=str(uuid.uuid4())))
    assert not ImportPart.objects.for_workspace(project).filter(token=token).exists()


@pytest.mark.django_db(transaction=True)
def test_a_part_sent_four_times_at_once_is_stored_once(project: Any) -> None:
    body, gate = part(token=str(uuid.uuid4())), Barrier(4)

    def send(_: int) -> Any:
        try:
            gate.wait(timeout=20)
            return call("post", f"{P}/contacts/import", body).json()
        finally:
            database.close()

    with ThreadPoolExecutor(4) as pool:
        answers = list(pool.map(send, range(4)))
    assert answers == [{"created": 1, "updated": 0, "skipped": 0, "errors": []}] * 4
    assert Contact.objects.for_workspace(project).count() == 1
